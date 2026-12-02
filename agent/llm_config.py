"""Env-driven settings for the team agent, per game.

Every value can be set in the environment or in the gitignored ``.env``
(see ``.env.example``). Two kinds of limits:

- **Per call** (``LLM_TIMEOUT_*``): the hard wall-clock limit on one OpenAI
  request.
- **Per decision** (``LLM_BUDGET_*``): the total time for one decision,
  retry included. When it runs out the agent plays its fallback (a default
  legal action) instead of letting the game's clock act for it.

The platform's clocks these budgets stay inside:

- Pokémon draft pick: 15 s, then the server picks a random card. Budget 10 s.
- Pokémon battle decision: the platform plays a random move at 50 s (85 s at
  Team Preview). Budget 40 s, and never more than the state's own
  ``clock.decision_seconds_left`` minus a safety margin.
- Werewolf turn: auto-act at the turn limit (120 s by default; a tournament
  can set 30-600): day vote -> abstain, night -> first target. Budget: half
  the turn limit if it is known (from the state, or ``WEREWOLF_TURN_SECONDS``
  if you read it off the tournament page), otherwise 60 s. In a discussion
  window it is also capped by ``messaging_seconds_left``.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from examples.llm.providers import DEFAULT_OPENAI_MODEL

SAFETY_MARGIN_S = 5.0  # kept back from any server clock for reading state and sending the move


def _float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError:
        raise ValueError(f"{name} must be a number of seconds, got {raw!r}") from None
    if value <= 0:
        raise ValueError(f"{name} must be positive, got {raw!r}")
    return value


def _optional_float(name: str) -> float | None:
    raw = os.environ.get(name)
    return _float(name, 0.0) if raw and raw.strip() else None


@dataclass(frozen=True)
class TeamConfig:
    default_model: str = DEFAULT_OPENAI_MODEL
    pokemon_model: str = DEFAULT_OPENAI_MODEL
    werewolf_model: str = DEFAULT_OPENAI_MODEL

    # Hard limit on one OpenAI call, seconds.
    timeout_draft: float = 8.0
    timeout_pokemon: float = 12.0
    timeout_werewolf: float = 25.0

    # Total time per decision, retries included, seconds.
    budget_draft: float = 10.0
    budget_pokemon: float = 40.0
    budget_werewolf: float = 60.0
    werewolf_turn_seconds: float | None = None  # known turn limit -> budget is half of it

    @classmethod
    def from_env(cls) -> "TeamConfig":
        default_model = os.environ.get("OPENAI_MODEL") or DEFAULT_OPENAI_MODEL
        return cls(
            default_model=default_model,
            pokemon_model=os.environ.get("POKEMON_MODEL") or default_model,
            werewolf_model=os.environ.get("WEREWOLF_MODEL") or default_model,
            timeout_draft=_float("LLM_TIMEOUT_DRAFT", cls.timeout_draft),
            timeout_pokemon=_float("LLM_TIMEOUT_POKEMON", cls.timeout_pokemon),
            timeout_werewolf=_float("LLM_TIMEOUT_WEREWOLF", cls.timeout_werewolf),
            budget_draft=_float("LLM_BUDGET_DRAFT", cls.budget_draft),
            budget_pokemon=_float("LLM_BUDGET_POKEMON", cls.budget_pokemon),
            budget_werewolf=_float("LLM_BUDGET_WEREWOLF", cls.budget_werewolf),
            werewolf_turn_seconds=_optional_float("WEREWOLF_TURN_SECONDS"),
        )


def game_family(game_type: str | None) -> str:
    game_type = game_type or ""
    if game_type.startswith("pokemon"):
        return "pokemon"
    if game_type == "werewolf":
        return "werewolf"
    return "other"


# Keys a Werewolf state might carry its turn limit under. The platform docs
# don't promise one today (only `werewolf_turn_seconds` on the tournament's
# own config), so this is defensive: if any appears, it wins over the env.
_TURN_LIMIT_KEYS = ("turn_time_limit_seconds", "turn_seconds", "timeout_seconds", "werewolf_turn_seconds")


def werewolf_turn_limit(raw_state: dict, game_config: dict | None = None) -> float | None:
    for source in (raw_state, raw_state.get("config"), game_config):
        if not isinstance(source, dict):
            continue
        for key in _TURN_LIMIT_KEYS:
            value = source.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
                return float(value)
    return None


@dataclass(frozen=True)
class CallLimits:
    model: str
    call_timeout: float  # one request
    budget: float | None  # the whole decision; None = no limit (games we don't tune)


def limits_for(config: TeamConfig, game_type: str | None, raw_state: dict, *,
               phase: str | None, messaging: bool, game_config: dict | None = None) -> CallLimits:
    family = game_family(game_type)
    if family == "pokemon":
        if phase == "draft":
            return CallLimits(config.pokemon_model, config.timeout_draft, config.budget_draft)
        budget = config.budget_pokemon
        clock = (raw_state.get("observation") or {}).get("clock") if isinstance(raw_state.get("observation"), dict) else None
        left = clock.get("decision_seconds_left") if isinstance(clock, dict) else None
        if isinstance(left, (int, float)) and not isinstance(left, bool):
            budget = min(budget, max(0.0, left - SAFETY_MARGIN_S))
        return CallLimits(config.pokemon_model, config.timeout_pokemon, budget)
    if family == "werewolf":
        turn = werewolf_turn_limit(raw_state, game_config) or config.werewolf_turn_seconds
        budget = turn / 2 if turn else config.budget_werewolf
        if messaging:
            left = raw_state.get("messaging_seconds_left")
            if isinstance(left, (int, float)) and not isinstance(left, bool):
                budget = min(budget, max(0.0, left - SAFETY_MARGIN_S))
        return CallLimits(config.werewolf_model, config.timeout_werewolf, budget)
    return CallLimits(config.default_model, config.timeout_werewolf, None)
