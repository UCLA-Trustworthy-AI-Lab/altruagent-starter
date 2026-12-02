"""One doubles turn: rank every option of each slot, list threats and combined KOs.

Inputs are the ``doubles_turn`` template (slots -> options, with
``target_options`` naming who each target is) and the battle observation
(``active_pokemon``, ``opponent_active_pokemon``, side conditions, fields,
weather). Targets: 1/2 = opponent A/B, -1/-2 = our slot 0 / slot 1, 0 = none.

Each row's score is a heuristic, used to order the table the model reads and
to pick replacements for vetoed or timed-out choices; the model decides.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from itertools import product

from agent.pokemon.calc import (
    FAKE_OUT,
    Mon,
    best_attack,
    damage_range,
    effective_speed,
    ko_chance,
    make_mon,
    tags,
    type_multiplier,
)
from agent.pokemon.data import Move, move, to_id


@dataclass
class Row:
    slot: int
    option: int
    payload: dict
    text: str
    score: float
    kind: str  # move | switch | pass
    move_id: str = ""
    target: int | None = None
    hits_ally: bool = False
    damaging: bool = False
    tags: set[str] = field(default_factory=set)
    low: float = 0.0
    high: float = 0.0
    ko: str = "none"

    @property
    def key(self) -> tuple[int, int | None]:
        return (self.option, self.target)


@dataclass
class Board:
    ours: list[Mon | None]
    foes: list[Mon | None]
    our_positions: list[int]  # board position per slot (-1 / -2)
    tailwind_ours: bool
    tailwind_foes: bool
    trick_room: bool
    weather: str
    turn: int
    our_side: str = ""  # our side conditions, as one to_id'd string (reflect, lightscreen, ...)
    field_ids: str = ""  # field effects (trickroom, terrains, gravity, ...), to_id'd


def _ids(container: object) -> str:
    """Every key / entry of a side-condition or field container, to_id'd and joined."""
    if isinstance(container, dict):
        return "|".join(to_id(k) for k in container)
    if isinstance(container, (list, tuple, set)):
        return "|".join(to_id(x) for x in container)
    return to_id(container) if container else ""


# A move that sets something already up wastes the turn (Trick Room cancels itself).
_WEATHER_IDS = {"raindance": ("rain",), "sunnyday": ("sun",), "sandstorm": ("sand",),
                "snowscape": ("snow", "hail"), "hail": ("snow", "hail")}
_SIDE_IDS = {"reflect": "reflect", "lightscreen": "lightscreen", "auroraveil": "auroraveil",
             "safeguard": "safeguard", "mist": "mist", "luckychant": "luckychant"}
_FIELD_IDS = {"electricterrain": "electricterrain", "grassyterrain": "grassyterrain",
              "psychicterrain": "psychicterrain", "mistyterrain": "mistyterrain",
              "gravity": "gravity", "magicroom": "magicroom", "wonderroom": "wonderroom"}


def already_active(board: "Board", move_id: str) -> str | None:
    """What a field / side / weather move would duplicate (or cancel), or None."""
    mid = to_id(move_id)
    if mid == "tailwind" and board.tailwind_ours:
        return "our Tailwind is already up"
    if mid == "trickroom" and board.trick_room:
        return "Trick Room is already up and would be cancelled"
    if mid in _SIDE_IDS and _SIDE_IDS[mid] in board.our_side:
        return f"{mid} is already up on our side"
    if mid in _FIELD_IDS and _FIELD_IDS[mid] in board.field_ids:
        return f"{mid} is already up"
    if mid in _WEATHER_IDS and any(w in to_id(board.weather) for w in _WEATHER_IDS[mid]):
        return f"the weather from {mid} is already up"
    return None


def _has(container: object, word: str) -> bool:
    word = to_id(word)
    if isinstance(container, dict):
        return any(word in to_id(k) for k in container)
    if isinstance(container, (list, tuple, set)):
        return any(word in to_id(x) for x in container)
    return word in to_id(container) if container else False


def _list2(value: object) -> list:
    if isinstance(value, list):
        return (value + [None, None])[:2]
    return [value, None]


