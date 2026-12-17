"""Cell Arena examples: the LLM player (examples/llm/cellarena.py) and the
smoke agent's real-time fallback, built from the state shape Agent_ACP's
GameAPI emits (gameapi/src/gameapi/runtime_adapters/cellarena_adapter.py
``_state``) and the reference ``get_game_config`` returns
(cellarena_discovery.py)."""

from __future__ import annotations

import copy
import json

import pytest

from altruagent import WAIT, DecisionContext, WithReasoning
from altruagent.models import GameState
from altruagent.runner import run_game
from examples import smoke_agent
from examples.llm import cellarena
from examples.llm.providers import ProviderError
from examples.llm_agent import REALTIME_PLAYERS, LLMAgent
from tests.test_realtime import RealtimeFakeGame
from tests.test_runner import result_dict, terminal_state

CTX = DecisionContext(session_id="c", tournament_id=None, game_type="cellarena", agent_id="a")
EXAMPLE_ACTION = {"move": {"mode": "point", "x": 3500, "y": 3500}, "split": 0, "eject": 0, "duration_ms": 1000}
CONFIG = {
    "game_type": "cellarena",
    "example_action": EXAMPLE_ACTION,
    "match_rules": "Free-for-all. Eat food and smaller cells to grow.",
    "observation_fields": {"tick": "Game tick."},
}
CONFIG_CTX = DecisionContext(
    session_id="c", tournament_id=None, game_type="cellarena", agent_id="a", game_config=CONFIG
)


class FakeProvider:
    model = "fake-model"

    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls: list[dict] = []

    def complete_structured(self, messages, schema_name, schema):
        self.calls.append({"messages": messages, "schema_name": schema_name, "schema": schema})
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def obs(*, cells=None, players=None, food=None, sectors=None, can_split=True, can_eject=True, tick=100):
    cells = [[1, 1000, 1000, 40, 160]] if cells is None else cells
    own = [[c[0], 0, c[1], c[2], c[3], c[4]] for c in cells]
    return {
        "tick": tick,
        "time_left_ms": 200_000,
        "phase": "playing",
        "map": {"w": 7000, "h": 7000},
        "me": {"alive": bool(cells), "mass": 160, "cells": cells, "can_split": can_split,
               "can_eject": can_eject, "merge_in_ms": 0, "intent": None, "budget": {"tokens": 2, "next_in_ms": 0}},
        "view": [0, 0, 2000, 2000],
        "players": own + (players or []),
        "viruses": [],
        "ejected": [],
        "food": [[1100, 1000], [1500, 1500]] if food is None else food,
        "food_sectors": sectors or [0] * 8,
        "leaderboard": [[0, 160]],
        "alive": 2,
        "events": [],
        "truncated": False,
    }


def payload(observation=None, *, current=True, version=None):
    observation = obs() if observation is None else observation
    version = observation["tick"] if version is None else version
    out = {
        "session_id": "c", "game_type": "cellarena", "runtime_adapter": "cellarena",
        "status": "in_progress", "phase": "playing",
        "state_version": version,
        "is_current_actor": current, "is_terminal": False, "current_actor": None, "your_seat": 0,
        "pacing": {"mode": "realtime", "ticks_per_second": 25},
        "observation": observation, "result": None, "new_messages": [],
    }
    if current:  # GameAPI's get_game_state embeds get_legal_actions' answer when you can act
        out["legal_actions"] = {"session_id": "c", "state_version": version, "actions": []}
    return out


def state(observation=None, **kw) -> GameState:
    return GameState.from_mcp_state(payload(observation, **kw))


def _unwrap(decision):
    assert isinstance(decision, WithReasoning)
    return decision.action


def _player(*answers, clock=None):
    provider = FakeProvider(*answers)
    return provider, cellarena.CellArenaPlayer(provider, log=lambda _: None, clock=clock or Clock())


def answer(x=2000, y=2500, split=0, eject=0, duration_ms=1500, reasoning="Going for food."):
    return {"x": x, "y": y, "split": split, "eject": eject, "duration_ms": duration_ms,
            "reasoning_summary": reasoning}


# -- the LLM player --------------------------------------------------------------------


