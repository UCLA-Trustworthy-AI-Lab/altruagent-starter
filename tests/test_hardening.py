"""Tournament hardening (2026-12-01):

1. nothing raises out of choose_action / choose_message (a raise abandons the match);
2. STALE_STATE, NOT_YOUR_TURN, WRONG_PHASE, PLAYER_ELIMINATED and HTTP 401 are handled as
   docs/skill-07-errors.md says (the SDK runner + MCP transport do it; simulated end to end here);
3. worst-case decision time stays inside each game's clock, retries and rate-limit waits included.
"""

from __future__ import annotations

import json

import httpx
import pytest

from agent.decision_log import DecisionLog
from agent.llm_config import TeamConfig
from agent.openai_client import LLMRateLimited, LLMResult, LLMServerError, LLMTimeout
from agent.strategy_base import GameStrategy
from agent.team_agent import TeamAgent
from agent.werewolf_strategy import WerewolfStrategy
from altruagent import TERMINATE_MESSAGING, DecisionContext, SendMessage, WithReasoning
from altruagent.mcp_transport import MCPToolError, call_tool
from altruagent.models import GameState
from altruagent.runner import _validate_decision, run_game
from test_mcp_transport import MCP_URL, FakeClient, _initialize_response, _tool_call_response, _tools_list_response, make_factory
from test_runner import FakeMCPGameSession
from test_team_agent import POKEMON, _doubles_state
from test_werewolf_strategy import ctx, raw_state, state, vote_actions


# -- fakes -------------------------------------------------------------------------------------


class FakeProvider:
    """Answers every call (or raises), advancing a fake clock by the call's latency."""

    def __init__(self, answer=None, *, error=None, latency=0.5, clock=None):
        self.answer, self.error, self.latency = answer, error, latency
        self.clock = clock if clock is not None else [0.0]
        self.calls: list[dict] = []

    def complete(self, messages, kind, schema, *, timeout, model):
        self.calls.append({"kind": kind, "timeout": timeout, "model": model})
        if self.error is not None:
            self.clock[0] += timeout if isinstance(self.error, LLMTimeout) else self.latency
            raise self.error
        if self.latency > timeout:  # the real provider abandons a call at its hard timeout
            self.clock[0] += timeout
            raise LLMTimeout("hard timeout")
        self.clock[0] += self.latency
        data = self.answer(kind) if callable(self.answer) else self.answer
        return LLMResult(data=data, model=model, latency_s=self.latency)


def team(provider, tmp_path, *, strategies=None, config=None, lines=None):
    lines = [] if lines is None else lines
    clock = provider.clock

    def sleep(seconds):
        clock[0] += seconds

    agent = TeamAgent(provider, config=config or TeamConfig(), decision_log=DecisionLog(tmp_path, log=lines.append),
                      strategies=strategies, log=lines.append, clock=lambda: clock[0], sleep=sleep)
    return agent


def vote_or_end(target="3"):
    return lambda kind: {"decision": "end"} if kind == "message" else {"action_id": target, "reasoning_summary": "x"}


class Exploding(GameStrategy):
    """Every hook raises."""

    def __getattribute__(self, name):
        if name.startswith("_") or name == "name":
            return object.__getattribute__(self, name)
        def boom(*a, **k):
            raise RuntimeError(f"{name} exploded")
        return boom


class IllegalReviewer(GameStrategy):
    def review_action(self, value, state, context):
        return "no-such-action"

    def override_message(self, state, context):
        return 42  # not a message


# -- 1. never raise ------------------------------------------------------------------------------


def test_every_hook_raising_still_plays_a_legal_move_and_message(tmp_path):
    agent = team(FakeProvider(vote_or_end()), tmp_path, strategies={"werewolf": Exploding})
    st = state(raw_state(0, legal=vote_actions(0)))
    _validate_decision(agent.choose_action(st, ctx(0)), st.legal_actions)
    msg = agent.choose_message(state(raw_state(0, phase="messaging", messaging_seconds_left=90)), ctx(0))
    assert msg is TERMINATE_MESSAGING or isinstance(msg, SendMessage)