def make_board(template: dict, obs: dict, cards: dict[str, dict]) -> Board:
    slots = sorted(template.get("slots") or [], key=lambda s: s.get("slot", 0))
    our_summaries = _list2(obs.get("active_pokemon"))
    ours: list[Mon | None] = []
    positions = []
    for i in range(2):
        slot = slots[i] if i < len(slots) else {}
        summary = our_summaries[i] if isinstance(our_summaries[i], dict) else slot.get("active")
        if isinstance(summary, dict) and not summary.get("fainted"):
            ours.append(make_mon(summary, cards.get(to_id(summary.get("species") or summary.get("name")))))
        else:
            ours.append(None)
        positions.append(slot.get("board_position", -1 - i))
    foes: list[Mon | None] = []
    for summary in _list2(obs.get("opponent_active_pokemon")):
        if isinstance(summary, dict) and not summary.get("fainted"):
            foes.append(make_mon(summary, cards.get(to_id(summary.get("species") or summary.get("name")))))
        else:
            foes.append(None)
    return Board(
        ours=ours, foes=foes, our_positions=positions,
        tailwind_ours=_has(obs.get("side_conditions"), "tailwind"),
        tailwind_foes=_has(obs.get("opponent_side_conditions"), "tailwind"),
        trick_room=_has(obs.get("fields"), "trickroom") or _has(obs.get("field"), "trickroom"),
        weather=str(obs.get("weather") or ""),
        turn=int(obs.get("turn") or 0),
        our_side=_ids(obs.get("side_conditions")),
        field_ids=_ids(obs.get("fields")) + "|" + _ids(obs.get("field")),
    )


def _option_move(option: dict) -> Move:
    known = move(option.get("move_id"))
    category = to_id(option.get("category")) or (known.category if known else "status")
    return Move(
        to_id(option.get("move_id")),
        to_id(option.get("move_type") or option.get("type_of_move")) or (known.type if known else "normal"),
        category if category in ("physical", "special", "status") else "status",
        int(option.get("base_power") or (known.power if known else 0)),
        int(option.get("priority") if isinstance(option.get("priority"), int) else (known.priority if known else 0)),
        known.target if known else "n",
    )


def _moves_first(board: Board, me: Mon, foe: Mon, priority: int) -> bool:
    if priority > 0:
        return True
    mine = effective_speed(me, tailwind=board.tailwind_ours)
    theirs = effective_speed(foe, tailwind=board.tailwind_foes)
    return mine < theirs if board.trick_room else mine > theirs


def threatened(board: Board, slot: int) -> str:
    """'likely' / 'possible' / 'none': can a living foe KO this slot this turn?"""
    me = board.ours[slot]
    if me is None:
        return "none"
    worst = "none"
    for foe in board.foes:
        if foe is None:
            continue
        low, high, _ = best_attack(foe, me)
        chance = ko_chance(low, high, me.hp_fraction * 100)
        if chance == "likely":
            return "likely"
        if chance == "possible":
            worst = "possible"
    return worst