def test_registered_for_llm_agent():
    assert REALTIME_PLAYERS["cellarena"] is cellarena.CellArenaPlayer


TO_MODEL_POINT = {"mode": "direction", "dx": 0.555, "dy": 0.832}  # (1000, 1000) -> (2000, 2500)
FOOD_HEADING = {"mode": "direction", "dx": 0.996, "dy": 0.091}  # obs()'s two pellets, mostly east


def test_model_answer_becomes_a_held_heading():
    # The point becomes a direction (the cell does not stop there) and the
    # duration is floored so a slow next answer does not strand the cell.
    provider, player = _player(answer())
    decision = player.choose_action(state(), CONFIG_CTX)
    assert _unwrap(decision) == {"move": TO_MODEL_POINT, "duration_ms": cellarena.MODEL_MIN_DURATION_MS}
    assert decision.reasoning_summary == "Going for food."
    call = provider.calls[0]
    assert call["schema_name"] == "cellarena_move"
    assert "Free-for-all. Eat food" in call["messages"][0]["content"]
    assert '"tick":100' in call["messages"][1]["content"]


def test_answer_is_clamped_and_impossible_split_dropped():
    _, player = _player(answer(x=-50, y=9999.6, split=9, eject=3, duration_ms=60_000))
    decision = player.choose_action(state(obs(can_split=False)), CTX)
    assert _unwrap(decision) == {
        "move": {"mode": "point", "x": 0, "y": 7000}, "eject": 3, "duration_ms": 5000,
    }


def test_split_kept_when_allowed():
    _, player = _player(answer(split=2))
    action = _unwrap(player.choose_action(state(), CTX))
    assert action["split"] == 2
    assert action["move"] == {"mode": "point", "x": 2000, "y": 2500}  # splits aim at the exact point


def test_model_point_on_our_cell_stays_a_point():
    _, player = _player(answer(x=1010, y=1000, duration_ms=3000))
    assert _unwrap(player.choose_action(state(), CTX)) == {
        "move": {"mode": "point", "x": 1010, "y": 1000}, "duration_ms": 3000,
    }


def test_model_split_dropped_when_a_bigger_cell_is_close():
    # Not a threat to us whole (no reflex flee), but it could eat our halves.
    _, player = _player(answer(split=1))
    view = obs(cells=[[1, 1000, 1000, 100, 1000]], players=[[9, 1, 1700, 1000, 90, 810]])
    action = _unwrap(player.choose_action(state(view), CTX))
    assert "split" not in action and action["move"] == TO_MODEL_POINT


@pytest.mark.parametrize("bad", [None, [], {"x": "a", "y": 1}, {"x": True, "y": 3}, {"y": 3}])
def test_malformed_answer_plays_heuristic(bad):
    _, player = _player(bad)
    decision = player.choose_action(state(), CTX)
    assert _unwrap(decision)["move"] == FOOD_HEADING
    assert decision.reasoning_summary.startswith("Fallback:")
    assert player.fallbacks == {"bad_answer": 1}


def test_provider_error_backs_off_with_heuristic_moves():
    clock = Clock()
    provider, player = _player(ProviderError("HTTP 500"), answer(), clock=clock)
    assert _unwrap(player.choose_action(state(), CTX))["move"] == FOOD_HEADING
    # Within the backoff no model call is made, but the cell keeps moving.
    assert _unwrap(player.choose_action(state(), CTX))["move"] == FOOD_HEADING
    assert len(provider.calls) == 1
    clock.now += cellarena.BACKOFF_FIRST_SECONDS
    assert _unwrap(player.choose_action(state(), CTX))["move"] == TO_MODEL_POINT
    assert player.fallbacks == {"error": 1, "backoff": 1}


def test_call_cap_switches_to_heuristic():
    provider, player = _player(answer())
    player.max_calls = 1
    player.choose_action(state(), CTX)
    decision = player.choose_action(state(), CTX)
    assert decision.reasoning_summary.startswith("Fallback:")
    assert len(provider.calls) == 1


