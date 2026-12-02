"""Werewolf tone adjustments (2026-12-02, branch ww-tone): calm factual chat, the tone guard,
villager vote notes, the seer claim format and challenge replies, the stricter seer rule (c),
and wolf table-matching."""

from __future__ import annotations

import json

import pytest

from agent.werewolf import prompts
from agent.werewolf_strategy import WerewolfStrategy, caps_words, suspects_named
from altruagent import SendMessage
from test_polish import _agent, _say
from test_werewolf_strategy import ctx, observed, raw_state, state, vote_actions


def _talk(me, role="VILLAGER", **kw):
    return raw_state(me, role=role, phase="messaging", sub_phase="day", **kw)


def _review(strat: WerewolfStrategy, text: str):
    return strat.review_message(SendMessage(text), None, ctx(strat.mem.me))


# -- prompts -----------------------------------------------------------------------------------------


@pytest.mark.parametrize("role", ["villager", "seer", "wolf"])
def test_every_prompt_asks_for_calm_factual_tone_and_stays_under_300_words(role):
    text = prompts.system_prompt(role)
    assert len(text.split()) <= 300
    for phrase in ("calm", "At most one accusation per", "concrete reason", "exact words", "never invent a quote",
                   "correct it once", "No all-caps words"):
        assert phrase in " ".join(text.split())


def test_role_specific_prompt_rules():
    villager = " ".join(prompts.system_prompt("villager").split())
    assert "Don't vote for a player only because they accused you" in villager
    assert "misquoting others, over-defending one player, overreacting" in villager
    seer = " ".join(prompts.system_prompt("seer").split())
    assert "sound like an ordinary villager; don't steer votes hard" in seer
    assert "5 or fewer players are alive" in seer and "day 3 or later" in seer
    assert "night by night" in seer
    wolf = " ".join(prompts.system_prompt("wolf").split())
    assert "never the loudest" in wolf and "usual message length and tone" in wolf
    assert "answer once, calmly, with facts" in wolf
    assert "Don't over-defend an ally or attack an ally's accuser" in wolf
    assert "never invent quotes" in wolf


# -- 1. chat guard -----------------------------------------------------------------------------------


@pytest.mark.parametrize("text, blocked", [
    ("Player4 voted against the seer claim, that is SUSPICIOUS.", True),
    ("P4 is lying!! Vote P4.", True),
    ("P4 changed their vote at the last second! Why?", False),
    ("P4 and P7 are both suspicious.", True),
    ("I think P4 is lying, they voted P2 out.", False),  # one suspect: "voted" is a fact, not a push
    ("P4 is pushing hard, that's suspicious. P7 is lying too.", True),
    ("P4 voted out a villager yesterday. Vote P4.", False),
    ("OK, P5, who would you pick and why?", False),
])
def test_tone_guard(text, blocked):
    strat = observed(_talk(1, day=2))
    assert (_review(strat, text) is not None) == blocked


def test_caps_and_suspect_helpers():
    assert caps_words("Night 1: Player3 = WOLF") == []
    assert caps_words("Player3 is a WOLF") == ["WOLF"]
    assert suspects_named("P4, why did you vote P7?") == {7}
    assert suspects_named("P4 is not a wolf, P7 is lying") == {7}
    assert suspects_named("P4 is pushing hard, that's suspicious") == {4}


def test_quotes_must_be_exact_words_from_the_chat():
    msgs = [(1, 4, "I never said P2 was safe, just quiet.", [])]
    strat = observed(_talk(1, day=2, messages=msgs))
    assert _review(strat, 'P4 said "just quiet" about P2. Why the change?') is None
    reason = _review(strat, 'P4 said "P2 is totally safe". That is odd.')
    assert reason is not None and "nobody said" in reason


def test_one_accusation_per_window_and_no_repeat_without_new_evidence():
    strat = observed(_talk(1, day=2))
    assert _review(strat, "P4 voted out a villager yesterday. Vote P4.") is None
    again = _review(strat, "Seriously, vote P4.")
    assert again is not None and "don't repeat the push" in again
    other = _review(strat, "P7 is lying about their vote.")
    assert other is not None and "one accusation per discussion" in other
    assert _review(strat, "P7, what made you vote that way?") is None  # a question is fine
    ctx_block = strat.prompt_context(state(_talk(1, day=2)), ctx(1), "message")
    assert "You already accused P4" in ctx_block["tone"]
    assert "P4 voted out a villager yesterday. Vote P4." in ctx_block["your_exact_words_today"]
    # a new day is a new window
    strat.observe(state(_talk(1, day=3)), ctx(1))
    assert _review(strat, "P7 is lying about their vote.") is None