def rank_slot(board: Board, template_slot: dict, slot: int, *, first_turn_out: bool, protected_last_turn: bool,
              reserves: dict[str, Mon]) -> list[Row]:
    me = board.ours[slot]
    ally = board.ours[1 - slot]
    own_pos = board.our_positions[slot]
    ally_pos = board.our_positions[1 - slot]
    danger = threatened(board, slot)
    ally_danger = threatened(board, 1 - slot)
    foes_alive = [f for f in board.foes if f is not None]
    rows: list[Row] = []
    for index, option in enumerate(template_slot.get("options") or []):
        kind = option.get("type")
        if kind == "pass":
            rows.append(Row(slot, index, {"type": "pass"}, f"opt {index}: pass", -500, "pass"))
            continue
        if kind == "switch":
            species = option.get("species")
            reserve = reserves.get(to_id(species))
            score = -5.0
            if danger == "likely" and reserve is not None:
                taken = max((best_attack(f, reserve)[1] for f in foes_alive), default=0)
                score = 25.0 if taken < 50 else -5.0
            rows.append(Row(slot, index, {"type": "switch", "species": species},
                            f"opt {index}: switch to {species}", score, "switch"))
            continue
        if me is None:
            continue
        mv = _option_move(option)
        mv_tags = tags(mv, server_target=option.get("target"))
        targets = option.get("targets") or []
        names = {t.get("target"): t for t in option.get("target_options") or [] if isinstance(t, dict)}
        for target in (targets or [None]):
            score, parts = 0.0, []
            low = high = 0.0
            ko = "none"
            hits_ally = False
            first = None
            target_desc = "no target"
            if target is not None and target > 0:
                foe = board.foes[target - 1] if target - 1 < len(board.foes) else None
                target_desc = f"P{target} OPPONENT {foe.species if foe else names.get(target, {}).get('species', '?')}"
                if foe is not None and mv.damaging:
                    low, high = damage_range(me, foe, mv, weather=board.weather)
                    ko = ko_chance(low, high, foe.hp_fraction * 100)
                    first = _moves_first(board, me, foe, mv.priority)
                    score += min((low + high) / 2, foe.hp_fraction * 100)
            elif target is not None and target < 0:
                is_ally = target == ally_pos
                target_desc = "ALLY " + (ally.species if ally else "?") if is_ally else "SELF"
                if is_ally and mv.damaging and ally is not None:
                    a_low, a_high = damage_range(me, ally, mv, weather=board.weather)
                    if a_high > 0:
                        hits_ally = True
                        low, high = a_low, a_high
                        score -= 1.5 * min((a_low + a_high) / 2, ally.hp_fraction * 100) + 30
            elif mv.damaging:  # spread or untargeted damaging move
                spread = "SPREAD" in mv_tags and len(foes_alive) > 1
                target_desc = "all foes" if "SPREAD" in mv_tags else "auto target"
                for foe in foes_alive:
                    f_low, f_high = damage_range(me, foe, mv, spread=spread, weather=board.weather)
                    low, high = low + f_low, high + f_high
                    score += min((f_low + f_high) / 2, foe.hp_fraction * 100)
                    if ko_chance(f_low, f_high, foe.hp_fraction * 100) != "none":
                        ko = "possible"
                if "HITS_ALLY" in mv_tags and ally is not None:
                    a_low, a_high = damage_range(me, ally, mv, spread=True, weather=board.weather)
                    if a_high > 0:
                        hits_ally = True
                        score -= 1.5 * min((a_low + a_high) / 2, ally.hp_fraction * 100) + 15
                        target_desc += f" + ALLY {ally.species} ({a_low:.0f}-{a_high:.0f}%)"
                if foes_alive:
                    first = _moves_first(board, me, foes_alive[0], mv.priority)
            score += {"likely": 50, "possible": 20}.get(ko, 0)
            if mv.id == FAKE_OUT:
                if not first_turn_out:
                    score -= 200
                    parts.append("FAILS: not this Pokémon's first turn out")
                else:
                    foe = board.foes[target - 1] if target and target > 0 and target - 1 < len(board.foes) else None
                    if foe is not None and (type_multiplier("normal", foe) == 0 or foe.ability == "innerfocus"):
                        score -= 40
                        parts.append("no flinch (Ghost or Inner Focus)")
                    else:
                        score += 35
            if "PROTECT" in mv_tags:
                score += {"likely": 45, "possible": 20}.get(danger, 5)
                if protected_last_turn:
                    score -= 200
                    parts.append("FAILS often: protected last turn")
            if "SPEED_CONTROL" in mv_tags:
                ours_avg = sum(effective_speed(m) for m in board.ours if m) / max(1, sum(1 for m in board.ours if m))
                foes_avg = sum(effective_speed(m) for m in foes_alive) / max(1, len(foes_alive))
                if mv.id == "trickroom":
                    score += 30 if ours_avg < foes_avg and not board.trick_room else -30
                elif mv.id == "tailwind":
                    score += 30 if not board.tailwind_ours and board.turn <= 3 else 3
                else:
                    score += 12 if board.turn <= 3 else 4
            if "REDIRECTION" in mv_tags:
                score += 15 if ally_danger != "none" else 3
            if not mv.damaging and not (mv_tags & {"PROTECT", "SPEED_CONTROL", "REDIRECTION"}) and mv.id != FAKE_OUT:
                score += 5
            payload = {"type": "move", "move_id": option.get("move_id")}
            if targets:
                payload["target"] = target
            first_txt = "?" if first is None else ("yes" if first else "no")
            note = f" [{'; '.join(parts)}]" if parts else ""
            text = (f"opt {index}: {mv.id} -> {target_desc} | {low:.0f}-{high:.0f}% | KO {ko} | "
                    f"hits ally {'YES' if hits_ally else 'no'} | moves first {first_txt}{note}")
            rows.append(Row(slot, index, payload, text, round(score, 1), "move", mv.id, target, hits_ally,
                            mv.damaging, mv_tags, low, high, ko))
    return sorted(rows, key=lambda r: -r.score)