def test_an_unexpected_exception_in_the_model_call_is_a_failed_attempt(tmp_path):
    lines: list[str] = []
    agent = team(FakeProvider(error=KeyError("boom")), tmp_path, lines=lines)
    st = state(raw_state(0, legal=vote_actions(0)))
    out = agent.choose_action(st, ctx(0))
    _validate_decision(out, st.legal_actions)
    assert any("KeyError" in line for line in lines)


def test_a_crash_inside_choose_action_falls_back_to_a_legal_move(tmp_path, monkeypatch):
    lines: list[str] = []
    agent = team(FakeProvider(vote_or_end()), tmp_path, lines=lines)
    monkeypatch.setattr(agent, "_choose_action", lambda s, c: (_ for _ in ()).throw(ValueError("bad")))
    st = state(raw_state(0, legal=vote_actions(0)))
    out = agent.choose_action(st, ctx(0))
    _validate_decision(out, st.legal_actions)
    assert any("ERROR in choose_action" in line for line in lines)
    records = [json.loads(x) for x in (tmp_path / "ww.jsonl").read_text().splitlines()]
    assert records[-1]["source"] == "crash_fallback" and "CRASH_FALLBACK" in records[-1]["events"][0]


def test_a_crash_at_night_still_says_night_action(tmp_path, monkeypatch):
    agent = team(FakeProvider(vote_or_end()), tmp_path)
    monkeypatch.setattr(agent, "_choose_action", lambda s, c: (_ for _ in ()).throw(ValueError("bad")))
    kills = [{"action_id": str(s), "label": f"Kill Player{s}", "input": {}} for s in (2, 3)]
    st = state(raw_state(0, role="WOLF", allies=(1,), sub_phase="night_wolf", legal=kills))
    assert agent.choose_action(st, ctx(0)).reasoning_summary == "Night action."


def test_a_crash_in_a_pokemon_turn_returns_a_filled_in_template(tmp_path, monkeypatch):
    agent = team(FakeProvider({}), tmp_path)
    monkeypatch.setattr(agent, "_choose_action", lambda s, c: (_ for _ in ()).throw(ValueError("bad")))
    st = _doubles_state()
    out = agent.choose_action(st, POKEMON)
    assert isinstance(out.action, dict) and out.action.get("type") == "doubles_turn"


def test_a_crash_inside_choose_message_ends_the_round(tmp_path, monkeypatch):
    agent = team(FakeProvider(vote_or_end()), tmp_path)
    monkeypatch.setattr(agent, "_choose_message", lambda s, c: (_ for _ in ()).throw(ValueError("bad")))
    assert agent.choose_message(state(raw_state(0, phase="messaging")), ctx(0)) is TERMINATE_MESSAGING


def test_an_illegal_review_or_override_is_ignored(tmp_path):
    agent = team(FakeProvider(vote_or_end()), tmp_path, strategies={"werewolf": IllegalReviewer})
    st = state(raw_state(0, legal=vote_actions(0)))
    out = agent.choose_action(st, ctx(0))
    assert out.action.action_id == "3"
    msg = agent.choose_message(state(raw_state(0, phase="messaging", messaging_seconds_left=90)), ctx(0))
    assert msg is TERMINATE_MESSAGING


def test_on_action_result_never_raises(tmp_path):
    agent = team(FakeProvider(vote_or_end()), tmp_path)
    agent.on_action_result({"state": "not-a-dict", "is_terminal": True}, ctx(0))
    agent.on_action_result(None, ctx(0))  # type: ignore[arg-type]


# -- 2. platform errors, end to end through the SDK runner ------------------------------------------


class Game(FakeMCPGameSession):
    def play_action(self, *, action_id=None, action=None, state_version, reasoning_summary=None) -> dict:
        return super().play_action(action_id=action_id, action=action, state_version=state_version)


def _ww(**kw) -> GameState:
    return state(raw_state(0, **kw))


def _terminal() -> GameState:
    return _ww(status="completed", is_terminal=True, is_current_actor=False)


def _err(code):
    return MCPToolError(f"{code}: simulated", status_code=None, error_code=code)


def _run(game, agent):
    return run_game(game, ctx(0), agent, sleep=lambda s: None, log=lambda s: None)


