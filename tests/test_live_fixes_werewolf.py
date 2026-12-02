"""Live-test fixes (2026-12-01): Werewolf day-1 chat, random tie-breaks, the robotic-chat guard,
seer target choice and terse wolf coordination."""

from __future__ import annotations

import json
import re

import httpx

from agent.decision_log import DecisionLog
from agent.llm_config import TeamConfig
from agent.openai_client import RobustOpenAIProvider
from agent.team_agent import TeamAgent
from agent.werewolf import prompts
from agent.werewolf.stats import numbers_block, suspicion
from agent.werewolf_strategy import _ROBOTIC_RE, WerewolfStrategy
from altruagent import DecisionContext, SendMessage
from test_werewolf_strategy import N, ctx, observed, raw_state, state, vote_actions


def ctx_for(seat: int, session: str) -> DecisionContext:
    return DecisionContext(session_id=session, tournament_id="t", game_type="werewolf", agent_id=f"a{seat}",
                           seat_position=seat)


def observed_in(raw, session: str) -> WerewolfStrategy:
    strat = WerewolfStrategy(log=lambda _: None)
    strat.observe(state(raw), ctx_for(raw["your_position"], session))
    return strat


# -- 1a: no fake ranking when everyone is at the base rate ------------------------------------------


def test_day1_numbers_say_no_evidence_instead_of_top_suspects():
    text = numbers_block(observed(raw_state(0, phase="messaging", sub_phase="day")).mem)
    assert "Top suspects" not in text
    assert "No evidence yet: everyone is at the base rate (~27%)" in text  # 3 wolves among 11 others


def test_day1_wolf_view_and_vote_ranking_are_flat_too():
    wolf = observed(raw_state(1, role="WOLF", allies=(6, 10), phase="messaging", sub_phase="day"))
    assert "How the village likely sees it: No evidence yet" in numbers_block(wolf.mem)
    vill = observed(raw_state(0, legal=vote_actions(0)))
    ranking = vill.prompt_context(state(raw_state(0, legal=vote_actions(0))), ctx(0), "choose_action")["vote_ranking"]
    assert len(ranking) == 1 and ranking[0].startswith("No evidence yet")


def test_real_evidence_still_gives_a_ranking():
    raw = raw_state(0, day=2, dead=[(5, "villager", "vote", 1)], votes=[(1, {3: 5, 4: 5, 7: 5}, 5)])
    text = numbers_block(observed(raw).mem)
    assert "Top suspects: " in text and "No evidence" not in text


def test_a_known_wolf_is_still_shown_when_the_rest_is_flat():
    text = numbers_block(observed(raw_state(3, role="SEER", investigations=[(7, "wolf")])).mem)
    assert "P7 100%" in text and "no evidence yet" in text.lower()


# -- 1b: ties are broken randomly per match, never by seat ------------------------------------------


def test_ties_are_seeded_per_match_not_by_seat():
    raw = raw_state(0, phase="messaging", sub_phase="day")
    firsts = [suspicion(observed_in(raw, f"match-{i}").mem)[0].seat for i in range(30)]
    assert len(set(firsts)) >= 4 and firsts.count(1) < 30  # seat 1 (lowest other seat) isn't always first
    again = [suspicion(observed_in(raw, f"match-{i}").mem)[0].seat for i in range(30)]
    assert firsts == again  # same match -> same order


# -- 1c: system prompts ban robotic talk ------------------------------------------------------------


def test_every_system_prompt_bans_strategy_talk_and_stays_short():
    for role in ("villager", "seer", "wolf"):
        text = prompts.system_prompt(role)
        assert "Never mention suspicion lists, rankings, percentages" in text
        assert '"strategy", "numbers" or\n"flagged"' in text or '"flagged"' in text
        assert "votes, claims, what people\nsaid, who was quiet" in text or "who was quiet" in text
        assert len(text.split()) <= 250


# -- 1d: day-1 directive ----------------------------------------------------------------------------


def test_day1_directive_asks_one_light_question_and_varies():
    raw = raw_state(0, phase="messaging", sub_phase="day")
    directives = set()
    for i in range(12):
        strat = observed_in(raw, f"m{i}")
        d = strat.prompt_context(state(raw), ctx_for(0, f"m{i}"), "message")["directive"]
        assert d.startswith("Day 1, no evidence yet.") and "at most one or two players" in d
        assert len(set(re.findall(r"P(\d+)", d))) <= 1
        directives.add(d)
    assert len(directives) >= 4


def test_no_day1_directive_once_someone_claims_seer_or_after_day1():
    claimed = raw_state(0, phase="messaging", sub_phase="day", messages=[(1, 4, "I am the seer. Player2 is a villager.", [])])
    strat = observed(claimed)
    assert "directive" not in strat.prompt_context(state(claimed), ctx(0), "message")
    day2 = raw_state(0, day=2, phase="messaging", sub_phase="day", dead=[(5, "villager", "night_kill", 2)])
    strat = observed(day2)
    assert "directive" not in strat.prompt_context(state(day2), ctx(0), "message")


