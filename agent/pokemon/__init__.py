"""Pokémon helpers for agent/pokemon_strategy.py.

- ``data``: Gen 9 type chart, natures, and an embedded table of common VGC
  species (types, base stats) and moves (type, category, power, priority,
  target). The server's own data (types/base_stats in Team Preview and battle,
  move power/type in battle options) always wins over this table; the table
  matters mostly in the draft, where cards only name their moves.
- ``calc``: stats, damage ranges, speed order, move tags.
- ``draft``: card scoring for the snake draft.
- ``preview``: the Team Preview matchup matrix and bring-4 options.
- ``battle``: the per-turn option table, threats, combined KOs and vetoes.
"""
