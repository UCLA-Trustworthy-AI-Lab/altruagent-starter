"""Pokémon (pokemon_vgc_doubles_draft) strategy: OWNED BY THE POKÉMON TEAMMATE.

Plugs into agent/team_agent.py through the hooks in agent/strategy_base.py.
The model makes the choice; code computes facts, ranks options and vetoes
clearly self-harmful moves. Helpers live in agent/pokemon/.

- ``observe``: remembers every draft card seen (both sides' sets are public),
  the rosters, and per-Pokémon battle history (first turn out, last Protect).
- ``system_prompt``: draft, lead and doubles tactics.
- ``prompt_context``:
  * draft pick: the top 6 legal cards by code score, each with a reason;
  * Team Preview: a 6x6 matchup matrix and the top 3 bring-4 options;
  * doubles turn: per slot, the top 6 options (3 when the bank is under 90 s)
    with damage %, KO chance, ally hits and speed; threats; combined KOs.
- ``override_action`` (time savers, logged): a draft pick with under 4 s left
  takes the top-scored card (DRAFT_SAVER); a battle turn with under 30 s of
  bank takes the top-ranked option per slot (BANK_SAVER).
- ``review_action``: vetoes (a damaging move into our non-immune ally; Protect
  twice in a row; Fake Out after the first turn out), better replacements for
  model fallbacks and illegal picks, and a short Sun Tzu line on draft picks.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Callable

from agent.pokemon import battle
from agent.pokemon.calc import PROTECT, make_mon
from agent.pokemon.data import to_id
from agent.pokemon.draft import score_cards
from agent.pokemon.preview import bring_options, matrix
from agent.strategy_base import GameStrategy
from altruagent import DecisionContext, GameState, LegalAction, WithReasoning

DRAFT_SAVER_SECONDS = 4.0
BANK_SHORTEN_SECONDS = 90.0
BANK_SAVER_SECONDS = 30.0
SUMMARY_LIMIT = 119  # "under 120 characters"

# Sun Tzu, The Art of War, Lionel Giles translation (1910, public domain).
SUN_TZU = [
    "All warfare is based on deception.",
    "Attack him where he is unprepared.",
    "Rapidity is the essence of war.",
    "He will win who knows when to fight.",
    "Let your plans be dark as night.",
    "In war, let your great object be victory.",
    "Appear where you are not expected.",
]

SYSTEM_PROMPT = """You are playing Pokémon VGC doubles (level 50, no Tera) after a snake draft.
The request's "strategy" block has code-computed facts: rankings, damage % ranges, KO
chances, speed, threats. They are estimates; use them, but you choose.

Draft: build a TEAM, not six strong cards. Cover each other's weaknesses, keep both
physical and special attackers, get Fake Out / Intimidate / speed control / redirection,
and deny the card that best completes the opponent's roster.

Team Preview: lead with Fake Out + a strong attacker, or a speed-control setter + an
attacker. Keep a pivot that resists their main attackers in the back. Never bring four
that share a common weakness.

Each turn:
- Concentrate force: if both slots together can KO one target, hit the same target.
- Take a likely KO first; prefer KOing the faster or more dangerous foe.
- Fake Out only on a Pokémon's first turn out; aim it at the foe that threatens a KO or
  sets speed control, never at Ghost types or Inner Focus.
- Protect a slot that faces a likely KO while its partner attacks. Never Protect twice
  in a row. Attack a foe that Protected last turn.
- Never damage your own ally unless it is immune; prefer single-target moves over
  spread moves that hit your ally.
- Use speed control early (Tailwind, Icy Wind, Electroweb, Thunder Wave; Trick Room only
  if our side is slower).