def test_day1_message_naming_three_players_is_blocked():
    raw = raw_state(0, phase="messaging", sub_phase="day")
    strat = observed(raw)
    reason = strat.review_message(SendMessage("Player3, Player5 and Player8 seem quiet."), state(raw), ctx(0))
    assert reason and "three or more players" in reason
    assert strat.review_message(SendMessage("Player5, who are you leaning toward?"), state(raw), ctx(0)) is None


# -- chat guard: robotic wording is rewritten ---------------------------------------------------------


ROBOTIC = [
    "P0, P1 and P2 are our top suspects.",
    "According to strategy, P3 is flagged.",
    "P4 is at 27% so I'd vote them.",
    "The numbers point at P7.",
    "My suspicion list has P2 first.",
    "Ranking-wise P5 is highest.",
]


def test_robotic_messages_are_rewritten_into_plain_talk():
    raw = raw_state(0, phase="messaging", sub_phase="day")
    for text in ROBOTIC:
        strat = observed(raw)
        out = strat.rewrite_message(SendMessage(text), state(raw), ctx(0))
        assert isinstance(out, SendMessage), text
        assert not _ROBOTIC_RE.search(out.content), out.content
        assert len(set(re.findall(r"P(\d+)", out.content))) <= 1
        assert any(e.startswith("MESSAGE_REWRITTEN") for e in strat.drain_events())


def test_rewrite_keeps_the_human_part_and_leaves_normal_chat_alone():
    raw = raw_state(0, phase="messaging", sub_phase="day")
    strat = observed(raw)
    out = strat.rewrite_message(SendMessage("Top suspects are P1 and P2. P6, why did you go quiet after that?"),
                                state(raw), ctx(0))
    assert out.content == "P6, why did you go quiet after that?"
    assert strat.rewrite_message(SendMessage("P4, that was a suspicious vote."), state(raw), ctx(0)) is None
    claim = "I am the seer. Night 1: Player7 is wolf. Vote Player7."
    assert strat.rewrite_message(SendMessage(claim), state(raw), ctx(0)) is None


def test_team_agent_sends_the_rewritten_message(tmp_path):
    reply = {"decision": "send", "message": "P0, P1 and P2 are our top suspects according to strategy.",
             "recipient": None}

    def handler(request):
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(reply)}}]})

    provider = RobustOpenAIProvider("sk-test-fake", transport=httpx.MockTransport(handler),
                                    base_url="https://openai.example.test/v1")
    agent = TeamAgent(provider, config=TeamConfig(), decision_log=DecisionLog(tmp_path, log=lambda _: None),
                      log=lambda _: None)
    msg = agent.choose_message(state(raw_state(5, phase="messaging", sub_phase="day", messaging_seconds_left=100)),
                               ctx(5))
    assert isinstance(msg, SendMessage)
    assert not _ROBOTIC_RE.search(msg.content) and "top suspects" not in msg.content.lower()
    records = [json.loads(line) for f in tmp_path.glob("*.jsonl") for line in f.read_text().splitlines()]
    assert any(e.startswith("MESSAGE_REWRITTEN") for r in records for e in r.get("events", []))


# -- 2: seer target choice ------------------------------------------------------------------------


def test_seer_prefers_talkers_and_vote_pushers_when_suspicion_is_flat():
    msgs = [(1, 9, "hello all", []), (2, 9, "let's be careful", []), (3, 6, "Player4 is sus, vote Player4", []),
            (4, 6, "Player4 again", []), (5, 6, "vote Player4", [])]
    raw = raw_state(3, role="SEER", investigations=[], sub_phase="night_seer", phase="moving", messages=msgs)
    strat = observed(raw)
    rows, _ = strat._investigate_rows()
    assert [r.seat for r in rows[:2]] == [6, 9]
    ranking = strat.prompt_context(state(raw), ctx(3), "choose_action")["investigate_ranking"]
    assert ranking[0].startswith("No evidence yet") and ranking[1].startswith("P6,")


def test_seer_with_no_information_does_not_default_to_the_lowest_seat():
    raw = raw_state(3, role="SEER", investigations=[], sub_phase="night_seer", phase="moving")
    picks = [observed_in(raw, f"g{i}")._investigate_rows()[0][0].seat for i in range(30)]
    assert len(set(picks)) >= 4 and picks.count(0) < 30


# -- 3: wolf private coordination ---------------------------------------------------------------------


def test_wolf_coordination_is_terse_with_no_reason():
    raw = raw_state(1, role="WOLF", allies=(6, 10), phase="messaging",
                    messages=[(1, 4, "I'm the seer and Player2 is a villager", [])])
    strat = observed(raw)
    first = strat.override_message(state(raw), ctx(1))
    assert first.content == "Tonight: Player4?"
    later = raw_state(10, role="WOLF", allies=(1, 6), phase="messaging",
                      messages=[(1, 1, "Tonight: Player4?", [10])])
    agreed = observed(later).override_message(state(later), ctx(10))
    assert agreed.content == "Agreed: Player4."
    assert "(" not in first.content and "(" not in agreed.content
    assert observed(later).agreed_target() == 4
