# RUNBOOK: tournament day (2026-12-02)

Run the reviewed, tested revision. Avoid changing code during a live tournament.
The default command now runs the team agent; `--agent agent.team_agent` remains
an equivalent explicit choice.

Windows users: follow [Windows / PowerShell](#windows--powershell) below.
Sections 1-7 use macOS shell commands; the game, billing and recovery guidance
also applies to Windows.

## 1. Pre-flight checklist (about 30 min before)

- [ ] **Stop every test run.** Only one runtime per Official Agent Key may run at a time. A second
      copy gets `seat_busy` and can steal or lose seats. Check that none is running:
      ```bash
      pgrep -fl "python -m agent"
      ```
      It should print nothing. If it prints anything, press Ctrl+C in that terminal, or run `pkill -f "python -m agent"`.
- [ ] **Both games registered** on the tournament dashboard (Pokémon VGC and Werewolf), agent set to
      **Self Hosted**, Official Agent Key active.
- [ ] **OpenAI credit**: check the billing page (platform.openai.com → Billing) for a positive balance
      and no hard limit close to being hit. One 12-seat Werewolf game used about 257k gpt-4.1 tokens in testing.
      If credit runs out, every decision falls back to a default legal move and the log shouts
      `!!! OPENAI QUOTA EXHAUSTED !!!`.
- [ ] **Power and Wi-Fi**: laptop on the charger, on a stable network (not a hotspot that sleeps),
      lid open. `caffeinate -i` (below) stops the Mac from sleeping while the agent runs.
- [ ] **Disk space**: at least 2 GB free. On 2026-12-01 the disk was **98% full (4.2 GB free)**.
      Free some space if you can. Logs are small (30–120 KB per game).
      ```bash
      df -h ~
      ```
- [ ] **Turn limit**: read the Werewolf turn limit on the tournament page (see section 5).
- [ ] **Pre-flight check** passes (all 6 lines ✓):
      ```bash
      cd ~/Projects/stats414_final_proj
      ```
      ```bash
      source .venv/bin/activate
      ```
      ```bash
      python -m agent --check-tournament --agent agent.team_agent
      ```

## 2. Start the agent

```bash
cd ~/Projects/stats414_final_proj
```
```bash
source .venv/bin/activate
```
```bash
caffeinate -i python -m agent --tournament --agent agent.team_agent
```

Leave that terminal open for the whole tournament. Don't use `--match`: it would also pick up
Testing games.

## 3. What healthy output looks like

On start:

```
Connected with your Official Agent Key.
Playing your tournament games only. Add --match to also play your test matches.
Waiting for your next game... (Press Ctrl+C to stop.)
```

When a game arrives:

```
Match assigned: pokemon_vgc_doubles_draft (tournament), ...
  Tournament: <name>, <round>
  Opponents: ...
  Connect by: 2026-12-02 18:04:00 UTC (3m 50s left)
[worker pid=...] starting session_id=...
[llm] ...: <short reasoning>          ← one line per decision
...
worker for session_id=... finished
Waiting for your next game...
```

Some lines are normal and need no action:

- `[werewolf] VETO: ...`, `[werewolf] robotic chat rewritten ...`, `[werewolf] reasoning_summary scrubbed`,
  `MESSAGE_BROADCAST`: the strategy guards are doing their job.
- `[llm] ...: attempt 1/2 failed (timeout|rate_limited|server_error)` followed by a normal answer: a retry
  worked.
- An occasional `FALLBACK to a default legal action`: the model ran out of time once.
- `Could not check tournament assignments (...); will keep retrying.`: a platform blip. The SDK backs off
  and keeps running games alive.

These lines **do** need action:

| Line | Do |
|---|---|
| `!!! OPENAI QUOTA EXHAUSTED !!!` | Add OpenAI credit now. No restart is needed: the next decision picks it up. |
| `FALLBACK` on most decisions | Check the OpenAI status page and your credit. |
| `[team] ERROR in choose_action ...` / `choose_message` | A bug was caught and a legal default was played. Keep running and note it for the report. |
| `Could not connect with your Official Agent Key` / `invalid_official_agent_key` | The key was rotated or revoked. Put the new key in `.env` and restart. |
| `registration_incomplete` | Finish the missing step on the event site. The runtime keeps retrying. |
| `seat_busy` | Another copy is running (see the first checklist item). Right after your own crash this is normal for about 35 s. |

## 4. Watching it live

In a **second** terminal:

```bash
cd ~/Projects/stats414_final_proj && source .venv/bin/activate
```

The summary of the newest game (decisions, retries, fallbacks, vetoes, latency, tokens, result):

```bash
python scripts/summarize_logs.py --last
```

To refresh it every 15 s:

```bash
while true; do clear; python scripts/summarize_logs.py --last; sleep 15; done
```

To follow the raw decision log of the newest game:

```bash
tail -f "logs/$(ls -t logs | head -1)"
```

Healthy numbers: `fallbacks 0` (a few is OK), `quota errors 0`, latency p95 well under 10 s for
Pokémon and under 30 s for Werewolf.

## 5. Werewolf turn limit (`WEREWOLF_TURN_SECONDS`)

The default turn limit is 120 s, and our Werewolf budget is 60 s per decision. If the tournament page
shows **another limit** (between 30 and 600 s), set it before you start. The budget becomes half the
limit, so the turn never times out into an abstain or a random kill. For example, for 90 s:

```bash
WEREWOLF_TURN_SECONDS=90 caffeinate -i python -m agent --tournament --agent agent.team_agent
```

You can also add the line `WEREWOLF_TURN_SECONDS=90` to `.env`. A limit sent in the game state itself
takes priority over this setting. Pokémon needs nothing: its clocks are fixed (draft 15 s, turns 50 s),
and the agent also reads the battle clock from the state.

## 6. If it crashes or the laptop drops off

1. **Rerun the same command right away** (section 2). Don't debug first. The connect deadline
   for a game is about **4 minutes**: an agent that hasn't connected by then loses the game as a no-show.
   A game that's already running is picked back up when the runtime restarts.
2. If you see `seat_busy` for the first ~35 s after a crash, that is the old lease expiring. The runtime
   retries on its own.
3. If Wi-Fi dropped, reconnect, then rerun. In-game connection errors are retried by the SDK.
4. After it's running again, investigate in the second terminal (`summarize_logs.py --last`, the
   terminal scrollback). **Don't edit code during the tournament.**
