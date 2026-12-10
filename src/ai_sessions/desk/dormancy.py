"""Dormant desks: a slow, stat-only check instead of full passes.

When no watched transcript has changed for `dormant_hours` (48 by default; 0 turns
it off, set with `ses desk idle NAME --dormant-hours H`), the observer stops its
full passes and its discussion, outbox, answer-check and activity loops go quiet.
Once a minute it compares the watched transcripts' modification times and the
desk's revision (bumped by every request, answer and discussion) with what it saw
on falling asleep, and wakes to the normal cadence on any change.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path

# A desk woken by a request or answer, not by a transcript, stays awake this long.
LINGER = 3600


def _watched(result) -> list[str]:
    paths = set()
    for source in [
        *(result.get("sources") or []),
        *((result.get("observation") or {}).get("sources") or []),
    ]:
        storage = source.get("storage")
        if not isinstance(storage, str) or not storage:
            continue
        paths.add(storage)
        # A Grok projection only moves when the observer syncs it; watch its stream.
        if storage.endswith("updates.jsonl.desk.jsonl"):
            paths.add(storage[: -len(".desk.jsonl")])
    return sorted(paths)


def _newest(paths) -> float:
    newest = 0.0
    for path in paths:
        try:
            newest = max(newest, Path(path).stat().st_mtime)
        except OSError:
            continue
    return newest


def revision(store, name):
    """The desk's revision without parsing its whole record."""
    try:
        with store._connect() as db:
            row = db.execute(
                "SELECT json_extract(data, '$.revision') FROM desks WHERE name=?", (name,)
            ).fetchone()
        return row[0] if row else None
    except sqlite3.Error:
        return store.get(name).get("revision")


class Dormancy:
    def __init__(self, store, name, *, clock=time.time, publish=None):
        self.store, self.name, self.clock = store, name, clock
        self.publish = publish
        self.since: float | None = None
        self.woke_at = 0.0
        self._paths: list[str] = []
        self._newest = 0.0
        self._revision = None
        self._event = threading.Event()  # set while awake

        self._event.set()

    @property
    def dormant(self) -> bool:
        return self.since is not None

    def _hours(self) -> float:
        try:
            from .idle import load_config

            return float(load_config(self.store, self.name)["dormant_hours"])
        except Exception:
            return 48.0

    def _set(self, since):
        self.since = since
        if since is None:
            self._event.set()
        else:
            self._event.clear()
        if self.publish is not None:
            try:
                self.publish(since)
            except Exception:
                pass

    def after_pass(self, result) -> bool:
        """Decide after a full pass whether to fall asleep; True if now dormant."""
        hours = self._hours()
        # A failing briefing sleeps too: retrying it cannot help until a source changes.
        if hours <= 0 or not isinstance(result, dict):
            return False
        now = self.clock()
        paths = _watched(result)
        newest = _newest(paths)
        if not paths or now - newest < hours * 3600 or now - self.woke_at < LINGER:
            return False
        self._paths, self._newest = paths, newest
        self._revision = result.get("revision")
        self._set(now)
        return True

    def check_wake(self) -> bool:
        """While dormant: True (and awake) if a transcript or the desk changed."""
        if not self.dormant:
            return True
        changed = _newest(self._paths) > self._newest
        if not changed:
            try:
                changed = revision(self.store, self.name) != self._revision
            except Exception:
                changed = False
        if changed:
            self.wake()
        return changed

    def wake(self):
        if self.dormant:
            self.woke_at = self.clock()
            self._set(None)

    def wait_awake(self, stop, seconds) -> None:
        """Sleep while dormant, returning early when woken or stopped."""
        deadline = time.monotonic() + seconds
        while self.dormant and not stop.is_set():
            left = deadline - time.monotonic()
            if left <= 0:
                return
            self._event.wait(min(5.0, left))
