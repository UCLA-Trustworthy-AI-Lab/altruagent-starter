"""Tests for the Werewolf strategy (agent/werewolf_strategy.py, agent/werewolf/).

States mirror docs/skill-werewolf.md: a text observation, game_state keyed by
display name, players mapping names to seats, new_messages with seq numbers.
"""

from __future__ import annotations

import json
import time

import httpx
import pytest

from agent.decision_log import DecisionLog
from agent.llm_config import TeamConfig
from agent.openai_client import RobustOpenAIProvider
from agent.team_agent import TeamAgent
from agent.werewolf.memory import WerewolfMemory
from agent.werewolf.stats import mistakes_left, numbers_block, stall_count, suspicion, wolves_left
from agent.werewolf_strategy import WerewolfStrategy, cap_words
from altruagent import DecisionContext, SendMessage, WithReasoning
from altruagent.models import GameState, LegalAction

N = 12
NAMES = [f"Bot{i} (Official)" for i in range(N)]  # display names never contain the seat
PLAYERS = [{"position": i, "name": NAMES[i], "agent_id": f"a{i}"} for i in range(N)]


def ctx(seat: int) -> DecisionContext:
    return DecisionContext(session_id="ww", tournament_id="t", game_type="werewolf", agent_id=f"a{seat}",
                           seat_position=seat)


def raw_state(me, *, role="VILLAGER", allies=(), investigations=None, day=1, sub_phase="day_vote",
              phase="moving", dead=(), votes=(), messages=(), legal=None, eliminated=False, **extra):
    lines = ["=== Werewolf ===", f"Your role: {role}"]
    if allies:
        lines.append("Your fellow wolves: " + ", ".join(f"Player{a}" for a in allies))
    if investigations is not None:
        lines.append("Your investigations: " + ", ".join(f"Player{s} is {r}" for s, r in investigations)
                     if investigations else "You have not investigated anyone yet.")
    dead_seats = {s for s, *_ in dead}
    raw = {
        "session_id": "ww", "game_type": "werewolf", "status": "in_progress", "phase": phase,
        "is_current_actor": legal is not None, "is_terminal": False, "state_version": 7,
        "observation": "\n".join(lines), "your_position": me, "players": PLAYERS, "eliminated": eliminated,
        "game_state": {
            "day": day, "phase": sub_phase,
            "alive": [NAMES[i] for i in range(N) if i not in dead_seats],
            "dead": [{"day": d, "player": NAMES[s], "role": r, "cause": c} for s, r, c, d in dead],
            "vote_history": [{"day": d, "votes": {NAMES[v]: (NAMES[t] if t is not None else "abstain")
                                                  for v, t in vs.items()},
                              "eliminated": NAMES[e] if e is not None else None} for d, vs, e in votes],
            "winner": None,
        },
        "new_messages": [{"seq": seq, "sender": s, "recipients": list(r), "content": c, "type": "chat"}
                         for seq, s, c, r in messages],
        **extra,
    }
    if legal is not None:
        raw["legal_actions"] = {"session_id": "ww", "state_version": 7, "actions": legal}
    return raw


def vote_actions(me, alive=range(N)):
    acts = [{"action_id": str(s), "label": f"Vote to eliminate Player{s}",
             "input": {"session_id": "ww", "action_id": str(s), "state_version": 7}} for s in alive if s != me]
    acts.append({"action_id": str(N), "label": "Abstain", "input": {"session_id": "ww", "action_id": str(N), "state_version": 7}})
    return acts


def state(raw) -> GameState:
    return GameState.from_mcp_state(raw)


def observed(raw, seat=None) -> WerewolfStrategy:
    strat = WerewolfStrategy(log=lambda _: None)
    strat.observe(state(raw), ctx(raw["your_position"] if seat is None else seat))
    return strat


def action(st: GameState, label: str) -> LegalAction:
    return next(a for a in st.legal_actions if a.label == label)


# -- memory ----------------------------------------------------------------------------------------


