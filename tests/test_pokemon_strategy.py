"""Tests for the Pokémon strategy (agent/pokemon_strategy.py, agent/pokemon/)."""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

import pytest

from agent.pokemon.calc import (
    damage_range,
    effective_speed,
    make_mon,
    speed_order,
    stat,
    tags,
    type_multiplier,
)
from agent.pokemon.data import move
from agent.pokemon.preview import bring_options, matrix
from agent.pokemon_strategy import PokemonStrategy
from altruagent import WithReasoning
from altruagent.models import LegalAction
from pokemon_fixtures import (
    BY_ID,
    CTX,
    INC,
    RILLA,
    doubles_raw,
    draft_raw,
    inc_options,
    rilla_options,
    state,
    summary,
)


def mon(types, ability="", base=None, **kw):
    return make_mon({"species": "x", "types": types, "base_stats": base or {s: 100 for s in
                                                                            ("hp", "atk", "def", "spa", "spd", "spe")},
                     "ability": ability, **kw})


def strategy():
    return PokemonStrategy(log=lambda _: None)


# -- battle math ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("attack, defender, ability, expected", [
    ("electric", ["ground"], "", 0.0),
    ("fire", ["grass"], "", 2.0),
    ("ghost", ["normal"], "", 0.0),
    ("fairy", ["dragon"], "", 2.0),
    ("dragon", ["fairy"], "", 0.0),
    ("ground", ["flying"], "", 0.0),
    ("ice", ["dragon", "ground"], "", 4.0),
    ("fighting", ["fairy", "flying"], "", 0.25),
    ("water", ["fire", "ground"], "", 4.0),
    ("ground", ["steel"], "levitate", 0.0),
    ("fire", ["grass"], "flashfire", 0.0),
    ("water", ["fire"], "stormdrain", 0.0),
    ("electric", ["water"], "lightningrod", 0.0),
    ("grass", ["water"], "sapsipper", 0.0),
])
def test_type_chart_and_immunity_abilities(attack, defender, ability, expected):
    assert type_multiplier(attack, mon(defender, ability)) == expected


def test_stats_match_the_level_50_formula():
    inc = make_mon(None, BY_ID["vgc-incineroar"])
    ursh = make_mon(None, BY_ID["vgc-urshifu-rapid-strike"])
    assert stat(inc, "hp") == 202 and stat(ursh, "atk") == 200 and stat(ursh, "spe") == 149


def test_damage_is_ordered_super_effective_over_neutral_over_resisted():
    attacker = make_mon(None, BY_ID["vgc-rillaboom"])
    wood = move("woodhammer")
    se = damage_range(attacker, mon(["water"]), wood)
    neutral = damage_range(attacker, mon(["normal"]), wood)
    resisted = damage_range(attacker, mon(["fire"]), wood)
    assert se[0] > neutral[1] and neutral[0] > resisted[1] > 0
    assert se[0] < se[1]  # a real 85-100% roll range
    single = damage_range(attacker, mon(["normal"]), move("rockslide"))
    spread = damage_range(attacker, mon(["normal"]), move("rockslide"), spread=True)
    assert spread[1] < single[1]


def test_speed_order_handles_tailwind_trick_room_paralysis_and_scarf():
    fast, slow = mon(["normal"], base={"spe": 130}), mon(["normal"], base={"spe": 50})
    assert [x[0] for x in speed_order([("fast", fast, False), ("slow", slow, False)])] == ["fast", "slow"]
    assert [x[0] for x in speed_order([("fast", fast, False), ("slow", slow, False)], trick_room=True)] == ["slow", "fast"]
    assert effective_speed(slow, tailwind=True) == 2 * effective_speed(slow)
    paralysed = mon(["normal"], base={"spe": 130}, status="par")
    scarf = mon(["normal"], base={"spe": 130}, item="Choice Scarf")
    assert effective_speed(paralysed) == effective_speed(fast) / 2 and effective_speed(scarf) == 1.5 * effective_speed(fast)


def test_move_tags():
    assert {"SPREAD", "HITS_ALLY"} <= tags(move("earthquake"))
    assert "HITS_ALLY" not in tags(move("rockslide")) and "SPREAD" in tags(move("rockslide"))
    assert "PROTECT" in tags(move("spikyshield")) and "FAKE_OUT" in tags(move("fakeout"))
    assert "PRIORITY" in tags(move("aquajet")) and "SPEED_CONTROL" in tags(move("icywind"))
    assert "REDIRECTION" in tags(move("ragepowder"))


# -- draft -------------------------------------------------------------------------------------------


