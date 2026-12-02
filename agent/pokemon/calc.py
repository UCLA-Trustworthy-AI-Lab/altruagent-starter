"""Battle math: stats, type effectiveness, damage ranges, speed order, move tags.

Level 50 throughout (VGC). Damage (spec):
    base = floor(floor(floor(2*50/5+2) * BP * A/D) / 50) + 2
    x1.5 STAB, x type multiplier, x0.75 spread (when it hits both foes),
    x1.3 Life Orb, x1.5 Choice Band (physical) / Specs (special),
    x0.5 burned physical attacker, x1.5/x0.5 sun/rain on Fire/Water,
and the 0.85-1.00 random roll gives the (low, high) range, as % of the
target's max HP. Stats use 31 IVs and the card's EVs/nature when known
(0 EVs, neutral nature otherwise). Abilities other than the listed
immunities, crits, screens and terrain are ignored: these are estimates.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from agent.pokemon.data import CHART, IMMUNITY_ABILITIES, NATURES, STATS, Move, move, species, to_id

LEVEL = 50

HITS_ALLY = {"earthquake", "surf", "discharge", "bulldoze", "explosion", "selfdestruct", "lavaplume",
             "sludgewave", "boomburst", "paraboliccharge", "petalblizzard"}
PROTECT = {"protect", "detect", "spikyshield", "kingsshield", "banefulbunker", "silktrap", "burningbulwark"}
SPEED_CONTROL = {"tailwind", "trickroom", "icywind", "electroweb", "thunderwave"}
REDIRECTION = {"followme", "ragepowder"}
FAKE_OUT = "fakeout"

_STAT_ALIASES = {
    "hp": "hp", "atk": "atk", "attack": "atk", "def": "def", "defense": "def", "spa": "spa", "spatk": "spa",
    "specialattack": "spa", "spd": "spd", "spdef": "spd", "specialdefense": "spd", "spe": "spe", "speed": "spe",
}


def _norm_stats(raw: object) -> dict[str, int]:
    out: dict[str, int] = {}
    if isinstance(raw, dict):
        for key, value in raw.items():
            stat = _STAT_ALIASES.get(to_id(key))
            if stat and isinstance(value, (int, float)):
                out[stat] = int(value)
    return out


@dataclass
class Mon:
    species: str
    types: list[str]
    base: dict[str, int]
    evs: dict[str, int] = field(default_factory=dict)
    nature: str | None = None
    item: str = ""
    ability: str = ""
    moves: list[Move] = field(default_factory=list)
    hp_fraction: float = 1.0
    boosts: dict[str, int] = field(default_factory=dict)
    status: str = ""
    known: bool = True  # False when base stats are a guess

    @property
    def name(self) -> str:
        return self.species


def make_mon(summary: dict | None = None, card: dict | None = None) -> Mon:
    """Combine the server's summary (battle / Team Preview) with a draft card and our tables."""
    summary = summary if isinstance(summary, dict) else {}
    card = card if isinstance(card, dict) else {}
    name = summary.get("species") or summary.get("name") or card.get("species") or "unknown"
    data = species(name)
    types = [str(t).lower() for t in summary.get("types") or []] or (list(data.types) if data else ["normal"])
    base = _norm_stats(summary.get("base_stats")) or (dict(data.base) if data else {})
    known = bool(base)
    if not base:
        base = {s: 80 for s in STATS}
    moves = []
    for m in (card.get("moves") or []) + [x for x in summary.get("moves") or [] if isinstance(x, str)]:
        mv = move(m)
        if mv and mv.id not in {x.id for x in moves}:
            moves.append(mv)
    hp_fraction = summary.get("current_hp_fraction")
    if not isinstance(hp_fraction, (int, float)):
        cur, mx = summary.get("current_hp"), summary.get("max_hp")
        hp_fraction = cur / mx if isinstance(cur, (int, float)) and isinstance(mx, (int, float)) and mx else 1.0
    if summary.get("fainted"):
        hp_fraction = 0.0
    return Mon(
        species=to_id(name), types=types, base=base,
        evs=_norm_stats(card.get("evs")), nature=to_id(card.get("nature")) or None,
        item=to_id(summary.get("item") or card.get("item")), ability=_ability(summary, card, data),
        moves=moves, hp_fraction=float(hp_fraction), boosts=_norm_stats(summary.get("boosts")),
        status=to_id(summary.get("status")), known=known,
    )


def _ability(summary: dict, card: dict, data) -> str:
    """The revealed / drafted ability, else the species' only possible one (Showdown data)."""
    known = to_id(summary.get("ability") or card.get("ability"))
    if known:
        return known
    options = getattr(data, "abilities", None) or []
    return options[0] if len(options) == 1 else ""


