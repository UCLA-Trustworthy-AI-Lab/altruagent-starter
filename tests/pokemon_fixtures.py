"""Shared Pokémon state builders for tests (shapes from docs/skill-pokemon.md)."""
from __future__ import annotations

from altruagent import DecisionContext
from altruagent.models import GameState

ME, THEM = "agent-me", "agent-them"
CTX = DecisionContext(session_id="pk", tournament_id="t", game_type="pokemon_vgc_doubles_draft", agent_id=ME, seat_position=0)


def card(cid, species, item, ability, nature, evs, moves):
    return {"card_id": cid, "species": species, "item": item, "ability": ability, "nature": nature, "level": 50,
            "evs": evs, "ivs": {}, "moves": moves}


POOL = [
    card("vgc-incineroar", "Incineroar", "Sitrus Berry", "Intimidate", "Careful", {"hp": 252, "atk": 4, "spd": 252},
         ["Fake Out", "Flare Blitz", "Knock Off", "Parting Shot"]),
    card("vgc-urshifu-rapid-strike", "Urshifu-Rapid-Strike", "Mystic Water", "Unseen Fist", "Adamant",
         {"hp": 4, "atk": 252, "spe": 252}, ["Surging Strikes", "Close Combat", "Aqua Jet", "Protect"]),
    card("vgc-rillaboom", "Rillaboom", "Assault Vest", "Grassy Surge", "Adamant", {"hp": 252, "atk": 252, "spd": 4},
         ["Fake Out", "Grassy Glide", "Wood Hammer", "High Horsepower"]),
    card("vgc-amoonguss", "Amoonguss", "Rocky Helmet", "Regenerator", "Relaxed", {"hp": 252, "def": 252, "spd": 4},
         ["Spore", "Rage Powder", "Pollen Puff", "Protect"]),
    card("vgc-flutter-mane", "Flutter Mane", "Choice Specs", "Protosynthesis", "Timid", {"spa": 252, "spe": 252},
         ["Moonblast", "Shadow Ball", "Dazzling Gleam", "Icy Wind"]),
    card("vgc-tornadus", "Tornadus", "Covert Cloak", "Prankster", "Timid", {"hp": 252, "spe": 252},
         ["Tailwind", "Bleakwind Storm", "Taunt", "Protect"]),
    card("vgc-landorus-therian", "Landorus-Therian", "Life Orb", "Intimidate", "Adamant", {"atk": 252, "spe": 252},
         ["Stomping Tantrum", "Rock Slide", "U-turn", "Protect"]),
    card("vgc-gholdengo", "Gholdengo", "Choice Specs", "Good as Gold", "Modest", {"hp": 252, "spa": 252},
         ["Make It Rain", "Shadow Ball", "Nasty Plot", "Protect"]),
    card("vgc-garchomp", "Garchomp", "Clear Amulet", "Rough Skin", "Jolly", {"atk": 252, "spe": 252},
         ["Earthquake", "Dragon Claw", "Rock Slide", "Protect"]),
]
BY_ID = {c["card_id"]: c for c in POOL}


def draft_raw(ours=(), theirs=(), available=None, deadline="2099-01-01T00:00:00+00:00", version=5):
    available = [c for c in POOL if c["card_id"] not in set(ours) | set(theirs)] if available is None else available
    legal = [{"action_id": f"draft_pick:{c['card_id']}", "label": f"Draft {c['species']}",
              "input": {"session_id": "pk", "action_id": f"draft_pick:{c['card_id']}", "state_version": version,
                        "action": {"type": "draft_pick", "card_id": c["card_id"]}}} for c in available]
    return {
        "session_id": "pk", "game_type": "pokemon_vgc_doubles_draft", "status": "in_progress", "phase": "draft",
        "state_version": version, "is_terminal": False, "is_current_actor": True,
        "observation": {"phase": "draft", "current_seat": ME, "available_card_ids": [c["card_id"] for c in available],
                        "available_cards": available,
                        "rosters": {ME: [{"card_id": c, "species": BY_ID[c]["species"]} for c in ours],
                                    THEM: [{"card_id": c, "species": BY_ID[c]["species"]} for c in theirs]},
                        "decision_timeout_seconds": 15, "decision_deadline_at": deadline},
        "legal_actions": {"session_id": "pk", "state_version": version, "actions": legal},
    }