def test_draft_scoring_returns_six_legal_cards_with_reasons():
    raw = draft_raw(ours=["vgc-incineroar"], theirs=["vgc-urshifu-rapid-strike", "vgc-flutter-mane"])
    st = state(raw)
    s = strategy()
    s.observe(st, CTX)
    top = s.prompt_context(st, CTX, "choose_action")["draft_top6_by_code"]
    legal = {a.input["action"]["card_id"] for a in st.legal_actions}
    assert len(top) == 6 and all(line.split(" ")[0] in legal for line in top)
    assert all(": " in line for line in top)


def test_draft_saver_takes_the_top_card_when_time_is_nearly_out():
    soon = (datetime.now(timezone.utc) + timedelta(seconds=2)).isoformat()
    st = state(draft_raw(deadline=soon))
    s = strategy()
    s.observe(st, CTX)
    out = s.override_action(st, CTX)
    assert isinstance(out, WithReasoning) and isinstance(out.action, LegalAction)
    assert out.action.action_id == f"draft_pick:{s.draft_ranking(st)[0][0].card_id}"
    assert s.savers == ["DRAFT_SAVER"]
    relaxed = state(draft_raw())  # deadline far away: the model picks
    assert strategy().override_action(relaxed, CTX) is None


def test_draft_review_replaces_an_illegal_pick_and_adds_a_short_sun_tzu_line():
    st = state(draft_raw())
    s = strategy()
    s.observe(st, CTX)
    bogus = LegalAction(action_id="draft_pick:vgc-mewtwo", label="x", input={})
    out = s.review_action(WithReasoning(bogus, "Mewtwo!"), st, CTX)
    assert out.action.action_id in {a.action_id for a in st.legal_actions}
    kept = s.review_action(WithReasoning(st.legal_actions[2], "Rillaboom gives us Fake Out and Grassy Glide."), st, CTX)
    assert kept.action is st.legal_actions[2]
    assert len(kept.reasoning_summary) < 120 and kept.reasoning_summary.endswith(".")


# -- team preview ------------------------------------------------------------------------------------


def test_preview_matrix_and_bring_options():
    ours = [make_mon(None, BY_ID[c]) for c in ("vgc-incineroar", "vgc-rillaboom", "vgc-amoonguss", "vgc-tornadus",
                                                 "vgc-gholdengo", "vgc-garchomp")]
    theirs = [make_mon(None, BY_ID[c]) for c in ("vgc-urshifu-rapid-strike", "vgc-flutter-mane", "vgc-landorus-therian")]
    rows = matrix(ours, theirs)
    assert len(rows) == 6 and all(row.count("vs ") == 3 for row in rows)
    options = bring_options(ours, theirs)
    assert len(options) == 3
    assert all(len(o["bring"]) == 4 and set(o["leads"]) <= set(o["bring"]) for o in options)


def test_bring_options_never_share_a_weakness_across_all_four():
    grass = [make_mon({"species": f"g{i}", "types": ["grass"], "base_stats": {}}) for i in range(5)]
    other = make_mon(None, BY_ID["vgc-incineroar"])
    for option in bring_options(grass + [other], [other]):
        assert "incineroar" in option["bring"]  # four grass types would share the fire weakness


# -- doubles turns -------------------------------------------------------------------------------------


def _decide(s, raw, slot_0, slot_1, reason="Model choice."):
    st = state(raw)
    s.observe(st, CTX)
    return s.review_action(WithReasoning({"type": "doubles_turn", "slot_0": slot_0, "slot_1": slot_1}, reason), st, CTX)


def test_the_turn_table_ranks_options_with_damage_ko_and_threats():
    s = strategy()
    s.observe(state(draft_raw()), CTX)  # the draft showed every card's full set (EVs, moves)
    st = state(doubles_raw(inc_options(), rilla_options()))
    s.observe(st, CTX)
    ctx = s.prompt_context(st, CTX, "doubles_turn")
    assert len(ctx["slot_0_options_ranked"]) == 6 and len(ctx["slot_1_options_ranked"]) == 6  # top 6 of 7 rows each
    assert ctx["slot_1_options_ranked"][0].startswith("opt 0: woodhammer -> P1 OPPONENT")
    assert "KO likely" in ctx["slot_1_options_ranked"][0]  # 252 Atk Adamant Rillaboom, Grass vs Water
    assert any("urshifurapidstrike can KO our slot 0 incineroar (closecombat" in t for t in ctx["threats"])
    assert not any(t.startswith("P2 garchomp") for t in ctx["threats"])  # spread Earthquake: ~70-82% at full HP

    hurt = state(doubles_raw(inc_options(), rilla_options(), ours=(dict(INC, current_hp_fraction=0.6), RILLA)))
    s.observe(hurt, CTX)
    threats = s.prompt_context(hurt, CTX, "doubles_turn")["threats"]
    assert any("garchomp can KO our slot 0 incineroar (earthquake" in t for t in threats)

    blind = strategy()  # no draft seen: 0 EVs and guessed moves, so weaker estimates
    blind.observe(st, CTX)
    assert "KO none" not in blind.prompt_context(st, CTX, "doubles_turn")["slot_1_options_ranked"][0]


