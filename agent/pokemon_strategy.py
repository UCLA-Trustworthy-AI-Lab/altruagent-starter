"""Pokémon (pokemon_vgc_doubles_draft) strategy: OWNED BY THE POKÉMON TEAMMATE.

Stub for now: every hook is the no-op default, so Pokémon plays exactly like
examples/llm_agent.py (the model picks; examples/llm/pokemon.py validates).
Only edit this file for Pokémon work, so it never conflicts with Werewolf work.

Hook points (see agent/strategy_base.py for the call order):

- ``observe``: track what the opponent has revealed (species, moves, items),
  draft picks so far, and HP/status across turns. ``state.raw["observation"]``
  holds the board; see docs/skill-pokemon.md sections 4, 6 and 7.
- ``override_action``: deterministic moves that don't need the model, e.g. a
  draft pick from a scored card list (the draft has 15 s per pick and the
  model only gets ~10 s), or an obvious KO.
- ``prompt_context``: hand the model precomputed facts: type matchups, speed
  order, damage estimates, threats on the opponent's roster.
- ``review_action``: veto bad picks the model makes, e.g. attacking your own
  ally (targets -1/-2) by accident, or double-switching.

Clocks to respect (docs/skill-pokemon.md "Move timer"): draft 15 s, Team
Preview 90 s, each battle decision 55 s out of a 7-minute bank. The team
agent already enforces time budgets (agent/llm_config.py), and hooks run
inside them, so keep helpers fast.
"""

from __future__ import annotations

from agent.strategy_base import GameStrategy


class PokemonStrategy(GameStrategy):
    name = "pokemon"

    # TODO(pokemon): per-match memory, e.g.
    # def __init__(self):
    #     self.opponent_revealed: dict[str, dict] = {}
