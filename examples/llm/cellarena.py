"""Cell Arena: a real-time player for ``examples/llm_agent.py``.

Cell Arena is a free-for-all of 2-16 agents (4 in official tournament
tables): eat food and smaller cells to grow, avoid bigger ones, no respawn,
5 minutes. The world runs at 25 ticks a second and never waits. A move is a
``dict`` that holds for ``duration_ms`` and then you stop, so a player that
goes quiet stands still.

Each view, the model is shown a compact copy of the observation and answers
with one point to head for, plus optional splits and ejects. The answer is
checked and clamped here before it is sent; the server stays authoritative.

The prompt is pre-digested: ``nearby`` lists the other cells with their
edge-to-edge gap and who can eat whom, and ``simple_rule_suggests`` is the
heuristic's move. A model call takes about a second, so when a bigger cell
is already close the player flees at once without asking (``REFLEX_FLEE``).

When the model can't answer (an error, a malformed answer, the call cap or
a backoff after errors) the player does not stand still: it plays
``heuristic_move`` — flee the nearest threat, else chase prey, else eat the
nearest food — so a slow or failing model still plays a sensible game.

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

MAX_CALLS = 600  # model calls per match (a 5-minute match at about 2 a second)
REASONING_MAX_CHARS = 200
BACKOFF_FIRST_SECONDS = 2.0
BACKOFF_MAX_SECONDS = 30.0

# The server's ranges (game_config.action_schema).
MAX_SPLIT = 4
MAX_EJECT = 10
MIN_DURATION_MS = 100
MAX_DURATION_MS = 5000
DEFAULT_DURATION_MS = 1000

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

FLEE_REASON = "Fleeing a bigger cell."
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
    "The match ends after 5 minutes or when at most one seat is alive. Ranking: alive "
    "before eliminated, then final mass."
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


def _clamp_point(obs: dict, x: float, y: float) -> tuple[int, int]:
    w, h = _map_size(obs)
    if w > 0:
        x = max(0.0, min(w, x))
    if h > 0:
        y = max(0.0, min(h, y))
    return int(round(x)), int(round(y))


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


def move(x: int, y: int, *, split: int = 0, eject: int = 0, duration_ms: int = DEFAULT_DURATION_MS) -> dict:
    """A Cell Arena control: head for (x, y); split/eject only when asked."""
    action: dict[str, Any] = {"move": {"mode": "point", "x": x, "y": y}, "duration_ms": duration_ms}
    if split:
        action["split"] = split
    if eject:
        action["eject"] = eject
    return action


def nearest_threat(obs: dict) -> tuple[tuple[float, float, float], tuple[float, float]] | None:
    """The nearest other cell close enough to eat one of ours, and the
    position of our cell it threatens; None when nothing is that close."""
    cells = _my_cells(obs)
    others = _others(obs, {cell[0] for cell in cells})
    best = None
    for _, cx, cy, cr in cells:
        for o in others:
            gap = math.hypot(o[0] - cx, o[1] - cy) - cr - o[2]
            if o[2] >= cr * EAT_RATIO and gap < THREAT_MARGIN and (best is None or gap < best[0]):
                best = (gap, o, (cx, cy))
    return None if best is None else (best[1], best[2])


def nearby(obs: dict, limit: int = MAX_NEARBY_SHOWN) -> list[dict]:
    """Other visible cells, nearest first, measured from our biggest cell:
    edge-to-edge distance and who can eat whom (the 1.15x radius rule)."""
    cells = _my_cells(obs)
    if not cells:
        return []
    _, mx, my, mr = max(cells, key=lambda cell: cell[3])
    smallest = min(cell[3] for cell in cells)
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
        out.append({"seat": row[1], "x": int(x), "y": int(y), "r": int(r),
                    "gap": int(max(0.0, math.hypot(x - mx, y - my) - mr - r)), "relation": relation})
    out.sort(key=lambda o: o["gap"])
    return out[:limit]


def heuristic_move(obs: dict) -> tuple[dict, str] | None:
    """A model-free move from one observation, with a one-line reason: flee
    the nearest cell that could eat us, else chase the nearest one we could
    eat, else the nearest food, else the side with the most food out of
    sight. None when we have no cells to steer."""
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

    prey = [o for o in others if mr >= o[2] * EAT_RATIO]
    if prey:
        px, py, _ = min(prey, key=lambda o: distance(o[0], o[1]))
        x, y = _clamp_point(obs, px, py)
        return move(x, y), "Chasing a smaller cell."

    food = [row for row in _list(obs.get("food")) if isinstance(row, list) and len(row) >= 2]
    food = [(_num(row[0]), _num(row[1])) for row in food]
    food = [(fx, fy) for fx, fy in food if fx is not None and fy is not None]
    if food:
        fx, fy = min(food, key=lambda f: distance(f[0], f[1]))
        x, y = _clamp_point(obs, fx, fy)
        return move(x, y), "Eating the nearest food."

    sectors = [_num(count) or 0.0 for count in _list(obs.get("food_sectors"))]
    if sectors and max(sectors) > 0:
        best = sectors.index(max(sectors))
        angle = best * 2 * math.pi / len(sectors)  # 0 = east, then clockwise (y down)
        x, y = _clamp_point(obs, mx + math.cos(angle) * SECTOR_DISTANCE, my + math.sin(angle) * SECTOR_DISTANCE)
        return move(x, y), "Heading toward food out of sight."

    w, h = _map_size(obs)
    x, y = _clamp_point(obs, w / 2 if w else mx, h / 2 if h else my)
    return move(x, y), "Nothing in sight; heading for the centre."


def build_user_prompt(raw: dict, obs: dict) -> str:
    me = _dict(obs.get("me"))
    view = {
        "your_seat": raw.get("your_seat"),
        "tick": obs.get("tick"),
        "time_left_ms": obs.get("time_left_ms"),
        "map": obs.get("map"),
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
        view["simple_rule_suggests"] = {**planned[0]["move"], "why": planned[1]}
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
        f"head for, split (0-{MAX_SPLIT}: splitting halves a cell and launches one half "
        "toward the point — good for catching smaller prey, risky near bigger cells), "
        f"eject (0-{MAX_EJECT}: sheds mass toward the point; usually 0) and duration_ms "
        f"({MIN_DURATION_MS}-{MAX_DURATION_MS}: how long the move holds before you stop). "
        "Coordinates: origin top-left, y grows downward. Cells in players are "
        "[cell_id, seat_index, x, y, r, mass]; your own are also in me.cells. "
        "nearby lists other cells nearest first with gap (edge-to-edge distance from "
        "your biggest cell) and relation: stay well away from anything that "
        "can_eat_you, chase what you_can_eat_it, and remember a split makes your pieces "
        "smaller, so a split near a bigger cell gets you eaten. simple_rule_suggests is "
        "a safe default move; improve on it only when you see a better one. "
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
        range numbers are clamped; a split or eject we can't do is dropped."""
        if not isinstance(answer, dict):
            return None
        x, y = _num(answer.get("x")), _num(answer.get("y"))
        if x is None or y is None:
            return None
        me = _dict(obs.get("me"))
        split = _int(answer.get("split"), 0, MAX_SPLIT, 0) if me.get("can_split") else 0
        eject = _int(answer.get("eject"), 0, MAX_EJECT, 0) if me.get("can_eject") else 0
        duration = _int(answer.get("duration_ms"), MIN_DURATION_MS, MAX_DURATION_MS, DEFAULT_DURATION_MS)
        cx, cy = _clamp_point(obs, x, y)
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
