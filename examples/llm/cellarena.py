"""Cell Arena: a real-time player for ``examples/llm_agent.py``.

Cell Arena is a free-for-all of 2-16 agents (8 in official tournament
tables): eat food and smaller cells to grow, avoid bigger ones, no respawn,
15 minutes. The world runs at 25 ticks a second and never waits. A move is a
``dict`` that holds for ``duration_ms`` and then you stop, so a player that
goes quiet stands still.

Each view, the model is shown a compact copy of the observation and answers
with one point to head for, plus optional splits and ejects. The answer is
checked and clamped here before it is sent; the server stays authoritative.

Movement is kept continuous. A ``point`` move stops when the cell gets
there, and any move stops when its ``duration_ms`` runs out, so a cell
steered pellet by pellet keeps pausing. So every move here is held for at
least two seconds (longer than a model call), and the model's point becomes
a ``direction`` heading: the cell keeps going past it until the next answer.
The heuristic steers toward where the food is densest, not the single
nearest pellet.

The prompt is pre-digested: ``nearby`` lists the other cells with their
edge-to-edge gap and who can eat whom, and ``simple_rule_suggests`` is the
heuristic's move. A model call takes about a second, so when a bigger cell
is already close the player flees at once without asking (``REFLEX_FLEE``).

It also attacks: a smaller cell within reach of a split is flagged
``split_kill_possible`` in ``nearby``, and the heuristic splits at it (see
``split_kill_targets``) unless a cell that could eat our halves is close.
A split the model asks for at such a moment is dropped.

When the model can't answer (an error, a malformed answer, the call cap or
a backoff after errors) the player does not stand still: it plays
``heuristic_move`` — flee the nearest threat, else split onto prey in
reach, else chase prey, else head for the food — so a slow or failing model
still plays a sensible game.

The control format and observation fields are the game's own reference,
``context.game_config`` (``action_schema``, ``observation_fields``,
``match_rules``), which the runtime fetches once per match.
"""

from __future__ import annotations

import json
import math
import time
from typing import Any, Callable

from altruagent import WAIT, DecisionContext, GameState, WithReasoning
from examples.llm.base import object_schema
from examples.llm.providers import LLMProvider, ProviderError

GAME_TYPE = "cellarena"

MAX_CALLS = 1800  # model calls per match (a 15-minute match at about 2 a second)
REASONING_MAX_CHARS = 200
BACKOFF_FIRST_SECONDS = 2.0
BACKOFF_MAX_SECONDS = 30.0

# The server's ranges (game_config.action_schema).
MAX_SPLIT = 4
MAX_EJECT = 10
MIN_DURATION_MS = 100
MAX_DURATION_MS = 5000
DEFAULT_DURATION_MS = 1000
MAX_CELLS = 16

# Every move is held well past the next decision (about a second, plus a
# model call), so a slow answer never leaves the cell standing still.
MOVE_DURATION_MS = 2500
MODEL_MIN_DURATION_MS = 2000

# How much of the observation the model sees (lists arrive nearest first).
MAX_PLAYERS_SHOWN = 16
MAX_FOOD_SHOWN = 12
MAX_VIRUSES_SHOWN = 6
MAX_EVENTS_SHOWN = 8

# A cell eats another when its radius is at least EAT_RATIO times the other's.
EAT_RATIO = 1.15
THREAT_MARGIN = 300.0  # a bigger cell nearer than r + their r + this is a threat
FLEE_DISTANCE = 1000.0
SECTOR_DISTANCE = 1000.0

# Splitting (engine: Server.splitPlayerCell / boostCell). Each cell of at
# least MIN_SPLIT_RADIUS splits in two (radius / sqrt 2) and the half is
# launched from the parent's centre toward the target, sliding a total of
# about 780 * r**0.0122 (~820) map units, 65% of it in the first 9 ticks.
# To eat, its centre must come within (its r - prey r / 3) of the prey's.
# SPLIT_LUNGE counts only ~3/4 of that slide, since the prey keeps moving.
MIN_SPLIT_RADIUS = 59.16
SPLIT_LUNGE = 600.0
SPLIT_SAFE_GAP = 1000.0  # no split when a cell that could eat our halves is this close