def test_a_damaging_move_into_our_ally_is_vetoed():
    s = strategy()
    out = _decide(s, doubles_raw(inc_options(), rilla_options()),
                  {"type": "move", "move_id": "knockoff", "target": 1},
                  {"type": "move", "move_id": "woodhammer", "target": -1})
    assert out.action["slot_0"] == {"type": "move", "move_id": "knockoff", "target": 1}  # untouched
    assert out.action["slot_1"].get("target") != -1
    assert any("own ally" in v for v in s.vetoes)


def test_protect_twice_in_a_row_is_vetoed():
    s = strategy()
    protect = {"type": "move", "move_id": "protect"}
    first = _decide(s, doubles_raw(inc_options(), rilla_options(), turn=1), {"type": "move", "move_id": "knockoff", "target": 1}, protect)
    assert first.action["slot_1"] == protect
    second = _decide(s, doubles_raw(inc_options(), rilla_options(), turn=2), {"type": "move", "move_id": "knockoff", "target": 1}, protect)
    assert second.action["slot_1"] != protect
    assert any("Protect last turn" in v for v in s.vetoes)


def test_fake_out_after_the_first_turn_out_is_vetoed():
    s = strategy()
    fake = {"type": "move", "move_id": "fakeout", "target": 1}
    ok = _decide(s, doubles_raw(inc_options(), rilla_options(), turn=1), fake, {"type": "move", "move_id": "woodhammer", "target": 1})
    assert ok.action["slot_0"] == fake
    late = _decide(s, doubles_raw(inc_options(), rilla_options(), turn=2), fake, {"type": "move", "move_id": "woodhammer", "target": 1})
    assert late.action["slot_0"]["move_id"] != "fakeout"


def test_bank_saver_plays_the_top_option_per_slot():
    st = state(doubles_raw(inc_options(), rilla_options(), bank=20))
    s = strategy()
    s.observe(st, CTX)
    out = s.override_action(st, CTX)
    assert isinstance(out, WithReasoning) and out.action["type"] == "doubles_turn"
    assert out.action["slot_1"] == {"type": "move", "move_id": "woodhammer", "target": 1}
    assert s.savers == ["BANK_SAVER"]


def test_a_short_bank_shortens_the_table_and_a_healthy_bank_does_nothing():
    st = state(doubles_raw(inc_options(), rilla_options(), bank=60))
    s = strategy()
    s.observe(st, CTX)
    assert s.override_action(st, CTX) is None
    ctx = s.prompt_context(st, CTX, "doubles_turn")
    assert len(ctx["slot_1_options_ranked"]) == 3 and "shortened" in ctx["clock"]


def test_a_model_fallback_is_replaced_by_the_ranked_table():
    s = strategy()
    out = _decide(s, doubles_raw(inc_options(), rilla_options()), {"type": "pass"}, {"type": "pass"},
                  reason="Fallback: the model gave no valid answer.")
    assert out.action["slot_1"] == {"type": "move", "move_id": "woodhammer", "target": 1}


def test_hooks_are_fast():
    raw = doubles_raw(inc_options(), rilla_options(), team={"p1: Amoonguss": summary(
        "Amoonguss", ["grass", "poison"], {"hp": 114, "atk": 85, "def": 70, "spa": 85, "spd": 80, "spe": 30})})
    st = state(raw)
    s = strategy()
    t0 = time.perf_counter()
    s.observe(st, CTX)
    s.prompt_context(st, CTX, "doubles_turn")
    s.review_action(WithReasoning({"type": "doubles_turn", "slot_0": {"type": "pass"}, "slot_1": {"type": "pass"}},
                                  "Fallback"), st, CTX)
    preview_ours = [make_mon(None, BY_ID[c]) for c in BY_ID][:6]
    bring_options(preview_ours, preview_ours)
    assert time.perf_counter() - t0 < 0.2
    assert INC and RILLA  # fixtures in use