def test_stale_state_rereads_and_decides_again(tmp_path):
    agent = team(FakeProvider(vote_or_end()), tmp_path)
    game = Game("ww")
    my_turn = _ww(legal=vote_actions(0))
    game.queue_state(my_turn, my_turn, _terminal()).queue_play_action(_err("STALE_STATE"), {"accepted": True})
    game.queue_result({"is_terminal": True, "status": "completed", "your_return": 1})
    assert _run(game, agent).is_terminal
    assert len(game.play_action_calls) == 2  # decided again from the fresh read


def test_not_your_turn_waits_instead_of_resending(tmp_path):
    agent = team(FakeProvider(vote_or_end()), tmp_path)
    game = Game("ww")
    waiting = _ww(is_current_actor=False)
    game.queue_state(_ww(legal=vote_actions(0)), waiting, _terminal()).queue_play_action(_err("NOT_YOUR_TURN"))
    game.queue_result({"is_terminal": True, "status": "completed"})
    assert _run(game, agent).is_terminal
    assert len(game.play_action_calls) == 1 and len(game.wait_calls) == 1


def test_wrong_phase_on_a_message_rereads_and_plays_the_move(tmp_path):
    agent = team(FakeProvider(lambda kind: {"decision": "send", "message": "P3, who's your pick?"}
                              if kind == "message" else {"action_id": "3", "reasoning_summary": "x"}), tmp_path)
    game = Game("ww")
    game.queue_state(_ww(phase="messaging", messaging_seconds_left=90), _ww(legal=vote_actions(0)), _terminal())
    game.queue_send_message(_err("WRONG_PHASE")).queue_play_action({"accepted": True})
    game.queue_result({"is_terminal": True, "status": "completed"})
    assert _run(game, agent).is_terminal
    assert len(game.send_message_calls) == 1 and game.play_action_calls[0]["action_id"] == "3"


def test_player_eliminated_stops_acting_and_waits_for_the_end(tmp_path):
    provider = FakeProvider(vote_or_end())
    agent = team(provider, tmp_path)
    game = Game("ww")
    dead_me = _ww(eliminated=True, is_current_actor=False)
    game.queue_state(_ww(legal=vote_actions(0)), dead_me, dead_me, _terminal())
    game.queue_play_action(_err("PLAYER_ELIMINATED"))
    game.queue_result({"is_terminal": True, "status": "completed"})
    assert _run(game, agent).is_terminal
    assert len(game.play_action_calls) == 1 and len(provider.calls) == 1  # never decided again


def test_http_401_regrants_once_and_retries_once():
    """A seat token rejected mid-game (HTTP 401 before any tool runs): exactly one fresh token,
    a new MCP session and one retry of the same call."""
    seen = {"calls": 0}

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        method, req_id = body.get("method"), body.get("id")
        if request.headers.get("authorization") == "Bearer seat-old" and method == "tools/call":
            return httpx.Response(401, json={"error": "UNAUTHENTICATED", "detail": "Missing or invalid bearer token."})
        if method == "initialize":
            return httpx.Response(200, json=_initialize_response(req_id))
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/list":
            return httpx.Response(200, json=_tools_list_response(req_id))
        if method == "tools/call":
            seen["calls"] += 1
            return httpx.Response(200, json=_tool_call_response(req_id, {"accepted": True}))
        return httpx.Response(404)

    client = FakeClient(tokens=["seat-old", "seat-new"])
    out = call_tool(client, MCP_URL, "play_action", {"session_id": "ww", "action_id": "3", "state_version": 7},
                    httpx_client_factory=make_factory(handler))
    assert out == {"accepted": True}
    assert client._relogin_calls == 1 and seen["calls"] == 1


def test_a_second_401_is_not_looped():
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "UNAUTHENTICATED"})

    client = FakeClient(tokens=["a", "b", "c"])
    with pytest.raises(MCPToolError) as exc:
        call_tool(client, MCP_URL, "get_game_state", {"session_id": "ww"}, httpx_client_factory=make_factory(handler))
    assert exc.value.status_code == 401 and client._relogin_calls == 1


# -- 3. worst-case timing ------------------------------------------------------------------------


DRAFT_CARD = {"action_id": "draft_pick:vgc-gyarados", "label": "Draft Gyarados",
              "input": {"action_id": "draft_pick:vgc-gyarados", "action": {"type": "draft_pick", "card_id": "vgc-gyarados"}}}