# The closing zone (observation.zone): from 3:00 to 1:00 left the playable
# area shrinks to `final`, and its edge pushes cells in. ZONE_LEAD_MS before
# it starts, a cell outside `final` heads inside it.
ZONE_LEAD_MS = 30_000
ZONE_REASON = "Moving inside the closing zone."

FLEE_REASON = "Fleeing a bigger cell."
SPLIT_REASON = "Splitting to eat a smaller cell."
MAX_NEARBY_SHOWN = 8

FALLBACK_CAP = "cap"
FALLBACK_ERROR = "error"
FALLBACK_BAD_ANSWER = "bad_answer"
FALLBACK_BACKOFF = "backoff"
REFLEX_FLEE = "reflex_flee"  # a bigger cell is close: flee now, no model call

ANSWER_SCHEMA = object_schema(
    {
        "x": {"type": "number", "description": "Map x to head for."},
        "y": {"type": "number", "description": "Map y to head for."},
        "split": {"type": "integer", "description": f"0-{MAX_SPLIT} splits toward (x, y)."},
        "eject": {"type": "integer", "description": f"0-{MAX_EJECT} ejects toward (x, y)."},
        "duration_ms": {
            "type": "integer",
            "description": f"{MIN_DURATION_MS}-{MAX_DURATION_MS}: how long the move holds.",
        },
    }
)

FALLBACK_RULES = (
    "Free-for-all. Eat food and smaller cells to grow; a cell eats another when its "
    "radius is at least 1.15x the other's and it covers the other's centre. No respawn. "
    "The match ends after 15 minutes or when at most one seat is alive. From 3:00 to "
    "1:00 left the playable area shrinks to 60% of each side. Ranking: alive before "
    "eliminated, then final mass."
)


def _list(value: Any) -> list:
    return value if isinstance(value, list) else []


def _dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def _int(value: Any, low: int, high: int, default: int) -> int:
    number = _num(value)
    if number is None:
        return default
    return max(low, min(high, int(round(number))))


def _map_size(obs: dict) -> tuple[float, float]:
    size = _dict(obs.get("map"))
    return _num(size.get("w")) or 0.0, _num(size.get("h")) or 0.0


def _rect(value: Any) -> tuple[float, float, float, float] | None:
    box = [_num(v) for v in _list(value)]
    if len(box) != 4 or any(v is None for v in box) or box[2] <= box[0] or box[3] <= box[1]:
        return None
    return box[0], box[1], box[2], box[3]


def _zone(obs: dict, key: str = "now") -> tuple[float, float, float, float] | None:
    """The closing zone's area now (or its ``final`` area), or None when the
    match has none."""
    return _rect(_dict(obs.get("zone")).get(key))


def _clamp_point(obs: dict, x: float, y: float) -> tuple[int, int]:
    """Keep a target on the map, and inside the closing zone: a point past
    its edge only pins the cell against it."""
    w, h = _map_size(obs)
    if w > 0:
        x = max(0.0, min(w, x))
    if h > 0:
        y = max(0.0, min(h, y))
    zone = _zone(obs)
    if zone is not None:
        x = max(zone[0], min(zone[2], x))
        y = max(zone[1], min(zone[3], y))
    return int(round(x)), int(round(y))


def zone_move(obs: dict, mx: float, my: float) -> dict | None:
    """When the zone starts closing within ZONE_LEAD_MS (or already is) and
    (mx, my) is outside where it will stop, a move to the nearest point
    well inside it; else None."""
    zone = _dict(obs.get("zone"))
    final = _zone(obs, "final")
    shrink_in = _num(zone.get("shrink_in_ms"))
    if final is None or shrink_in is None or shrink_in > ZONE_LEAD_MS:
        return None
    x0, y0, x1, y1 = final
    if x0 <= mx <= x1 and y0 <= my <= y1:
        return None
    margin = min(x1 - x0, y1 - y0) * 0.1
    x = max(x0 + margin, min(x1 - margin, mx))
    y = max(y0 + margin, min(y1 - margin, my))
    return move(*_clamp_point(obs, x, y))


