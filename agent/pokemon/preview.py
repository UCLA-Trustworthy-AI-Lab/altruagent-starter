"""Team Preview: a 6x6 matchup matrix and the best bring-4 options.

Pair value v(ours, theirs) = min(our best hit %, 100) - min(their best hit %, 100)
+ 10 if we are faster. A bring-4 option scores the mean over their six of our
best pair value, + 8 per team role covered, - 25 per type that 3 of the 4 are
weak to; options where all 4 share a weakness are dropped.
"""

from __future__ import annotations

from itertools import combinations

from agent.pokemon.calc import Mon, best_attack, effective_speed, roles, type_multiplier
from agent.pokemon.data import TYPES


def pair(ours: Mon, theirs: Mon) -> dict:
    deal = best_attack(ours, theirs)
    take = best_attack(theirs, ours)
    faster = effective_speed(ours) > effective_speed(theirs)
    value = min((deal[0] + deal[1]) / 2, 100) - min((take[0] + take[1]) / 2, 100) + (10 if faster else 0)
    return {"deal": deal, "take": take, "faster": faster, "value": value}


def matrix(ours: list[Mon], theirs: list[Mon]) -> list[str]:
    rows = []
    for u in ours:
        cells = []
        for t in theirs:
            p = pair(u, t)
            cells.append(f"vs {t.species}: deal {p['deal'][0]:.0f}-{p['deal'][1]:.0f}%, take "
                         f"{p['take'][0]:.0f}-{p['take'][1]:.0f}%, {'faster' if p['faster'] else 'slower'}")
        rows.append(f"{u.species}: " + "; ".join(cells))
    return rows


def _shared_weakness(team: list[Mon]) -> tuple[int, list[str]]:
    worst, types = 0, []
    for t in TYPES:
        weak = sum(1 for m in team if type_multiplier(t, m) > 1)
        if weak >= 3:
            types.append(t)
        worst = max(worst, weak)
    return worst, types


def suggest_leads(team: list[Mon], theirs: list[Mon]) -> list[Mon]:
    attack = {m.species: sum(pair(m, t)["deal"][1] for t in theirs) for m in team}
    by_attack = sorted(team, key=lambda m: -attack[m.species])
    for role in ("FAKE_OUT", "SPEED_CONTROL"):
        setters = [m for m in team if role in roles(m)]
        if setters:
            setter = setters[0]
            partner = next(m for m in by_attack if m is not setter)
            return [setter, partner]
    return by_attack[:2]


def bring_options(ours: list[Mon], theirs: list[Mon], top: int = 3) -> list[dict]:
    if len(ours) < 4:
        return []
    values = {(u.species, t.species): pair(u, t)["value"] for u in ours for t in theirs}
    options = []
    for combo in combinations(ours, 4):
        team = list(combo)
        worst, weak_types = _shared_weakness(team)
        if worst == 4:
            continue  # never bring four with a common weakness
        coverage = sum(max(values[(u.species, t.species)] for u in team) for t in theirs) / max(1, len(theirs))
        team_roles = set().union(*(roles(m) for m in team))
        score = coverage + 8 * len(team_roles) - 25 * len(weak_types)
        leads = suggest_leads(team, theirs) if theirs else team[:2]
        options.append({"bring": [m.species for m in team], "leads": [m.species for m in leads], "score": round(score, 1),
                        "roles": sorted(team_roles), "shared_weakness": weak_types})
    return sorted(options, key=lambda o: -o["score"])[:top]
