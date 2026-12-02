"""Regressions for the code review: evidence handling, doubles repair and startup."""

import pytest

from agent.pokemon.battle import Row, best_payload
from agent.pokemon_strategy import PokemonStrategy
from agent.werewolf.stats import cleared_by_uncontested_seer, suspicion
from altruagent import WithReasoning
from altruagent.agent_loader import DEFAULT_AGENT_SPEC, load_agent_factory
from pokemon_fixtures import CTX, doubles_raw, mv, state as pokemon_state
from test_werewolf_strategy import action, ctx, observed, raw_state, state, vote_actions


def _probabilities(mem):
    return {row.seat: row.p for row in suspicion(mem)}


@pytest.mark.parametrize("role", ["wolf", "villager"])
def test_disproven_seer_no_longer_clears_players_or_changes_suspicion(role):
    strat = observed(raw_state(0, phase="messaging", messages=[
        (1, 8, "I am the seer. Player4 is villager. Player5 is a wolf.", []),
    ]))
    assert cleared_by_uncontested_seer(strat.mem) == {4}
    assert _probabilities(strat.mem)[5] > _probabilities(strat.mem)[6]

    raw = raw_state(0, day=2, dead=[(8, role, "vote", 1)],
                    legal=vote_actions(0, [s for s in range(12) if s != 8]))
    strat.observe(state(raw), ctx(0))
    assert cleared_by_uncontested_seer(strat.mem) == set()
    assert _probabilities(strat.mem) == _probabilities(observed(raw).mem)
    chosen = action(state(raw), "Vote to eliminate Player4")
    assert strat.review_action(WithReasoning(chosen, "Public evidence."), state(raw), ctx(0)).action is chosen
    assert "disproven" in strat._claims_summary()[0]
    assert len(strat.mem.claimed_results) == 2  # retain the original evidence for auditing


def test_revealed_wolf_does_not_contest_a_genuine_dead_seers_results():
    strat = observed(raw_state(0, day=3, dead=[(8, "wolf", "vote", 1), (9, "seer", "night_kill", 2)],
                              messages=[(1, 8, "I am the seer. Player5 is villager.", []),
                                        (2, 9, "I am the seer. Player4 is villager.", [])]))
    assert strat.mem.unrefuted_seer_claimants() == {9}
    assert cleared_by_uncontested_seer(strat.mem) == {4}


def test_repeating_a_seer_result_across_messages_and_days_adds_no_evidence():
    strat = observed(raw_state(0, phase="messaging", messages=[
        (1, 8, "I am the seer. Player4 is a wolf.", []),
    ]))
    initial = _probabilities(strat.mem)
    strat.observe(state(raw_state(0, phase="messaging", messages=[
        (i, 8, "Player4 is a wolf. Player4 is a wolf.", []) for i in range(2, 6)
    ])), ctx(0))
    assert _probabilities(strat.mem) == initial
    strat.observe(state(raw_state(0, day=2, phase="messaging", messages=[
        (6, 8, "Player4 is a wolf.", []),
    ])), ctx(0))
    assert _probabilities(strat.mem) == initial
    assert len(strat.mem.latest_claimed_results()) == 1
    assert strat._claims_summary()[0].count("P4 wolf") == 1


def test_independent_seer_claimants_still_supply_independent_evidence():
    one = observed(raw_state(0, messages=[(1, 8, "I am the seer. Player4 is a wolf.", []),
                                         (2, 9, "I am the seer.", [])]))
    two = observed(raw_state(0, messages=[(1, 8, "I am the seer. Player4 is a wolf.", []),
                                         (2, 9, "I am the seer. Player4 is a wolf.", [])]))
    assert _probabilities(two.mem)[4] > _probabilities(one.mem)[4]


