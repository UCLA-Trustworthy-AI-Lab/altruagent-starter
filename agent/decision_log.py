"""One JSON line per decision, in ``logs/<session_id>.jsonl``.

Each record: when, which game/seat/phase, which model, the prompt size
(characters, and tokens when OpenAI reports them), tokens used, latency,
every attempt's outcome, whether a retry or the FALLBACK was used, and the
action sent.

What is never written: API keys, the Official Agent Key, seat tokens, or the
prompt text itself (only its size). Records are built from game state and
model answers only; nothing reads the environment.

Writing a log line must never cost a game: any I/O error is reported once
through ``log`` and otherwise ignored.
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any, Callable

from altruagent import TERMINATE_MESSAGING, LegalAction, SendMessage, WithReasoning

REPO_ROOT = Path(__file__).resolve().parents[1]


def default_log_dir() -> Path:
    configured = os.environ.get("TEAM_LOG_DIR")
    if configured:
        path = Path(configured).expanduser()
        return path if path.is_absolute() else REPO_ROOT / path
    return REPO_ROOT / "logs"


def describe_action(value: Any) -> Any:
    """A JSON-safe description of what was sent."""
    if isinstance(value, WithReasoning):
        return {"action": describe_action(value.action), "reasoning_summary": value.reasoning_summary}
    if isinstance(value, LegalAction):
        return {"action_id": value.action_id, "label": value.label}
    if isinstance(value, SendMessage):
        return {"message": value.content, "recipients": value.recipients}
    if value is TERMINATE_MESSAGING:
        return "terminate_messaging"
    if isinstance(value, (dict, list, str, int, float, bool)) or value is None:
        return value
    return repr(value)


class DecisionLog:
    def __init__(self, directory: Path | None = None, *, log: Callable[[str], None] = print) -> None:
        self.directory = Path(directory) if directory is not None else default_log_dir()
        self._log = log
        self._warned = False

    def path_for(self, session_id: str | None) -> Path:
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", session_id or "unknown-session")[:128]
        return self.directory / f"{safe}.jsonl"

    def write(self, session_id: str | None, record: dict) -> None:
        record = {"ts": round(time.time(), 3), **record}
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            line = json.dumps(record, ensure_ascii=False, default=str)
            with open(self.path_for(session_id), "a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except (OSError, TypeError, ValueError) as exc:
            if not self._warned:
                self._warned = True
                self._log(f"[team] decision log unavailable ({type(exc).__name__}); playing on without it")