def test_memory_reads_role_allies_results_deaths_votes_and_claims():
    raw = raw_state(
        3, role="SEER", investigations=[(7, "wolf"), (1, "villager")], day=2,
        dead=[(5, "villager", "night_kill", 2), (2, "villager", "vote", 1)],
        votes=[(1, {0: 2, 1: 2, 4: None}, 2)],
        messages=[(1, 9, "I am the seer. Player4 is a wolf.", []), (2, 6, "Player9 is lying, vote Player9", [])],
    )
    mem = observed(raw).mem
    assert (mem.me, mem.role, mem.n_players) == (3, "seer", 12)
    assert mem.seer_results == {7: "wolf", 1: "villager"}
    assert mem.dead[5].cause == "night_kill" and mem.dead[2].role == "villager"
    assert 5 not in mem.alive and len(mem.alive) == 10
    assert mem.vote_days[0].votes == {0: 2, 1: 2, 4: None} and mem.vote_days[0].eliminated == 2
    assert 9 in mem.seer_claims
    assert [(c.speaker, c.target, c.result) for c in mem.claimed_results] == [(9, 4, "wolf")]
    assert (2, 6, 9) in mem.accusations


def test_transcript_survives_new_messages_resetting():
    strat = observed(raw_state(0, phase="messaging", messages=[(1, 4, "Player8 is sus", [])]))
    strat.observe(state(raw_state(0, messages=[])), ctx(0))  # vote phase: new_messages is empty
    assert [line.content for line in strat.mem.transcript] == ["Player8 is sus"]


# -- statistics --------------------------------------------------------------------------------


def test_suspicion_sums_to_the_wolves_left():
    raw = raw_state(
        0, day=3, dead=[(2, "villager", "vote", 1), (5, "seer", "night_kill", 2), (9, "wolf", "vote", 2)],
        votes=[(1, {1: 2, 3: 2, 4: 2, 6: 1}, 2), (2, {1: 9, 3: 9, 7: 9, 8: 4}, 9)],
        messages=[(1, 3, "Player9 is a wolf", []), (2, 7, "I trust Player9", [])],
    )
    mem = observed(raw).mem
    assert wolves_left(mem) == 2  # 3 by default at 12 players, one dead
    probs = [s.p for s in suspicion(mem)]
    assert len(probs) == 8  # living players except me
    assert sum(probs) == pytest.approx(2.0, abs=1e-6)
    assert all(0.02 <= p <= 0.95 for p in probs)
    top = suspicion(mem)[0]
    assert top.seat in (1, 4)  # voted out a revealed villager


def test_seer_checks_are_certain_and_removed_from_the_unknown():
    mem = observed(raw_state(3, role="SEER", investigations=[(7, "wolf"), (1, "villager")])).mem
    by_seat = {s.seat: s.p for s in suspicion(mem)}
    assert by_seat[7] == 1.0 and by_seat[1] == 0.0
    unknown = [p for s, p in by_seat.items() if s not in (1, 7)]
    assert sum(unknown) == pytest.approx(2.0, abs=1e-6)  # 3 wolves - 1 known


@pytest.mark.parametrize("wolves, others, expected", [(3, 9, 2), (2, 5, 1), (1, 1, 0), (0, 4, 99), (1, 4, 1)])
def test_mistakes_left(wolves, others, expected):
    assert mistakes_left(wolves, others) == expected


def test_stall_count_and_numbers_block():
    raw = raw_state(0, day=4, dead=[(2, "villager", "vote", 1)],
                    votes=[(1, {1: 2}, 2), (2, {1: None}, None), (3, {1: 3, 3: 1}, None)])
    strat = observed(raw)
    assert stall_count(strat.mem) == 2
    block = numbers_block(strat.mem)
    assert "Wolves left: 3" in block and "Stall days: 2 of 3" in block
    assert "Mistakes the village can still afford: 2" in block and "Top suspects: P" in block


# -- seer reveal rule ------------------------------------------------------------------------------


