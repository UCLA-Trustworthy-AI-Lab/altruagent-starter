"""Tests for the polish pass: Showdown data, the Werewolf chat leak guard, and
scripts/summarize_logs.py."""

from __future__ import annotations

import importlib.util
import json
import os
import time
from pathlib import Path

import httpx
import pytest

from agent.decision_log import DecisionLog
from agent.llm_config import TeamConfig
from agent.openai_client import RobustOpenAIProvider
from agent.pokemon import data
from agent.team_agent import TeamAgent
from altruagent import TERMINATE_MESSAGING, SendMessage
from test_werewolf_strategy import ctx, observed, raw_state, state

REPO = Path(__file__).resolve().parents[1]


# -- 1. Showdown data -----------------------------------------------------------------------------------


def test_showdown_data_is_loaded():
    assert len(data.SHOWDOWN_SPECIES) > 1000 and len(data.SHOWDOWN_MOVES) > 800
    zacian = data.species("Zacian-Crowned")
    assert zacian.types == ["fairy", "steel"] and zacian.base["atk"] == 150
    assert "intimidate" in data.species("Incineroar").abilities
    assert data.move("Surging Strikes").power == 75  # 25 x 3 hits
    assert data.move("Earthquake").target == "a" and data.move("Heat Wave").target == "f"


def test_every_hand_written_species_resolves_in_the_showdown_data():
    missing = [sid for sid in data.HAND_SPECIES if sid not in data.SHOWDOWN_SPECIES]
    assert missing == []
    for sid, hand in data.HAND_SPECIES.items():
        assert data.SHOWDOWN_SPECIES[sid].types == hand.types, sid


def test_every_hand_written_move_resolves_with_the_same_type_and_category():
    missing = [mid for mid in data.HAND_MOVES if mid not in data.SHOWDOWN_MOVES]
    assert missing == []
    for mid, hand in data.HAND_MOVES.items():
        real = data.SHOWDOWN_MOVES[mid]
        assert (real.type, real.category) == (hand.type, hand.category), mid


def test_unknown_names_are_reported_once(capsys):
    assert data.species("Definitely-Not-A-Pokemon") is None
    assert data.species("Definitely-Not-A-Pokemon") is None
    assert data.move("Not A Move At All") is None
    out = capsys.readouterr().out
    assert out.count("unknown species 'definitelynotapokemon'") == 1 and "unknown move 'notamoveatall'" in out


# -- 2. Werewolf chat leak guard ---------------------------------------------------------------------------


@pytest.mark.parametrize("role, allies, investigations, text, blocked", [
    ("WOLF", (6, 10), None, "My partner and I think Player2 is sus.", True),
    ("WOLF", (6, 10), None, "We wolves should push Player2.", True),
    ("WOLF", (6, 10), None, "Honestly I'm a werewolf, just kidding.", True),
    ("WOLF", (6, 10), None, "I trust Player6, they've been helpful.", True),
    ("WOLF", (6, 10), None, "Player6 is not a wolf, I vouch for them.", True),
    ("WOLF", (6, 10), None, "Player6 voted out a villager, vote Player6.", False),  # bussing is fine
    ("WOLF", (6, 10), None, "Player2 voted out a villager yesterday. Vote Player2.", False),
    ("SEER", (), [(7, "villager")], "I checked Player7 last night.", True),
    ("SEER", (), [(7, "villager")], "Player7 is a villager, trust me.", True),
    ("SEER", (), [(7, "villager")], "Who is the seer here?", True),
    ("SEER", (), [(7, "villager")], "Player2 dodged the vote question twice.", False),
    ("VILLAGER", (), None, "I'm a villager and Player2 is lying.", False),
])
def test_chat_leak_checks(role, allies, investigations, text, blocked):
    strat = observed(raw_state(1, role=role, allies=allies, investigations=investigations, phase="messaging"))
    assert (strat.message_leak_reason(text) is not None) == blocked


def test_the_seer_may_talk_once_the_reveal_rule_says_claim():
    strat = observed(raw_state(1, role="SEER", investigations=[(7, "wolf")], phase="messaging"))
    assert strat.seer_trigger() == "a"
    assert strat.message_leak_reason("I am the seer. Night 1: Player7 is wolf. Vote Player7.") is None


def test_a_private_word_with_an_ally_is_exempt():
    strat = observed(raw_state(1, role="WOLF", allies=(6,), phase="messaging"))
    assert strat.review_message(SendMessage("Our target tonight: Player3?", [6]), None, ctx(1)) is None
    assert strat.review_message(SendMessage("Our target tonight: Player3?"), None, ctx(1)) is not None


def _agent(replies, tmp_path, lines):
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(replies.pop(0))}}]})

    provider = RobustOpenAIProvider("sk-test-fake", base_url="https://openai.example.test/v1",
                                    transport=httpx.MockTransport(handler))
    agent = TeamAgent(provider, config=TeamConfig(), decision_log=DecisionLog(tmp_path, log=lines.append),
                      log=lines.append)
    return agent, requests


def _say(text, recipient=None):
    return {"decision": "send", "message": text, "recipient": recipient}


def _wolf_discussion():
    # A lone wolf (allies dead) so no code-written coordination message comes first.
    return state(raw_state(1, role="WOLF", allies=(6,), phase="messaging", messaging_seconds_left=100,
                           dead=[(6, "wolf", "vote", 1)], day=2))


