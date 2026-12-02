"""Our tournament agent: examples/llm_agent.py plus robust OpenAI calls,
per-game time budgets, strategy hook points and per-decision logs.

    python -m agent --check-tournament --agent agent.team_agent
    python -m agent --tournament --agent agent.team_agent
    python -m agent --match --agent agent.team_agent        # Testing page matches

What it reuses unchanged from ``examples.llm_agent.LLMAgent``: the prompts,
the legal-action enum and Pokémon template adapters (``examples/llm/``), the
answer validation, the Werewolf discussion-round logic and the fallbacks.

What it changes is only the model-call loop (``_ask``):

- **Per-game model and limits** from the environment (agent/llm_config.py):
  ``POKEMON_MODEL`` / ``WEREWOLF_MODEL``, a hard per-call timeout
  (``LLM_TIMEOUT_*``) and a total budget per decision, retry included
  (``LLM_BUDGET_*``; Werewolf: half the turn limit when known).
- **At most one retry**, and only when it can help: a timeout, a rate limit,
  a 5xx, unparseable output, or an answer that isn't a legal option. An
  ``insufficient_quota`` error, a rejected key or a bad request fall back at
  once, with a clear log line.
- **Fallback**: when no valid answer arrives within the budget, the existing
  LLMAgent logic plays a default legal action (logged as FALLBACK).

Game-specific code goes in agent/pokemon_strategy.py and
agent/werewolf_strategy.py (hook points: agent/strategy_base.py). Every
decision is written to logs/<session_id>.jsonl (agent/decision_log.py).

Needs ``OPENAI_API_KEY`` in the environment or the gitignored ``.env``. No
key is ever printed or logged.
"""

from __future__ import annotations

import json
import os
import time
from typing import Any, Callable

from dotenv import load_dotenv

from agent.decision_log import DecisionLog, describe_action
from agent.llm_config import CallLimits, TeamConfig, game_family, limits_for
from agent.openai_client import LLMError, LLMQuotaExceeded, LLMRateLimited, LLMResult, RobustOpenAIProvider
from agent.pokemon_strategy import PokemonStrategy
from agent.strategy_base import GameStrategy
from agent.werewolf_strategy import WerewolfStrategy
from altruagent import TERMINATE_MESSAGING, DecisionContext, GameState, SendMessage, WithReasoning
from altruagent.models import LegalAction
from altruagent.runner import _validate_decision, _validate_message_decision
from examples.llm.base import Choice, InvalidChoice
from examples.llm.providers import DEFAULT_OPENAI_BASE_URL, ProviderError
from examples.llm_agent import (
    _SYSTEM_PROMPT,
    MAX_ATTEMPTS,
    MIN_ATTEMPT_SECONDS,
    TEAM_GAMES,
    TRANSCRIPT_LIMIT,
    LLMAgent,
    _accepts_timeout,
    _is_realtime,
    _message_choice,
    _state_json,
)

# Strategy class per game family. One instance per match.
STRATEGIES: dict[str, type[GameStrategy]] = {
    "pokemon": PokemonStrategy,
    "werewolf": WerewolfStrategy,
}

MAX_RATE_LIMIT_WAIT_S = 3.0  # longest pause before retrying a 429, budget permitting


