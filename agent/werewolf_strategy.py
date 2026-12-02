"""Werewolf strategy: OWNED BY THE WEREWOLF TEAMMATE.

Plugs into agent/team_agent.py through the hooks in agent/strategy_base.py.
The model makes every choice; code keeps memory, computes numbers, ranks
options and vetoes clearly self-harmful votes.

- ``observe``: per-game memory (agent/werewolf/memory.py).
- ``system_prompt``: a role-specific prompt (agent/werewolf/prompts.py).
- ``prompt_context``: the "numbers" block (agent/werewolf/stats.py), a ranked
  list for the current decision, and directives (seer CLAIM NOW, wolf
  COUNTER-CLAIM NOW, the night target agreed with allies).
- ``override_message``: wolves send ONE templated private message per living
  ally per discussion proposing tonight's target ("Tonight: Player5?"). The
  model still chooses the actual kill at night.
- ``review_message``: blocks a model-written chat that would leak (a wolf
  hinting at allies, vouching for an ally, or revealing its role; the seer
  mentioning seer information before the reveal rule says to claim). The
  team agent then regenerates it once; ``safe_message`` is the last resort.
  Code-written private wolf coordination is exempt.
- ``review_action``: vetoes (a villager/seer abstaining; the seer not voting a
  known living wolf; a wolf voting an ally outside the bus condition; a vote
  for a player cleared by an uncontested seer claim), a better choice when the
  model gave no answer (FALLBACK), and a scrub of ``reasoning_summary`` so it
  never leaks our role, allies or unclaimed seer results.

Discussion messages are capped at 40 words / 280 characters by the LLM agent
(examples/llm_agent.py), and at most two model messages per window.
"""

from __future__ import annotations

import math
import random
import re
import zlib
from typing import Any, Callable

from agent.strategy_base import GameStrategy
from agent.werewolf import prompts
from agent.werewolf.memory import (
    _ACCUSE_WORDS,
    _DEFEND_WORDS,
    _NEGATION_RE,
    _SEAT_RE,
    SEER,
    VILLAGER,
    WOLF,
    WerewolfMemory,
)
from agent.werewolf.stats import (
    cleared_by_uncontested_seer,
    is_flat,
    mistakes_left,
    no_evidence_text,
    numbers_block,
    suspicion,
    wolves_left,
)
from altruagent import DecisionContext, GameState, LegalAction, SendMessage, WithReasoning

MESSAGE_WORD_CAP = 40
MESSAGE_CHAR_CAP = 280
NEUTRAL_REASON = {
    "day_vote": "Voting on the public record and today's discussion.",
    "night_wolf": "Night action.",
    "night_seer": "Night action.",
}
SAFE_LINE = "Still weighing today's votes. I'll go with the strongest evidence."
_WOLF_ALLY_HINT_RE = re.compile(
    r"\bpartners?\b|\bfellow\s+(?:were)?wol(?:f|ves)\b|\bwe\s+(?:were)?wolves\b|\bus\s+(?:were)?wolves\b"
    r"|\bmy\s+(?:were)?wol(?:f|ves)\b|\bour\s+(?:pack|kill|night|target)\b|\bmy\s+pack\b"
    r"|\btonight\s+we\b|\bwe\s+(?:should\s+|will\s+)?kill\b|\bmy\s+ally\b|\bour\s+allies\b"
)
_SELF_WOLF_RE = re.compile(r"\b(?:i\s*am|i'm|im)\s+(?:a\s+|the\s+)?(?:were)?wolf\b|\bas\s+a\s+(?:were)?wolf\b")
_SEER_TALK_RE = re.compile(r"\bseer\b|investigat|\bchecked\b|\bmy\s+(?:checks?|results?|visions?)\b|\binspected\b")
_AGREED_RE = re.compile(r"\bagreed:\s*(?:player|p)\s*(\d{1,2})\b", re.I)
NIGHT_REASON = "Night action."
_TONIGHT_RE = re.compile(r"\b(?:tonight|target|kill|agreed)\b[^0-9]{0,20}(?:player|p)\s*(\d{1,2})", re.I)


