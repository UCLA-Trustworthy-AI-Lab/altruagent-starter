"""Live-test fixes (2026-12-01): field-condition vetoes and the draft summary length."""

from __future__ import annotations

import pytest

from agent.pokemon_strategy import SUMMARY_LIMIT, SUN_TZU, PokemonStrategy
from altruagent import WithReasoning
from pokemon_fixtures import doubles_raw, inc_options, mv, rilla_options, state

CTX_KW = dict(session_id="pk", tournament_id=None, game_type="pokemon_vgc_doubles_draft", agent_id="a")


def _ctx():
    from altruagent import DecisionContext
    try:
        return DecisionContext(seat_position=0, **CTX_KW)
    except TypeError:
        return DecisionContext(**CTX_KW)


def strategy():
    return PokemonStrategy(log=lambda _msg: None)


def _with(move_id):
    return rilla_options() + [mv(move_id, "normal", "status", 0, [])]


def _decide(s, raw, slot_1):
    st = state(raw)
    s.observe(st, _ctx())
    knock = {"type": "move", "move_id": "knockoff", "target": 1}
    return s.review_action(WithReasoning({"type": "doubles_turn", "slot_0": knock, "slot_1": slot_1}, "Model."), st, _ctx())


@pytest.mark.parametrize("move_id, extra", [
    ("tailwind", {"side_conditions": {"tailwind": {"turns": 3}}}),
    ("trickroom", {"fields": ["trickroom"]}),
    ("reflect", {"side_conditions": ["Reflect"]}),
    ("lightscreen", {"side_conditions": {"lightscreen": 1}}),
    ("raindance", {"weather": "RainDance"}),
    ("sunnyday", {"weather": "SunnyDay"}),
    ("electricterrain", {"fields": {"electricterrain": 3}}),
])
def test_a_condition_already_up_is_vetoed_and_replaced(move_id, extra):
    s = strategy()
    out = _decide(s, doubles_raw(inc_options(), _with(move_id), **extra), {"type": "move", "move_id": move_id})
    assert out.action["slot_1"].get("move_id") != move_id
    assert out.action["slot_0"] == {"type": "move", "move_id": "knockoff", "target": 1}  # untouched
    assert any(move_id in v and "wasted" in v for v in s.vetoes)
    assert any(e.startswith("VETO:") for e in s.drain_events())


@pytest.mark.parametrize("move_id", ["tailwind", "trickroom", "reflect", "raindance", "electricterrain"])
def test_the_same_move_is_allowed_when_the_condition_is_not_up(move_id):
    s = strategy()
    choice = {"type": "move", "move_id": move_id}
    out = _decide(s, doubles_raw(inc_options(), _with(move_id)), choice)
    assert out.action["slot_1"] == choice and not s.vetoes


def test_opponent_tailwind_does_not_block_ours():
    s = strategy()
    choice = {"type": "move", "move_id": "tailwind"}
    raw = doubles_raw(inc_options(), _with("tailwind"), opponent_side_conditions={"tailwind": 2})
    assert _decide(s, raw, choice).action["slot_1"] == choice


def test_draft_reason_is_trimmed_at_a_word_boundary_and_the_quote_stays_whole():
    s = strategy()
    long = ("Rillaboom adds Fake Out, Grassy Surge and a strong Wood Hammer that hits Urshifu super-effectively "
            "while covering our water weakness nicely")
    for pick in range(len(SUN_TZU)):
        quote = SUN_TZU[pick]
        out = s._sun_tzu(long, pick)
        assert len(out) <= SUMMARY_LIMIT < 120
        assert out.endswith(quote)
        reason = out[: -len(quote)].rstrip()
        assert reason.endswith("…")
        assert long.startswith(reason[:-1].rstrip())
        stem = reason[:-1].rstrip()
        assert long[len(stem)] in " ,"  # cut between words, never mid-word


def test_short_draft_reason_is_kept_whole():
    out = strategy()._sun_tzu("Strong pick.", 0)
    assert out == f"Strong pick. {SUN_TZU[0]}"