def test_waits_without_a_view_or_a_cell():
    _, player = _player()
    assert player.choose_action(state(current=False), CTX) is WAIT
    assert player.choose_action(state(obs(cells=[])), CTX) is WAIT
    no_obs = GameState.from_mcp_state({**payload(), "observation": None})
    assert player.choose_action(no_obs, CTX) is WAIT


def test_refusals_are_counted():
    _, player = _player()
    player.on_action_result({"error": "INVALID_ACTION", "detail": "bad"}, CTX)
    player.on_action_result({"status": "in_progress"}, CTX)
    assert player.refused == 1


def test_close_threat_flees_without_a_model_call():
    provider, player = _player()
    view = obs(players=[[9, 1, 1150, 1000, 80, 640]])
    decision = player.choose_action(state(view), CTX)
    assert _unwrap(decision)["move"]["x"] < 1000
    assert decision.reasoning_summary == "Fleeing a bigger cell."
    assert provider.calls == [] and player.fallbacks == {"reflex_flee": 1}


def test_threat_to_a_smaller_piece_counts():
    # Our big cell could not be eaten, but our small split piece could, and
    # the big cell could not eat the attacker either.
    view = obs(cells=[[1, 1000, 1000, 60, 360], [2, 2000, 2000, 20, 40]], players=[[9, 1, 2090, 2000, 60, 360]])
    (tx, ty, _), (cx, cy) = cellarena.nearest_threat(view)
    assert (tx, ty, cx, cy) == (2090, 2000, 2000, 2000)
    assert cellarena.heuristic_move(view)[0]["move"]["x"] < 2000


def test_a_cell_our_biggest_can_eat_is_chased_not_fled():
    # It could eat our small piece, but our big cell can eat it: no running.
    view = obs(cells=[[1, 1000, 1000, 60, 360], [2, 2000, 2000, 20, 40]], players=[[9, 1, 2060, 2000, 30, 90]])
    assert cellarena.nearest_threat(view) is None
    assert cellarena.heuristic_move(view)[1] == "Chasing a smaller cell."


def test_a_small_piece_from_an_earlier_split_does_not_block_a_split_kill():
    # The r 40 cell could eat our r 20 piece but not the r 70.7 halves a split makes.
    view = obs(cells=[[1, 1000, 1000, 100, 1000], [2, 1000, 1400, 20, 40]],
               players=[[9, 1, 1400, 1000, 50, 250], [8, 2, 1000, 1800, 40, 160]])
    assert cellarena.split_is_safe(view)
    assert cellarena.heuristic_move(view)[1] == cellarena.SPLIT_REASON


def test_prompt_has_nearby_relations_and_a_suggestion():
    provider, player = _player(answer())
    view = obs(players=[[9, 1, 1500, 1000, 20, 40], [8, 2, 1000, 1500, 100, 1000], [7, 3, 1000, 600, 41, 168]])
    player.choose_action(state(view), CTX)
    prompt = json.loads(provider.calls[0]["messages"][1]["content"])
    relations = {o["seat"]: o["relation"] for o in prompt["nearby"]}
    assert relations == {1: "you_can_eat_it", 2: "can_eat_you", 3: "similar_size"}
    assert [o["gap"] for o in prompt["nearby"]] == sorted(o["gap"] for o in prompt["nearby"])
    assert prompt["simple_rule_suggests"] == {"x": 2000, "y": 1000, "split": 0, "why": "Chasing a smaller cell."}
    assert not any("split_kill_possible" in o for o in prompt["nearby"])  # r 40: too small to split


def test_prompt_flags_split_kill_and_tells_the_model():
    provider, player = _player(answer())
    view = obs(cells=[[1, 1000, 1000, 100, 1000]], players=[[9, 1, 1500, 1000, 50, 250]])
    player.choose_action(state(view), CTX)
    system, user = (m["content"] for m in provider.calls[0]["messages"])
    assert "split_kill_possible" in system
    prompt = json.loads(user)
    assert prompt["nearby"][0]["split_kill_possible"] is True
    assert prompt["simple_rule_suggests"] == {"x": 1500, "y": 1000, "split": 1, "why": cellarena.SPLIT_REASON}


# -- the heuristic --------------------------------------------------------------------------