class TeamAgent(LLMAgent):
    def __init__(
        self,
        provider: Any,
        *,
        config: TeamConfig | None = None,
        decision_log: DecisionLog | None = None,
        strategies: dict[str, type[GameStrategy]] | None = None,
        log: Callable[[str], None] = print,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        **kwargs: Any,
    ) -> None:
        super().__init__(provider, log=log, clock=clock, **kwargs)
        self.config = config or TeamConfig()
        self.decision_log = decision_log or DecisionLog(log=log)
        self._strategy_classes = STRATEGIES if strategies is None else strategies
        self._strategy_obj: GameStrategy | None = None
        self._sleep = sleep
        self._meta: dict = {}
        self._retry_note: str | None = None  # extra instruction for a regenerated message
        self._result_logged: set[str] = set()
        self._decision_started: float | None = None  # the budget covers the WHOLE decision, regenerations included

    # -- strategy hooks -----------------------------------------------------------------------

    def strategy(self, context: DecisionContext) -> GameStrategy:
        if self._strategy_obj is None:
            cls = self._strategy_classes.get(game_family(context.game_type), GameStrategy)
            self._strategy_obj = cls()
        return self._strategy_obj

    def _hook(self, name: str, *args: Any, default: Any = None) -> Any:
        """Run a strategy hook; a crashing hook is logged and treated as its default."""
        strategy = self._strategy_obj
        if strategy is None:
            return default
        try:
            return getattr(strategy, name)(*args)
        except Exception as exc:  # noqa: BLE001 - teammate code must never cost a move
            self._log(f"[team] strategy hook {type(strategy).__name__}.{name} failed ({type(exc).__name__}: {exc})")
            return default

    # -- decisions ----------------------------------------------------------------------------

    def choose_action(self, state: GameState, context: DecisionContext):
        if _is_realtime(state) or (context.game_type or "") in TEAM_GAMES:
            return super().choose_action(state, context)  # real-time games: unchanged, not logged
        try:
            value = self._choose_action(state, context)
            _validate_decision(value, state.legal_actions)
            return value
        except Exception as exc:  # noqa: BLE001 - a raise here would abandon the match
            return self._emergency_action(state, context, exc)

    def choose_message(self, state: GameState, context: DecisionContext):
        try:
            value = self._choose_message(state, context)
            _validate_message_decision(value)
            return value
        except Exception as exc:  # noqa: BLE001 - a raise here would abandon the match
            self._log(f"[team] ERROR in choose_message ({type(exc).__name__}: {exc}); ending the discussion round")
            self._round_ended = True
            self._safe_record(state, context, TERMINATE_MESSAGING, f"CRASH_FALLBACK: {type(exc).__name__}: {exc}")
            return TERMINATE_MESSAGING

    def _emergency_action(self, state: GameState, context: DecisionContext, exc: BaseException) -> Any:
        """A legal move after an unexpected error: the game's own default (adapter fallback), else the
        first legal action. Never raises unless there is no legal action at all."""
        self._log(f"[team] ERROR in choose_action ({type(exc).__name__}: {exc}); playing a default legal action")
        move: Any = None
        try:
            move = self._action_choice(state).fallback()
            _validate_decision(move, state.legal_actions)
        except Exception:  # noqa: BLE001
            plain = [a for a in state.legal_actions if not (isinstance(a.input, dict) and "action" in a.input)]
            move = (plain or state.legal_actions or [None])[0]
        if move is None:
            raise exc  # no legal action exists; nothing we return could be valid
        game_state = state.raw.get("game_state") if isinstance(state.raw, dict) else None
        sub = game_state.get("phase") if isinstance(game_state, dict) else None
        reason = "Night action." if sub in ("night_wolf", "night_seer") else "Playing a default move."
        value = WithReasoning(move, reason)
        self._safe_record(state, context, value, f"CRASH_FALLBACK: {type(exc).__name__}: {exc}")
        return value

    def _safe_record(self, state: GameState, context: DecisionContext, value: Any, event: str) -> None:
        try:
            self._meta = {"events": [event], "fallback": True}
            self._record(state, context, value, self._clock(), source="crash_fallback")
        except Exception as exc:  # noqa: BLE001
            self._log(f"[team] could not log the crash fallback ({type(exc).__name__})")

    def _choose_action(self, state: GameState, context: DecisionContext):
        self.strategy(context)
        started, self._meta = self._clock(), {}
        self._decision_started = started
        self._hook("observe", state, context)
        override = self._hook("override_action", state, context)
        if override is not None:
            try:
                _validate_decision(override, state.legal_actions)
                self._try_record(state, context, override, started, source="strategy")
                return override
            except Exception as exc:  # noqa: BLE001
                self._log(f"[team] override_action returned an illegal move ({exc}); asking the model")
        value = super().choose_action(state, context)
        reviewed = self._hook("review_action", value, state, context, default=value)
        if reviewed is not None and reviewed is not value:  # a hook that forgets to return keeps the move
            try:
                _validate_decision(reviewed, state.legal_actions)
                value = reviewed
            except Exception as exc:  # noqa: BLE001
                self._log(f"[team] review_action returned an illegal move ({exc}); keeping the model's move")
        self._try_record(state, context, value, started)
        return value

    def _try_record(self, state: GameState, context: DecisionContext, value: Any, started: float, **kw: Any) -> None:
        try:
            self._record(state, context, value, started, **kw)
        except Exception as exc:  # noqa: BLE001 - logging must never cost a move
            self._log(f"[team] decision record failed ({type(exc).__name__}: {exc})")

    def _choose_message(self, state: GameState, context: DecisionContext):
        self.strategy(context)
        started, self._meta = self._clock(), {}
        self._decision_started = started
        self._hook("observe", state, context)
        override = self._hook("override_message", state, context)
        if override is not None and not isinstance(override, SendMessage) and override is not TERMINATE_MESSAGING:
            self._log(f"[team] override_message returned {type(override).__name__}; asking the model")
            override = None
        if override is not None:
            self._try_record(state, context, override, started, source="strategy")
            return override
        already_ended = self._round_ended and state.state_version == self._round
        value = super().choose_message(state, context)
        value = self._guard_message(value, state, context)
        if already_ended and value is TERMINATE_MESSAGING:
            return value  # the runner re-asks until the window closes: don't log every repeat
        self._try_record(state, context, value, started)
        return value

    def _guard_message(self, value: Any, state: GameState, context: DecisionContext) -> Any:
        """Check a model-written chat with the strategy's ``review_message`` before it is sent.

        A blocked message is regenerated once with the reason; if that one is
        blocked too, the strategy's ``safe_message`` (default: end the round) is
        sent instead. Messages from ``override_message`` never come through here.
        """
        if not isinstance(value, SendMessage):
            return value
        value = self._rewrite(value, state, context)
        problem = self._hook("review_message", value, state, context)
        if not problem:
            return value
        events = self._meta.setdefault("events", [])
        events.append(f"MESSAGE_BLOCKED: {problem}")
        self._log(f"[team] message blocked before sending ({problem}); asking the model once more")
        self._retry_note = (f"Your previous message was NOT sent because {problem}. Write a different message "
                            "that avoids this, or end your part of the discussion.")
        try:
            retry, _ = self._ask(_message_choice(state, requests_left=0), state, context, counter="message_calls")
        finally:
            self._retry_note = None
        if retry is TERMINATE_MESSAGING:
            self._round_ended = True
            return retry
        if isinstance(retry, SendMessage):
            retry = self._rewrite(retry, state, context)
            second = self._hook("review_message", retry, state, context)
            if not second:
                return retry
            events.append(f"MESSAGE_BLOCKED: {second}")
        safe = self._hook("safe_message", state, context, default=TERMINATE_MESSAGING)
        if not isinstance(safe, SendMessage) or self._hook("review_message", safe, state, context):
            safe = TERMINATE_MESSAGING
        self._log("[team] regenerated message still blocked; sending a safe line instead"
                  if isinstance(safe, SendMessage) else "[team] regenerated message still blocked; ending the round")
        events.append("MESSAGE_SAFE_LINE" if isinstance(safe, SendMessage) else "MESSAGE_TERMINATED")
        if safe is TERMINATE_MESSAGING:
            self._round_ended = True
        return safe

    def _rewrite(self, value: SendMessage, state: GameState, context: DecisionContext) -> SendMessage:
        """The strategy's ``rewrite_message`` (e.g. cutting robotic wording); keeps the original if it
        returns anything but a ``SendMessage``."""
        rewritten = self._hook("rewrite_message", value, state, context)
        return rewritten if isinstance(rewritten, SendMessage) else value

    def on_action_result(self, result: dict, context: DecisionContext) -> None:
        """Log the final result when a ``play_action`` answer shows the game ended. Never raises
        (the runner would abandon the match)."""
        try:
            self._on_action_result(result, context)
        except Exception as exc:  # noqa: BLE001
            self._log(f"[team] on_action_result failed ({type(exc).__name__}: {exc})")

    def _on_action_result(self, result: dict, context: DecisionContext) -> None:
        super().on_action_result(result, context)
        if not isinstance(result, dict) or context.session_id in self._result_logged:
            return
        state = result.get("state") if isinstance(result.get("state"), dict) else result
        if not (state.get("is_terminal") or state.get("status") == "completed"):
            return
        self._result_logged.add(context.session_id)
        outcome = state.get("final_result") if isinstance(state.get("final_result"), dict) else state
        self.decision_log.write(context.session_id, {
            "kind": "result", "session_id": context.session_id, "game_type": context.game_type,
            "seat": context.seat_position, "your_return": outcome.get("your_return"),
            "winner_agent_id": outcome.get("winner_agent_id"), "termination_reason": outcome.get("termination_reason"),
        })

    # -- the model-call loop (replaces LLMAgent._ask) -------------------------------------------

    def _ask(self, choice: Choice, state: GameState, context: DecisionContext, *, counter: str):
        limits = limits_for(
            self.config, context.game_type, state.raw,
            phase=state.phase, messaging=state.phase == "messaging", game_config=context.game_config,
        )
        messages = self._messages(choice, state, context)
        meta = self._meta
        meta.update(
            kind=choice.kind, model=limits.model, budget_s=limits.budget, call_timeout_s=limits.call_timeout,
            prompt_chars=sum(len(m["content"]) for m in messages), fallback=False,
        )
        meta.setdefault("attempts", [])  # a regenerated message keeps the first try's attempts
        start = self._decision_started if self._decision_started is not None else self._clock()
        deadline = None if limits.budget is None else start + limits.budget

        for attempt in range(1, MAX_ATTEMPTS + 1):
            timeout = limits.call_timeout
            if deadline is not None:
                left = deadline - self._clock()
                if left < MIN_ATTEMPT_SECONDS:
                    meta["out_of_time"] = True
                    self._log(f"[llm] {choice.kind}: out of time for another model call ({left:.1f}s of budget left)")
                    break
                timeout = min(timeout, left)
            setattr(self, counter, getattr(self, counter) + 1)
            record: dict = {"n": attempt, "timeout_s": round(timeout, 2)}
            meta["attempts"].append(record)
            t0 = self._clock()
            try:
                result = self._call(messages, choice, limits, timeout)
                record.update(latency_s=round(result.latency_s, 3), usage=result.usage)
                value = choice.build(result.data)
                record["outcome"] = "ok"
                return value, result.data
            except InvalidChoice as exc:
                record["outcome"] = "invalid_choice"
                self._log(f"[llm] {choice.kind}: invalid model answer (attempt {attempt}/{MAX_ATTEMPTS}): {exc}")
                messages.append({"role": "user", "content": f"That answer was invalid: {exc}. Answer again using only the given options."})
            except LLMQuotaExceeded as exc:
                record.update(outcome=exc.kind, latency_s=round(self._clock() - t0, 3))
                self._log(f"[llm] !!! OPENAI QUOTA EXHAUSTED (insufficient_quota) !!! {exc} Playing a default legal action.")
                break
            except LLMError as exc:
                record.update(outcome=exc.kind, latency_s=round(self._clock() - t0, 3))
                if not exc.retryable:
                    self._log(f"[llm] {choice.kind}: {exc} (not retryable)")
                    break
                self._log(f"[llm] {choice.kind}: attempt {attempt}/{MAX_ATTEMPTS} failed ({exc.kind}): {exc}")
                if isinstance(exc, LLMRateLimited) and attempt < MAX_ATTEMPTS:
                    self._wait_for_rate_limit(exc, deadline)
            except ProviderError as exc:  # a provider other than ours
                record.update(outcome="provider_error", latency_s=round(self._clock() - t0, 3))
                self._log(f"[llm] {choice.kind}: attempt {attempt}/{MAX_ATTEMPTS} failed: {exc}")
            except Exception as exc:  # noqa: BLE001 - anything unexpected: same as a failed attempt
                record.update(outcome="unexpected_error", latency_s=round(self._clock() - t0, 3))
                self._log(f"[llm] {choice.kind}: attempt {attempt}/{MAX_ATTEMPTS} raised "
                          f"{type(exc).__name__}: {exc}")

        meta["fallback"] = True
        return None, None

    def _messages(self, choice: Choice, state: GameState, context: DecisionContext) -> list[dict]:
        system = _SYSTEM_PROMPT
        extra_system = self._hook("system_prompt", context)
        if isinstance(extra_system, str) and extra_system.strip():
            system = f"{system}\n\n{extra_system.strip()}"
        payload = {
            "game_type": context.game_type,
            "your_seat": context.seat_position,
            "phase": state.phase,
            "decision": choice.kind,
            **choice.prompt,
        }
        extra = self._hook("prompt_context", state, context, choice.kind, default={})
        if isinstance(extra, dict) and extra:
            payload["strategy"] = extra
        payload["recent_messages"] = self._transcript[-TRANSCRIPT_LIMIT:]
        payload["state"] = _state_json(state)
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": json.dumps(payload, ensure_ascii=False, default=str)},
        ]
        if self._retry_note:
            messages.append({"role": "user", "content": self._retry_note})
        return messages

    def _call(self, messages: list[dict], choice: Choice, limits: CallLimits, timeout: float) -> LLMResult:
        provider = self._provider
        if isinstance(provider, RobustOpenAIProvider) or hasattr(provider, "complete"):
            return provider.complete(messages, choice.kind, choice.schema, timeout=timeout, model=limits.model)
        # Any other LLMProvider (e.g. a test double): no usage, latency measured here.
        t0 = self._clock()
        kwargs = {"timeout": timeout} if _accepts_timeout(provider) else {}
        data = provider.complete_structured(messages, choice.kind, choice.schema, **kwargs)
        return LLMResult(data=data, model=getattr(provider, "model", "?"), latency_s=self._clock() - t0)

    def _wait_for_rate_limit(self, exc: LLMRateLimited, deadline: float | None) -> None:
        wait = min(exc.retry_after if exc.retry_after is not None else 1.0, MAX_RATE_LIMIT_WAIT_S)
        if deadline is not None:
            wait = min(wait, deadline - self._clock() - MIN_ATTEMPT_SECONDS)
        if wait > 0:
            self._sleep(wait)

    # -- logging --------------------------------------------------------------------------------

    def _record(self, state: GameState, context: DecisionContext, value: Any, started: float, *,
                source: str | None = None) -> None:
        meta = self._meta
        attempts = meta.get("attempts", [])
        if source is None:
            source = "fallback" if meta.get("fallback") else ("model" if attempts else "rule")

        def total(key: str) -> int:
            return sum((a.get("usage") or {}).get(key) or 0 for a in attempts)

        game_state = state.raw.get("game_state")
        record = {
            "session_id": context.session_id,
            "tournament_id": context.tournament_id,
            "game_type": context.game_type,
            "seat": context.seat_position,
            "phase": state.phase,
            "sub_phase": game_state.get("phase") if isinstance(game_state, dict) else None,
            "state_version": state.state_version,
            "decision": meta.get("kind"),
            "source": source,
            "model": meta.get("model"),
            "prompt_chars": meta.get("prompt_chars"),
            "prompt_tokens": total("prompt_tokens"),
            "completion_tokens": total("completion_tokens"),
            "total_tokens": total("total_tokens"),
            "latency_s": round(self._clock() - started, 3),
            "llm_latency_s": round(sum(a.get("latency_s") or 0 for a in attempts), 3),
            "attempts": attempts,
            "retry_used": len(attempts) > 1,
            "fallback": bool(meta.get("fallback")),
            "out_of_time": bool(meta.get("out_of_time")),
            "budget_s": meta.get("budget_s"),
            "call_timeout_s": meta.get("call_timeout_s"),
            "action": describe_action(value),
            "events": list(meta.get("events", [])) + list(self._hook("drain_events", default=[]) or []),
        }
        self.decision_log.write(context.session_id, record)
        self._hook("on_decision", record)


def create_agent() -> TeamAgent:
    load_dotenv()  # no-op if already loaded; never overrides real env vars
    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        raise RuntimeError("OPENAI_API_KEY is not set — add it to your environment or the starter's .env.")
    config = TeamConfig.from_env()
    provider = RobustOpenAIProvider(
        api_key,
        config.default_model,
        base_url=os.environ.get("OPENAI_BASE_URL") or DEFAULT_OPENAI_BASE_URL,
        timeout=max(config.timeout_draft, config.timeout_pokemon, config.timeout_werewolf),
    )
    return TeamAgent(provider, config=config)