def _my_cells(obs: dict) -> list[tuple[Any, float, float, float]]:
    """``me.cells`` as (id, x, y, r), skipping malformed rows."""
    cells = []
    for row in _list(_dict(obs.get("me")).get("cells")):
        if isinstance(row, list) and len(row) >= 4:
            x, y, r = _num(row[1]), _num(row[2]), _num(row[3])
            if x is not None and y is not None and r is not None:
                cells.append((row[0], x, y, r))
    return cells


def _others(obs: dict, mine: set) -> list[tuple[float, float, float]]:
    """Other seats' visible cells as (x, y, r)."""
    cells = []
    for row in _list(obs.get("players")):
        if isinstance(row, list) and len(row) >= 5 and row[0] not in mine:
            x, y, r = _num(row[2]), _num(row[3]), _num(row[4])
            if x is not None and y is not None and r is not None:
                cells.append((x, y, r))
    return cells


def move(x: int, y: int, *, split: int = 0, eject: int = 0, duration_ms: int = MOVE_DURATION_MS) -> dict:
    """A Cell Arena control: head for (x, y) and stop there; split/eject
    only when asked."""
    action: dict[str, Any] = {"move": {"mode": "point", "x": x, "y": y}, "duration_ms": duration_ms}
    if split:
        action["split"] = split
    if eject:
        action["eject"] = eject
    return action


def heading(dx: float, dy: float, *, duration_ms: int = MOVE_DURATION_MS) -> dict | None:
    """A Cell Arena control: keep going in direction (dx, dy), not stopping
    anywhere until the move runs out. None for a zero direction."""
    norm = math.hypot(dx, dy)
    if not norm > 1e-9:
        return None
    ux, uy = round(dx / norm, 3), round(dy / norm, 3)
    if ux == 0 and uy == 0:
        return None
    return {"move": {"mode": "direction", "dx": ux, "dy": uy}, "duration_ms": duration_ms}


def _post_split_radius(obs: dict) -> float:
    """The smallest half one split makes. Pieces too small to split are left
    out: a split leaves them as they were, so it puts them in no new danger
    (counting them blocked nearly every split once we had split before)."""
    radii = [r for *_, r in _my_cells(obs)]
    halves = [r / math.sqrt(2) for r in radii if r >= MIN_SPLIT_RADIUS]
    return min(halves) if halves else min(radii)


def split_is_safe(obs: dict, prey: tuple[float, float, float] | None = None) -> bool:
    """True when no other cell (but ``prey``) that could eat one of our
    pieces after a split is within SPLIT_SAFE_GAP of any of our cells."""
    cells = _my_cells(obs)
    if not cells:
        return False
    smallest = _post_split_radius(obs)
    for o in _others(obs, {cell[0] for cell in cells}):
        if o == prey or o[2] < smallest * EAT_RATIO:
            continue
        if any(math.hypot(o[0] - cx, o[1] - cy) - cr - o[2] < SPLIT_SAFE_GAP for _, cx, cy, cr in cells):
            return False
    return True


def split_kill_targets(obs: dict) -> list[tuple[float, float, float]]:
    """Other cells (x, y, r) that one split of our biggest cell would eat:
    the launched half (radius / sqrt 2) is still 1.15x theirs, they are
    within SPLIT_LUNGE of its edge, we can split, and it is safe to."""
    cells = _my_cells(obs)
    if not cells or not _dict(obs.get("me")).get("can_split") or len(cells) >= MAX_CELLS:
        return []
    _, mx, my, mr = max(cells, key=lambda cell: cell[3])
    if mr < MIN_SPLIT_RADIUS:
        return []
    piece = mr / math.sqrt(2)
    out = [o for o in _others(obs, {cell[0] for cell in cells})
           if piece >= o[2] * EAT_RATIO and math.hypot(o[0] - mx, o[1] - my) - piece <= SPLIT_LUNGE]
    # Safety ignores the prey itself: it is smaller than the half aimed at it.
    return [o for o in out if split_is_safe(obs, o)]


