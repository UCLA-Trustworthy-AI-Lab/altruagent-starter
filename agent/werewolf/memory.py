"""Per-game Werewolf memory, updated from every state the runtime shows us.

Everything here is parsed from what the server sends (docs/skill-werewolf.md):

- the text ``observation``: our role, our fellow wolves, our seer results;
- ``game_state`` (keyed by display name): alive, dead with revealed role and
  cause, ``vote_history``; ``players`` maps names to seats;
- ``new_messages``: the discussion. It resets at every phase change, so we
  keep our own transcript, by day.

From the transcript we also extract, per speaker: seer claims, claimed
results ("Player7 is a wolf"), accusations and defenses. Other players'
messages are untrusted game talk: they are only pattern-matched, never
followed.
"""

from __future__ import annotations

import random
import re
from dataclasses import dataclass, field

WOLF, SEER, VILLAGER = "wolf", "seer", "villager"

_ROLE_WORDS = {"wolf": WOLF, "werewolf": WOLF, "seer": SEER, "villager": VILLAGER}
_SEAT = r"(?:player|p|seat)\s*#?\s*(\d{1,2})\b"
_SEAT_RE = re.compile(_SEAT, re.I)
_SEER_CLAIM_RE = re.compile(
    r"\b(?:i\s*am|i'm|im)\s+(?:the\s+|a\s+|your\s+)?seer\b|\bseer\s+here\b|\bas\s+(?:the\s+)?seer\b"
    r"|\bi\s+(?:checked|investigated|inspected|scanned)\b|\bmy\s+(?:checks?|results?|investigations?)\b",
    re.I,
)
_RESULT_RE = re.compile(
    _SEAT + r"\s*(?:is|was|=|:|->|came back|checked)\s*(?:a\s+|an\s+|the\s+)?"
    r"(wolf|werewolf|villager|innocent|clear(?:ed)?|good|town)\b",
    re.I,
)
_NEGATION_RE = re.compile(r"\b(?:not|isn't|isnt|never|no)\s+(?:a\s+)?(?:wolf|werewolf|sus)", re.I)
_ACCUSE_WORDS = re.compile(r"\b(?:wolf|werewolf|sus|suspicious|lying|liar|lie|vote|eliminate|scum|fake|shady)\b", re.I)
_DEFEND_WORDS = re.compile(r"\b(?:trust|innocent|clear|cleared|villager|town|good|defend|believe)\b", re.I)


@dataclass
class Death:
    role: str
    cause: str  # night_kill | vote | resigned
    day: int


@dataclass
class VoteDay:
    day: int
    votes: dict[int, int | None]  # voter seat -> target seat (None = abstain)
    eliminated: int | None


@dataclass
class ChatLine:
    seq: int
    day: int
    sender: int
    recipients: list[int]
    content: str


@dataclass
class ClaimedResult:
    speaker: int
    day: int
    target: int
    result: str  # wolf | villager


