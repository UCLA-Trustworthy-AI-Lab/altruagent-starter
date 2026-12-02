# CLAUDE.md: STATS 414 AltruAgent tournament agent

## Project
- STATS 414 (UCLA) final project: an agent for the **AltruAgent tournament on 2026-12-02**.
  - Pokémon VGC doubles draft: round robin against 11 teams (50% of the grade).
  - 12-player Werewolf (50%).
- Team: Ashish Singh (the only person editing code), Juan Cortes-Aguiar, Ravikiran Madichetty.
- **Course rule:** the LLM makes the final decisions. Code may compute facts, rank options and
  veto clearly self-harmful moves; every veto, saver and rewrite is logged.
- The working copy is `~/Projects/stats414_final_proj`. The old copy under `~/Documents` is stale
  and iCloud-offloaded, so don't use it.

## Repo map
| Path | What |
|---|---|
| `agent/team_agent.py` | `TeamAgent`: wraps `examples/llm_agent.py`, picks a strategy per game, runs the hooks, chat guard, logging |
| `agent/openai_client.py` | Robust OpenAI provider (timeouts, retries, rate limits) |
| `agent/llm_config.py` | Models, per-call timeouts and per-decision budgets (env-driven) |
| `agent/strategy_base.py` | Hook interface: observe, override_action/message, system_prompt, prompt_context, rewrite_message, review_message, safe_message, review_action, drain_events |
| `agent/pokemon_strategy.py` + `agent/pokemon/` | data (vendored Showdown JSON), calc (damage/speed), draft, preview, battle (turn tables, field checks) |
| `agent/werewolf_strategy.py` + `agent/werewolf/` | memory (transcript, claims, votes), stats (suspicion, mistakes_left, stalls), prompts |
| `agent/decision_log.py` | JSONL decision records in `logs/<session_id>.jsonl` |
| `scripts/summarize_logs.py` | Per-match summary (vetoes, savers, rewrites, latency, tokens, result) |
| `scripts/vendor_showdown.py` | Regenerates `agent/pokemon/data/*.json` from Showdown |
| `analysis/werewolf_seer_sim.py` | Seer reveal-timing simulation |
| `docs/` | Platform docs (skill-*.md): the source of truth for rules |
| `examples/` | Course starter code. **Don't edit.** |
| `REPORT_steps_3_4.md` | Running report of the strategy work (gitignored) |
| `RUNBOOK.md` | Tournament-day commands, checklist and crash recovery |

## Game facts and limits
**Pokémon**
- Clocks: draft pick 15 s (server picks a random card), our budget 10 s.
- Team Preview: 90 s (random at 85 s).
- Battle decision: random move at 50 s, our budget 40 s. Bank 420 s per battle; an empty bank forfeits.
- Savers: BANK_SAVER under 30 s of bank; DRAFT_SAVER under 4 s to the pick deadline. The table shrinks to the top 3 rows under 90 s of bank.
- Vetoes:
  - damaging our own ally
  - Protect twice in a row
  - Fake Out after the first turn out
  - re-setting a condition that's already up (our Tailwind, Trick Room (it would cancel), screens, same weather, terrain)

**Werewolf**
- Table: 12 players, 3 wolves, 1 seer. Night 1 is peaceful.
- The wolf kill is the most-named target; ties go to the lower seat.
- Discussion:
  - The platform allows 5 chats per window, 50 words and 1024 chars each; the window lasts about 120 s.
  - We send at most 2 model chats per window, each ≤ 40 words / 280 chars.
  - Code-written wolf coordination is extra: "Tonight: PlayerN?" / "Agreed: PlayerN.", with no reason given.
- Turn limit: 120 s by default (a tournament can set 30–600). On timeout: day → abstain, night → first target.
- **Stalling rule:** 3 days in a row with no elimination (ties and all-abstain days count) = wolves win.
- **Abstain by label:** it's the action labelled `Abstain`, never a hard-coded seat number.
- Scoring: village win +1 / loss 0; wolf win +2 / loss -1; dead players still score.
- **Seer reveal rule:** claim (a) right after finding a wolf, (b) when someone else claims seer, or
  (c) at ≤ 6 alive or mistakes_left ≤ 1. Simulation over 50k games, village win rate:
  - never reveal: 23.2%
  - reveal on day 1: 25.2%
  - reveal once a wolf is found: **36.4%**
- Chat style:
  - Never mention suspicion lists, rankings, percentages, "strategy", "numbers" or "flagged".
  - Talk only about what players can see.
  - Day 1 = one light question. Ties are broken by a per-match seed, never by seat.
- **Sun Tzu** lines (Giles 1910): only at the end of Pokémon draft `reasoning_summary`s (seen by
  spectators), with the whole summary under 120 chars and the quote kept whole. **Never in Werewolf chat.**

## Config
- OpenAI only. The key lives in `.env` (gitignored).
- `POKEMON_MODEL` = gpt-4o-mini; `WEREWOLF_MODEL` = gpt-4.1 (pinned in `.env.example`; `OPENAI_MODEL` is the default for both).
- Timeouts and budgets are in `agent/llm_config.py`, all env-overridable:
  - `LLM_TIMEOUT_DRAFT/POKEMON/WEREWOLF` = 8/12/25 s
  - `LLM_BUDGET_DRAFT/POKEMON/WEREWOLF` = 10/40/60 s
  - `WEREWOLF_TURN_SECONDS`

