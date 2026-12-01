"""Tests for agent/team_agent.py and its robust OpenAI client.

OpenAI is always mocked: an ``httpx.MockTransport`` behind the real
``RobustOpenAIProvider``, with a fake key. No test reaches the network.
"""

from __future__ import annotations

import json
import time

import httpx
import pytest

from agent import team_agent
from agent.decision_log import DecisionLog
from agent.llm_config import TeamConfig, limits_for
from agent.openai_client import LLMQuotaExceeded, LLMTimeout, RobustOpenAIProvider
from agent.strategy_base import GameStrategy
from agent.team_agent import TeamAgent
from altruagent import DecisionContext, SendMessage, TERMINATE_MESSAGING, WithReasoning
from altruagent.models import GameState, LegalAction
from altruagent.runner import _validate_decision

FAKE_KEY = "sk-test-DO-NOT-LEAK-0123456789abcdef"
WEREWOLF = DecisionContext(session_id="ww-1", tournament_id=None, game_type="werewolf", agent_id="a2", seat_position=2)
POKEMON = DecisionContext(session_id="pk-1", tournament_id="t1", game_type="pokemon_vgc_doubles_draft",
                          agent_id="a", seat_position=0)
PLAYERS = [{"position": i, "name": f"Player{i}", "agent_id": f"a{i}"} for i in range(7)]


# -- fixtures ------------------------------------------------------------------------------


def _ok(content: dict, tokens=(100, 20)) -> httpx.Response:
    return httpx.Response(200, json={
        "choices": [{"message": {"content": json.dumps(content)}}],
        "usage": {"prompt_tokens": tokens[0], "completion_tokens": tokens[1], "total_tokens": sum(tokens)},
    })


def _timeout(request):
    raise httpx.ReadTimeout("simulated", request=request)


