"""Hardening fixes from the last live Werewolf test (2026-12-01):

a. the wolf night kill sticks to the target agreed with allies ("Agreed: PlayerN.");
b. villagers and the seer always broadcast; only wolf-to-ally chat may be private;
c. night actions always carry the reasoning_summary "Night action."
"""

from __future__ import annotations

import json

import httpx

from agent.decision_log import DecisionLog
from agent.llm_config import TeamConfig
from agent.openai_client import RobustOpenAIProvider
from agent.team_agent import TeamAgent
from agent.werewolf_strategy import WerewolfStrategy
from altruagent import SendMessage, WithReasoning
from test_werewolf_strategy import N, ctx, observed, raw_state, state


def kill_actions(wolves, alive=range(N)):
    return [{"action_id": str(s), "label": f"Kill Player{s}",
             "input": {"session_id": "ww", "action_id": str(s), "state_version": 7}}
            for s in alive if s not in wolves]


def investigate_actions(me, alive=range(N)):
    return [{"action_id": str(s), "label": f"Investigate Player{s}",
             "input": {"session_id": "ww", "action_id": str(s), "state_version": 7}}
            for s in alive if s != me]


def wolf_night(messages, *, me=1, allies=(6, 10), dead=(), day=2):
    alive = [s for s in range(N) if s not in {d[0] for d in dead}]
    return raw_state(me, role="WOLF", allies=allies, day=day, sub_phase="night_wolf", dead=dead,
                     messages=messages, legal=kill_actions({me, *allies}, alive))


def pick(st, label):
    return next(a for a in st.legal_actions if a.label == label)


# -- a. agreed night target ---------------------------------------------------------------------------


def test_received_agreement_goes_first_in_prompt_context():
    raw = wolf_night([(1, 6, "Agreed: Player4.", [1])])
    st = state(raw)
    out = observed(raw).prompt_context(st, ctx(1), "choose_action")
    first_key = next(iter(out))
    assert first_key == "agreed_with_allies"
    assert out[first_key] == "Agreed with allies: Player4 (ties go to the lower seat, so stick to it)"


def test_sent_agreement_counts_too():
    talk = raw_state(10, role="WOLF", allies=(1, 6), phase="messaging", messages=[(1, 1, "Tonight: Player4?", [10])])
    strat = observed(talk)
    sent = strat.override_message(state(talk), ctx(10))
    assert sent.content == "Agreed: Player4."
    night = raw_state(10, role="WOLF", allies=(1, 6), day=1, sub_phase="night_wolf",
                      legal=kill_actions({1, 6, 10}))
    strat.observe(state(night), ctx(10))
    assert strat.agreed_with_allies() == 4
    assert next(iter(strat.prompt_context(state(night), ctx(10), "choose_action"))) == "agreed_with_allies"


def test_a_different_kill_is_vetoed_to_the_agreed_target_and_logged():
    logs = []
    raw = wolf_night([(1, 6, "Agreed: Player4.", [1])])
    st = state(raw)
    strat = WerewolfStrategy(log=logs.append)
    strat.observe(st, ctx(1))
    out = strat.review_action(WithReasoning(pick(st, "Kill Player7"), "P7 is loud."), st, ctx(1))
    assert out.action.label == "Kill Player4"
    assert out.reasoning_summary == "Night action."
    events = strat.drain_events()
    assert any(e.startswith("VETO:") and "agreed" in e for e in events)
    assert any("VETO" in line for line in logs)


def test_the_agreed_kill_is_kept_as_is():
    raw = wolf_night([(1, 6, "Agreed: Player4.", [1])])
    st = state(raw)
    strat = observed(raw)
    out = strat.review_action(WithReasoning(pick(st, "Kill Player4"), "x"), st, ctx(1))
    assert out.action.label == "Kill Player4" and not strat.vetoes


def test_no_veto_when_the_agreed_target_is_no_longer_legal():
    # Player4 died (voted out) after the agreement: the model's own pick stands.
    raw = wolf_night([(1, 6, "Agreed: Player4.", [1])], dead=[(4, "villager", "vote", 2)])
    st = state(raw)
    strat = observed(raw)
    assert strat.agreed_with_allies() is None
    out = strat.review_action(WithReasoning(pick(st, "Kill Player7"), "x"), st, ctx(1))
    assert out.action.label == "Kill Player7" and not strat.vetoes
    assert "agreed_with_allies" not in strat.prompt_context(st, ctx(1), "choose_action")


def test_agreement_from_a_non_wolf_or_in_public_is_ignored():
    raw = wolf_night([(1, 3, "Agreed: Player4.", [1]), (2, 6, "Agreed: Player5.", [])])
    assert observed(raw).agreed_with_allies() is None


# -- b. broadcast only, except wolf-to-ally --------------------------------------------------------


def test_villager_and_seer_private_chats_become_broadcasts():
    for role, extra in (("VILLAGER", {}), ("SEER", {"investigations": []})):
        raw = raw_state(1, role=role, phase="messaging", **extra)
        strat = observed(raw)
        out = strat.rewrite_message(SendMessage("Player3, who are you voting for?", [3]), state(raw), ctx(1))
        assert isinstance(out, SendMessage)
        assert out.recipients == [] and out.content == "Player3, who are you voting for?"
        assert any(e.startswith("MESSAGE_BROADCAST") for e in strat.drain_events())


def test_wolf_private_to_a_non_ally_is_broadcast_but_to_an_ally_stays_private():
    raw = raw_state(1, role="WOLF", allies=(6,), phase="messaging")
    strat = observed(raw)
    assert strat.rewrite_message(SendMessage("Tonight: Player4?", [6]), state(raw), ctx(1)) is None
    out = strat.rewrite_message(SendMessage("Player3, what's your read?", [3]), state(raw), ctx(1))
    assert out.recipients == []


def test_team_agent_sends_a_villager_dm_to_everyone(tmp_path):
    reply = {"decision": "send", "message": "Player3, who are you voting for today?", "recipient": 3}

    def handler(request):
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(reply)}}]})

    provider = RobustOpenAIProvider("sk-test-fake", transport=httpx.MockTransport(handler),
                                    base_url="https://openai.example.test/v1")
    agent = TeamAgent(provider, config=TeamConfig(), decision_log=DecisionLog(tmp_path, log=lambda _: None),
                      log=lambda _: None)
    msg = agent.choose_message(state(raw_state(0, phase="messaging", messaging_seconds_left=100)), ctx(0))
    assert isinstance(msg, SendMessage) and msg.recipients == []


# -- c. night reasoning -----------------------------------------------------------------------------


def test_night_actions_always_say_night_action():
    seer = raw_state(2, role="SEER", investigations=[], day=1, sub_phase="night_seer",
                     legal=investigate_actions(2))
    st = state(seer)
    out = observed(seer).review_action(WithReasoning(pick(st, "Investigate Player5"), "P5 talks a lot."), st, ctx(2))
    assert out.reasoning_summary == "Night action." and out.action.label == "Investigate Player5"

    wolf = wolf_night([])
    st = state(wolf)
    for reason in ("Killing the loudest villager.", "Fallback: the model gave no valid answer.", None):
        out = observed(wolf).review_action(WithReasoning(st.legal_actions[0], reason), st, ctx(1))
        assert out.reasoning_summary == "Night action."
