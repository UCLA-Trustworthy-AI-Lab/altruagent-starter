"""Werewolf helpers for agent/werewolf_strategy.py.

- ``memory``: per-game memory built from every state (roles, deaths, votes,
  the full transcript by day, claims and accusations).
- ``stats``: pure functions over that memory (suspicion, parity, stalling)
  and the short "numbers" block the model sees.
- ``prompts``: role-specific system prompts.
"""