def nearest_threat(obs: dict) -> tuple[tuple[float, float, float], tuple[float, float]] | None:
    """The nearest other cell close enough to eat one of ours, and the
    position of our cell it threatens; None when nothing is that close.
    A cell our biggest could eat is not a threat but prey: fleeing it to
    save a small piece made a split player run and chase by turns."""
    cells = _my_cells(obs)
    biggest = max((cell[3] for cell in cells), default=0.0)
    others = [o for o in _others(obs, {cell[0] for cell in cells}) if biggest < o[2] * EAT_RATIO]
    best = None
    for _, cx, cy, cr in cells:
        for o in others:
            gap = math.hypot(o[0] - cx, o[1] - cy) - cr - o[2]
            if o[2] >= cr * EAT_RATIO and gap < THREAT_MARGIN and (best is None or gap < best[0]):
                best = (gap, o, (cx, cy))
    return None if best is None else (best[1], best[2])


def nearby(obs: dict, limit: int = MAX_NEARBY_SHOWN) -> list[dict]:
    """Other visible cells, nearest first, measured from our biggest cell:
    edge-to-edge distance, who can eat whom (the 1.15x radius rule), and
    ``split_kill_possible`` on cells a split now would eat."""
    cells = _my_cells(obs)
    if not cells:
        return []
    _, mx, my, mr = max(cells, key=lambda cell: cell[3])
    smallest = min(cell[3] for cell in cells)
    kills = split_kill_targets(obs)
    out = []
    for row in _list(obs.get("players")):
        if not (isinstance(row, list) and len(row) >= 5) or row[0] in {c[0] for c in cells}:
            continue
        x, y, r = _num(row[2]), _num(row[3]), _num(row[4])
        if x is None or y is None or r is None:
            continue
        if r >= smallest * EAT_RATIO:
            relation = "can_eat_you" if r >= mr * EAT_RATIO else "can_eat_your_smaller_pieces"
        elif mr >= r * EAT_RATIO:
            relation = "you_can_eat_it"
        else:
            relation = "similar_size"
        entry = {"seat": row[1], "x": int(x), "y": int(y), "r": int(r),
                 "gap": int(max(0.0, math.hypot(x - mx, y - my) - mr - r)), "relation": relation}
        if (x, y, r) in kills:
            entry["split_kill_possible"] = True
        out.append(entry)
    out.sort(key=lambda o: o["gap"])
    return out[:limit]