def test_heuristic_flees_a_bigger_cell():
    view = obs(players=[[9, 1, 1200, 1000, 80, 640]])
    action, why = cellarena.heuristic_move(view)
    assert action["move"]["x"] < 1000 and action["move"]["y"] == 1000
    assert "split" not in action and action["duration_ms"] == cellarena.MOVE_DURATION_MS
    assert why == "Fleeing a bigger cell."


def test_heuristic_flees_rather_than_split_attacks():
    # Prey in split range, but a bigger cell is closer still: flee.
    view = obs(cells=[[1, 1000, 1000, 100, 1000]],
               players=[[9, 1, 1500, 1000, 50, 250], [8, 2, 800, 1000, 130, 1690]])
    action, why = cellarena.heuristic_move(view)
    assert why == "Fleeing a bigger cell." and "split" not in action


def test_heuristic_chases_smaller_cell_before_food():
    view = obs(players=[[9, 1, 1600, 1000, 20, 40]])
    action, why = cellarena.heuristic_move(view)
    assert action == {"move": {"mode": "direction", "dx": 1.0, "dy": 0.0}, "duration_ms": cellarena.MOVE_DURATION_MS}
    assert why == "Chasing a smaller cell."


def test_heuristic_split_attacks_prey_in_reach():
    # r 100 splits into halves of r 70.7, which is >= 1.15 x 50; prey 400 away.
    view = obs(cells=[[1, 1000, 1000, 100, 1000]], players=[[9, 1, 1400, 1300, 50, 250]])
    action, why = cellarena.heuristic_move(view)
    assert action == {"move": {"mode": "point", "x": 1400, "y": 1300}, "split": 1,
                      "duration_ms": cellarena.MOVE_DURATION_MS}
    assert why == cellarena.SPLIT_REASON


@pytest.mark.parametrize("cells, prey, can_split", [
    ([[1, 1000, 1000, 100, 1000]], [9, 1, 1500, 1000, 70, 490], True),   # half (70.7) not 1.15x its 70
    ([[1, 1000, 1000, 100, 1000]], [9, 1, 2000, 1000, 50, 250], True),   # out of split range
    ([[1, 1000, 1000, 100, 1000]], [9, 1, 1500, 1000, 50, 250], False),  # can't split now
    ([[1, 1000, 1000, 55, 300]], [9, 1, 1200, 1000, 20, 40], True),      # too small to split
])
def test_heuristic_only_chases_when_a_split_would_not_eat(cells, prey, can_split):
    view = obs(cells=cells, players=[prey], can_split=can_split)
    assert cellarena.split_kill_targets(view) == []
    assert cellarena.heuristic_move(view)[1] == "Chasing a smaller cell."


def test_heuristic_does_not_split_near_a_cell_that_eats_halves():
    # The big cell is far enough not to be a threat to us whole (no flee),
    # but it could eat a half of us.
    view = obs(cells=[[1, 1000, 1000, 100, 1000]],
               players=[[9, 1, 1400, 1000, 50, 250], [8, 2, 1000, 1700, 90, 810]])
    assert cellarena.nearest_threat(view) is None
    action, why = cellarena.heuristic_move(view)
    assert "split" not in action and why == "Chasing a smaller cell."


def test_heuristic_ignores_equal_sized_cells():
    view = obs(players=[[9, 1, 1050, 1000, 42, 170]])
    assert cellarena.heuristic_move(view)[1] == "Heading for the most food nearby."


def test_heuristic_heads_for_a_food_cluster_not_the_nearest_pellet():
    # One pellet just west, a cluster of five a little further east.
    cluster = [[1300 + 20 * i, 1000 + 10 * i] for i in range(5)]
    action, why = cellarena.heuristic_move(obs(food=[[900, 1000]] + cluster))
    assert action["move"]["mode"] == "direction" and action["move"]["dx"] > 0.9
    assert action["duration_ms"] == cellarena.MOVE_DURATION_MS
    assert why == "Heading for the most food nearby."


def test_heuristic_follows_food_sectors_then_centre():
    south = [0, 0, 5, 0, 0, 0, 0, 0]
    action, _ = cellarena.heuristic_move(obs(food=[], sectors=south))
    assert action["move"] == {"mode": "direction", "dx": 0.0, "dy": 1.0}
    action, why = cellarena.heuristic_move(obs(food=[]))
    assert action["move"] == {"mode": "point", "x": 3500, "y": 3500}
    assert cellarena.heuristic_move(obs(cells=[])) is None


