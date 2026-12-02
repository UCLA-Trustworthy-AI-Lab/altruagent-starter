"""Default tournament agent: the team LLM agent for Pokemon and Werewolf.

Run python -m agent --tournament or python -m agent --match.
Requires OPENAI_API_KEY and the platform configuration described in README.md.
Use --agent examples.basic_agent to explicitly select the first-move baseline.
"""


def create_agent():
    # Each match worker creates a fresh TeamAgent; importing this module is inert.
    from agent.team_agent import create_agent as create_team_agent

    return create_team_agent()