def heuristic_move(obs: dict) -> tuple[dict, str] | None:
    """A model-free move from one observation, with a one-line reason: flee
    the nearest cell that could eat us, else split onto the biggest cell a
    split would eat, else get inside the closing zone, else chase the nearest one we could eat, else head
    where the visible food is densest, else the side with the most food out
    of sight. Every move but a flee or a split is a ``direction`` heading
    held for MOVE_DURATION_MS, so the cell never pauses at a target. None
    when we have no cells to steer."""
    cells = _my_cells(obs)
    if not cells:
        return None
    _, mx, my, mr = max(cells, key=lambda cell: cell[3])
    others = _others(obs, {cell[0] for cell in cells})

    def distance(x: float, y: float) -> float:
        return math.hypot(x - mx, y - my)

    threat = nearest_threat(obs)
    if threat is not None:
        (tx, ty, _), (cx, cy) = threat
        dx, dy = cx - tx, cy - ty
        norm = math.hypot(dx, dy) or 1.0
        x, y = _clamp_point(obs, cx + dx / norm * FLEE_DISTANCE, cy + dy / norm * FLEE_DISTANCE)
        return move(x, y), FLEE_REASON

    kills = split_kill_targets(obs)
    if kills:
        px, py, _ = max(kills, key=lambda o: (o[2], -distance(o[0], o[1])))
        x, y = _clamp_point(obs, px, py)  # a point: splits aim exactly at it
        return move(x, y, split=1), SPLIT_REASON

    inward = zone_move(obs, mx, my)
    if inward is not None:
        return inward, ZONE_REASON

    prey = [o for o in others if mr >= o[2] * EAT_RATIO]
    if prey:
        px, py, _ = min(prey, key=lambda o: distance(o[0], o[1]))
        action = heading(px - mx, py - my)
        if action is not None:
            return action, "Chasing a smaller cell."

    food = [row for row in _list(obs.get("food")) if isinstance(row, list) and len(row) >= 2]
    food = [(_num(row[0]), _num(row[1])) for row in food]
    food = [(fx, fy) for fx, fy in food if fx is not None and fy is not None]
    if food:
        # Sum each pellet's unit vector weighted by 1 / distance: the heading
        # leans toward clusters and nearby food rather than one pellet.
        vx = vy = 0.0
        for fx, fy in food:
            d = distance(fx, fy)
            if d > 1e-6:
                weight = 1.0 / (d * max(d, mr))
                vx += (fx - mx) * weight
                vy += (fy - my) * weight
        action = heading(vx, vy)
        if action is None:  # food balanced all round: take the nearest
            fx, fy = min(food, key=lambda f: distance(f[0], f[1]))
            action = heading(fx - mx, fy - my)
        if action is not None:
            return action, "Heading for the most food nearby."

    sectors = [_num(count) or 0.0 for count in _list(obs.get("food_sectors"))]
    if sectors and max(sectors) > 0:
        best = sectors.index(max(sectors))
        angle = best * 2 * math.pi / len(sectors)  # 0 = east, then clockwise (y down)
        return heading(math.cos(angle), math.sin(angle)), "Heading toward food out of sight."

    w, h = _map_size(obs)
    x, y = _clamp_point(obs, w / 2 if w else mx, h / 2 if h else my)
    return move(x, y), "Nothing in sight; heading for the centre."


def suggested_point(obs: dict, action: dict) -> tuple[int, int]:
    """The map point a control heads for: its own point, or for a direction
    move a point FLEE_DISTANCE ahead of our biggest cell."""
    m = action["move"]
    if m.get("mode") == "point":
        return m["x"], m["y"]
    _, mx, my, _ = max(_my_cells(obs), key=lambda cell: cell[3])
    return _clamp_point(obs, mx + m["dx"] * FLEE_DISTANCE, my + m["dy"] * FLEE_DISTANCE)


def build_user_prompt(raw: dict, obs: dict) -> str:
    me = _dict(obs.get("me"))
    view = {
        "your_seat": raw.get("your_seat"),
        "tick": obs.get("tick"),
        "time_left_ms": obs.get("time_left_ms"),
        "map": obs.get("map"),
        "zone": obs.get("zone"),
        "me": {key: me.get(key) for key in ("mass", "cells", "can_split", "can_eject", "merge_in_ms", "intent")},
        "view": obs.get("view"),
        "nearby": nearby(obs),
        "players": _list(obs.get("players"))[:MAX_PLAYERS_SHOWN],
        "viruses": _list(obs.get("viruses"))[:MAX_VIRUSES_SHOWN],
        "food": _list(obs.get("food"))[:MAX_FOOD_SHOWN],
        "food_sectors": obs.get("food_sectors"),
        "leaderboard": obs.get("leaderboard"),
        "alive": obs.get("alive"),
        "events": _list(obs.get("events"))[-MAX_EVENTS_SHOWN:],
    }
    planned = heuristic_move(obs)
    if planned is not None:
        x, y = suggested_point(obs, planned[0])
        view["simple_rule_suggests"] = {"x": x, "y": y, "split": planned[0].get("split", 0), "why": planned[1]}
    return json.dumps(view, separators=(",", ":"), default=str)