def threats(board: Board) -> list[str]:
    out = []
    for f_index, foe in enumerate(board.foes):
        if foe is None:
            continue
        for slot, me in enumerate(board.ours):
            if me is None:
                continue
            low, high, mv_id = best_attack(foe, me)
            chance = ko_chance(low, high, me.hp_fraction * 100)
            if chance != "none":
                out.append(f"P{f_index + 1} {foe.species} can KO our slot {slot} {me.species} "
                           f"({mv_id}: {low:.0f}-{high:.0f}% vs {me.hp_fraction * 100:.0f}% left, {chance})")
    return out


def combined_kos(board: Board, tables: list[list[Row]]) -> list[str]:
    out = []
    for target in (1, 2):
        foe = board.foes[target - 1] if target - 1 < len(board.foes) else None
        if foe is None or len(tables) < 2:
            continue
        best = []
        for rows in tables:
            hits = [r for r in rows if r.target == target and r.damaging and not r.hits_ally]
            best.append(max(hits, key=lambda r: r.score, default=None))
        if all(best):
            lows = [r.low for r in best]
            left = foe.hp_fraction * 100
            if sum(lows) >= left and all(low < left for low in lows):
                out.append(f"Both slots on P{target} {foe.species} KO it: {best[0].move_id} + {best[1].move_id} "
                           f"(at least {sum(lows):.0f}% vs {left:.0f}% left)")
    return out


def best_payload(tables: list[list[Row]], *, exclude: dict[int, set] | None = None,
                 keep: dict[int, dict] | None = None) -> dict:
    """Top-ranked legal choice per slot, respecting the doubles rules.

    ``exclude``: per slot, row keys (option, target) not to pick.
    ``keep``: per slot, a payload to keep as is (only the other slot is chosen).
    """
    exclude = exclude or {}
    keep = keep or {}

    def options(slot: int, *, preserve: bool, filter_rows: bool) -> list[dict]:
        if preserve and slot in keep:
            return [keep[slot]]
        rows = tables[slot] if slot < len(tables) else []
        if not rows:
            return [{"type": "pass"}]
        return [r.payload for r in rows if not filter_rows or r.key not in exclude.get(slot, set())]

    # Consider both slots before committing to either choice. In particular, a
    # preserved slot_1 switch reserves its destination before slot_0 is repaired.
    # A strategic exclusion may be relaxed when necessary, but game rules may not.
    for preserve, filter_rows in ((True, True), (True, False), (False, True), (False, False)):
        for first, second in product(options(0, preserve=preserve, filter_rows=filter_rows),
                                     options(1, preserve=preserve, filter_rows=filter_rows)):
            if first.get("type") == second.get("type") == "switch" \
                    and to_id(first.get("species")) == to_id(second.get("species")):
                continue
            if first.get("type") == second.get("type") == "pass":
                continue
            return {"type": "doubles_turn", "slot_0": dict(first), "slot_1": dict(second)}
    raise ValueError("No legal pair of doubles choices is available")