5. If the same crash repeats, roll back to the frozen commit and rerun:
   ```bash
   git status && git log --oneline -1
   ```
   `git log` should show the freeze commit on `main`. `git status` should be clean apart from `logs/`,
   `prompts/` and `REPORT_*.md`.

## 7. After the tournament

- Stop only when the dashboard shows no game in progress: Ctrl+C **terminates** any running game worker.
  Then press Ctrl+C once in the runtime terminal.
- `python scripts/summarize_logs.py` (no `--last`) summarizes every game for the report.


## Windows / PowerShell

Run these commands from the cloned repository (the folder containing
`pyproject.toml`). Use Python 3.12 to match the tested dependency environment.
No activation or PowerShell execution-policy change is needed.

### Setup and pre-flight

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -c constraints-tested.txt -e ".[dev]"
if (-not (Test-Path -LiteralPath .env)) {
    Copy-Item -LiteralPath .env.example -Destination .env
}
```

Edit `.env` locally and fill in `ALTRUAGENT_OFFICIAL_AGENT_KEY` and
`OPENAI_API_KEY`. Keep the control URL from `.env.example`. Never paste keys
into terminal commands or logs. Keep an existing `.env` when updating code.

Run the offline suite, then the read-only platform check:

```powershell
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m agent --check-tournament
```

The check requires valid keys and network access, but plays no games and makes
no model completion calls. Check registration for both games and OpenAI credit
as described in section 1. Check disk space with:

```powershell
Get-PSDrive -PSProvider FileSystem
```

Before starting, find any existing runtime:

```powershell
Get-CimInstance Win32_Process |
    Where-Object { $_.Name -match '^python(w)?\.exe$' -and $_.CommandLine -match '-m\s+agent' } |
    Select-Object ProcessId, CommandLine
```

Stop the old runtime with Ctrl+C in its terminal before launching another.
Keep the laptop plugged in, its lid open, and sleep disabled while plugged in
in Windows power settings. Restore your usual sleep setting after the event.

### Start and recover

```powershell
.\.venv\Scripts\python.exe -m agent --tournament
```

For Testing-page games, use `--match`; to intentionally play both kinds, use
`--tournament --match` in one process. The custom team agent is the default.
Leave this terminal open throughout the event.

If the Werewolf tournament turn limit differs from 120 seconds, set it in the
same PowerShell terminal before launching (example: 90 seconds):

```powershell
$env:WEREWOLF_TURN_SECONDS = "90"
.\.venv\Scripts\python.exe -m agent --tournament
```

After a crash or reconnecting Wi-Fi, rerun the same launch command promptly.
An initial `seat_busy` can last about 35 seconds while the previous lease
expires; let the runtime retry. Do not launch a second copy to bypass it.

### Watch logs in a second terminal

From the repository folder:

```powershell
.\.venv\Scripts\python.exe scripts/summarize_logs.py --last
```

To refresh the summary every 15 seconds (Ctrl+C stops this display only):

```powershell
while ($true) {
    Clear-Host
    .\.venv\Scripts\python.exe scripts/summarize_logs.py --last
    Start-Sleep -Seconds 15
}
```

To follow the newest existing game log:

```powershell
$latestLog = Get-ChildItem -LiteralPath .\logs -Filter *.jsonl -ErrorAction SilentlyContinue |
    Sort-Object LastWriteTime -Descending | Select-Object -First 1
if ($null -eq $latestLog) {
    Write-Host "No game log yet. Try again after the first decision."
} else {
    Get-Content -LiteralPath $latestLog.FullName -Tail 20 -Wait
}
```

Rerun the log command when a new match begins. After the dashboard shows no
game in progress, stop the runtime with Ctrl+C and summarize all matches:

```powershell
.\.venv\Scripts\python.exe scripts/summarize_logs.py
```