def build_system_prompt(config: dict | None) -> str:
    config = _dict(config)
    rules = config.get("match_rules") if isinstance(config.get("match_rules"), str) else FALLBACK_RULES
    fields = config.get("observation_fields")
    fields_text = json.dumps(fields, ensure_ascii=False) if isinstance(fields, dict) else ""
    return (
        "You control one seat in Cell Arena, a real-time free-for-all on the AltruAgent "
        f"platform. {rules} The game never waits for you: while you think, cells keep "
        "moving, so plan a move that stays good for a second or two.\n"
        "Each request is your current view as JSON. Answer with the map point (x, y) to "
        "head toward: your cell keeps moving that way, past the point, until your next "
        f"answer or duration_ms runs out ({MODEL_MIN_DURATION_MS}-{MAX_DURATION_MS}; then "
        "you stop), so aim at where food is densest or at prey, never stand still. "
        f"split (0-{MAX_SPLIT}): splitting halves each of your cells (radius / 1.41) and "
        f"launches one half about {int(SPLIT_LUNGE)}-800 units toward the point — the way "
        "to catch smaller cells, which are faster than you. "
        f"eject (0-{MAX_EJECT}): sheds mass toward the point; usually 0. "
        "Coordinates: origin top-left, y grows downward. Cells in players are "
        "[cell_id, seat_index, x, y, r, mass]; your own are also in me.cells. "
        "nearby lists other cells nearest first with gap (edge-to-edge distance from "
        "your biggest cell) and relation: stay well away from anything that "
        "can_eat_you, and be aggressive: chase what you_can_eat_it. When a nearby cell "
        "has split_kill_possible, answer its x, y with split 1 to eat it — that is the "
        "best move you will get. A split makes your pieces smaller, so a split near a "
        "bigger cell gets you eaten: a split asked for while one is close is dropped. "
        "zone: in the last minutes the playable area shrinks to zone.final and its "
        "edge pushes you in; be inside final before shrink_in_ms reaches 0. "
        "simple_rule_suggests is a good default move; improve on it only when you see a "
        "better one. "
        "reasoning_summary is one short public sentence for spectators."
        + (f"\nObservation fields: {fields_text}" if fields_text else "")
    )