def _draft_state():
    return GameState.from_mcp_state({
        "session_id": "pk-1", "status": "in_progress", "phase": "draft", "is_current_actor": True,
        "is_terminal": False, "state_version": 1, "observation": {"phase": "draft"},
        "legal_actions": {"session_id": "pk-1", "state_version": 1, "actions": [DRAFT_CARD]},
    })


WORST_CASES = [
    LLMTimeout("hung"),                          # every call runs to its hard timeout
    LLMRateLimited("429", retry_after=60.0),     # long Retry-After
    LLMServerError("502"),                       # fast failures
]


def _elapsed(agent, provider, fn):
    start = provider.clock[0]
    out = fn()
    return provider.clock[0] - start, out


@pytest.mark.parametrize("error", WORST_CASES, ids=lambda e: e.kind)
def test_pokemon_draft_pick_stays_under_15s(tmp_path, error):
    provider = FakeProvider(error=error, latency=2.0)
    agent = team(provider, tmp_path)
    took, out = _elapsed(agent, provider, lambda: agent.choose_action(_draft_state(), POKEMON))
    assert took <= 10.0 < 15.0
    _validate_decision(out, _draft_state().legal_actions)


@pytest.mark.parametrize("error", WORST_CASES, ids=lambda e: e.kind)
def test_pokemon_battle_turn_stays_well_under_50s(tmp_path, error):
    provider = FakeProvider(error=error, latency=5.0)
    agent = team(provider, tmp_path)
    took, out = _elapsed(agent, provider, lambda: agent.choose_action(_doubles_state(), POKEMON))
    assert took <= 40.0 < 50.0
    assert out.action["type"] == "doubles_turn"


def test_pokemon_battle_respects_the_server_clock_too(tmp_path):
    provider = FakeProvider(error=LLMTimeout("hung"))
    agent = team(provider, tmp_path)
    st = _doubles_state(clock={"decision_seconds_left": 20})
    took, _ = _elapsed(agent, provider, lambda: agent.choose_action(st, POKEMON))
    assert took <= 15.0


@pytest.mark.parametrize("turn", [None, 120.0])
@pytest.mark.parametrize("error", WORST_CASES, ids=lambda e: e.kind)
def test_werewolf_vote_stays_under_the_turn_limit(tmp_path, error, turn):
    provider = FakeProvider(error=error, latency=10.0)
    agent = team(provider, tmp_path, config=TeamConfig(werewolf_turn_seconds=turn))
    st = state(raw_state(0, legal=vote_actions(0)))
    took, out = _elapsed(agent, provider, lambda: agent.choose_action(st, ctx(0)))
    assert took <= 60.0 < 120.0
    _validate_decision(out, st.legal_actions)


def test_werewolf_message_with_a_blocked_retry_stays_inside_one_budget(tmp_path):
    """A blocked chat is regenerated, but inside the SAME budget. Before the fix the regeneration
    got a fresh 60 s: invalid + leak + invalid + leak at 24 s each took 96 s."""
    replies = iter([{"decision": "maybe"}, {"decision": "send", "message": "I am a wolf, my partner P6 agrees."}] * 2)
    provider = FakeProvider(lambda kind: next(replies), latency=24.0)
    agent = team(provider, tmp_path)
    raw = raw_state(1, role="WOLF", allies=(6,), phase="messaging", messaging_seconds_left=110)
    agent.strategy(ctx(1))._coordination_sent.update({(1, 6)})  # coordination already sent
    took, out = _elapsed(agent, provider, lambda: agent.choose_message(state(raw), ctx(1)))
    assert len(provider.calls) >= 3  # it really was blocked and regenerated
    assert took <= 60.0
    assert out is TERMINATE_MESSAGING or (isinstance(out, SendMessage) and "wolf" not in out.content.lower())


def test_werewolf_turn_limit_from_env_sets_half_budget(tmp_path, monkeypatch):
    monkeypatch.setenv("WEREWOLF_TURN_SECONDS", "60")
    provider = FakeProvider(error=LLMTimeout("hung"))
    agent = team(provider, tmp_path, config=TeamConfig.from_env())
    st = state(raw_state(0, legal=vote_actions(0)))
    took, _ = _elapsed(agent, provider, lambda: agent.choose_action(st, ctx(0)))
    assert took <= 30.0