## Commands
```bash
cd ~/Projects/stats414_final_proj && source .venv/bin/activate
python -m pytest -q                                          # full suite
python -m agent --check-tournament --agent agent.team_agent  # pre-tournament checks (6)
python -m agent --match --agent agent.team_agent             # Testing-page matches
python -m agent --tournament --agent agent.team_agent        # tournament games
python scripts/summarize_logs.py --last                      # summary of the newest match log
```
Only one runtime per Official Agent Key can run at a time.

## Working rules
- Always use the repo `.venv`.
- Never edit, print or commit `.env` or any key.
- Never delete files outside this repo. Never touch iCloud folders (`~/Documents`, `~/Desktop`).
- Don't edit `examples/`.
- Every hook must be non-raising and fast (tests check under 0.2 s). `TeamAgent` must never raise out of a decision.
- Keep the full test suite green; add tests for each change.
- Work on a branch. Merge to `main` only when pytest **and** `--check-tournament` pass. Never force-push.
- At the end of each task, update the status log below.

## Status (dated log)
- 2026-11 **infra**: team agent, robust OpenAI client, config, decision log, check-tournament.
- 2026-12-01 **werewolf** + **pokemon** strategies merged (`406b919`, 878 tests).
- 2026-12-01 **polish** (`f7283e8`): vendored Showdown data, Werewolf chat leak guard, `summarize_logs.py`.
- 2026-12-01 **fixes** (live-test fixes):
  - flat "no evidence" suspicion text instead of fake top-suspect lists; seeded random tie-breaks
  - prompts ban strategy talk; varied day-1 directive; `rewrite_message` chat guard for robotic wording; day-1 block on naming 3+ players
  - seer targets by influence; terse wolf coordination
  - Pokémon veto on re-setting active conditions; draft reason trimmed at a word boundary
  - CLAUDE.md
- 2026-12-01 **hardening** (code freeze; `main` pushed):
  - Werewolf: the night kill sticks to the target agreed with allies ("Agreed: PlayerN.", sent or received)
    while it's legal, and a different pick is vetoed and logged. Only wolf-to-ally chat may be private;
    any other private chat is rewritten as a broadcast. Night actions always say "Night action."
  - `TeamAgent`: `choose_action`/`choose_message`/`on_action_result` never raise (a raise abandons the
    match). Errors fall back to a legal move (`CRASH_FALLBACK` in the log) or end the round. Illegal
    `override_*`/`review_action` output is ignored. An unexpected error in a model call counts as a
    failed attempt.
  - The budget now covers the WHOLE decision, including a blocked chat's regeneration. Before, that path
    could take 2× the budget (96 s seen in a test).
  - Platform errors: the SDK already handles STALE_STATE, NOT_YOUR_TURN, WRONG_PHASE and
    PLAYER_ELIMINATED (runner) and 401 (one re-grant and one retry); simulated end to end in
    `tests/test_hardening.py`, along with worst-case timing per clock.
  - `.env.example` pins POKEMON_MODEL=gpt-4o-mini, WEREWOLF_MODEL=gpt-4.1. `REPORT_*.md` is gitignored.
    No secret is in git history.
  - `RUNBOOK.md`: tournament-day commands, healthy output, live log watching, crash recovery, turn limit,
    pre-flight checklist.
- 2026-12-01 **review fixes and setup** (branch `fix/strategy-guards-and-setup`):
  - Pokemon repair checks both slots together, including preserved switches; never returns duplicate
    switch destinations or two passes. Added forced-switch and veto-repair regressions.
  - Werewolf ignores disproven seer claimants in clearances and suspicion. A revealed real seer's
    results remain usable. Repeated claims count once per speaker/target; the latest verdict wins,
    with the full claim history retained for auditing.
  - `agent/agent.py` now creates the custom TeamAgent by default. Offline runtime tests explicitly
    select `examples.basic_agent`; default-factory tests cover fresh instances and missing keys.
  - Direct dependencies and `constraints-tested.txt` pin the validated runtime/test versions;
    installation with constraints and `pip check` passed on Python 3.12 / Windows. Package discovery
    includes the example modules imported by the default team agent.
  - README, CLI help and RUNBOOK document the default and Windows PowerShell setup, launch,
    monitoring and recovery. All PowerShell code blocks pass the PowerShell parser.
  - Full validation: **985 passed**, 84 existing MCP deprecation warnings. No live platform or
    paid-model calls were made; no merge to main was performed.
- 2026-12-01 **expanded offline stress validation**:
  - Added `tests/test_review_stress.py`: 128 new cases; 142 cases with the review regressions.
    Coverage includes 8,844 Pokemon choice scenarios with independent legality checks, 96
    Werewolf reveal-order simulations, up to 5,000 repeated messages with 20 duplicate polls,
    8,000 claim corrections, 192 factory instances with 1/4/8 threads, and model failure paths.
  - `scripts/validate_review.py` runs identical tests against isolated baseline `6bf9dc7` and
    current source, verifying imports and recording per-case outcomes/timings, XML and dependencies.
    Baseline: 16 passed / 126 failed. Updated: 142 passed / 0 failed. No pass-to-fail regressions.
  - Generated archives/results live under gitignored `review_validation/`; pytest defaults to
    `tests/` to avoid collecting archived copies. README documents both validation commands.
  - Full suite: **1113 passed**, 84 existing MCP deprecation warnings, 48.07 seconds. All
    validation was offline; these deliberately targeted cases do not measure tournament win rate.
- **Next:** configure credentials locally, run `python -m agent --check-tournament`, then follow
  `RUNBOOK.md` for tournament operation.