def summary(species, types, base, hp=1.0, **extra):
    return {"species": species, "types": [t.upper() for t in types], "base_stats": base,
            "current_hp_fraction": hp, "fainted": hp <= 0, **extra}


INC = summary("Incineroar", ["fire", "dark"], {"hp": 95, "atk": 115, "def": 90, "spa": 80, "spd": 90, "spe": 60})
RILLA = summary("Rillaboom", ["grass"], {"hp": 100, "atk": 125, "def": 90, "spa": 60, "spd": 70, "spe": 85})
URSH = summary("Urshifu-Rapid-Strike", ["fighting", "water"], {"hp": 100, "atk": 130, "def": 100, "spa": 63, "spd": 60, "spe": 97})
GARCH = summary("Garchomp", ["dragon", "ground"], {"hp": 108, "atk": 130, "def": 95, "spa": 80, "spd": 85, "spe": 102})


def mv(move_id, move_type, category, power, targets, names=None):
    opt = {"type": "move", "move_id": move_id, "base_power": power, "category": category.upper(),
           "move_type": move_type.upper(), "current_pp": 10, "accuracy": 100, "targets": targets}
    if names:
        opt["target_options"] = [{"target": t, "side": side, "species": sp} for t, side, sp in names]
    return opt


FOE_NAMES = [(1, "opponent", "urshifurapidstrike"), (2, "opponent", "garchomp")]


def doubles_raw(slot0_options, slot1_options, *, ours=(INC, RILLA), foes=(URSH, GARCH), turn=1, bank=300, version=3, **obs_extra):
    template = {"type": "doubles_turn", "slots": [
        {"slot": 0, "board_position": -1, "active": ours[0], "force_switch": False, "options": slot0_options},
        {"slot": 1, "board_position": -2, "active": ours[1], "force_switch": False, "options": slot1_options},
    ], "target_legend": {"1": "opponent A", "2": "opponent B", "-1": "your A", "-2": "your B"},
        "instructions": "One choice per slot."}
    obs = {"phase": "moving", "is_doubles": True, "turn": turn, "active_pokemon": list(ours),
           "opponent_active_pokemon": list(foes), "side_conditions": {}, "opponent_side_conditions": {},
           "fields": [], "weather": "", "clock": {"decision_seconds_left": 45, "bank_seconds_left": bank}, **obs_extra}
    return {
        "session_id": "pk", "game_type": "pokemon_vgc_doubles_draft", "status": "in_progress", "phase": "moving",
        "state_version": version, "is_terminal": False, "is_current_actor": True, "observation": obs,
        "legal_actions": {"session_id": "pk", "state_version": version, "actions": [
            {"action_id": "doubles_turn", "label": "doubles_turn",
             "input": {"session_id": "pk", "action_id": "doubles_turn", "state_version": version, "action": template}}]},
    }


def inc_options():
    return [
        mv("fakeout", "normal", "physical", 40, [1, 2], FOE_NAMES),
        mv("flareblitz", "fire", "physical", 120, [1, 2], FOE_NAMES),
        mv("knockoff", "dark", "physical", 65, [1, 2], FOE_NAMES),
        {"type": "switch", "species": "Amoonguss"},
    ]


def rilla_options():
    return [
        mv("woodhammer", "grass", "physical", 120, [1, 2, -1], FOE_NAMES + [(-1, "ally", "incineroar")]),
        mv("highhorsepower", "ground", "physical", 95, [1, 2, -1], FOE_NAMES + [(-1, "ally", "incineroar")]),
        mv("protect", "normal", "status", 0, []),
        {"type": "switch", "species": "Amoonguss"},
    ]


def state(raw) -> GameState:
    return GameState.from_mcp_state(raw)
