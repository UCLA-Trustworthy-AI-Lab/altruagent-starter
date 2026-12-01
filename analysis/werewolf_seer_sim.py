"""Monte Carlo: when should the seer reveal? (STATS 414 final project)

Simplified 12-player model: 3 wolves, 1 seer, 8 villagers; night 1 is peaceful.
- Day: if the seer has revealed and a known wolf is alive, the village eliminates
  it with probability p_believe; otherwise it eliminates a uniformly random
  living player who isn't confirmed innocent (cleared players and a revealed seer
  are safe).
- Night: wolves kill a revealed seer if there is one, else a random non-wolf.
  The seer checks one unchecked living player each night (night 1 included).
Wolves win at parity (wolves >= others). The stalling rule is ignored.

Usage: python analysis/werewolf_seer_sim.py [n_games]
"""
import random
import sys

STRATEGIES = {
    "never reveal": lambda found_wolf, day: False,
    "reveal on day 1 regardless": lambda found_wolf, day: True,
    "reveal once a wolf is found": lambda found_wolf, day: found_wolf,
    "reveal on wolf, or from day 2": lambda found_wolf, day: found_wolf or day >= 2,
}


def play(rule, p_believe, rng, n=12, n_wolves=3):
    wolves = set(range(n_wolves))
    seer = n_wolves
    alive = set(range(n))
    cleared, known_wolves = set(), set()
    revealed = False

    def check():
        options = sorted(alive - {seer} - cleared - known_wolves)
        if options:
            t = rng.choice(options)
            (known_wolves if t in wolves else cleared).add(t)

    check()  # night 1 (peaceful)
    day = 1
    while True:
        if seer in alive and not revealed:
            revealed = rule(bool(known_wolves & alive), day)
        targets = sorted(known_wolves & alive) if revealed else []
        if targets and rng.random() < p_believe:
            out = targets[0]
        else:
            safe = cleared | ({seer} if revealed else set())
            out = rng.choice(sorted(alive - safe))
        alive.discard(out)
        w = len(wolves & alive)
        if w == 0:
            return 1
        if w >= len(alive) - w:
            return 0
        victim = seer if (revealed and seer in alive) else rng.choice(sorted(alive - wolves))
        if seer in alive:
            check()  # the seer still gets tonight's check
        alive.discard(victim)
        w = len(wolves & alive)
        if w >= len(alive) - w:
            return 0
        day += 1


if __name__ == "__main__":
    n_games = int(sys.argv[1]) if len(sys.argv) > 1 else 200_000
    rng = random.Random(414)
    print(f"Village win rate, {n_games:,} simulated 12-player games")
    for name, rule in STRATEGIES.items():
        row = [sum(play(rule, pb, rng) for _ in range(n_games)) / n_games for pb in (1.0, 0.7)]
        print(f"  {name:32s} believed 100%: {row[0]:.3f}   believed 70%: {row[1]:.3f}")