- Switch only when a slot is about to be KO'd and a reserve resists the expected hit.
- If time runs out the match can be decided on remaining HP: when ahead, preserve HP;
  when behind, trade aggressively."""


def _observation(state: GameState) -> dict:
    obs = state.raw.get("observation")
    return obs if isinstance(obs, dict) else {}


def _template(state: GameState, kind: str) -> dict | None:
    for action in state.legal_actions:
        tmpl = action.input.get("action") if isinstance(action.input, dict) else None
        if isinstance(tmpl, dict) and tmpl.get("type") == kind:
            return tmpl
    return None


def _seconds_until(iso: object) -> float | None:
    if not isinstance(iso, str):
        return None
    try:
        deadline = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return None
    if deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=timezone.utc)
    return (deadline - datetime.now(timezone.utc)).total_seconds()


class PokemonStrategy(GameStrategy):
    name = "pokemon"

    def __init__(self, log: Callable[[str], None] = print) -> None:
        self._log = log
        self.cards: dict[str, dict] = {}  # card_id -> full card (both sides; the pool is public)
        self.cards_by_species: dict[str, dict] = {}
        self.rosters: dict[str, list[tuple[str, str]]] = {}  # agent_id -> [(card_id, species)]
        self.me: str | None = None
        self.turn = 0
        self.active_since: dict[str, int] = {}  # species -> turn it came in (this stint)
        self._prev_active: set[str] = set()
        self.last_protect: dict[str, int] = {}  # species -> turn it last used Protect
        self.vetoes: list[str] = []
        self.savers: list[str] = []
        self.events: list[str] = []

    def drain_events(self) -> list[str]:
        events, self.events = self.events, []
        return events

    # -- memory ---------------------------------------------------------------------------------

    def observe(self, state: GameState, context: DecisionContext) -> None:
        self.me = context.agent_id
        obs = _observation(state)
        for card in obs.get("available_cards") or []:
            if isinstance(card, dict) and card.get("card_id"):
                self.cards[card["card_id"]] = card
                self.cards_by_species[to_id(card.get("species"))] = card
        rosters = obs.get("rosters")
        if isinstance(rosters, dict):
            for agent_id, entries in rosters.items():
                self.rosters[agent_id] = [(e["card_id"], str(e.get("species") or e["card_id"]))
                                          for e in entries or [] if isinstance(e, dict) and e.get("card_id")]
        if state.phase == "moving":
            turn = obs.get("turn")
            self.turn = int(turn) if isinstance(turn, int) else self.turn + 1
            active = {to_id(m.get("species") or m.get("name")) for m in obs.get("active_pokemon") or []
                      if isinstance(m, dict) and not m.get("fainted")}
            for species in active - self._prev_active:
                self.active_since[species] = self.turn
            self._prev_active = active

    def _card(self, card_id: str, species: str) -> dict:
        # A card taken before we ever saw it: species only (types/base stats from our table, moves unknown).
        return self.cards.get(card_id) or {"card_id": card_id, "species": species}

    def our_cards(self) -> list[dict]:
        return [self._card(c, s) for c, s in self.rosters.get(self.me or "", [])]

    def their_cards(self) -> list[dict]:
        return [self._card(c, s) for agent_id, entries in self.rosters.items() if agent_id != self.me
                for c, s in entries]

    # -- draft ---------------------------------------------------------------------------------

    def _legal_cards(self, state: GameState) -> list[tuple[LegalAction, dict]]:
        out = []
        for action in state.legal_actions:
            tmpl = action.input.get("action") if isinstance(action.input, dict) else None
            card_id = tmpl.get("card_id") if isinstance(tmpl, dict) else None
            if card_id is None and action.action_id.startswith("draft_pick:"):
                card_id = action.action_id.split(":", 1)[1]
            if card_id:
                out.append((action, self.cards.get(card_id, {"card_id": card_id, "species": card_id})))
        return out

    def draft_ranking(self, state: GameState):
        legal = self._legal_cards(state)
        scores = score_cards([card for _, card in legal], self.our_cards(), self.their_cards())
        by_id = {card.get("card_id"): action for action, card in legal}
        return [(s, by_id.get(s.card_id)) for s in scores if by_id.get(s.card_id) is not None]

    # -- battle ---------------------------------------------------------------------------------

    def _reserves(self, obs: dict) -> dict:
        reserves = {}
        team = obs.get("team")
        entries = team.values() if isinstance(team, dict) else team if isinstance(team, list) else []
        for summary in entries:
            if isinstance(summary, dict) and not summary.get("active") and not summary.get("fainted"):
                sid = to_id(summary.get("species") or summary.get("name"))
                reserves[sid] = make_mon(summary, self.cards_by_species.get(sid))
        return reserves

    def turn_tables(self, state: GameState):
        tmpl = _template(state, "doubles_turn")
        if tmpl is None:
            return None
        obs = _observation(state)
        board = battle.make_board(tmpl, obs, self.cards_by_species)
        reserves = self._reserves(obs)
        slots = sorted(tmpl.get("slots") or [], key=lambda s: s.get("slot", 0))
        tables = []
        for i, slot in enumerate(slots[:2]):
            mon = board.ours[i]
            sid = mon.species if mon else ""
            tables.append(battle.rank_slot(
                board, slot, i,
                first_turn_out=self.active_since.get(sid, self.turn) >= self.turn,
                protected_last_turn=self.last_protect.get(sid) == self.turn - 1,
                reserves=reserves,
            ))
        return board, tables

    def _bank(self, state: GameState) -> float | None:
        clock = _observation(state).get("clock")
        bank = clock.get("bank_seconds_left") if isinstance(clock, dict) else None
        return float(bank) if isinstance(bank, (int, float)) and not isinstance(bank, bool) else None

    # -- hooks ------------------------------------------------------------------------------------

    def system_prompt(self, context: DecisionContext) -> str | None:
        return SYSTEM_PROMPT

    def override_action(self, state: GameState, context: DecisionContext) -> Any | None:
        if state.phase == "draft" and state.legal_actions:
            left = _seconds_until(_observation(state).get("decision_deadline_at"))
            # -30 guards against a badly skewed local clock making every pick "late"
            if left is not None and -30 < left < DRAFT_SAVER_SECONDS:
                ranking = self.draft_ranking(state)
                if ranking:
                    score, action = ranking[0]
                    self.savers.append("DRAFT_SAVER")
                    self.events.append(f"DRAFT_SAVER: {left:.1f}s left")
                    self._log(f"[pokemon] DRAFT_SAVER: {left:.1f}s left, taking top-scored {score.card_id}")
                    return WithReasoning(action, f"Quick pick: {score.species}, the top-ranked card.")
        if state.phase == "moving":
            bank = self._bank(state)
            if bank is not None and bank < BANK_SAVER_SECONDS:
                built = self.turn_tables(state)
                if built:
                    payload = battle.best_payload(built[1])
                    self._remember(payload, built[0])
                    self.savers.append("BANK_SAVER")
                    self.events.append(f"BANK_SAVER: {bank:.0f}s of bank left")
                    self._log(f"[pokemon] BANK_SAVER: {bank:.0f}s of bank left, playing the top-ranked option per slot")
                    return WithReasoning(payload, "Quick move to save the clock.")
        return None

    def prompt_context(self, state: GameState, context: DecisionContext, decision_kind: str) -> dict:
        if state.phase == "draft":
            ranking = self.draft_ranking(state)[:6]
            return {
                "draft_top6_by_code": [f"{s.card_id} ({s.species}) score {s.score:.2f}: {s.reason}" for s, _ in ranking],
                "our_roster": [c.get("species") for c in self.our_cards()],
                "opponent_roster": [c.get("species") for c in self.their_cards()],
                "note": "Pick one card_id; the ranking weighs power, team fit, matchup and denial.",
            }
        if decision_kind == "select_lineup":
            ours, theirs = self._preview_mons(state)
            return {
                "matchup_matrix": matrix(ours, theirs),
                "top_bring_options": [f"bring {', '.join(o['bring'])} | lead {' + '.join(o['leads'])} | score "
                                      f"{o['score']} | roles {', '.join(o['roles']) or 'none'}"
                                      + (f" | shared weakness {', '.join(o['shared_weakness'])}" if o["shared_weakness"] else "")
                                      for o in bring_options(ours, theirs)],
            }
        if decision_kind == "doubles_turn":
            built = self.turn_tables(state)
            if not built:
                return {}
            board, tables = built
            bank = self._bank(state)
            top = 3 if bank is not None and bank < BANK_SHORTEN_SECONDS else 6
            out = {f"slot_{i}_options_ranked": [r.text for r in rows[:top]] for i, rows in enumerate(tables)}
            out["threats"] = battle.threats(board) or ["none found"]
            combined = battle.combined_kos(board, tables)
            if combined:
                out["combined_kos"] = combined
            if bank is not None:
                out["clock"] = f"{bank:.0f}s of battle bank left" + (" (shortened table)" if top == 3 else "")
            return out
        return {}

    def _preview_mons(self, state: GameState):
        obs = _observation(state)

        def mons(entries):
            out = []
            for e in entries or []:
                if isinstance(e, dict):
                    sid = to_id(e.get("species") or e.get("name"))
                    out.append(make_mon(e, self.cards_by_species.get(sid)))
            return out

        ours = mons(obs.get("your_roster")) or [make_mon(None, c) for c in self.our_cards()]
        theirs = mons(obs.get("opponent_roster")) or [make_mon(None, c) for c in self.their_cards()]
        return ours, theirs

    def review_action(self, value: Any, state: GameState, context: DecisionContext) -> Any:
        action = value.action if isinstance(value, WithReasoning) else value
        reason = value.reasoning_summary if isinstance(value, WithReasoning) else None
        fallback = bool(reason) and reason.startswith("Fallback")
        if state.phase == "draft":
            return self._review_draft(action, reason, fallback, state)
        if isinstance(action, dict) and action.get("type") == "select_lineup" and fallback:
            better = self._best_lineup(state)
            return WithReasoning(better, "Lineup from the matchup table.") if better else value
        if isinstance(action, dict) and action.get("type") == "doubles_turn":
            return self._review_doubles(action, reason, fallback, state)
        return value

    def _review_draft(self, action: Any, reason: str | None, fallback: bool, state: GameState) -> Any:
        legal_ids = {a.action_id for a in state.legal_actions}
        ranking = self.draft_ranking(state)
        if ranking and (not isinstance(action, LegalAction) or action.action_id not in legal_ids or fallback):
            score, best = ranking[0]
            self.vetoes.append("draft: illegal or fallback pick")
            self.events.append("VETO: draft: illegal or fallback pick")
            self._log(f"[pokemon] VETO draft pick -> top-scored {score.card_id}")
            action, reason = best, f"Drafting {score.species}: {score.reason}."
        return WithReasoning(action, self._sun_tzu(reason or "Strong pick for our team.", len(self.our_cards())))

    def _sun_tzu(self, summary: str, pick_number: int) -> str:
        quote = SUN_TZU[pick_number % len(SUN_TZU)]
        summary = summary.strip()
        room = SUMMARY_LIMIT - len(quote) - 1
        if room < 1:
            return quote[:SUMMARY_LIMIT]
        if len(summary) > room:
            # trim the reason at a word boundary; the quote always stays whole
            cut = summary[: room - 1]
            if " " in cut and not summary[room - 1].isspace():
                cut = cut.rsplit(" ", 1)[0]
            summary = cut.rstrip(" ,;:-") + "…"
        return f"{summary} {quote}" if summary.strip("…") else quote

    def _best_lineup(self, state: GameState) -> dict | None:
        tmpl = _template(state, "select_lineup")
        if not tmpl:
            return None
        roster = {to_id(name): name for name in tmpl.get("roster") or []}
        ours, theirs = self._preview_mons(state)
        for option in bring_options(ours, theirs):
            bring = [roster.get(s) for s in option["bring"]]
            leads = [roster.get(s) for s in option["leads"]]
            if all(bring) and all(leads) and len(set(bring)) == 4 and set(leads) <= set(bring):
                return {"type": "select_lineup", "bring": bring, "leads": leads}
        return None

    def _violations(self, row: battle.Row, board: battle.Board) -> str | None:
        slot = row.slot
        mon = board.ours[slot]
        sid = mon.species if mon else ""
        if row.kind == "move" and row.damaging and row.target is not None and row.target < 0 \
                and row.target == board.our_positions[1 - slot] and row.hits_ally:
            return f"slot {slot}: {row.move_id} would hit our own ally"
        if row.kind == "move" and row.move_id in PROTECT and self.last_protect.get(sid) == self.turn - 1:
            return f"slot {slot}: {sid} used Protect last turn"
        if row.kind == "move" and row.move_id == "fakeout" and self.active_since.get(sid, self.turn) < self.turn:
            return f"slot {slot}: Fake Out only works on the first turn out"
        if row.kind == "move":
            up = battle.already_active(board, row.move_id)
            if up:
                return f"slot {slot}: {row.move_id} wasted ({up})"
        return None

    def _review_doubles(self, action: dict, reason: str | None, fallback: bool, state: GameState) -> Any:
        built = self.turn_tables(state)
        if not built:
            return WithReasoning(action, reason)
        board, tables = built
        if fallback:
            payload = battle.best_payload(tables, exclude=self._bad_keys(tables, board))
            self._log("[pokemon] model fallback replaced by the top-ranked option per slot")
            self._remember(payload, board)
            return WithReasoning(payload, "Best options from the damage table.")
        payload = dict(action)
        bad_slots = {}
        for slot in (0, 1):
            choice = payload.get(f"slot_{slot}") or {}
            row = self._row_for(tables[slot] if slot < len(tables) else [], choice)
            problem = self._violations(row, board) if row else None
            if problem:
                bad_slots[slot] = problem
        if bad_slots:
            keep = {s: payload[f"slot_{s}"] for s in (0, 1) if s not in bad_slots}
            payload = battle.best_payload(tables, exclude=self._bad_keys(tables, board), keep=keep)
            for problem in bad_slots.values():
                self.vetoes.append(problem)
                self.events.append(f"VETO: {problem}")
                self._log(f"[pokemon] VETO {problem}")
            reason = "Adjusted to avoid a self-harmful move."
        self._remember(payload, board)
        return WithReasoning(payload, reason)

    def _bad_keys(self, tables, board) -> dict[int, set]:
        return {slot: {r.key for r in rows if self._violations(r, board)} for slot, rows in enumerate(tables)}

    @staticmethod
    def _row_for(rows: list[battle.Row], choice: dict) -> battle.Row | None:
        kind = choice.get("type")
        for row in rows:
            if kind == "move" and row.kind == "move" and to_id(row.move_id) == to_id(choice.get("move_id")) \
                    and (row.target == choice.get("target") or not row.payload.get("target") and "target" not in choice):
                return row
            if kind == "switch" and row.kind == "switch" and to_id(row.payload.get("species")) == to_id(choice.get("species")):
                return row
        return None

    def _remember(self, payload: dict, board: battle.Board) -> None:
        for slot in (0, 1):
            choice = payload.get(f"slot_{slot}") or {}
            mon = board.ours[slot] if slot < len(board.ours) else None
            if mon and choice.get("type") == "move" and to_id(choice.get("move_id")) in PROTECT:
                self.last_protect[mon.species] = self.turn