def test_seer_rule_a_fires_once_a_wolf_is_found():
    strat = observed(raw_state(3, role="SEER", investigations=[(7, "wolf")], phase="messaging", sub_phase="day_vote"))
    assert strat.seer_trigger() == "a"
    directive = strat.prompt_context(state(raw_state(3, role="SEER", investigations=[(7, "wolf")])), ctx(3), "message")["directive"]
    assert "CLAIM NOW" in directive and "Night 1: Player7 = WOLF" in directive and "Please vote Player7 today" in directive
    assert len(strat.claim_message().split()) <= 40


def test_seer_rule_b_fires_on_another_seer_claim():
    raw = raw_state(3, role="SEER", investigations=[(1, "villager")], phase="messaging",
                    messages=[(1, 8, "I'm the seer, Player3 is a wolf", [])])
    assert observed(raw).seer_trigger() == "b"


def test_seer_rule_c_fires_late_without_a_wolf():
    dead = [(s, "villager", "night_kill", 2 + i) for i, s in enumerate((0, 1, 2, 4, 5, 6))]
    raw = raw_state(3, role="SEER", investigations=[(8, "villager")], day=6, dead=dead)
    strat = observed(raw)
    assert len(strat.mem.alive) == 6 and strat.seer_trigger() == "c"


def test_seer_stays_quiet_early_without_a_wolf_and_after_claiming():
    assert observed(raw_state(3, role="SEER", investigations=[(8, "villager")])).seer_trigger() is None
    claimed = raw_state(3, role="SEER", investigations=[(7, "wolf")], messages=[(1, 3, "I am the seer. Player7 is wolf.", [])])
    assert observed(claimed).seer_trigger() is None


# -- vetoes ----------------------------------------------------------------------------------------


def test_a_villager_abstaining_is_vetoed_to_the_top_suspect():
    raw = raw_state(0, day=2, dead=[(2, "villager", "vote", 1)], votes=[(1, {4: 2, 5: 1}, 2)],
                    legal=vote_actions(0, [s for s in range(N) if s != 2]))
    st = state(raw)
    strat = observed(raw)
    out = strat.review_action(WithReasoning(action(st, "Abstain"), "Not sure."), st, ctx(0))
    assert out.action.label == "Vote to eliminate Player4"  # voted out the revealed villager
    assert strat.vetoes and "must not abstain" in strat.vetoes[0]


def test_a_wolf_voting_an_ally_is_vetoed_unless_bussing():
    raw = raw_state(1, role="WOLF", allies=(6, 10), legal=vote_actions(1))
    st = state(raw)
    strat = observed(raw)
    out = strat.review_action(WithReasoning(action(st, "Vote to eliminate Player6"), "Sus."), st, ctx(1))
    assert out.action.label not in ("Vote to eliminate Player6", "Vote to eliminate Player10", "Abstain")
    assert "ally" in strat.vetoes[0]

    accusers = [(i + 1, s, "Player6 is a wolf, vote Player6", []) for i, s in enumerate((0, 2, 3, 4, 5, 7))]
    bus = raw_state(1, role="WOLF", allies=(6, 10), legal=vote_actions(1), messages=accusers)
    st2 = state(bus)
    kept = observed(bus).review_action(WithReasoning(action(st2, "Vote to eliminate Player6"), "Sus."), st2, ctx(1))
    assert kept.action.label == "Vote to eliminate Player6"  # half the table named them: bus allowed


def test_the_seer_must_vote_a_known_wolf_and_nobody_votes_a_cleared_player():
    raw = raw_state(3, role="SEER", investigations=[(7, "wolf")], legal=vote_actions(3))
    st = state(raw)
    out = observed(raw).review_action(WithReasoning(action(st, "Vote to eliminate Player2"), "x"), st, ctx(3))
    assert out.action.label == "Vote to eliminate Player7"

    cleared = raw_state(0, legal=vote_actions(0), messages=[(1, 8, "I am the seer. Player4 is villager.", [])])
    st2 = state(cleared)
    out2 = observed(cleared).review_action(WithReasoning(action(st2, "Vote to eliminate Player4"), "x"), st2, ctx(0))
    assert out2.action.label != "Vote to eliminate Player4"