# Robotic chat: talk about the strategy block instead of what players can see. Sentences with
# these are cut by ``rewrite_message``; if nothing useful is left, a light question replaces it.
_ROBOTIC_RE = re.compile(
    r"\bsuspicion\s+(?:lists?|scores?|levels?|values?|ratings?)\b|\b(?:high|higher|highest|low|lowest|top)\s+suspicion\b"
    r"|\btop\s+suspects?\b|\bsuspects?\s+lists?\b|\brank(?:s|ed|ing|ings)?\b|\d+(?:\.\d+)?\s*%|\bper\s?cent(?:age)?s?\b"
    r"|\bstrateg(?:y|ies|ic)\b|\bnumbers?\b|\bflagged\b|\bbase\s+rate\b|\bprobabilit(?:y|ies)\b",
    re.I,
)
_LIGHT_LINES = [
    "P{x}, who are you leaning toward so far, and why?",
    "Nothing solid from me yet. P{x}, what was your first read today?",
    "P{x}, what would change your mind about today's vote?",
    "Quiet start so far. P{x}, has anything stood out to you?",
    "I want to hear more before I vote. P{x}, what's your take?",
    "P{x}, if you had to vote right now, who and why?",
]
_DAY1_ANGLES = [
    "Ask P{x} one specific question, e.g. who they would vote for right now and why.",
    "Make one light observation about something visible so far (who spoke first, who hasn't spoken), then ask P{x} for their read.",
    "React briefly, in your own words, to one thing someone has said so far.",
    "Ask P{x} how they think the village should decide today's vote.",
    "Say you have nothing solid yet and ask P{x} what they noticed.",
    "Ask P{x} what kind of behaviour would make them suspicious today.",
]


def cap_words(text: str, words: int = MESSAGE_WORD_CAP, chars: int = MESSAGE_CHAR_CAP) -> str:
    """Trim a chat message to the word and character caps."""
    return " ".join(str(text).split()[:words])[:chars].strip()


def _seat(action: LegalAction) -> int | None:
    """The seat a Werewolf action points at; None for Abstain."""
    if (action.label or "").strip().lower() == "abstain":
        return None
    try:
        return int(action.action_id)
    except (TypeError, ValueError):
        return None