def test_the_team_agent_rewrites_a_shouting_chat_once(tmp_path):
    lines: list[str] = []
    agent, requests = _agent([_say("P4 is LYING!! Vote P4."), _say("P4 changed their vote twice. Vote P4.")],
                             tmp_path, lines)
    msg = agent.choose_message(state(_talk(1, day=2, messaging_seconds_left=100)), ctx(1))
    assert isinstance(msg, SendMessage) and msg.content == "P4 changed their vote twice. Vote P4."
    assert len(requests) == 2 and "all-caps" in requests[1]["messages"][-1]["content"]


# -- 2. villager -------------------------------------------------------------------------------------


def test_villager_vote_context_says_an_accusation_alone_is_no_reason():
    raw = raw_state(1, day=2, legal=vote_actions(1), messages=[(1, 5, "P1 is suspicious, vote P1.", [])])
    out = observed(raw).prompt_context(state(raw), ctx(1), "vote")
    assert "P5 accused you today" in out["note"] and "not a reason" in out["note"]


def test_patterns_flag_over_defending_and_misquotes():
    msgs = [(1, 6, "I trust P3, they are clearly good.", []),
            (2, 6, "P3 is a villager, I believe them.", []),
            (3, 8, 'P2 said "kill the quiet ones" earlier.', [])]
    strat = observed(_talk(1, day=2, messages=msgs))
    patterns = strat.prompt_context(state(_talk(1, day=2)), ctx(1), "message")["patterns_today"]
    assert "P6 defended P3 2 times today" in patterns
    assert any(p.startswith('P8 quoted "kill the quiet ones"') for p in patterns)


# -- 3. seer claim and challenges -----------------------------------------------------------------------


def test_seer_claim_lists_every_result_by_night_with_a_vote_request_and_pledge():
    strat = observed(_talk(3, role="SEER", investigations=[(6, "villager")]))
    strat.mem.seer_results[7] = "wolf"
    strat.mem.seer_result_night[7] = 2
    claim = strat.claim_message()
    assert claim == ("I am the seer. Night 1: Player6 = villager, Night 2: Player7 = WOLF. "
                     "Please vote Player7 today. If Player7 flips villager, vote me out tomorrow.")
    assert len(claim.split()) <= 40
    assert strat.seer_trigger() == "a" and _review(strat, claim) is None


def test_seer_before_claiming_is_still_blocked_from_seer_talk():
    strat = observed(_talk(3, role="SEER", investigations=[(6, "villager")]))
    assert strat.seer_trigger() is None
    assert _review(strat, "I checked Player6 last night.") is not None


def _challenged_seer(extra_msgs=(), **kw):
    msgs = [(1, 3, "I am the seer. Night 1: Player7 = WOLF. Please vote Player7 today.", []),
            (2, 9, "I'm the seer. Player3 is a wolf.", []), *extra_msgs]
    return observed(_talk(3, role="SEER", investigations=[(7, "wolf")], day=2, messages=msgs, **kw))


def test_challenged_seer_directive_asks_for_night_by_night_results():
    strat = _challenged_seer()
    assert strat.seer_challenged()
    directive = strat.seer_directive()
    assert "ask P9 for their results night by night" in directive and "Up to 3 messages" in directive
    # naming the counter-claimant and the wolf in one message is allowed while challenged
    assert _review(strat, "P9 is lying about being seer. Vote Player7.") is None


def test_challenge_reply_is_the_third_chat_only_and_once():
    strat = _challenged_seer()
    assert strat.override_message(state(_talk(3)), ctx(3)) is None  # one chat of ours so far
    strat.observe(state(_talk(3, role="SEER", day=2, messages=[(4, 3, "P9, name your night 1 check.", [])])), ctx(3))
    reply = strat.override_message(state(_talk(3)), ctx(3))
    assert isinstance(reply, SendMessage) and reply.recipients == []
    assert reply.content.startswith("Player9, please give your results night by night.")
    assert "Player7 = WOLF" in reply.content and len(reply.content.split()) <= 40
    assert strat.override_message(state(_talk(3)), ctx(3)) is None  # once per window


