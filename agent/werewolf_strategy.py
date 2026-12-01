"""Werewolf strategy: OWNED BY THE WEREWOLF TEAMMATE.

Stub for now: every hook is the no-op default, so Werewolf plays exactly like
examples/llm_agent.py. Only edit this file for Werewolf work, so it never
conflicts with Pokémon work.

Hook points (see agent/strategy_base.py for the call order):

- ``observe``: build per-game memory from every state: your role and allies
  or seer results (``state.observation`` text), deaths and revealed roles and
  vote history (``state.raw["game_state"]``), and the discussion
  (``state.new_messages``; empty during the vote, so keep your own copy).
  Map display names to seats with ``state.raw["players"]``.
- ``system_prompt``: role-specific instructions. examples/werewolf_strategy.md
  is a ready-made strategy text you could load here.
- ``prompt_context``: hand the model your memory: suspicion scores, who
  voted for confirmed villagers, claims made, wolves left, parity distance.
- ``override_action`` / ``override_message``: hard rules, e.g. a seer always
  votes out a confirmed wolf, or wolves agree a night target privately.
- ``review_action``: never abstain as a villager when the stalling count is
  at 2 (three days with no elimination hands the game to the wolves).

Facts to respect (docs/skill-werewolf.md): seats 0..N-1, abstain is the
action labelled "Abstain" (one past the last seat; never hard-code 7); a
12-player table has 3 wolves and 1 seer by default; chats are at most 50
words, 5 per window; the turn limit (default 120 s) auto-abstains by day.
The team agent's Werewolf time budget is half the turn limit (60 s default).
"""

from __future__ import annotations

from agent.strategy_base import GameStrategy


class WerewolfStrategy(GameStrategy):
    name = "werewolf"

    # TODO(werewolf): per-game memory, e.g.
    # def __init__(self):
    #     self.transcript: list[dict] = []
    #     self.suspicion: dict[int, float] = {}