class WerewolfStrategy(GameStrategy):
    name = "werewolf"

    def __init__(self, log: Callable[[str], None] = print) -> None:
        self.mem = WerewolfMemory()
        self.vetoes: list[str] = []
        self._coordination_sent: set[tuple[int, int]] = set()  # (day, ally seat)
        self._agreed_sent: dict[int, int] = {}  # day -> target of an "Agreed: PlayerN." we sent
        self._log = log
        self.events: list[str] = []
        self._seeded = False
        self.rng = random.Random(0)

    # -- hooks -------------------------------------------------------------------------------

    def observe(self, state: GameState, context: DecisionContext) -> None:
        if self.mem.me is None and context.seat_position is not None:
            self.mem.me = context.seat_position
        if not self._seeded:
            # one seed per match (and seat, so our own seats at one table differ): random tie-breaks
            self.mem.seed = zlib.crc32(f"{context.session_id}:{context.seat_position}".encode())
            self.rng = random.Random(self.mem.seed)
            self._seeded = True
        observation = state.observation if isinstance(state.observation, str) else str(state.observation or "")
        self.mem.observe(state.raw, observation)

    def system_prompt(self, context: DecisionContext) -> str | None:
        return prompts.system_prompt(self.mem.role)

    def prompt_context(self, state: GameState, context: DecisionContext, decision_kind: str) -> dict:
        mem = self.mem
        out: dict[str, Any] = {"numbers": numbers_block(mem)}
        if mem.role == SEER and mem.seer_results:
            out["your_seer_results"] = self._results_text()
        claims = self._claims_summary()
        if claims:
            out["seer_claims"] = claims
        cleared = sorted(cleared_by_uncontested_seer(mem) & mem.alive)
        if cleared:
            out["cleared_by_uncontested_seer"] = [f"P{s}" for s in cleared]

        if decision_kind == "message":
            today = sorted({(s, t) for d, s, t in mem.accusations if d == mem.day})
            if today:
                out["accusations_today"] = [f"P{s}->P{t}" for s, t in today][:20]
            directive = self.seer_directive() or self.wolf_counterclaim_directive() or self.day1_directive()
            if directive:
                out["directive"] = directive
        elif mem.sub_phase == "night_seer":
            out["investigate_ranking"] = self._investigate_ranking()
        elif mem.sub_phase == "night_wolf":
            out["kill_ranking"] = [f"P{s}: {why}" for s, why in self.wolf_kill_ranking()[:5]]
            settled = self.agreed_with_allies()
            if settled is not None and self._legal_seat(state.legal_actions, settled) is not None:
                # first in the block, so the model reads it before anything else
                out = {"agreed_with_allies": f"Agreed with allies: Player{settled} (ties go to the lower seat, "
                                             "so stick to it)", **out}
            else:
                agreed = self.agreed_target()
                if agreed is not None:
                    out["agreed_target"] = f"P{agreed} (proposed in your private chat; pick it so the votes don't split)"
        elif mem.sub_phase == "day_vote":
            out["vote_ranking"] = self._vote_ranking_text()
            if mem.role == SEER:
                known = self.known_living_wolves()
                if known:
                    out["directive"] = f"Vote P{min(known)}: your own check says wolf."
        return out

    def override_message(self, state: GameState, context: DecisionContext) -> Any | None:
        """Wolves: one templated private proposal per living ally per discussion."""
        mem = self.mem
        if mem.role != WOLF or mem.eliminated_me or mem.phase != "messaging":
            return None
        for ally in sorted(mem.allies & mem.alive):
            if (mem.day, ally) in self._coordination_sent:
                continue
            self._coordination_sent.add((mem.day, ally))
            proposed = self._proposals(mem.day)
            earlier = {p: t for p, t in proposed.items() if p != mem.me and (mem.me is None or p < mem.me)}
            if earlier:
                target = earlier[min(earlier)]
                text = f"Agreed: Player{target}."
                self._agreed_sent[mem.day] = target
            else:
                ranking = self.wolf_kill_ranking()
                if not ranking:
                    continue
                target = ranking[0][0]
                text = f"Tonight: Player{target}?"
            return SendMessage(cap_words(text), [ally])
        return None

    def review_action(self, value: Any, state: GameState, context: DecisionContext) -> Any:
        action = value.action if isinstance(value, WithReasoning) else value
        reason = value.reasoning_summary if isinstance(value, WithReasoning) else None
        if not isinstance(action, LegalAction):
            return value
        is_fallback = bool(reason) and reason.startswith("Fallback")
        replacement, why = self._agreed_kill_veto(action, state.legal_actions)
        if replacement is None:
            replacement, why = self._veto(action, state.legal_actions, is_fallback)
        if replacement is not None and replacement is not action:
            self.vetoes.append(why)
            self.events.append(f"VETO: {why}")
            self._log(f"[werewolf] VETO: {why} -> {replacement.label}")
            action, reason = replacement, NEUTRAL_REASON.get(self.mem.sub_phase or "", "Playing on.")
        if self.mem.sub_phase in ("night_wolf", "night_seer"):
            return WithReasoning(action, NIGHT_REASON)  # night actions never explain themselves
        return WithReasoning(action, self.scrub_reasoning(reason))

    def _agreed_kill_veto(self, action: LegalAction, legal: list[LegalAction]) -> tuple[LegalAction | None, str]:
        """Night kill: replace a different target with the one agreed with allies, while it's legal."""
        if self.mem.role != WOLF or self.mem.sub_phase != "night_wolf":
            return None, ""
        settled = self.agreed_with_allies()
        agreed_action = self._legal_seat(legal, settled) if settled is not None else None
        if agreed_action is None or _seat(action) == settled:
            return None, ""
        return agreed_action, f"wolf kill must be P{settled}, agreed with allies (model picked {action.label})"

    @staticmethod
    def _legal_seat(legal: list[LegalAction], seat: int) -> LegalAction | None:
        return next((a for a in legal if _seat(a) == seat), None)

    def review_message(self, message: Any, state: GameState, context: DecisionContext) -> str | None:
        recipients = getattr(message, "recipients", None) or []
        if self.mem.role == WOLF and recipients and set(recipients) <= self.mem.allies:
            return None  # a private word with an ally can mention the pack
        content = getattr(message, "content", "") or ""
        return self.message_leak_reason(content) or self.day1_crowd_reason(content)

    def rewrite_message(self, message: Any, state: GameState, context: DecisionContext) -> Any | None:
        """Cut robotic sentences (suspicion lists, rankings, percentages, "strategy", "numbers",
        "flagged") from a public chat. Returns the rewritten ``SendMessage``, or None to keep it."""
        recipients = list(getattr(message, "recipients", None) or [])
        if recipients and self.mem.role == WOLF and set(recipients) <= self.mem.allies:
            return None  # wolf-to-ally coordination is the only private chat
        content = getattr(message, "content", "") or ""
        if recipients:
            self.events.append(f"MESSAGE_BROADCAST: private recipients {recipients} rewritten to everyone")
            self._log(f"[werewolf] private chat to {recipients} rewritten as a broadcast")
            recipients = []
            if not _ROBOTIC_RE.search(content):
                return SendMessage(content, [])
        if not _ROBOTIC_RE.search(content):
            return None
        kept = [part for part in re.split(r"(?<=[.!?])\s+", content.strip()) if part and not _ROBOTIC_RE.search(part)]
        text = " ".join(kept).strip()
        if len(text.split()) < 4 or not re.search(r"[A-Za-z]", text):
            text = self.light_line()
        self.events.append("MESSAGE_REWRITTEN: robotic wording")
        self._log(f"[werewolf] robotic chat rewritten: {content!r} -> {text!r}")
        return SendMessage(cap_words(text), recipients)

    def _someone(self) -> int | None:
        """A random living player to address (not us, not an ally)."""
        mem = self.mem
        pool = sorted(mem.alive - {mem.me} - mem.allies) or sorted(mem.alive - {mem.me})
        return self.rng.choice(pool) if pool else None

    def light_line(self) -> str:
        x = self._someone()
        if x is None:
            return SAFE_LINE
        return self.rng.choice(_LIGHT_LINES).format(x=x)

    def _day1_open(self) -> bool:
        """Day 1 with no seer claim on the table and nothing for us to claim."""
        mem = self.mem
        return mem.day <= 1 and not mem.seer_claims and not mem.claimed_results \
            and not self.seer_trigger() and not self.wolf_counterclaim_directive()

    def day1_directive(self) -> str | None:
        if not self._day1_open():
            return None
        x = self._someone()
        angle = self.rng.choice(_DAY1_ANGLES).format(x=x if x is not None else "someone")
        return (f"Day 1, no evidence yet. {angle} One short message; name at most one or two players; "
                "vary your wording; no lists.")

    def day1_crowd_reason(self, text: str) -> str | None:
        if not self._day1_open():
            return None
        seats = {int(s) for s in _SEAT_RE.findall(text)}
        if len(seats) >= 3:
            return "it names three or more players at once on day 1; ask one player one question instead"

    def safe_message(self, state: GameState, context: DecisionContext) -> Any | None:
        mem = self.mem
        spoke = any(line.sender == mem.me and line.day == mem.day and not line.recipients for line in mem.transcript)
        return None if spoke else SendMessage(SAFE_LINE)

    def drain_events(self) -> list[str]:
        events, self.events = self.events, []
        return events

    def message_leak_reason(self, text: str) -> str | None:
        """Why a chat must not be sent, or None. Same spirit as the reasoning_summary scrub."""
        mem = self.mem
        low = text.lower()
        if mem.role == WOLF:
            if _WOLF_ALLY_HINT_RE.search(low):
                return "it hints that you have wolf allies"
            if _SELF_WOLF_RE.search(low):
                return "it reveals that you are a wolf"
            for sentence in re.split(r"[.!?;\n]+", low):
                seats = {int(s) for s in _SEAT_RE.findall(sentence)} & mem.allies
                if not seats:
                    continue
                negated = bool(_NEGATION_RE.search(sentence))
                accuses = bool(_ACCUSE_WORDS.search(sentence)) and not negated
                if negated or (_DEFEND_WORDS.search(sentence) and not accuses) or "vouch" in sentence:
                    return f"it vouches for Player{min(seats)}, your ally, which can expose you both"
        if mem.role == SEER and not mem.my_claimed and self.seer_trigger() is None:
            if _SEER_TALK_RE.search(low):
                return "it mentions seer information, and the reveal rule does not say to claim yet"
            for seat in mem.seer_results:
                if re.search(rf"\b(?:player|p)\s*{seat}\b[^.]{{0,20}}\b(?:is|was)\b[^.]{{0,8}}\b(?:wolf|villager|innocent)", low):
                    return "it gives away a private seer result before you claim"
        return None

    # -- seer -------------------------------------------------------------------------------

    def known_living_wolves(self) -> set[int]:
        return {s for s, r in self.mem.seer_results.items() if r == WOLF and s in self.mem.alive}

    def seer_trigger(self) -> str | None:
        """Which reveal rule fires now: 'a' wolf found, 'b' counter-claim, 'c' endgame; None."""
        mem = self.mem
        if mem.role != SEER or mem.me not in mem.alive or mem.my_claimed:
            return None
        if any(s != mem.me for s in mem.unrefuted_seer_claimants()):
            return "b"
        if self.known_living_wolves():
            return "a"
        left = wolves_left(mem)
        if len(mem.alive) <= 6 or mistakes_left(left, len(mem.alive) - left) <= 1:
            return "c"
        return None

    def claim_message(self) -> str:
        wolves = sorted(self.known_living_wolves())
        text = f"I am the seer. {self._results_text()}."
        if wolves:
            text += f" Vote Player{wolves[0]}."
        return cap_words(text)

    def seer_directive(self) -> str | None:
        mem = self.mem
        trigger = self.seer_trigger()
        if trigger:
            why = {"a": "you found a wolf", "b": "someone else claims seer", "c": "the endgame is near"}[trigger]
            return f"CLAIM NOW (rule {trigger}: {why}). Send this to everyone: \"{self.claim_message()}\""
        if mem.role == SEER and mem.my_claimed and mem.seer_results:
            return f"You already claimed seer. Share any new result: {self._results_text()}."
        return None

    def _results_text(self) -> str:
        mem = self.mem
        items = sorted(mem.seer_results.items(), key=lambda kv: (mem.seer_result_night.get(kv[0], 0), kv[0]))
        return ", ".join(f"Night {mem.seer_result_night.get(s, '?')}: Player{s} is {r}" for s, r in items)

    def _investigate_rows(self):
        """Unchecked players: suspicion (ignored when flat), then influence (messages + accusations
        made), then a seeded random tie-break. Never defaults to the lowest seat."""
        mem = self.mem
        talk = {s: sum(1 for line in mem.transcript if line.sender == s) for s in mem.alive}
        pushes = {s: sum(1 for _, speaker, _ in mem.accusations if speaker == s) for s in mem.alive}
        rows = [s for s in suspicion(mem) if s.seat not in mem.seer_results and s.seat != mem.me]
        flat = is_flat(rows)
        rows.sort(key=lambda s: (0.0 if flat else -round(s.p, 2),
                                 -(talk.get(s.seat, 0) + pushes.get(s.seat, 0)), mem.tie(s.seat)))
        return rows, talk

    def _investigate_ranking(self) -> list[str]:
        rows, talk = self._investigate_rows()
        if is_flat(rows):  # no evidence: order by influence (random among equals), no fake ranking by suspicion
            return [no_evidence_text(rows) + "; these talk or push votes most"] + \
                [f"P{s.seat}, {talk.get(s.seat, 0)} messages" for s in rows[:5]]
        return [f"P{s.seat} {s.p:.0%}, {talk.get(s.seat, 0)} messages" + (f" ({s.reasons[0]})" if s.reasons else "")
                for s in rows[:5]]

    # -- wolf -------------------------------------------------------------------------------

    def _wolves(self) -> set[int]:
        return self.mem.allies | ({self.mem.me} if self.mem.me is not None else set())

    def wolf_kill_ranking(self) -> list[tuple[int, str]]:
        """Living non-wolves: (1) seer claimants, (2) accusers of wolves, (3) most trusted."""
        mem = self.mem
        wolves = self._wolves()
        targets = sorted(mem.alive - wolves)
        if not targets:
            return []
        public = {s.seat: s.p for s in suspicion(mem, public=True)}
        accusing = {t: sum(1 for d, s, w in mem.accusations if s == t and w in wolves and d >= mem.day - 1)
                    for t in targets}
        talk = {t: sum(1 for line in mem.transcript if line.sender == t) for t in targets}

        def key(t: int):
            if t in mem.seer_claims:
                return (0, 0, 0, mem.tie(t))
            if accusing[t]:
                return (1, -accusing[t], 0, mem.tie(t))
            return (2, round(public.get(t, 0.5), 6), -talk[t], mem.tie(t))

        ranked = sorted(targets, key=key)
        reasons = []
        for t in ranked:
            if t in mem.seer_claims:
                reasons.append((t, "claims seer"))
            elif accusing[t]:
                reasons.append((t, "accusing us"))
            else:
                reasons.append((t, "trusted by the table"))
        return reasons

    def _proposals(self, day: int) -> dict[int, int]:
        """Night targets proposed in private wolf chat on ``day``: proposer -> target."""
        mem = self.mem
        wolves = self._wolves()
        found: dict[int, int] = {}
        for line in mem.transcript:
            if line.day != day or line.sender not in wolves or not line.recipients:
                continue
            match = _TONIGHT_RE.search(line.content)
            if match and int(match.group(1)) in mem.alive and int(match.group(1)) not in wolves:
                found[line.sender] = int(match.group(1))
        return found

    def agreed_target(self) -> int | None:
        """The lowest-seat wolf's latest proposal (today's discussion, else yesterday's)."""
        for day in (self.mem.day, self.mem.day - 1):
            proposals = self._proposals(day)
            if proposals:
                return proposals[min(proposals)]
        return None

    def agreed_with_allies(self) -> int | None:
        """The target settled by an "Agreed: PlayerN." private wolf message we sent or received
        (today's discussion, else yesterday's), if that player is alive and not a wolf."""
        mem = self.mem
        wolves = self._wolves()
        for day in (mem.day, mem.day - 1):
            found = None
            for line in mem.transcript:
                if line.day != day or line.sender not in wolves or not line.recipients:
                    continue
                match = _AGREED_RE.search(line.content)
                if match:
                    found = int(match.group(1))
            if found is None:
                found = self._agreed_sent.get(day)
            if found is not None and found in mem.alive and found not in wolves:
                return found
        return None

    def wolf_counterclaim_directive(self) -> str | None:
        mem = self.mem
        if mem.role != WOLF or mem.me not in mem.alive:
            return None
        wolves = self._wolves()
        if any(s in wolves for s in mem.unrefuted_seer_claimants()):
            return None  # one of us already claimed
        accusers = {c.speaker for c in mem.latest_claimed_results()
                    if c.result == WOLF and c.target in wolves and c.speaker not in wolves and c.speaker in mem.alive}
        if not accusers:
            return None
        living_wolves = sorted(wolves & mem.alive)
        if living_wolves and mem.me != living_wolves[0]:
            return None  # convention: the lowest-seat living wolf counter-claims, so only one of us does
        seer = min(accusers)
        fake = self._fake_wolf_for(seer)
        if fake is None:
            return None
        return (f"COUNTER-CLAIM NOW: P{seer} named one of you. Claim seer and say Player{fake} is a wolf "
                f"(P{fake} votes with P{seer}). Stay calm and specific.")

    def _fake_wolf_for(self, claimant: int) -> int | None:
        mem = self.mem
        candidates = sorted(mem.alive - self._wolves() - {claimant})
        if not candidates:
            return None
        agree = {c: sum(1 for vd in mem.vote_days
                        if vd.votes.get(c) is not None and vd.votes.get(c) == vd.votes.get(claimant))
                 for c in candidates}
        return sorted(candidates, key=lambda c: (-agree[c], mem.tie(c)))[0]

    def bus_ok(self, ally: int) -> bool:
        """An ally certain to be voted out anyway: at least half the living players named them."""
        mem = self.mem
        named = {s for d, s, t in mem.accusations if t == ally and d == mem.day}
        named |= {c.speaker for c in mem.latest_claimed_results() if c.target == ally and c.result == WOLF}
        return len(named & mem.alive) >= math.ceil(len(mem.alive) / 2)

    # -- votes and vetoes ----------------------------------------------------------------------

    def _vote_ranking_text(self) -> list[str]:
        mem = self.mem
        if mem.role == WOLF:
            rows = [s for s in suspicion(mem, public=True) if s.seat not in self._wolves()]
        else:
            rows = [s for s in suspicion(mem) if s.p > 0]
        if is_flat(rows):
            known = [f"P{s.seat} (your own seer check: wolf)" for s in rows if s.known and s.p >= 1.0]
            return known + [no_evidence_text(rows) + ". Vote for whoever today's discussion gave a concrete "
                            "reason against (a claim, a vote, something said), not by seat."]
        return [f"P{s.seat} {s.p:.0%}" + (f" ({s.reasons[0]})" if s.reasons else "") for s in rows[:5]]

    def _vote_order(self) -> list[int]:
        """Seats in the order this role should prefer to vote them out."""
        mem = self.mem
        if mem.role == WOLF:
            return [s.seat for s in suspicion(mem, public=True) if s.seat not in self._wolves()]
        known = sorted(self.known_living_wolves())
        rest = [s.seat for s in suspicion(mem) if s.seat not in known and s.p > 0]
        return known + rest

    def _best(self, legal: list[LegalAction], order: list[int], exclude: set[int]) -> LegalAction | None:
        by_seat = {_seat(a): a for a in legal if _seat(a) is not None}
        for seat in order:
            if seat in by_seat and seat not in exclude:
                return by_seat[seat]
        return None

    def _veto(self, action: LegalAction, legal: list[LegalAction], is_fallback: bool) -> tuple[LegalAction | None, str]:
        mem = self.mem
        target = _seat(action)
        sub = mem.sub_phase
        if sub == "night_seer" and is_fallback:
            order = [s.seat for s in self._investigate_rows()[0]]
            return self._best(legal, order, set()), "fallback: seer checks the top suspect"
        if sub == "night_wolf" and is_fallback:
            agreed = self.agreed_target()
            order = ([agreed] if agreed is not None else []) + [t for t, _ in self.wolf_kill_ranking()]
            return self._best(legal, order, set()), "fallback: wolves take the agreed/ranked target"
        if sub != "day_vote":
            return None, ""
        cleared = cleared_by_uncontested_seer(mem) if mem.role != SEER else set()
        exclude = cleared | (self._wolves() if mem.role == WOLF else set())
        if mem.role in (VILLAGER, SEER) and target is None:
            return self._best(legal, self._vote_order(), exclude), f"{mem.role} must not abstain"
        known = self.known_living_wolves()
        if mem.role == SEER and known and target not in known:
            return self._best(legal, sorted(known), set()), f"seer must vote known wolf P{min(known)}"
        if mem.role == WOLF and target in mem.allies and not self.bus_ok(target):
            return self._best(legal, self._vote_order(), exclude), f"wolf must not vote ally P{target}"
        if target is not None and target in cleared:
            return self._best(legal, self._vote_order(), exclude), f"P{target} is cleared by an uncontested seer claim"
        if is_fallback:
            return self._best(legal, self._vote_order(), exclude), "fallback: vote the top suspect"
        return None, ""

    # -- reasoning scrub -----------------------------------------------------------------------

    def leaks(self, text: str | None) -> bool:
        if not text:
            return False
        mem = self.mem
        low = text.lower()
        if mem.role == WOLF:
            if re.search(r"\b(?:fellow|my)\s+wol(?:f|ves)\b|\bally\b|\ballies\b|\bas a (?:were)?wolf\b"
                         r"|\bi(?:'m| am) a (?:were)?wolf\b|\bwe wolves\b|\bour (?:team|pack|kill)\b|\bpack\b", low):
                return True
            for ally in mem.allies:
                if re.search(rf"\b(?:player|p)\s*{ally}\b", low):
                    return True
        if mem.role == SEER and not mem.my_claimed:
            if re.search(r"\bseer\b|investigat|\bchecked\b|\bmy (?:check|result)", low):
                return True
        if mem.role == SEER and not mem.my_claimed and mem.seer_results:
            for seat in mem.seer_results:
                if re.search(rf"\b(?:player|p)\s*{seat}\b[^.]{{0,20}}\b(?:is|was)\b[^.]{{0,8}}\b(?:wolf|villager|innocent)", low):
                    return True
        return False

    def scrub_reasoning(self, text: str | None) -> str | None:
        if self.leaks(text):
            self.events.append("SCRUB: reasoning_summary")
            self._log("[werewolf] reasoning_summary scrubbed (it leaked private info)")
            return NEUTRAL_REASON.get(self.mem.sub_phase or "", "Playing on.")
        return text

    def _claims_summary(self) -> list[str]:
        mem = self.mem
        out = []
        for speaker, day in sorted(mem.seer_claims.items()):
            results = [f"P{c.target} {c.result}" for c in mem.latest_claimed_results() if c.speaker == speaker]
            alive = "" if speaker in mem.alive else f", dead ({mem.dead[speaker].role})" if speaker in mem.dead else ""
            if speaker not in mem.unrefuted_seer_claimants():
                alive += ", disproven: ignore these results"
            out.append(f"P{speaker} claims seer since day {day}{alive}: " + (", ".join(results) or "no results"))
        return out
