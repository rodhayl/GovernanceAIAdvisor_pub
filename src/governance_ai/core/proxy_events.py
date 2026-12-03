"""Read local proxy metadata without importing or starting the Agent runtime."""
from __future__ import annotations

import json
from pathlib import Path
import threading

from governance_ai.core.platform import state_dir

_RECENT_EVENTS_LOCK = threading.Lock()
_ALLOWED_EVENT_KEYS = {
    "timestamp", "cli", "model", "input_tokens", "output_tokens",
    "cache_tokens", "cost", "ticket", "trace_id",
}


def _events_file() -> Path:
    return state_dir() / "proxy-events.jsonl"


def get_recent_events(limit: int = 20) -> list[dict]:
    with _RECENT_EVENTS_LOCK:
        try:
            fpath = _events_file()
            if not fpath.exists():
                return []
            lines = fpath.read_text(encoding="utf-8").splitlines()
            events = []
            for line in reversed(lines):
                raw = line.strip()
                if not raw:
                    continue
                try:
                    ev = json.loads(raw)
                    clean = {k: ev[k] for k in _ALLOWED_EVENT_KEYS if k in ev}
                    events.append(clean)
                    if len(events) >= limit:
                        break
                except Exception:
                    continue
            return events
        except Exception:  # noqa: BLE001
            return []
