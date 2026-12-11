"""Progress alerts for running queue jobs: stall, heartbeat and overdue messages to the owner.

The dispatcher already reads every running job's status once per pass, with one
call per machine; the runner adds the output log's size and last lines to that
reply, so watching progress costs no extra SSH round trip. Nothing here does
I/O: ``observe`` notes when the log last grew, ``due`` returns the messages to
send now and marks them sent.

- stall: no new log output for ``stall_min`` minutes (default 15; 0 = off). One
  message, then quiet until the log grows again (re-armed).
- heartbeat: every ``heartbeat_min`` minutes (default 0 = off).
- overdue: once, when the run passes ``scheduler.OVERDUE_ALERT`` x its estimate.

``AI_SESSIONS_QUEUE_ALERT_MINUTE_SECONDS`` (default 60) sets how many seconds
an alert "minute" lasts, for tests only.
"""

from __future__ import annotations

import os

from . import progress, scheduler

MINUTE_ENV = "AI_SESSIONS_QUEUE_ALERT_MINUTE_SECONDS"
BUSY_CPU = 0.1  # average CPUs over a silence above which a job counts as busy
KEEP = 50  # alerts kept on a job record (history.jsonl keeps them all)
DEFAULT_STALL_MIN = 15.0
RESUMED = "output resumed after a stall alert"


def minute() -> float:
    try:
        return max(1.0, float(os.environ.get(MINUTE_ENV, "") or 60))
    except ValueError:
        return 60.0


def span(seconds: float) -> str:
    seconds = max(0.0, seconds)
    if seconds < 90:
        return f"{seconds:.0f}s"
    return f"{seconds / 60:.0f}m" if seconds < 5400 else f"{seconds / 3600:.1f}h"


def observe(job, status: dict, now: float) -> bool:
    """Track when the job's log last grew, from a status reply carrying ``log_size``.
    True when output resumed after a stall alert (recorded, re-armed, not messaged)."""
    size = status.get("log_size")
    if size is None:
        return False
    if job.log_size >= 0 and size == job.log_size and job.log_changed:
        return False
    resumed = job.stall_alerted and job.log_size >= 0
    cpu = job.cpu_seconds
    if cpu is None and job.started and now - job.started < 120:
        cpu = 0.0  # just started; Windows reports its first CPU reading after 5 seconds
    job.log_size, job.log_changed, job.cpu_at_change = int(size), now, cpu
    if resumed:
        job.stall_alerted = False
        _remember(job, "resumed", RESUMED, now)
    return resumed


def silent_seconds(job, now: float) -> float:
    if job.state != "running" or not job.log_changed:
        return 0.0
    return max(0.0, now - job.log_changed)


def silent_note(job, now: float, unit: float | None = None) -> str:
    """ "silent 17m" when a running job has printed nothing for its stall threshold."""
    unit = minute() if unit is None else unit
    limit = (job.stall_min or DEFAULT_STALL_MIN) * unit
    quiet = silent_seconds(job, now)
    return f"silent {span(quiet)}" if quiet and (quiet >= limit or job.stall_alerted) else ""


def _cpu(then, current, seconds: float) -> float | None:
    if then is None or current is None or seconds <= 0:
        return None
    return max(0.0, (float(current) - float(then)) / seconds)


def _ran(job, now: float) -> str:
    return f"ran {span(now - job.started)} of a {job.minutes:g}m estimate"


def _tail(status: dict, limit: int = 600) -> str:
    text = " | ".join(" ".join(line.split()) for line in status.get("log_tail") or [])
    if len(text) > limit:
        text = "..." + text[-limit:]
    return text or "(the log is empty)"


def _remember(job, kind: str, text: str, now: float) -> None:
    job.alerts = [*(job.alerts or []), {"at": now, "kind": kind, "text": text}][-KEEP:]


PINNED_WAIT_MIN = 10.0  # minutes a pinned job waits before its owner hears others are free


def pinned_wait(job, hint: str, now: float, unit: float | None = None) -> str:
    """One message, once, when a job pinned to a busy machine has waited PINNED_WAIT_MIN
    minutes while other machines could start it now; marks it sent."""
    unit = minute() if unit is None else unit
    if any(a.get("kind") == "pinned" for a in job.alerts or []):
        return ""
    waited = now - job.created
    if waited < PINNED_WAIT_MIN * unit:
        return ""
    text = (
        f"cloudwork: queue job {job.id} has waited {span(waited)} for {job.where}: {hint}. "
        "If it does not need this machine's files, cancel it and resubmit with --where auto "
        "(send small files with --input FILE, or run from a repo the machine can clone); "
        f"otherwise ignore this. next: cloudwork cancel {job.id}"
    )
    _remember(job, "pinned", text, now)
    return text


def due(job, status: dict, now: float, unit: float | None = None) -> list[tuple[str, str]]:
    """The (kind, message) alerts to send now for one running job; marks them sent."""
    if job.state != "running" or not job.started:
        return []
    unit = minute() if unit is None else unit
    head = f"cloudwork: queue job {job.id} on {job.machine}"
    nexts = f"next: cloudwork log {job.id} / cloudwork cancel {job.id}"
    out: list[tuple[str, str]] = []
    quiet = silent_seconds(job, now)
    if job.stall_min > 0 and not job.stall_alerted and quiet >= job.stall_min * unit:
        rate = _cpu(job.cpu_at_change, job.cpu_seconds, quiet)
        if rate is None:
            cpu = "CPU use over the silence unknown"
        elif rate >= BUSY_CPU:
            cpu = f"silent but BUSY: {rate:.1f} CPUs avg while silent"
        else:
            cpu = f"silent and IDLE: {rate:.2f} CPUs avg while silent"
        out.append(
            (
                "stall",
                f"{head} has printed NOTHING for {span(quiet)} ({_ran(job, now)}; {cpu}). "
                f"Last lines: {_tail(status)} | {nexts}",
            )
        )
        job.stall_alerted = True
    if job.heartbeat_min > 0:
        last = job.heartbeat_at or job.started
        if now - last >= job.heartbeat_min * unit:
            rate = _cpu(job.heartbeat_cpu if job.heartbeat_at else 0.0, job.cpu_seconds, now - last)
            cpu = "CPU unknown" if rate is None else f"{rate:.1f} CPUs avg since the last beat"
            lines = status.get("log_tail") or []
            last_line = " ".join(lines[-1].split())[:300] if lines else "(the log is empty)"
            moved = f"progress: {progress.note(job, now, span)}; " if job.progress else ""
            out.append(
                (
                    "heartbeat",
                    f"{head} heartbeat: {_ran(job, now)}; {cpu}; {moved}last line: {last_line}",
                )
            )
            job.heartbeat_at, job.heartbeat_cpu = now, job.cpu_seconds
    if not job.overdue_alerted and scheduler.overdue(
        job.started, job.minutes, now, scheduler.OVERDUE_ALERT
    ):
        out.append(
            (
                "overdue",
                f"{head} is OVERDUE: {_ran(job, now)} ({scheduler.OVERDUE_ALERT:g}x passed; it "
                f"keeps running). Last lines: {_tail(status, 300)} | {nexts}",
            )
        )
        job.overdue_alerted = True
    for kind, text in out:
        _remember(job, kind, text, now)
    return out
