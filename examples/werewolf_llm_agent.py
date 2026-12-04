"""Example: a Werewolf agent driven by a strategy prompt you write.

    python -m agent --check-tournament --agent examples.werewolf_llm_agent
    python -m agent --match --agent examples.werewolf_llm_agent

It is the general LLM agent (examples/llm_agent.py), unchanged, plus one
addition: the text of examples/werewolf_strategy.md is added to the model's
instructions on every Werewolf decision. Edit that file to change how your
agent plays. No code changes are needed.

Like llm_agent.py it needs OPENAI_API_KEY (and optionally OPENAI_MODEL) in your
environment or in the starter's gitignored .env. The key is never printed.
Decisions in other games are passed through untouched.
"""

from __future__ import annotations

from pathlib import Path

from dotenv import load_dotenv

from examples.llm.providers import provider_from_env
from examples.llm.strategy import GameStrategyProvider
from examples.llm_agent import LLMAgent

STRATEGY_FILE = Path(__file__).with_name("werewolf_strategy.md")


class StrategyProvider(GameStrategyProvider):
    def __init__(self, inner, strategy: str) -> None:
        super().__init__(inner, strategy, game_type="werewolf", game_name="Werewolf")


def create_agent() -> LLMAgent:
    load_dotenv()  # no-op if already loaded; never overrides real env vars
    strategy = STRATEGY_FILE.read_text(encoding="utf-8")
    return LLMAgent(StrategyProvider(provider_from_env(), strategy))