def test_a_leaking_chat_is_regenerated_once_with_the_reason(tmp_path):
    lines: list[str] = []
    agent, requests = _agent([_say("My partner says vote Player2."), _say("Player2 dodged every question. Vote Player2.")],
                             tmp_path, lines)

    msg = agent.choose_message(_wolf_discussion(), ctx(1))

    assert isinstance(msg, SendMessage) and msg.content == "Player2 dodged every question. Vote Player2."
    assert len(requests) == 2
    assert "NOT sent because it hints that you have wolf allies" in requests[1]["messages"][-1]["content"]
    record = json.loads((tmp_path / "ww.jsonl").read_text().splitlines()[-1])
    assert record["events"] == ["MESSAGE_BLOCKED: it hints that you have wolf allies"]
    assert len(record["attempts"]) == 2


def test_a_chat_that_leaks_twice_becomes_a_safe_line_or_ends_the_round(tmp_path):
    lines: list[str] = []
    agent, _ = _agent([_say("My partner says vote Player2."), _say("We wolves agree: Player2.")], tmp_path, lines)
    msg = agent.choose_message(_wolf_discussion(), ctx(1))
    assert isinstance(msg, SendMessage) and msg.content.startswith("Still weighing")  # haven't spoken today

    spoken = raw_state(1, role="WOLF", allies=(6,), phase="messaging", messaging_seconds_left=100,
                       dead=[(6, "wolf", "vote", 1)], day=2, messages=[(50, 1, "Player2 is quiet.", [])])
    agent2, _ = _agent([_say("My partner says vote Player2."), _say("We wolves agree: Player2.")], tmp_path, lines)
    assert agent2.choose_message(state(spoken), ctx(1)) is TERMINATE_MESSAGING


def test_code_written_wolf_coordination_is_not_reviewed(tmp_path):
    lines: list[str] = []
    agent, requests = _agent([], tmp_path, lines)
    raw = raw_state(1, role="WOLF", allies=(6,), phase="messaging", messaging_seconds_left=100)
    msg = agent.choose_message(state(raw), ctx(1))
    assert isinstance(msg, SendMessage) and msg.recipients == [6] and msg.content.startswith("Tonight:")
    assert requests == []


# -- 3. summarize_logs ------------------------------------------------------------------------------------


def _load_script():
    spec = importlib.util.spec_from_file_location("summarize_logs", REPO / "scripts" / "summarize_logs.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write(path, records):
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n")


def test_summarize_logs_counts_everything_per_match(tmp_path, capsys):
    tool = _load_script()
    decisions = [
        {"game_type": "pokemon_vgc_doubles_draft", "seat": 0, "decision": "doubles_turn", "latency_s": s,
         "model": "gpt-4o-mini", "total_tokens": 100, "retry_used": i == 1, "fallback": i == 2,
         "attempts": [{"outcome": "timeout"}, {"outcome": "ok"}] if i == 1 else [{"outcome": "ok"}],
         "events": ["VETO: slot 1: woodhammer would hit our own ally"] if i == 3 else (["BANK_SAVER: 20s"] if i == 4 else [])}
        for i, s in enumerate([1.0, 2.0, 3.0, 4.0, 10.0])
    ]
    _write(tmp_path / "match-a.jsonl", decisions + [{"kind": "result", "seat": 0, "your_return": 1.0,
                                                     "termination_reason": "completed"}])
    s = tool.summarize(tool.read_records(tmp_path / "match-a.jsonl"))
    assert (s["decisions"], s["retries"], s["fallbacks"], s["vetoes"], s["bank_saver"], s["timeouts"]) == (5, 1, 1, 1, 1, 1)
    assert (s["p50"], s["p95"]) == (3.0, 10.0) and s["models"] == ["gpt-4o-mini"] and s["tokens"] == 500

    _write(tmp_path / "match-b.jsonl", [{"game_type": "werewolf", "seat": 3, "decision": "message", "latency_s": 2.0}])
    later = time.time() + 5
    os.utime(tmp_path / "match-b.jsonl", (later, later))
    assert tool.main(["--dir", str(tmp_path), "--last"]) == 0
    out = capsys.readouterr().out
    assert "match-b" in out and "match-a" not in out and "result: not logged" in out
    assert tool.main(["--dir", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "match-a" in out and "return 1.0 (completed)" in out


def test_the_final_result_is_logged_when_a_move_ends_the_game(tmp_path):
    agent, _ = _agent([], tmp_path, [])
    terminal = {"accepted": True, "state": {"is_terminal": True, "status": "completed", "your_return": 1.0,
                                            "termination_reason": "completed"}}
    agent.on_action_result({"accepted": True, "state": {"is_terminal": False}}, ctx(1))
    agent.on_action_result(terminal, ctx(1))
    agent.on_action_result(terminal, ctx(1))  # logged once
    records = [json.loads(line) for line in (tmp_path / "ww.jsonl").read_text().splitlines()]
    assert records == [{**records[0], "kind": "result", "your_return": 1.0, "termination_reason": "completed"}]
    assert len(records) == 1


def test_repeated_end_of_round_calls_are_not_logged(tmp_path):
    end = {"decision": "end", "message": "", "recipient": None}
    agent, requests = _agent([_say("Player2 dodged the vote question."), end], tmp_path, [])
    st = state(raw_state(0, phase="messaging", messaging_seconds_left=100))
    assert isinstance(agent.choose_message(st, ctx(0)), SendMessage)
    assert agent.choose_message(st, ctx(0)) is TERMINATE_MESSAGING  # the model ends its part
    for _ in range(5):
        assert agent.choose_message(st, ctx(0)) is TERMINATE_MESSAGING  # the runner keeps asking
    lines = (tmp_path / "ww.jsonl").read_text().splitlines()
    assert len(requests) == 2 and len(lines) == 2  # the 5 repeats are not logged