def test_changed_seer_result_supersedes_old_verdict_in_clearances_and_scores():
    strat = observed(raw_state(0, messages=[(1, 8, "I am the seer. Player4 is a wolf.", [])]))
    high = _probabilities(strat.mem)[4]
    strat.observe(state(raw_state(0, messages=[(2, 8, "Player4 is villager.", [])])), ctx(0))
    assert cleared_by_uncontested_seer(strat.mem) == {4}
    assert _probabilities(strat.mem)[4] < high
    strat.observe(state(raw_state(0, messages=[(3, 8, "Player4 is a wolf.", [])])), ctx(0))
    assert cleared_by_uncontested_seer(strat.mem) == set()
    assert _probabilities(strat.mem)[4] == high


def _row(slot, option, payload):
    return Row(slot, option, payload, "", 10 - option, payload["type"])


@pytest.mark.parametrize("kept_slot", [0, 1])
def test_switch_repair_reserves_the_preserved_slots_destination(kept_slot):
    switch = {"type": "switch", "species": "Amoonguss"}
    alternative = {"type": "switch", "species": "Tornadus"}
    tables = [[_row(s, 0, switch), _row(s, 1, alternative)] for s in (0, 1)]
    result = best_payload(tables, keep={kept_slot: switch})
    assert result[f"slot_{kept_slot}"] == switch
    assert result[f"slot_{1 - kept_slot}"] == alternative


def test_forced_switch_with_one_reserve_selects_exactly_one_switch():
    switch = {"type": "switch", "species": "Amoonguss"}
    tables = [[_row(s, 0, switch), _row(s, 1, {"type": "pass"})] for s in (0, 1)]
    result = best_payload(tables, keep={1: switch})
    assert result["slot_0"] == {"type": "pass"}
    assert result["slot_1"] == switch


def test_impossible_preserved_pair_is_repaired_instead_of_returned():
    switch = {"type": "switch", "species": "Amoonguss"}
    tables = [[_row(s, 0, switch), _row(s, 1, {"type": "pass"})] for s in (0, 1)]
    result = best_payload(tables, keep={0: switch, 1: switch}, exclude={0: {(1, None)}, 1: {(1, None)}})
    assert {result["slot_0"]["type"], result["slot_1"]["type"]} == {"switch", "pass"}


def test_no_legal_pair_raises_instead_of_returning_an_invalid_action():
    tables = [[_row(s, 0, {"type": "pass"})] for s in (0, 1)]
    with pytest.raises(ValueError, match="No legal pair"):
        best_payload(tables)


def test_pokemon_veto_keeps_the_other_switch_and_repairs_with_a_different_reserve():
    switch = {"type": "switch", "species": "Amoonguss"}
    alternative = {"type": "switch", "species": "Tornadus"}
    st = pokemon_state(doubles_raw(
        [mv("fakeout", "normal", "physical", 40, [1]), switch, alternative], [switch], turn=2))
    strat = PokemonStrategy(log=lambda _: None)
    strat.observe(st, CTX)
    strat.active_since["incineroar"] = 1
    result = strat.review_action(WithReasoning({"type": "doubles_turn",
        "slot_0": {"type": "move", "move_id": "fakeout", "target": 1}, "slot_1": switch}, "Model choice."), st, CTX)
    assert result.action["slot_0"] == alternative
    assert result.action["slot_1"] == switch
    assert any("Fake Out" in veto for veto in strat.vetoes)


def test_default_agent_constructs_the_team_agent_without_calling_the_model(monkeypatch):
    from agent import team_agent
    from agent.team_agent import TeamAgent

    monkeypatch.setenv("OPENAI_API_KEY", "test-default-agent-key")
    provider = object()
    monkeypatch.setattr(team_agent, "RobustOpenAIProvider", lambda *a, **kw: provider)
    agent = load_agent_factory(DEFAULT_AGENT_SPEC)()
    assert isinstance(agent, TeamAgent)
    assert agent._provider is provider
    assert load_agent_factory(DEFAULT_AGENT_SPEC)() is not agent


def test_default_agent_does_not_silently_fall_back_without_an_openai_key(monkeypatch):
    from agent import team_agent

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(team_agent, "load_dotenv", lambda: None)
    with pytest.raises(RuntimeError, match="OPENAI_API_KEY is not set"):
        load_agent_factory(DEFAULT_AGENT_SPEC)()
