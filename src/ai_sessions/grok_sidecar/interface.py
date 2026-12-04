"""The only door the sessions CLI uses to deliver one peer frame."""

from __future__ import annotations

import json
from pathlib import Path

from .hook import enqueue_via_prompt_queue, pinned_process


def session_pid(session_id: str, home: Path | None = None) -> int | None:
    path = (home or Path.home() / ".grok") / "active_sessions.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    rows = payload if isinstance(payload, list) else payload.get("sessions", [])
    if not isinstance(rows, list):
        return None
    for row in rows:
        if not isinstance(row, dict):
            continue
        if str(row.get("id") or row.get("session_id") or "") != session_id:
            continue
        try:
            pid = int(row.get("pid") or 0)
        except (TypeError, ValueError):
            continue
        if pid > 0 and pinned_process(pid):
            return pid
    return None


def deliver_peer(
    session_id: str,
    text: str,
    *,
    enqueue=None,
    pid: int | None = None,
) -> dict:
    """Accept once, or refuse. Never submits a second time."""
    submit = enqueue_via_prompt_queue if enqueue is None else enqueue
    owner = pid if pid is not None else session_pid(session_id)
    if owner is None or not pinned_process(owner):
        return {
            "status": "unavailable",
            "reason": "target is not a live pinned stock Grok 1.0.92 process",
        }
    try:
        status = submit(owner, text)
    except TimeoutError:
        return {"status": "uncertain", "reason": "sidecar timed out; no automatic retry"}
    except OSError as error:
        return {"status": "unavailable", "reason": f"sidecar attach failed: {error}"}
    if status == "accepted":
        return {"status": "accepted"}
    if status == "uncertain":
        return {"status": "uncertain", "reason": "sidecar timed out; no automatic retry"}
    return {
        "status": "unavailable",
        "reason": "target is not a live pinned stock Grok 1.0.92 process",
    }