class CellArenaPlayer:
    """One Cell Arena match's decisions. ``choose_action`` returns
    ``WithReasoning(<control dict>, reasoning)`` or ``WAIT``."""

    def __init__(
        self,
        provider: LLMProvider,
        *,
        log: Callable[[str], None] = print,
        max_calls: int = MAX_CALLS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._provider = provider
        self._log = log
        self.max_calls = max_calls
        self._clock = clock
        self.calls = 0
        self.ok = 0
        self.fallbacks: dict[str, int] = {}
        self.refused = 0
        self._config: dict | None = None
        self._system: str | None = None
        self._errors_in_row = 0
        self._backoff_until = 0.0

    def stats(self) -> dict[str, Any]:
        return {"calls": self.calls, "ok": self.ok, "fallbacks": dict(self.fallbacks), "refused": self.refused}

    def choose_action(self, state: GameState, context: DecisionContext):
        raw = state.raw
        obs = raw.get("observation")
        if not isinstance(obs, dict) or not state.is_current_actor or not _my_cells(obs):
            return WAIT  # not playing yet, or nothing left to steer
        self._use_config(context.game_config)
        if self.calls >= self.max_calls:
            return self._fallback(obs, FALLBACK_CAP)
        if self._clock() < self._backoff_until:
            return self._fallback(obs, FALLBACK_BACKOFF)
        if nearest_threat(obs) is not None:
            # A model call takes about a second; a bigger cell this close
            # does not give us one.
            return self._fallback(obs, REFLEX_FLEE)
        messages = [
            {"role": "system", "content": self._system_prompt()},
            {"role": "user", "content": build_user_prompt(raw, obs)},
        ]
        self.calls += 1
        try:
            answer = self._provider.complete_structured(messages, "cellarena_move", ANSWER_SCHEMA)
        except ProviderError as exc:
            self._errors_in_row += 1
            pause = min(BACKOFF_MAX_SECONDS, BACKOFF_FIRST_SECONDS * 2 ** (self._errors_in_row - 1))
            self._backoff_until = self._clock() + pause
            return self._fallback(obs, FALLBACK_ERROR, f"{exc}; no model call for {pause:g} s")
        self._errors_in_row = 0
        action = self.validate_answer(obs, answer)
        if action is None:
            return self._fallback(obs, FALLBACK_BAD_ANSWER, f"unusable answer {str(answer)[:120]}")
        self.ok += 1
        reasoning = str(answer.get("reasoning_summary") or "").strip()[:REASONING_MAX_CHARS]
        return WithReasoning(action, reasoning or "Model move (no reasoning given).")

    @staticmethod
    def validate_answer(obs: dict, answer: Any) -> dict | None:
        """The model's answer as a control the server accepts, or None. Out of
        range numbers are clamped; a split or eject we can't do, or a split
        a nearby cell could punish, is dropped. The duration is at least
        MODEL_MIN_DURATION_MS, and unless it splits or ejects (which aim at
        the exact point) the point becomes a heading from our biggest cell,
        so the cell does not stop when it gets there."""
        if not isinstance(answer, dict):
            return None
        x, y = _num(answer.get("x")), _num(answer.get("y"))
        if x is None or y is None:
            return None
        me = _dict(obs.get("me"))
        split = _int(answer.get("split"), 0, MAX_SPLIT, 0) if me.get("can_split") else 0
        if split and not split_is_safe(obs):
            split = 0
        eject = _int(answer.get("eject"), 0, MAX_EJECT, 0) if me.get("can_eject") else 0
        duration = _int(answer.get("duration_ms"), MODEL_MIN_DURATION_MS, MAX_DURATION_MS, MOVE_DURATION_MS)
        cx, cy = _clamp_point(obs, x, y)
        cells = _my_cells(obs)
        if not split and not eject and cells:
            _, mx, my, mr = max(cells, key=lambda cell: cell[3])
            if math.hypot(cx - mx, cy - my) > mr:
                action = heading(cx - mx, cy - my, duration_ms=duration)
                if action is not None:
                    return action
        return move(cx, cy, split=split, eject=eject, duration_ms=duration)

    def on_action_result(self, result: dict, context: DecisionContext) -> None:
        if isinstance(result, dict) and result.get("error"):
            self.refused += 1
            if self.refused == 1 or result.get("error") == "INVALID_ACTION":
                self._log(f"[llm] cellarena: move refused: {result.get('error')} {str(result.get('detail'))[:200]}")

    def _fallback(self, obs: dict, reason: str, detail: str | None = None):
        count = self.fallbacks.get(reason, 0) + 1
        self.fallbacks[reason] = count
        # cap and backoff repeat on every decision while they last: log the first.
        if reason not in (FALLBACK_CAP, FALLBACK_BACKOFF, REFLEX_FLEE) or count == 1:
            self._log(f"[llm] cellarena: FALLBACK ({reason}), heuristic move" + (f": {detail[:200]}" if detail else ""))
        planned = heuristic_move(obs)
        if planned is None:
            return WAIT
        action, why = planned
        return WithReasoning(action, why if reason == REFLEX_FLEE else f"Fallback: {why}")

    def _use_config(self, config: dict | None) -> None:
        if isinstance(config, dict) and config is not self._config:
            self._config = config
            self._system = None

    def _system_prompt(self) -> str:
        if self._system is None:
            self._system = build_system_prompt(self._config)
        return self._system
