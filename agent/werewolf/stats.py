"""Werewolf statistics: pure functions over ``WerewolfMemory``.

The model sees the result at every decision as a short "numbers" block
(``numbers_block``). Code only computes facts and rankings here; the model
still makes every choice.

Suspicion model: for each living player whose role we don't know, start
from the base rate (wolves left among the unknown players) in log-odds,
add the log of each likelihood ratio below that applies, then shift every
log-odds by the same amount so the probabilities (clipped to 0.02-0.95) sum
to the number of wolves hidden among them. The ratios are rough priors,
not fitted; tune them here.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from agent.werewolf.memory import SEER, VILLAGER, WOLF, WerewolfMemory

# -- tunable likelihood ratios ------------------------------------------------------------------
LR_VOTED_REVEALED_VILLAGER = 1.6  # per vote for a player later revealed as a villager (seer included)
LR_VOTED_REVEALED_WOLF = 0.6  # per vote for a player later revealed as a wolf
LR_DEFENDED_REVEALED_WOLF = 2.0  # per revealed wolf they defended
LR_ACCUSED_WOLF_BEFORE_REVEAL = 0.5  # per revealed wolf they accused before it was revealed
LR_NAMED_WOLF_BY_SOLE_SEER = 3.0  # named as a wolf by the only seer claimant
LR_NAMED_WOLF_BY_CONTESTED_SEER = 1.5  # named as a wolf by one of several seer claimants
LR_COUNTER_SEER_CLAIM = 1.8  # claims seer while another seer claim exists
LR_BANDWAGON_ON_VILLAGER = 1.3  # voted out a villager without having accused them that day
LR_SILENT_DAY = 1.1  # per silent discussion, day 2 onward

P_MIN, P_MAX = 0.02, 0.95
FLAT_SPREAD = 0.05  # suspicions this close together are "no evidence yet", not a ranking
STALL_LIMIT = 3  # days in a row with no elimination -> wolves win


# -- counts ------------------------------------------------------------------------------------


def default_wolves(n_players: int) -> int:
    """The platform default when the organizers set nothing (docs/skill-werewolf.md section 1)."""
    if n_players >= 16:
        return 4
    if n_players >= 12:
        return 3
    return 2


def starting_wolves(mem: WerewolfMemory) -> int:
    n = max(mem.n_players, len(mem.alive) + len(mem.dead))
    estimate = mem.wolves_override or default_wolves(n)
    if mem.role == WOLF:
        estimate = 1 + len(mem.allies | ({s for s, d in mem.dead.items() if d.role == WOLF} - {mem.me}))
    dead_wolves = sum(1 for d in mem.dead.values() if d.role == WOLF)
    known_living_wolves = sum(1 for s, r in mem.known_roles().items() if r == WOLF)
    return max(estimate, dead_wolves + known_living_wolves)


def wolves_left(mem: WerewolfMemory) -> int:
    return max(0, starting_wolves(mem) - sum(1 for d in mem.dead.values() if d.role == WOLF))


def mistakes_left(wolves: int, others: int) -> int:
    """Wrong day eliminations the village can still afford before parity.

    Simulated from the start of a day: each wrong elimination removes a
    non-wolf, then the night kill removes another. Returns how many wrong
    eliminations can happen while the village still has a day to vote.
    3 wolves vs 9 others -> 2; 2 wolves vs 5 others -> 1.
    """
    if wolves <= 0:
        return 99
    if wolves >= others:
        return 0
    afforded = 0
    while True:
        others -= 1  # a wrong elimination
        if wolves >= others:
            return afforded
        others -= 1  # the night kill
        if wolves >= others:
            return afforded
        afforded += 1


def stall_count(mem: WerewolfMemory) -> int:
    """Completed days in a row (most recent first) that eliminated nobody.

    A day on which someone resigned counts as an elimination (it resets the
    count, docs/skill-werewolf.md section 6).
    """
    resign_days = {d.day for d in mem.dead.values() if d.cause == "resigned"}
    count = 0
    for day in sorted(mem.vote_days, key=lambda d: d.day, reverse=True):
        if day.eliminated is not None or day.day in resign_days:
            break
        count += 1
    return count


# -- suspicion ---------------------------------------------------------------------------------


@dataclass
class Suspect:
    seat: int
    p: float
    reasons: list[str]
    known: bool = False  # certain (our own role knowledge or seer check), not an estimate


def _logit(p: float) -> float:
    p = min(max(p, 1e-6), 1 - 1e-6)
    return math.log(p / (1 - p))


def _sigmoid(x: float) -> float:
    if x >= 0:
        return 1 / (1 + math.exp(-x))
    e = math.exp(x)
    return e / (1 + e)


def scale_to_total(logodds: dict[int, float], total: float) -> dict[int, float]:
    """Shift every log-odds equally so the clipped probabilities sum to ``total``."""
    if not logodds:
        return {}
    n = len(logodds)
    if total <= 0:
        return {s: 0.0 for s in logodds}
    if total >= n:
        return {s: 1.0 for s in logodds}

    def summed(shift: float) -> float:
        return sum(min(P_MAX, max(P_MIN, _sigmoid(l + shift))) for l in logodds.values())

    lo, hi = -40.0, 40.0
    for _ in range(80):
        mid = (lo + hi) / 2
        if summed(mid) < total:
            lo = mid
        else:
            hi = mid
    shift = (lo + hi) / 2
    return {s: min(P_MAX, max(P_MIN, _sigmoid(l + shift))) for s, l in logodds.items()}


def _alive_for_discussion(mem: WerewolfMemory, seat: int, day: int) -> bool:
    death = mem.dead.get(seat)
    if death is None:
        return True
    if death.cause == "night_kill":
        return death.day > day  # killed the night before day `death.day`
    return death.day >= day


def _completed_discussion_days(mem: WerewolfMemory) -> list[int]:
    days = list(range(1, mem.day))
    if mem.sub_phase == "day_vote" and mem.phase == "moving":
        days.append(mem.day)
    return days


def suspicion(mem: WerewolfMemory, *, public: bool = False) -> list[Suspect]:
    """Suspicion of each living player, most suspicious first.

    ``public=False``: our own view (seer results and a wolf's knowledge are
    certain). ``public=True``: what an ordinary villager could infer from the
    public record (used to show a wolf how the village sees everyone,
    including itself).
    """
    known = {} if public else mem.known_roles()
    living = set(mem.alive)
    if not public and mem.me is not None:
        living.discard(mem.me)
    unknown = sorted(s for s in living if s not in known)
    hidden_wolves = wolves_left(mem) - sum(1 for s, r in known.items() if r == WOLF and s in living)
    if public:
        hidden_wolves = wolves_left_public(mem)

    seer_claimants = mem.unrefuted_seer_claimants()
    claims = mem.latest_claimed_results()
    contested = len(seer_claimants) > 1
    dead_role = {s: d.role for s, d in mem.dead.items()}
    discussion_days = _completed_discussion_days(mem)

    logodds: dict[int, float] = {}
    reasons: dict[int, list[tuple[float, str]]] = {}
    base = _logit(hidden_wolves / len(unknown)) if unknown and 0 < hidden_wolves < len(unknown) else 0.0
    for seat in unknown:
        factors: list[tuple[float, str]] = []
        for vd in mem.vote_days:
            target = vd.votes.get(seat)
            if target is None or target not in dead_role:
                continue
            if dead_role[target] in (VILLAGER, SEER):
                factors.append((LR_VOTED_REVEALED_VILLAGER, f"voted for revealed villager P{target}"))
                accused_that_day = any(d == vd.day and s == seat and t == target for d, s, t in mem.accusations)
                if vd.eliminated == target and not accused_that_day:
                    factors.append((LR_BANDWAGON_ON_VILLAGER, f"jumped on the vote that removed villager P{target}"))
            elif dead_role[target] == WOLF:
                factors.append((LR_VOTED_REVEALED_WOLF, f"voted for revealed wolf P{target}"))
        for wolf in {t for (_, s, t) in mem.defenses if s == seat and dead_role.get(t) == WOLF}:
            factors.append((LR_DEFENDED_REVEALED_WOLF, f"defended revealed wolf P{wolf}"))
        for wolf in {t for (d, s, t) in mem.accusations
                     if s == seat and dead_role.get(t) == WOLF and d <= mem.dead[t].day}:
            factors.append((LR_ACCUSED_WOLF_BEFORE_REVEAL, f"accused P{wolf} before they were revealed a wolf"))
        for claim in claims:
            if claim.target == seat and claim.result == WOLF and claim.speaker != seat \
                    and claim.speaker in seer_claimants:
                ratio = LR_NAMED_WOLF_BY_CONTESTED_SEER if contested else LR_NAMED_WOLF_BY_SOLE_SEER
                factors.append((ratio, f"named a wolf by seer claimant P{claim.speaker}"))
        if seat in seer_claimants and contested:
            factors.append((LR_COUNTER_SEER_CLAIM, "claims seer against another seer claim"))
        for day in discussion_days:
            if day >= 2 and _alive_for_discussion(mem, seat, day) and seat not in mem.chatters_on(day) \
                    and any(line.day == day for line in mem.transcript):
                factors.append((LR_SILENT_DAY, f"silent on day {day}"))
        logodds[seat] = base + sum(math.log(r) for r, _ in factors)
        reasons[seat] = factors

    probs = scale_to_total(logodds, hidden_wolves)
    out = [Suspect(s, p, [text for r, text in sorted(reasons[s], key=lambda f: -abs(math.log(f[0])))])
           for s, p in probs.items()]
    for seat, role in known.items():
        if seat in living:
            out.append(Suspect(seat, 1.0 if role == WOLF else 0.0,
                               ["your own seer check" if seat in mem.seer_results else "known"], known=True))
    # ties (e.g. everyone at the base rate on day 1) go in a seeded random order, never by seat
    return sorted(out, key=lambda x: (-round(x.p, 6), mem.tie(x.seat)))


def is_flat(suspects: list[Suspect]) -> bool:
    """True when the estimated suspicions are all within FLAT_SPREAD: no real evidence yet."""
    estimated = [s.p for s in suspects if not s.known]
    return len(estimated) < 2 or max(estimated) - min(estimated) <= FLAT_SPREAD


def no_evidence_text(suspects: list[Suspect]) -> str:
    estimated = [s.p for s in suspects if not s.known]
    rate = sum(estimated) / len(estimated) if estimated else 0.0
    return f"No evidence yet: everyone is at the base rate (~{rate:.0%})"


def suspects_text(suspects: list[Suspect], top: int = 3) -> str:
    """Top suspects, or the no-evidence line when the estimates are flat (known wolves always shown)."""
    if not is_flat(suspects):
        return "Top suspects: " + _format_suspects(suspects, top)
    known = [s for s in suspects if s.known and s.p >= 1.0]
    text = no_evidence_text(suspects)
    if known:
        text = "Known: " + _format_suspects(known, top) + "; others: " + text[0].lower() + text[1:]
    return text


def wolves_left_public(mem: WerewolfMemory) -> int:
    n = max(mem.n_players, len(mem.alive) + len(mem.dead))
    start = mem.wolves_override or default_wolves(n)
    return max(0, start - sum(1 for d in mem.dead.values() if d.role == WOLF))


def cleared_by_uncontested_seer(mem: WerewolfMemory) -> set[int]:
    """Players a single, uncontested seer claimant has called villager."""
    claimants = mem.unrefuted_seer_claimants()
    if len(claimants) != 1:
        return set()
    (claimant,) = claimants
    return {c.target for c in mem.latest_claimed_results() if c.speaker == claimant and c.result == VILLAGER}


# -- the numbers block ---------------------------------------------------------------------------


def numbers_block(mem: WerewolfMemory, *, top: int = 3) -> str:
    left = wolves_left(mem)
    stalls = stall_count(mem)
    parts = [
        f"Alive: {len(mem.alive)} of {max(mem.n_players, len(mem.alive) + len(mem.dead))}",
        f"Wolves left: {left}",
        f"Mistakes the village can still afford: {mistakes_left(left, len(mem.alive) - left)}",
        f"Stall days: {stalls} of {STALL_LIMIT} ({STALL_LIMIT - stalls} left before a wolf win)",
    ]
    if mem.role == WOLF:
        view = suspicion(mem, public=True)
        me = next((s for s in view if s.seat == mem.me), None)
        others = [s for s in view if s.seat != mem.me]
        seen = no_evidence_text(others) if is_flat(others) else _format_suspects(others, top)
        parts.append("How the village likely sees it: " + seen)
        if me is not None:
            parts.append(f"Suspicion on you: {me.p:.0%}")
    else:
        parts.append(suspects_text(suspicion(mem), top))
    return " | ".join(parts)


def _format_suspects(suspects: list[Suspect], top: int) -> str:
    shown = []
    for s in suspects[:top]:
        why = f" ({s.reasons[0]})" if s.reasons else ""
        shown.append(f"P{s.seat} {s.p:.0%}{why}")
    return ", ".join(shown) or "none"
