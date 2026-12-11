"""Progress that a queue job reports by printing ``PROGRESS`` lines.

Convention (recommended for every job longer than a few minutes)::

    PROGRESS 40/120 fitting models
    PROGRESS 35% downloading bars
    PROGRESS warming caches

The runner returns the newest such line with each status read. The queue shows it,
its age, and an ETA when it carries a count or percentage.
"""

from __future__ import annotations

import re

LINE = re.compile(r"^\s*PROGRESS\b[:\s]*(.*)$")
COUNT = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(?:/|of)\s*(\d+(?:\.\d+)?)\b")
PERCENT = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*%")


def from_tail(lines) -> str:
    """The newest PROGRESS text in a list of log lines (for runners that predate it)."""
    for line in reversed(list(lines or [])):
        match = LINE.match(line)
        if match:
            return " ".join(match.group(1).split())
    return ""


def fraction(text: str) -> float | None:
    """0..1 from a leading "3/10", "3 of 10" or "30%"; None when the text has neither."""
    match = COUNT.match(text or "")
    if match:
        done, total = float(match.group(1)), float(match.group(2))
        return min(1.0, done / total) if total > 0 else None
    match = PERCENT.match(text or "")
    if match:
        return min(1.0, float(match.group(1)) / 100)
    return None


def update(job, status: dict, now: float) -> None:
    """Record a new PROGRESS line from a status read on the job."""
    text = status.get("progress") or from_tail(status.get("log_tail"))
    if text and text != job.progress:
        job.progress, job.progress_at = text[:240], now
        job.progress_done = fraction(text)


def eta(job, now: float) -> float | None:
    """Seconds left, extrapolated from the fraction done and the time running."""
    done = job.progress_done
    if not done or done <= 0 or not job.started:
        return None
    ran = (job.progress_at or now) - job.started
    if ran <= 0:
        return None
    return max(0.0, ran / done - (now - job.started))


def note(job, now: float, span) -> str:
    """'PROGRESS text (4m ago, ~12m left)' for listings, or '' when none was printed."""
    if not job.progress:
        return ""
    bits = [f"{span(now - job.progress_at)} ago"] if job.progress_at else []
    left = eta(job, now)
    if left is not None:
        bits.append(f"~{span(left)} left")
    return job.progress + (f" ({', '.join(bits)})" if bits else "")
