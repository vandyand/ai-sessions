"""Idle workers: a one-time nudge, worker-time measurement, and the per-desk settings.

Runs inside the Desk's activity pass, which already reads each watched transcript
once a minute, so nothing here re-reads transcripts. The job queue file is read
only when a worker is idle and not mid-turn.

Nudges are off unless a desk turns them on (`ses desk idle NAME --nudge on`). A
worker idle for the configured minutes, with no live queue job, no background
task and no open turn, gets one message naming the next open item of its lane
file. It is not nudged again until it has replied. If it does not reply within
the same number of minutes, the supervisor is told once.
"""

from __future__ import annotations

import json
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path

CONFIG = "idle.json"
DEFAULTS = dict(nudge=False, minutes=10, paused=False, lanes={}, dormant_hours=48.0)
LIVE_JOB_STATES = {"queued", "starting", "running"}
# A session quiet this long is finished or parked; nudging it would be noise.
QUIET_SECONDS = 6 * 3600
# Gaps longer than this between activity passes (observer stopped, desk dormant,
# machine asleep) are not counted as worker time.
MAX_SPAN = 15 * 60
KEEP_DAYS = 14
CLOSED = re.compile(
    r"^(done|blocked|parked|cancel|drop|superseded|skipped|wontfix|won't)", re.IGNORECASE
)


def _path(store, name) -> Path:
    return store.folder(name) / CONFIG


