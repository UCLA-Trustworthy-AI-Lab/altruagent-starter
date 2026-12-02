"""Summarize the team agent's decision logs (logs/<session_id>.jsonl), one block per match.

    python scripts/summarize_logs.py            # every match in logs/
    python scripts/summarize_logs.py --last     # only the most recently written match
    python scripts/summarize_logs.py --dir path/to/logs

Per match: game, seats we played, decisions, retries, fallbacks, vetoes,
BANK_SAVER / DRAFT_SAVER uses, blocked chats, timeouts, p50/p95 latency,
models used, tokens, and the final result when the log has one (the agent
logs it when a move's answer shows the game ended; otherwise "not logged").

Reads only the log files; logs never contain keys.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections import Counter
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def percentile(values: list[float], pct: float) -> float | None:
    """Nearest-rank percentile; None for no values."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(pct / 100 * len(ordered)))
    return ordered[rank - 1]


def read_records(path: Path) -> list[dict]:
    records = []
    for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError:
            print(f"  (skipping unreadable line {line_no} in {path.name})", file=sys.stderr)
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def summarize(records: list[dict]) -> dict:
    decisions = [r for r in records if r.get("kind") != "result"]
    results = [r for r in records if r.get("kind") == "result"]
    events = [e for r in decisions for e in r.get("events") or []]
    attempts = [a for r in decisions for a in r.get("attempts") or []]
    latencies = [r["latency_s"] for r in decisions if isinstance(r.get("latency_s"), (int, float))]
    game = next((r.get("game_type") for r in records if r.get("game_type")), "?")
    return {
        "game": game,
        "seats": sorted({r.get("seat") for r in records if r.get("seat") is not None}),
        "decisions": len(decisions),
        "by_decision": Counter(r.get("decision") or r.get("source") or "?" for r in decisions),
        "retries": sum(1 for r in decisions if r.get("retry_used")),
        "fallbacks": sum(1 for r in decisions if r.get("fallback")),
        "vetoes": sum(1 for e in events if e.startswith("VETO")),
        "bank_saver": sum(1 for e in events if e.startswith("BANK_SAVER")),
        "draft_saver": sum(1 for e in events if e.startswith("DRAFT_SAVER")),
        "blocked_chats": sum(1 for e in events if e.startswith("MESSAGE_BLOCKED")),
        "scrubs": sum(1 for e in events if e.startswith("SCRUB")),
        "rewritten_chats": sum(1 for e in events if e.startswith("MESSAGE_REWRITTEN")),
        "timeouts": sum(1 for a in attempts if a.get("outcome") == "timeout"),
        "out_of_time": sum(1 for r in decisions if r.get("out_of_time")),
        "quota_errors": sum(1 for a in attempts if a.get("outcome") == "insufficient_quota"),
        "p50": percentile(latencies, 50),
        "p95": percentile(latencies, 95),
        "models": sorted({r.get("model") for r in decisions if r.get("model")}),
        "tokens": sum(r.get("total_tokens") or 0 for r in decisions),
        "results": results,
    }


def _seconds(value: float | None) -> str:
    return "-" if value is None else f"{value:.2f}s"


def render(name: str, s: dict) -> str:
    if s["results"]:
        result = "; ".join(
            f"seat {r.get('seat')}: return {r.get('your_return')} ({r.get('termination_reason') or 'ended'})"
            for r in s["results"])
    else:
        result = "not logged"
    kinds = ", ".join(f"{k} {n}" for k, n in sorted(s["by_decision"].items()))
    lines = [
        f"== {name}  [{s['game']}]  seats {', '.join(map(str, s['seats'])) or '?'}",
        f"   decisions {s['decisions']} ({kinds or 'none'})",
        f"   retries {s['retries']} | fallbacks {s['fallbacks']} | vetoes {s['vetoes']} | "
        f"BANK_SAVER {s['bank_saver']} | DRAFT_SAVER {s['draft_saver']} | blocked chats {s['blocked_chats']} | "
        f"rewritten chats {s['rewritten_chats']} | "
        f"scrubs {s['scrubs']}",
        f"   timeouts {s['timeouts']} | out of time {s['out_of_time']} | quota errors {s['quota_errors']} | "
        f"latency p50 {_seconds(s['p50'])} p95 {_seconds(s['p95'])}",
        f"   model {', '.join(s['models']) or '-'} | tokens {s['tokens']:,}",
        f"   result: {result}",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Summarize logs/<session_id>.jsonl, one block per match.")
    parser.add_argument("--last", action="store_true", help="only the most recently written match")
    parser.add_argument("--dir", default=str(REPO_ROOT / "logs"), help="log directory (default: the repo's logs/)")
    args = parser.parse_args(argv)

    files = sorted(Path(args.dir).glob("*.jsonl"), key=lambda p: p.stat().st_mtime)
    if not files:
        print(f"No logs in {args.dir}. Play a match with --agent agent.team_agent first.")
        return 1
    if args.last:
        files = files[-1:]
    for path in files:
        print(render(path.stem, summarize(read_records(path))))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