def stat(mon: Mon, key: str) -> int:
    base, ev = mon.base.get(key, 80), mon.evs.get(key, 0)
    core = (2 * base + 31 + ev // 4) * LEVEL // 100
    if key == "hp":
        return core + LEVEL + 10
    value = core + 5
    if mon.nature in NATURES:
        up, down = NATURES[mon.nature]
        value = math.floor(value * (1.1 if key == up else 0.9 if key == down else 1.0))
    return value


def _stage(value: int, stage: int) -> float:
    stage = max(-6, min(6, stage))
    return value * (2 + stage) / 2 if stage >= 0 else value * 2 / (2 - stage)


def type_multiplier(attack_type: str, defender: Mon) -> float:
    attack_type = attack_type.lower()
    if IMMUNITY_ABILITIES.get(defender.ability) == attack_type:
        return 0.0
    mult = 1.0
    for t in defender.types:
        mult *= CHART.get(attack_type, {}).get(t, 1.0)
    return mult


def damage_range(attacker: Mon, defender: Mon, mv: Move, *, spread: bool = False,
                 weather: str = "") -> tuple[float, float]:
    """(low, high) damage as % of the defender's max HP."""
    if not mv.damaging:
        return (0.0, 0.0)
    physical = mv.category == "physical"
    a_key, d_key = ("atk", "def") if physical else ("spa", "spd")
    attack = _stage(stat(attacker, a_key), attacker.boosts.get(a_key, 0))
    defense = max(1.0, _stage(stat(defender, d_key), defender.boosts.get(d_key, 0)))
    base = math.floor(math.floor(math.floor(2 * LEVEL / 5 + 2) * mv.power * attack / defense) / 50) + 2
    mods = type_multiplier(mv.type, defender)
    if mv.type in attacker.types:
        mods *= 1.5
    if spread:
        mods *= 0.75
    if attacker.item == "lifeorb":
        mods *= 1.3
    elif (attacker.item == "choiceband" and physical) or (attacker.item == "choicespecs" and not physical):
        mods *= 1.5
    if physical and attacker.status == "brn":
        mods *= 0.5
    weather = to_id(weather)
    if weather in ("sunnyday", "sun", "desolateland") and mv.type in ("fire", "water"):
        mods *= 1.5 if mv.type == "fire" else 0.5
    if weather in ("raindance", "rain", "primordialsea") and mv.type in ("fire", "water"):
        mods *= 1.5 if mv.type == "water" else 0.5
    max_hp = stat(defender, "hp")
    high = math.floor(base * mods)
    low = math.floor(math.floor(base * 0.85) * mods)
    return (100.0 * low / max_hp, 100.0 * high / max_hp)


def ko_chance(low: float, high: float, target_hp_pct: float) -> str:
    if high <= 0 or target_hp_pct <= 0:
        return "none"
    if low >= target_hp_pct:
        return "likely"
    if high >= target_hp_pct:
        return "possible"
    return "none"


def effective_speed(mon: Mon, *, tailwind: bool = False) -> float:
    speed = _stage(stat(mon, "spe"), mon.boosts.get("spe", 0))
    if tailwind:
        speed *= 2
    if mon.status == "par":
        speed *= 0.5
    if mon.item == "choicescarf":
        speed *= 1.5
    return speed


def speed_order(mons: list[tuple[str, Mon, bool]], *, trick_room: bool = False) -> list[tuple[str, float]]:
    """``mons``: (label, mon, tailwind on its side). Fastest-acting first (reversed under Trick Room)."""
    speeds = [(label, effective_speed(mon, tailwind=tw)) for label, mon, tw in mons]
    return sorted(speeds, key=lambda x: x[1], reverse=not trick_room)


def tags(mv: Move, *, server_target: str | None = None) -> set[str]:
    out: set[str] = set()
    target = to_id(server_target) if server_target else ""
    if mv.target in ("f", "a") or target in ("alladjacentfoes", "alladjacent"):
        out.add("SPREAD")
    if mv.id in HITS_ALLY or mv.target == "a" or target == "alladjacent":
        out.add("HITS_ALLY")
    if mv.id in PROTECT:
        out.add("PROTECT")
    if mv.priority > 0:
        out.add("PRIORITY")
    if mv.id == FAKE_OUT:
        out.add("FAKE_OUT")
    if mv.id in SPEED_CONTROL:
        out.add("SPEED_CONTROL")
    if mv.id in REDIRECTION:
        out.add("REDIRECTION")
    return out


def has_intimidate(mon: Mon) -> bool:
    return mon.ability == "intimidate"


def roles(mon: Mon) -> set[str]:
    """Team roles a mon brings: FAKE_OUT, INTIMIDATE, SPEED_CONTROL, SPREAD, REDIRECTION."""
    out = {"INTIMIDATE"} if has_intimidate(mon) else set()
    for mv in mon.moves:
        out |= tags(mv) & {"FAKE_OUT", "SPEED_CONTROL", "SPREAD", "REDIRECTION"}
        if "SPREAD" in out and not mv.damaging:
            out.discard("SPREAD")
    return out


def best_attack(attacker: Mon, defender: Mon) -> tuple[float, float, str]:
    """The attacker's best known move against the defender: (low%, high%, move id).

    Spread moves get the doubles 0.75 modifier (they usually hit both targets).

    With no known damaging move, assume an 80-power STAB of each type with the
    better attacking stat (an opponent whose moves we haven't seen).
    """
    candidates = [m for m in attacker.moves if m.damaging]
    if not candidates:
        cat = "physical" if stat(attacker, "atk") >= stat(attacker, "spa") else "special"
        candidates = [Move(f"stab-{t}", t, cat, 80, 0, "n") for t in attacker.types]
    best = (0.0, 0.0, "")
    for mv in candidates:
        low, high = damage_range(attacker, defender, mv, spread=mv.target in ("f", "a"))
        if high > best[1]:
            best = (low, high, mv.id)
    return best
