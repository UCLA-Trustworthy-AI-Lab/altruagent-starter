"""Add game-specific strategy text to the general agent's model requests."""

from __future__ import annotations

import json

from examples.llm_agent import _accepts_timeout


class GameStrategyProvider:
    def __init__(self, inner, strategy: str, *, game_type: str, game_name: str) -> None:
        self._inner = inner
        self._strategy = strategy.strip()
        self._game_type = game_type
        self._game_name = game_name
        self._takes_timeout = _accepts_timeout(inner)

    def complete_structured(self, messages, name, schema, **kwargs):
        if self._matches_game(messages):
            system = dict(messages[0])
            system["content"] = (
                f"{system['content']}\n\nHow to play {self._game_name} (your strategy):\n{self._strategy}"
            )
            messages = [system, *messages[1:]]
        if not self._takes_timeout:
            kwargs.pop("timeout", None)
        return self._inner.complete_structured(messages, name, schema, **kwargs)

    def __getattr__(self, item):
        return getattr(self._inner, item)

    def _matches_game(self, messages) -> bool:
        """The general agent puts the game type in its first user message."""
        try:
            return (
                messages[0]["role"] == "system"
                and json.loads(messages[1]["content"]).get("game_type") == self._game_type
            )
        except (IndexError, KeyError, TypeError, ValueError, AttributeError):
            return False