def load_config(store, name) -> dict:
    try:
        saved = json.loads(_path(store, name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        saved = {}
    if not isinstance(saved, dict):
        saved = {}
    value = dict(DEFAULTS, **{k: v for k, v in saved.items() if k in DEFAULTS})
    if not isinstance(value["lanes"], dict):
        value["lanes"] = {}
    return value


def save_config(store, name, **changes) -> dict:
    value = load_config(store, name)
    lanes = dict(value["lanes"])
    for worker, path in (changes.pop("lanes", None) or {}).items():
        if path:
            lanes[worker] = str(path)
        else:
            lanes.pop(worker, None)
    value.update({k: v for k, v in changes.items() if v is not None}, lanes=lanes)
    minutes = value["minutes"]
    if not isinstance(minutes, (int, float)) or not 1 <= minutes <= 24 * 60:
        raise ValueError("idle minutes must be between 1 and 1440")
    hours = value["dormant_hours"]
    if not isinstance(hours, (int, float)) or not 0 <= hours <= 24 * 365:
        raise ValueError("dormant hours must be between 0 (never) and 8760")
    path = _path(store, name)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, path)
    return value


# Lane files are re-read only when they change.
_LANES: dict = {}


def next_item(path) -> str | None:
    """First open bullet of a lane queue file, skipping done, blocked and proposed items."""
    try:
        file = Path(path).expanduser()
        stamp = file.stat().st_mtime_ns
        cached = _LANES.get(str(file))
        if cached and cached[0] == stamp:
            return cached[1]
        text = file.read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        return None
    found = None
    skipping = False
    for line in text.splitlines():
        if line.startswith("#"):
            skipping = "propos" in line.casefold()
            continue
        if skipping or not line.startswith("- "):
            continue
        body = line[2:].strip()
        status = re.search(r"\bstatus:\s*(.*)$", body, re.IGNORECASE)
        if status and CLOSED.match(status.group(1).strip()):
            continue
        found = " ".join(body.split())[:300]
        break
    _LANES[str(file)] = (stamp, found)
    return found


def _segment(handle: str) -> str:
    parts = str(handle or "").split("-")
    return parts[-2] if len(parts) >= 3 else ""


def lane_for(row, config) -> str | None:
    lanes = config.get("lanes") or {}
    for key in (row.get("handle"), row.get("address")):
        if key and key in lanes:
            return lanes[key]
    return None


def is_worker(row, config) -> bool:
    if row.get("role") in ("supervisor", "desk_conversation"):
        return False
    return _segment(row.get("handle", "")) == "wrk" or lane_for(row, config) is not None


def live_jobs(owners) -> dict | None:
    """Owner address -> live queue job ids; None when the queue cannot be read."""
    try:
        from ..jobqueue import store as queue

        jobs = queue.load()
    except Exception:
        return None
    found: dict[str, list[str]] = {}
    for job in jobs.values():
        if job.owner in owners and job.state in LIVE_JOB_STATES:
            found.setdefault(job.owner, []).append(job.id)
    return found


def _busy(row) -> bool:
    return bool(row.get("mid_turn") or row.get("asking") or row.get("stalled"))


def _day(now) -> str:
    from .time_format import EASTERN

    return datetime.fromtimestamp(now, timezone.utc).astimezone(EASTERN).date().isoformat()


def measure(previous: dict, workers, live, *, last, now) -> dict:
    """Add the time since the last pass to each worker's active/waiting/idle total."""
    days = {
        day: {k: dict(v) for k, v in rows.items()}
        for day, rows in (previous or {}).items()
        if isinstance(rows, dict)
    }
    span = now - last if last else 0
    if live is not None and 0 < span <= MAX_SPAN:
        today = days.setdefault(_day(now), {})
        for row in workers:
            entry = today.setdefault(
                row["address"], dict(handle=row["handle"], active=0.0, waiting=0.0, idle=0.0)
            )
            entry["handle"] = row["handle"]
            if row["modified"] > last or _busy(row):
                bucket = "active"
            elif row.get("background") or live.get(row["address"]):
                bucket = "waiting"
            else:
                bucket = "idle"
            entry[bucket] = round(entry.get(bucket, 0.0) + span, 1)
    for day in sorted(days)[:-KEEP_DAYS]:
        days.pop(day)
    return days


def _send(address: str, text: str, key: str) -> bool:
    """Deliver one peer message over sessions messaging; False if not reachable."""
    from ..messaging import cli as messaging

    tool, _, session_id = address.partition(":")
    matches = [
        row
        for row in messaging.reachable(enrich=False)
        if row.get("home")
        and row.get("generation")
        and row.get("tool") == tool
        and row.get("session_id") == session_id
    ]
    if len(matches) != 1:
        return False
    sender = {"tool": "system", "session_id": "desk", "name": "Desk"}
    message_id = str(uuid.uuid5(uuid.NAMESPACE_URL, key))
    metadata = dict(message_id=message_id, sender=sender, recipient=messaging._address(matches[0]))
    body = "\n".join(
        [
            "[ai-sessions message from a teammate session]",
            json.dumps(metadata, ensure_ascii=False),
            "[message text]",
            text,
            "[end peer message]",
        ]
    )
    messaging.deliver(matches[0], body, message_id, sender)
    return True


def nudge_text(minutes: int, item: str | None) -> str:
    lane = item or "check your queue"
    return (
        f"You've been idle {minutes} min with no queue job running. Next item in your lane: "
        f"{lane}. Long jobs: run them with `cloudwork start`/`cloudwork run` — you'll be "
        "messaged when they end."
    )


def _when(stamp) -> str:
    from .activity import _when as when

    return when(stamp)


def nudge(name, snapshot, workers, live, state, config, *, now, send=None) -> dict:
    """One nudge per idle stretch; one note to the supervisor if it goes unanswered."""
    send = send or _send
    state = {k: dict(v) for k, v in (state or {}).items() if isinstance(v, dict)}
    limit = float(config["minutes"]) * 60
    supervisor = next(
        (
            f"{s['tool']}:{s['session_id']}"
            for s in snapshot.get("sources", [])
            if s.get("role") == "supervisor"
        ),
        None,
    )
    for row in workers:
        address = row["address"]
        entry = state.get(address)
        if entry:
            if (row.get("agent_at") or 0) > entry["nudged_at"]:
                state.pop(address)  # it replied: the next idle stretch may be nudged
                entry = None
            elif not entry.get("escalated_at") and now - entry["nudged_at"] >= limit:
                entry["escalated_at"] = now
                if supervisor and supervisor != address:
                    item = entry.get("item")
                    reached = (
                        "did not reply to a nudge"
                        if entry.get("delivered")
                        else "could not be reached by a nudge"
                    )
                    text = (
                        f"Desk {name}: {row['handle']} has been idle since "
                        f"{_when(row['modified'])} with no queue job running and {reached} "
                        f"sent {_when(entry['nudged_at'])}."
                        + (f" Next item in its lane: {item}." if item else "")
                        + " Give it work, restart it, or tell it to stop. The Desk will not"
                        " nudge it again until it is active."
                    )
                    try:
                        send(
                            supervisor, text, f"desk:{name}:idle-sup:{address}:{entry['nudged_at']}"
                        )
                    except Exception:
                        pass
            continue
        idle = now - row["modified"]
        if (
            idle < limit
            or idle >= QUIET_SECONDS
            or _busy(row)
            or row.get("background")
            or live.get(address)
        ):
            continue
        lane = lane_for(row, config)
        item = next_item(lane) if lane else None
        text = nudge_text(int(idle // 60), item)
        try:
            delivered = send(address, text, f"desk:{name}:idle:{address}:{row['modified']}")
        except Exception:
            delivered = False
        state[address] = dict(nudged_at=now, delivered=bool(delivered), item=item)
    known = {row["address"] for row in workers}
    return {k: v for k, v in state.items() if k in known}


def process(store, name, snapshot, rows, previous, *, now, send=None) -> dict:
    """Worker-time totals and nudge state to save with the activity pass."""
    config = load_config(store, name)
    workers = [row for row in rows if is_worker(row, config)]
    if not workers:
        return dict(idle_time=previous.get("idle_time", {}), nudges={})
    last = previous.get("checked_at")
    waiting = [
        row
        for row in workers
        if not _busy(row) and row["modified"] <= (last or now) and not row.get("background")
    ]
    live = live_jobs({row["address"] for row in workers}) if waiting else {}
    idle_time = measure(previous.get("idle_time", {}), workers, live, last=last, now=now)
    nudges = previous.get("nudges", {})
    if config["nudge"] and not config["paused"] and live is not None:
        nudges = nudge(name, snapshot, workers, live, nudges, config, now=now, send=send)
    return dict(idle_time=idle_time, nudges=nudges)


def _duration(seconds) -> str:
    minutes = int(round(seconds / 60))
    return f"{minutes // 60}h {minutes % 60:02d}m" if minutes >= 60 else f"{minutes}m"


def markdown(activity, *, days=3) -> str:
    """The 'Worker time' block for review.md: only idle-without-job time is waste."""
    totals = activity.get("idle_time") or {}
    shown = sorted(totals, reverse=True)[:days]
    if not any(totals.get(day) for day in shown):
        return ""
    lines = [
        "## Worker time (ET days)",
        "Active, waiting (a queue job, background task or your answer is pending), and idle "
        "with nothing running. Only the last is lost time.",
    ]
    for day in shown:
        for entry in sorted(totals[day].values(), key=lambda e: e.get("handle", "")):
            lines.append(
                f"- {day} {entry.get('handle', '?')}: active {_duration(entry.get('active', 0))}, "
                f"waiting {_duration(entry.get('waiting', 0))}, "
                f"idle without a job {_duration(entry.get('idle', 0))}"
            )
    return "\n".join(lines)