def test_challenge_reply_points_to_a_contradicting_flip():
    dead = [(5, "wolf", "vote", 1)]
    strat = _challenged_seer(extra_msgs=[(3, 9, "Night 1: Player5 = villager.", []),
                                         (4, 3, "P9, your story keeps changing.", [])], dead=dead)
    assert "Player9 said Player5 = villager, but Player5 flipped wolf" in strat.challenge_facts()
    reply = strat.seer_challenge_reply()
    assert "Player5 flipped wolf" in reply and "Player7 = WOLF" in reply


def test_no_challenge_reply_without_a_challenge():
    msgs = [(1, 3, "I am the seer. Night 1: Player7 = WOLF.", []), (2, 3, "Please vote Player7.", [])]
    strat = observed(_talk(3, role="SEER", investigations=[(7, "wolf")], day=2, messages=msgs))
    assert not strat.seer_challenged() and strat.seer_challenge_reply() is None


# -- 4. seer rule (c) ----------------------------------------------------------------------------------


def _seer_with(alive_dead: int, day: int):
    dead = [(s, "villager", "night_kill", 1 + i) for i, s in enumerate((0, 1, 2, 4, 5, 6, 8)[:alive_dead])]
    return observed(raw_state(3, role="SEER", investigations=[(9, "villager")], day=day, dead=dead))


def test_rule_c_waits_for_day_3_when_mistakes_run_low():
    assert len(_seer_with(2, 2).mem.alive) == 10
    assert _seer_with(2, 2).seer_trigger() is None  # 1 mistake left, but only day 2: the old rule fired here
    assert _seer_with(2, 3).seer_trigger() == "c"


def test_rule_c_fires_at_five_alive_not_six_by_count_alone():
    assert _seer_with(7, 2).seer_trigger() == "c"  # 5 alive
    six = _seer_with(6, 2)
    assert len(six.mem.alive) == 6 and six.seer_trigger() is None  # the old rule fired at 6 alive
    assert _seer_with(6, 3).seer_trigger() == "c"  # no mistakes left and day 3


def test_rule_c_stays_quiet_early_and_rule_a_still_claims_at_once():
    assert _seer_with(0, 1).seer_trigger() is None
    assert observed(raw_state(3, role="SEER", investigations=[(7, "wolf")])).seer_trigger() == "a"


# -- 5. wolf -----------------------------------------------------------------------------------------


def test_wolf_sees_the_tables_typical_message_length():
    msgs = [(i, s, " ".join(["word"] * n), []) for i, (s, n) in enumerate([(2, 8), (4, 10), (5, 12), (7, 30)])]
    raw = _talk(1, role="WOLF", allies=(6,), day=2, messages=msgs)
    out = observed(raw).prompt_context(state(raw), ctx(1), "message")
    assert out["table_style"].startswith("Others' messages run about 12 words")


def test_wolf_must_not_attack_an_allys_accuser():
    msgs = [(1, 4, "P6 voted out a villager, vote P6.", [])]
    strat = observed(_talk(1, role="WOLF", allies=(6,), day=2, messages=msgs))
    reason = _review(strat, "P4 is pushing too hard, that's suspicious.")  # seat and accusing word apart
    assert reason is not None and "accuser" in reason
    assert _review(strat, "P8 dodged the vote question twice. Vote P8.") is None


def test_wolf_may_answer_someone_who_accused_the_wolf_itself():
    msgs = [(1, 4, "P6 and P1 are suspicious, vote P1.", [])]
    strat = observed(_talk(1, role="WOLF", allies=(6,), day=2, messages=msgs))
    assert _review(strat, "P4 is lying: I voted with the table yesterday.") is None


def test_wolf_invented_quote_is_blocked():
    msgs = [(1, 4, "I am not sure about anyone yet.", [])]
    strat = observed(_talk(1, role="WOLF", allies=(6,), day=2, messages=msgs))
    assert _review(strat, 'P4 said "I am not sure about anyone yet". Fair.') is None
    assert _review(strat, 'P4 said "I know who the wolf is". Then share it.') is not None


def test_private_wolf_coordination_is_still_exempt():
    strat = observed(_talk(1, role="WOLF", allies=(6,), day=2))
    assert strat.review_message(SendMessage("Tonight: Player3?", [6]), None, ctx(1)) is None
    assert json.dumps(strat.drain_events()) == "[]"