def zoned(shrink_in_ms, now=(0, 0, 7000, 7000), **kw):
    o = obs(**kw)
    o["zone"] = {"now": list(now), "final": [1400, 1400, 5600, 5600],
                 "shrink_in_ms": shrink_in_ms, "shrink_ends_in_ms": shrink_in_ms + 120_000}
    return o


def test_heuristic_gets_inside_the_closing_zone_in_time():
    # Our cell at (1000, 1000) is outside where the zone stops.
    action, why = cellarena.heuristic_move(zoned(20_000))
    assert why == cellarena.ZONE_REASON
    assert action["move"] == {"mode": "point", "x": 1820, "y": 1820}  # 10% inside the final edge
    # Long before it starts, or already inside final: play as usual.
    assert cellarena.heuristic_move(zoned(200_000))[1] != cellarena.ZONE_REASON
    inside = zoned(0, cells=[[1, 3000, 3000, 40, 160]], food=[[3100, 3000]])
    assert cellarena.heuristic_move(inside)[1] != cellarena.ZONE_REASON
    # A bigger cell close by still comes first.
    threat = zoned(0, players=[[9, 1, 1100, 1000, 120, 1440]])
    assert cellarena.heuristic_move(threat)[1] == cellarena.FLEE_REASON


def test_targets_are_kept_inside_the_zone_and_the_model_sees_it():
    o = zoned(0, now=(500, 500, 6500, 6500))
    assert cellarena._clamp_point(o, 100, 6900) == (500, 6500)
    assert cellarena._clamp_point(obs(), 100, 6900) == (100, 6900)  # no zone: the map
    prompt = json.loads(cellarena.build_user_prompt(payload(o), o))
    assert prompt["zone"]["final"] == [1400, 1400, 5600, 5600]
    assert "zone.final" in cellarena.build_system_prompt(CONFIG)


# -- the smoke agent's real-time fallback -----------------------------------------------------


def test_smoke_agent_sends_example_action_in_realtime():
    action = smoke_agent.choose_action(state(), CONFIG_CTX)
    assert action == EXAMPLE_ACTION
    action["move"]["x"] = 1  # a copy: the reference is left alone
    assert CONFIG["example_action"]["move"]["x"] == 3500


def test_smoke_agent_refuses_realtime_game_without_example():
    with pytest.raises(smoke_agent.SmokeAgentError, match="example_action"):
        smoke_agent.choose_action(state(), CTX)


# -- through the runner -----------------------------------------------------------------------


def test_runner_plays_cellarena_with_the_smoke_agent():
    game = RealtimeFakeGame(copy.deepcopy(CONFIG))
    accepted = {"session_id": "c", "status": "in_progress", "state_version": 101}
    game.queue_state(GameState.from_mcp_state(payload(version=100)), GameState.from_mcp_state(payload(version=125)))
    game.queue_state(terminal_state())
    game.queue_play_action(accepted, accepted).queue_result(result_dict())
    run_game(game, CTX, smoke_agent.create_agent(), sleep=lambda s: None)
    assert [c["action"] for c in game.play_action_calls] == [EXAMPLE_ACTION, EXAMPLE_ACTION]
    assert [c["state_version"] for c in game.play_action_calls] == [100, 125]


def test_runner_plays_cellarena_with_the_llm_agent():
    game = RealtimeFakeGame(copy.deepcopy(CONFIG))
    accepted = {"session_id": "c", "status": "in_progress", "state_version": 101}
    game.queue_state(GameState.from_mcp_state(payload(version=100)), terminal_state())
    game.queue_play_action(accepted).queue_result(result_dict())
    agent = LLMAgent(FakeProvider(answer()), log=lambda _: None)
    run_game(game, CTX, agent, sleep=lambda s: None)
    assert game.play_action_calls[0]["action"]["move"] == TO_MODEL_POINT
    assert game.play_action_calls[0]["reasoning_summary"] == "Going for food."