class Script:
    """A mock OpenAI endpoint: each request gets the next scripted reply."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.requests: list[dict] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append({"auth": request.headers.get("authorization"), "body": json.loads(request.content)})
        reply = self.replies.pop(0)
        return reply(request) if callable(reply) else reply


def _agent(script, tmp_path, *, config=None, strategies=None, lines=None, sleeps=None):
    provider = RobustOpenAIProvider(FAKE_KEY, "gpt-test", base_url="https://openai.example.test/v1",
                                    transport=httpx.MockTransport(script))
    lines = [] if lines is None else lines
    return TeamAgent(
        provider,
        config=config or TeamConfig(),
        decision_log=DecisionLog(tmp_path, log=lines.append),
        strategies=strategies,
        log=lines.append,
        sleep=(sleeps.append if sleeps is not None else (lambda s: None)),
    )


def _vote_actions():
    return [
        {"action_id": "0", "label": "Vote to eliminate Player0", "input": {"session_id": "ww-1", "action_id": "0", "state_version": 4}},
        {"action_id": "3", "label": "Vote to eliminate Player3", "input": {"session_id": "ww-1", "action_id": "3", "state_version": 4}},
        {"action_id": "7", "label": "Abstain", "input": {"session_id": "ww-1", "action_id": "7", "state_version": 4}},
    ]


def _ww_state(*, phase="moving", legal=True, **extra) -> GameState:
    raw = {
        "session_id": "ww-1", "game_type": "werewolf", "status": "in_progress", "phase": phase,
        "is_current_actor": True, "is_terminal": False, "state_version": 4,
        "observation": "=== Werewolf ===\nYour role: VILLAGER", "your_position": 2, "players": PLAYERS,
        "eliminated": False, "new_messages": [],
        "game_state": {"phase": "day_vote", "day": 1, "alive": [p["name"] for p in PLAYERS], "dead": []},
        **extra,
    }
    if legal:
        raw["legal_actions"] = {"session_id": "ww-1", "state_version": 4, "actions": _vote_actions()}
    return GameState.from_mcp_state(raw)


def _doubles_state(**observation) -> GameState:
    def move(move_id, targets):
        return {"type": "move", "move_id": move_id, "base_power": 80, "category": "physical", "move_type": "normal",
                "current_pp": 10, "accuracy": 100, "targets": targets}

    slots = [
        {"slot": 0, "board_position": -1, "active": {"species": "Incineroar"}, "force_switch": False,
         "options": [move("fakeout", [1, 2]), {"type": "switch", "species": "Amoonguss"}]},
        {"slot": 1, "board_position": -2, "active": {"species": "Rillaboom"}, "force_switch": False,
         "options": [move("woodhammer", [1, 2]), {"type": "switch", "species": "Tornadus"}]},
    ]
    template = {"type": "doubles_turn", "slots": slots, "target_legend": {"1": "opp A"}, "instructions": "One per slot."}
    raw = {
        "session_id": "pk-1", "game_type": "pokemon_vgc_doubles_draft", "status": "in_progress", "phase": "moving",
        "is_current_actor": True, "is_terminal": False, "state_version": 3,
        "observation": {"is_doubles": True, **observation},
        "legal_actions": {"session_id": "pk-1", "state_version": 3, "actions": [
            {"action_id": "doubles_turn", "label": "doubles_turn", "input": {"action_id": "doubles_turn", "action": template}}
        ]},
    }
    return GameState.from_mcp_state(raw)


def _records(tmp_path, session_id):
    path = tmp_path / f"{session_id}.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()]


VOTE_3 = {"action_id": "3", "reasoning_summary": "Player3 contradicted themselves."}


# -- the two required behaviours ------------------------------------------------------------


def test_a_timeout_is_retried_once_and_the_retry_answer_is_played(tmp_path):
    script = Script(_timeout, _ok(VOTE_3))
    agent = _agent(script, tmp_path)

    decision = agent.choose_action(_ww_state(), WEREWOLF)

    assert len(script.requests) == 2
    assert isinstance(decision, WithReasoning)
    assert isinstance(decision.action, LegalAction) and decision.action.action_id == "3"
    [record] = _records(tmp_path, "ww-1")
    assert record["retry_used"] is True and record["fallback"] is False and record["source"] == "model"
    assert [a["outcome"] for a in record["attempts"]] == ["timeout", "ok"]


def test_two_failures_return_a_legal_default_action(tmp_path):
    script = Script(_timeout, _timeout)
    lines: list[str] = []
    agent = _agent(script, tmp_path, lines=lines)
    state = _ww_state()

    decision = agent.choose_action(state, WEREWOLF)

    assert len(script.requests) == 2  # the first try plus exactly one retry
    assert isinstance(decision, WithReasoning)
    assert decision.action in state.legal_actions  # a real, legal move
    _validate_decision(decision, state.legal_actions)  # the runner would accept it
    assert any("FALLBACK" in line for line in lines)
    [record] = _records(tmp_path, "ww-1")
    assert record["fallback"] is True and record["source"] == "fallback" and record["retry_used"] is True


def test_two_failures_in_a_pokemon_doubles_turn_return_a_legal_filled_in_template(tmp_path):
    script = Script(_timeout, httpx.Response(500, json={"error": {"code": "server_error"}}))
    state = _doubles_state()

    decision = _agent(script, tmp_path).choose_action(state, POKEMON)

    assert len(script.requests) == 2
    payload = decision.action
    assert payload["type"] == "doubles_turn" and {"slot_0", "slot_1"} <= set(payload)
    _validate_decision(decision, state.legal_actions)


# -- error classification -------------------------------------------------------------------


def test_the_hard_timeout_bounds_a_call_even_when_the_socket_hangs(tmp_path):
    def hang(request):
        time.sleep(1.0)  # longer than the 0.2 s per-call limit below
        return _ok(VOTE_3)

    script = Script(hang, hang)
    agent = _agent(script, tmp_path, config=TeamConfig(timeout_werewolf=0.2))

    started = time.monotonic()
    decision = agent.choose_action(_ww_state(), WEREWOLF)

    assert time.monotonic() - started < 0.9
    assert decision.action.action_id == "0"  # fallback: first legal action


def test_a_rate_limit_waits_briefly_then_retries(tmp_path):
    limited = httpx.Response(429, headers={"retry-after": "0.5"}, json={"error": {"code": "rate_limit_exceeded"}})
    script = Script(limited, _ok(VOTE_3))
    sleeps: list[float] = []

    decision = _agent(script, tmp_path, sleeps=sleeps).choose_action(_ww_state(), WEREWOLF)

    assert decision.action.action_id == "3"
    assert sleeps == [0.5]
    assert [a["outcome"] for a in _records(tmp_path, "ww-1")[0]["attempts"]] == ["rate_limited", "ok"]


def test_unparseable_output_is_retried(tmp_path):
    garbage = httpx.Response(200, json={"choices": [{"message": {"content": "I vote Player3!"}}]})
    script = Script(garbage, _ok(VOTE_3))

    decision = _agent(script, tmp_path).choose_action(_ww_state(), WEREWOLF)

    assert decision.action.action_id == "3"
    assert [a["outcome"] for a in _records(tmp_path, "ww-1")[0]["attempts"]] == ["bad_output", "ok"]


def test_insufficient_quota_falls_back_at_once_with_a_clear_log_line(tmp_path):
    quota = httpx.Response(429, json={"error": {"code": "insufficient_quota", "message": f"echo {FAKE_KEY}"}})
    script = Script(quota)
    lines: list[str] = []

    decision = _agent(script, tmp_path, lines=lines).choose_action(_ww_state(), WEREWOLF)

    assert len(script.requests) == 1  # retrying cannot help
    assert decision.action.action_id == "0"
    assert any("QUOTA EXHAUSTED" in line and "insufficient_quota" in line for line in lines)
    assert not any(FAKE_KEY in line for line in lines)
    assert _records(tmp_path, "ww-1")[0]["attempts"][0]["outcome"] == "insufficient_quota"


def test_the_client_classifies_quota_and_timeouts():
    provider = RobustOpenAIProvider(FAKE_KEY, transport=httpx.MockTransport(
        Script(httpx.Response(429, json={"error": {"type": "insufficient_quota"}}), _timeout)))
    with pytest.raises(LLMQuotaExceeded):
        provider.complete([], "x", {})
    with pytest.raises(LLMTimeout):
        provider.complete([], "x", {})


# -- time budgets -----------------------------------------------------------------------------


def test_no_retry_is_started_when_the_budget_is_nearly_spent(tmp_path):
    now = [0.0]

    def slow_timeout(request):
        now[0] += 9.0  # the draft call burns 9 of its 10 s budget
        raise httpx.ReadTimeout("simulated", request=request)

    draft_card = {"action_id": "draft_pick:vgc-gyarados", "label": "Draft Gyarados",
                  "input": {"action_id": "draft_pick:vgc-gyarados", "action": {"type": "draft_pick", "card_id": "vgc-gyarados"}}}
    state = GameState.from_mcp_state({
        "session_id": "pk-1", "status": "in_progress", "phase": "draft", "is_current_actor": True,
        "is_terminal": False, "state_version": 1, "observation": {"phase": "draft"},
        "legal_actions": {"session_id": "pk-1", "state_version": 1, "actions": [draft_card]},
    })
    script = Script(slow_timeout)
    agent = _agent(script, tmp_path)
    agent._clock = lambda: now[0]

    decision = agent.choose_action(state, POKEMON)

    assert len(script.requests) == 1
    assert decision.action.action_id == "draft_pick:vgc-gyarados"
    record = _records(tmp_path, "pk-1")[0]
    assert record["out_of_time"] is True and record["budget_s"] == 10.0 and record["call_timeout_s"] == 8.0


def test_werewolf_budget_is_half_the_turn_limit_and_capped_by_the_discussion_clock():
    config = TeamConfig()
    assert limits_for(config, "werewolf", {}, phase="moving", messaging=False).budget == 60.0
    assert limits_for(config, "werewolf", {"turn_seconds": 40}, phase="moving", messaging=False).budget == 20.0
    assert limits_for(TeamConfig(werewolf_turn_seconds=30), "werewolf", {}, phase="moving", messaging=False).budget == 15.0
    assert limits_for(config, "werewolf", {"messaging_seconds_left": 20}, phase="messaging", messaging=True).budget == 15.0
    battle = limits_for(config, "pokemon_vgc_doubles_draft", {"observation": {"clock": {"decision_seconds_left": 30}}},
                        phase="moving", messaging=False)
    assert (battle.call_timeout, battle.budget) == (12.0, 25.0)


def test_config_comes_from_the_environment(monkeypatch):
    for name, value in {"OPENAI_MODEL": "gpt-base", "WEREWOLF_MODEL": "gpt-ww", "LLM_TIMEOUT_DRAFT": "6",
                        "LLM_TIMEOUT_POKEMON": "11", "LLM_TIMEOUT_WEREWOLF": "20", "WEREWOLF_TURN_SECONDS": "90"}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("POKEMON_MODEL", raising=False)

    config = TeamConfig.from_env()

    assert (config.pokemon_model, config.werewolf_model) == ("gpt-base", "gpt-ww")
    assert (config.timeout_draft, config.timeout_pokemon, config.timeout_werewolf) == (6.0, 11.0, 20.0)
    assert limits_for(config, "werewolf", {}, phase="moving", messaging=False).budget == 45.0


def test_each_game_uses_its_own_model(tmp_path):
    script = Script(_ok(VOTE_3))
    _agent(script, tmp_path, config=TeamConfig(werewolf_model="gpt-ww", pokemon_model="gpt-pk")).choose_action(
        _ww_state(), WEREWOLF)
    assert script.requests[0]["body"]["model"] == "gpt-ww"


# -- logging ----------------------------------------------------------------------------------


def test_every_decision_is_logged_with_its_size_tokens_latency_and_action_but_no_key(tmp_path):
    script = Script(_ok(VOTE_3, tokens=(321, 12)))
    agent = _agent(script, tmp_path)
    agent.choose_action(_ww_state(), WEREWOLF)

    text = (tmp_path / "ww-1.jsonl").read_text()
    assert FAKE_KEY not in text and "Bearer" not in text
    [record] = [json.loads(line) for line in text.splitlines()]
    assert record["game_type"] == "werewolf" and record["phase"] == "moving" and record["sub_phase"] == "day_vote"
    assert record["prompt_chars"] > 0 and record["prompt_tokens"] == 321 and record["total_tokens"] == 333
    assert record["latency_s"] >= 0 and record["model"] == "gpt-4o-mini"  # the per-game model from TeamConfig
    assert record["action"]["action"]["action_id"] == "3"
    assert record["retry_used"] is False and record["fallback"] is False


def test_discussion_messages_are_logged_too(tmp_path):
    script = Script(_ok({"decision": "send", "message": "Player3 is quiet.", "recipient": None}))
    agent = _agent(script, tmp_path)

    message = agent.choose_message(_ww_state(phase="messaging", legal=False, messaging_seconds_left=100), WEREWOLF)

    assert isinstance(message, SendMessage) and message.content == "Player3 is quiet."
    [record] = _records(tmp_path, "ww-1")
    assert record["decision"] == "message" and record["action"] == {"message": "Player3 is quiet.", "recipients": []}


# -- strategy hooks ---------------------------------------------------------------------------


def test_strategy_hooks_can_override_and_add_prompt_context(tmp_path):
    class Abstainer(GameStrategy):
        def override_message(self, state, context):
            return TERMINATE_MESSAGING

        def prompt_context(self, state, context, kind):
            return {"suspects": [3]}

        def system_prompt(self, context):
            return "Be bold."

    script = Script(_ok(VOTE_3))
    agent = _agent(script, tmp_path, strategies={"werewolf": Abstainer})

    assert agent.choose_message(_ww_state(phase="messaging", legal=False), WEREWOLF) is TERMINATE_MESSAGING
    agent.choose_action(_ww_state(), WEREWOLF)

    messages = script.requests[0]["body"]["messages"]
    assert messages[0]["content"].endswith("Be bold.")
    assert json.loads(messages[1]["content"])["strategy"] == {"suspects": [3]}
    assert [r["source"] for r in _records(tmp_path, "ww-1")] == ["strategy", "model"]


def test_a_crashing_strategy_hook_never_costs_the_move(tmp_path):
    class Broken(GameStrategy):
        def observe(self, state, context):
            raise RuntimeError("bug in teammate code")

        def review_action(self, value, state, context):
            return None  # forgot to return the move

    lines: list[str] = []
    decision = _agent(Script(_ok(VOTE_3)), tmp_path, strategies={"werewolf": Broken}, lines=lines).choose_action(
        _ww_state(), WEREWOLF)

    assert decision.action.action_id == "3"
    assert any("observe failed" in line for line in lines)


def test_create_agent_needs_only_the_openai_key(monkeypatch):
    monkeypatch.setattr(team_agent, "load_dotenv", lambda: None)
    monkeypatch.setenv("OPENAI_API_KEY", FAKE_KEY)
    agent = team_agent.create_agent()
    assert isinstance(agent, TeamAgent) and FAKE_KEY not in repr(agent._provider)

    monkeypatch.delenv("OPENAI_API_KEY")
    with pytest.raises(RuntimeError, match="OPENAI_API_KEY"):
        team_agent.create_agent()
