"""The hook points game-specific code plugs into.

``agent.team_agent.TeamAgent`` creates ONE strategy object per match (the
runtime builds a fresh agent per match), picked by game type:
``agent/pokemon_strategy.py`` for Pokémon, ``agent/werewolf_strategy.py`` for
Werewolf. Override only the hooks you need; every default here is a no-op,
so a stub strategy plays exactly like ``examples/llm_agent.py``.

Order of calls for one move (``choose_action``)::

    observe(state, context)                  # every decision, update your memory
    override_action(state, context)          # return a move to skip the model entirely
    system_prompt(context)                   # extra instructions for the model
    prompt_context(state, context, kind)     # extra facts added to the prompt as "strategy"
      ... model call(s), validation, retry, fallback ...
    review_action(value, state, context)     # last look: keep, or replace, the chosen move
    on_decision(record)                      # the logged record (game, latency, tokens, ...)

and for a Werewolf discussion message (``choose_message``) the same, with
``override_message`` in place of ``override_action``, ``rewrite_message`` (may
edit a chat) and ``review_message`` (may
block a chat once; ``safe_message`` is the last resort) in place of
``review_action``. ``drain_events`` feeds vetoes / savers into the log.

Rules for hooks:

- Never raise. TeamAgent catches exceptions from hooks, logs them, and carries
  on as if the hook returned its default, but a crash still costs time.
- Be fast. Hooks run inside the decision's time budget (see agent/llm_config.py).
- A move returned by ``override_action`` / ``review_action`` must be legal: one
  of ``state.legal_actions``, or a filled-in dict for Pokémon templates (see
  GAMES.md). ``altruagent.WithReasoning(move, "why")`` adds a public reason.
"""

from __future__ import annotations

from typing import Any

from altruagent import DecisionContext, GameState


class GameStrategy:
    """No-op base. Subclass it in your game's file."""

    name = "default"

    def observe(self, state: GameState, context: DecisionContext) -> None:
        """Called first on every decision and message. Update per-match memory here."""

    def override_action(self, state: GameState, context: DecisionContext) -> Any | None:
        """Return a move to play it without asking the model, or None to ask the model."""
        return None

    def override_message(self, state: GameState, context: DecisionContext) -> Any | None:
        """Return ``SendMessage(...)`` / ``TERMINATE_MESSAGING`` to skip the model, or None."""
        return None

    def system_prompt(self, context: DecisionContext) -> str | None:
        """Extra instructions appended to the model's system message, or None."""
        return None

    def prompt_context(self, state: GameState, context: DecisionContext, decision_kind: str) -> dict:
        """Extra facts for this decision, shown to the model under ``"strategy"``.

        ``decision_kind`` is ``choose_action`` (a pick from legal actions),
        ``select_lineup`` / ``doubles_turn`` (Pokémon templates) or ``message``.
        """
        return {}

    def rewrite_message(self, message: Any, state: GameState, context: DecisionContext) -> Any | None:
        """A model-written chat about to be sent. Return a replacement ``SendMessage`` (e.g. with
        robotic wording cut), or None to keep it. Runs before ``review_message``."""
        return None

    def review_message(self, message: Any, state: GameState, context: DecisionContext) -> str | None:
        """A model-written chat about to be sent (``SendMessage``). Return None to send it, or a
        short reason it must not be sent (the model then gets one retry with that reason).
        Messages from ``override_message`` are not reviewed."""
        return None

    def safe_message(self, state: GameState, context: DecisionContext) -> Any | None:
        """What to send when a regenerated chat is blocked again: a harmless ``SendMessage``,
        or None to end the round (``TERMINATE_MESSAGING``)."""
        return None

    def drain_events(self) -> list[str]:
        """Events since the last call (vetoes, savers, scrubs), written into the decision's log
        record. Return them and forget them."""
        return []

    def review_action(self, value: Any, state: GameState, context: DecisionContext) -> Any:
        """The move about to be sent (often ``WithReasoning``). Return it, or a legal replacement."""
        return value

    def on_decision(self, record: dict) -> None:
        """The decision's log record, after it is written. Read-only."""