def test_a_model_fallback_is_replaced_by_a_reasoned_vote():
    raw = raw_state(0, day=2, dead=[(2, "villager", "vote", 1)], votes=[(1, {9: 2}, 2)], legal=vote_actions(0, [s for s in range(N) if s != 2]))
    st = state(raw)
    out = observed(raw).review_action(WithReasoning(st.legal_actions[0], "Fallback: the model gave no valid answer."), st, ctx(0))
    assert out.action.label == "Vote to eliminate Player9"


# -- reasoning scrub and messages ------------------------------------------------------------------------


@pytest.mark.parametrize("role, allies, investigations, text", [
    ("WOLF", (6,), None, "Protecting my fellow wolf Player6."),
    ("WOLF", (6,), None, "Player6 seems fine to me."),
    ("SEER", (), [(7, "wolf")], "My check says Player7 is a wolf."),
    ("SEER", (), [(7, "wolf")], "As the seer I know enough."),
])
def test_reasoning_that_leaks_private_info_is_scrubbed(role, allies, investigations, text):
    raw = raw_state(1, role=role, allies=allies, investigations=investigations, legal=vote_actions(1))
    st = state(raw)
    out = observed(raw).review_action(WithReasoning(action(st, "Vote to eliminate Player2"), text), st, ctx(1))
    assert out.reasoning_summary == "Voting on the public record and today's discussion."


def test_harmless_reasoning_is_kept():
    raw = raw_state(1, role="VILLAGER", legal=vote_actions(1))
    st = state(raw)
    out = observed(raw).review_action(WithReasoning(action(st, "Vote to eliminate Player2"), "Player2 voted out a villager."), st, ctx(1))
    assert out.reasoning_summary == "Player2 voted out a villager."


def test_message_word_cap():
    assert len(cap_words(" ".join(["word"] * 70)).split()) == 40
    assert len(cap_words("x" * 2000)) <= 280


def test_model_messages_are_trimmed_to_40_words_by_the_agent(tmp_path):
    long = " ".join(f"w{i}" for i in range(70))
    reply = {"decision": "send", "message": long, "recipient": None}

    def handler(request):
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(reply)}}]})

    provider = RobustOpenAIProvider("sk-test-fake", transport=httpx.MockTransport(handler),
                                    base_url="https://openai.example.test/v1")
    agent = TeamAgent(provider, config=TeamConfig(), decision_log=DecisionLog(tmp_path, log=lambda _: None), log=lambda _: None)
    msg = agent.choose_message(state(raw_state(0, phase="messaging", messaging_seconds_left=100)), ctx(0))
    assert isinstance(msg, SendMessage) and len(msg.content.split()) == 40


def test_wolves_send_one_private_proposal_per_ally_per_discussion():
    raw = raw_state(1, role="WOLF", allies=(6, 10), phase="messaging",
                    messages=[(1, 4, "I'm the seer and Player2 is a villager", [])])
    strat = observed(raw)
    st = state(raw)
    first, second, third = (strat.override_message(st, ctx(1)) for _ in range(3))
    assert first.recipients == [6] and second.recipients == [10] and third is None
    assert first.content.startswith("Tonight: Player4?")  # the seer claimant
    assert len(first.content.split()) <= 40


def test_hooks_stay_fast_on_a_busy_late_game():
    msgs = [(i, i % 9, f"Player{(i * 7) % 12} is suspicious, vote Player{(i * 5) % 12}", []) for i in range(1, 300)]
    votes = [(d, {v: (v + d) % 12 for v in range(12)}, None) for d in range(1, 6)]
    raw = raw_state(0, day=6, messages=msgs, votes=votes, legal=vote_actions(0), dead=[(9, "villager", "vote", 2)])
    st = state(raw)
    strat = WerewolfStrategy(log=lambda _: None)
    t0 = time.perf_counter()
    strat.observe(st, ctx(0))
    strat.prompt_context(st, ctx(0), "choose_action")
    strat.review_action(WithReasoning(st.legal_actions[0], "x"), st, ctx(0))
    assert time.perf_counter() - t0 < 0.2