@dataclass
class WerewolfMemory:
    me: int | None = None
    n_players: int = 0
    names: dict[str, int] = field(default_factory=dict)  # display name -> seat
    role: str | None = None
    allies: set[int] = field(default_factory=set)
    seer_results: dict[int, str] = field(default_factory=dict)  # seat -> wolf | villager
    seer_result_night: dict[int, int] = field(default_factory=dict)
    alive: set[int] = field(default_factory=set)
    dead: dict[int, Death] = field(default_factory=dict)
    vote_days: list[VoteDay] = field(default_factory=list)
    day: int = 1
    sub_phase: str | None = None  # night_wolf | night_seer | day_vote
    phase: str | None = None  # messaging | moving
    transcript: list[ChatLine] = field(default_factory=list)
    seen_seqs: set[int] = field(default_factory=set)
    seer_claims: dict[int, int] = field(default_factory=dict)  # speaker -> first day claimed
    claimed_results: list[ClaimedResult] = field(default_factory=list)
    accusations: list[tuple[int, int, int]] = field(default_factory=list)  # (day, speaker, target)
    defenses: list[tuple[int, int, int]] = field(default_factory=list)
    eliminated_me: bool = False
    wolves_override: int | None = None  # set only when the state tells us the wolf count
    seed: int = 0  # per-match random seed (set by the strategy from the session id)
    _ties: dict[int, float] = field(default_factory=dict, repr=False)

    def tie(self, seat: int) -> float:
        """A per-match random tie-break key for ``seat`` (seeded, stable within the match).

        Equal suspicion is ordered by this, never by seat number, so low seats
        aren't always named first.
        """
        if seat not in self._ties:
            self._ties[seat] = random.Random(f"{self.seed}:{seat}").random()
        return self._ties[seat]

    # -- derived -------------------------------------------------------------------------------

    @property
    def my_claimed(self) -> bool:
        return self.me is not None and self.me in self.seer_claims

    def living_others(self) -> set[int]:
        return self.alive - ({self.me} if self.me is not None else set())

    def known_roles(self) -> dict[int, str]:
        """Roles we are sure of for LIVING players (private info included)."""
        known: dict[int, str] = {}
        if self.me is not None and self.role:
            known[self.me] = self.role
        if self.role == WOLF:
            for seat in self.alive:
                known[seat] = WOLF if seat in self.allies or seat == self.me else VILLAGER
        for seat, result in self.seer_results.items():
            known[seat] = result
        return {s: r for s, r in known.items() if s in self.alive}

    def chatters_on(self, day: int) -> set[int]:
        return {line.sender for line in self.transcript if line.day == day}

    def lines_on(self, day: int) -> list[ChatLine]:
        return [line for line in self.transcript if line.day == day]

    def unrefuted_seer_claimants(self) -> set[int]:
        """Keep living claimants and dead seers; a revealed non-seer is disproven."""
        return {s for s in self.seer_claims if s not in self.dead or self.dead[s].role == SEER}

    def latest_claimed_results(self) -> list[ClaimedResult]:
        """One current verdict per speaker/target; later corrections supersede earlier claims.

        The original claims and transcript remain available for auditing, but
        repeating a result (even on another day) supplies no additional evidence.
        """
        latest: dict[tuple[int, int], ClaimedResult] = {}
        for claim in self.claimed_results:
            latest[claim.speaker, claim.target] = claim
        return list(latest.values())

    # -- update --------------------------------------------------------------------------------

    def observe(self, raw: dict, observation: str | None) -> None:
        players = raw.get("players")
        if isinstance(players, list):
            for p in players:
                if isinstance(p, dict) and isinstance(p.get("position"), int):
                    if isinstance(p.get("name"), str):
                        self.names[p["name"]] = p["position"]
            self.n_players = max(self.n_players, len([p for p in players if isinstance(p, dict)]))
        if isinstance(raw.get("your_position"), int):
            self.me = raw["your_position"]
        self.phase = raw.get("phase") or self.phase
        self.eliminated_me = bool(raw.get("eliminated"))
        self._parse_game_state(raw.get("game_state"))  # first: sets the day new seer results belong to
        self._parse_observation(observation or "")
        self._parse_messages(raw.get("new_messages"))

    def _seat_of(self, name: object) -> int | None:
        if not isinstance(name, str):
            return None
        if name in self.names:
            return self.names[name]
        match = re.fullmatch(r"Player(\d+)", name)
        return int(match.group(1)) if match else None

    def _parse_observation(self, text: str) -> None:
        role = re.search(r"Your role:\s*([A-Za-z]+)", text)
        if role:
            self.role = _ROLE_WORDS.get(role.group(1).lower(), self.role)
        allies = re.search(r"Your fellow wolves:\s*([^\n]*)", text)
        if allies:
            self.allies = {int(s) for s in re.findall(r"Player(\d+)", allies.group(1))}
        results = re.search(r"Your investigations:\s*([^\n]*)", text)
        if results:
            for seat, result in re.findall(r"Player(\d+)\s+is\s+(wolf|villager)", results.group(1), re.I):
                seat = int(seat)
                if seat not in self.seer_results:
                    self.seer_result_night[seat] = self.day
                self.seer_results[seat] = result.lower()

    def _parse_game_state(self, gs: object) -> None:
        if not isinstance(gs, dict):
            return
        if isinstance(gs.get("day"), int):
            self.day = gs["day"]
        self.sub_phase = gs.get("phase")
        alive = gs.get("alive")
        if isinstance(alive, list):
            seats = {self._seat_of(n) for n in alive} - {None}
            if seats or not alive:
                self.alive = seats  # type: ignore[assignment]
        for entry in gs.get("dead") or []:
            if not isinstance(entry, dict):
                continue
            seat = self._seat_of(entry.get("player"))
            if seat is None:
                continue
            role = _ROLE_WORDS.get(str(entry.get("role", "")).lower(), str(entry.get("role", "")).lower())
            self.dead[seat] = Death(role=role, cause=str(entry.get("cause", "")), day=int(entry.get("day") or 0))
            self.alive.discard(seat)
        days: list[VoteDay] = []
        for entry in gs.get("vote_history") or []:
            if not isinstance(entry, dict) or not isinstance(entry.get("votes"), dict):
                continue
            votes: dict[int, int | None] = {}
            for voter, target in entry["votes"].items():
                v = self._seat_of(voter)
                if v is None:
                    continue
                votes[v] = None if target == "abstain" else self._seat_of(target)
            days.append(VoteDay(day=int(entry.get("day") or 0), votes=votes,
                                eliminated=self._seat_of(entry.get("eliminated"))))
        if days:
            self.vote_days = sorted(days, key=lambda d: d.day)

    def _parse_messages(self, messages: object) -> None:
        if not isinstance(messages, list):
            return
        for m in messages:
            if not isinstance(m, dict):
                continue
            seq = m.get("seq", m.get("index"))
            if not isinstance(seq, int) or seq in self.seen_seqs:
                continue
            self.seen_seqs.add(seq)
            if m.get("type", "chat") != "chat" or not isinstance(m.get("sender"), int):
                continue
            content = str(m.get("content") or "")[:1024]
            line = ChatLine(seq=seq, day=self.day, sender=m["sender"],
                            recipients=[r for r in m.get("recipients") or [] if isinstance(r, int)], content=content)
            self.transcript.append(line)
            self._extract(line)

    def _extract(self, line: ChatLine) -> None:
        speaker, text = line.sender, line.content
        if _SEER_CLAIM_RE.search(text) and line.recipients == []:
            self.seer_claims.setdefault(speaker, line.day)
        if speaker in self.seer_claims:
            for seat, result in _RESULT_RE.findall(text):
                seat = int(seat)
                if seat == speaker:
                    continue
                verdict = WOLF if result.lower() in ("wolf", "werewolf") else VILLAGER
                self.claimed_results.append(ClaimedResult(speaker, line.day, seat, verdict))
        for sentence in re.split(r"[.!?;\n]+", text):
            seats = {int(s) for s in _SEAT_RE.findall(sentence)} - {speaker}
            if not seats:
                continue
            negated = bool(_NEGATION_RE.search(sentence))
            accuse = bool(_ACCUSE_WORDS.search(sentence)) and not negated
            defend = negated or (bool(_DEFEND_WORDS.search(sentence)) and not accuse)
            for seat in seats:
                if accuse:
                    self.accusations.append((line.day, speaker, seat))
                elif defend:
                    self.defenses.append((line.day, speaker, seat))
