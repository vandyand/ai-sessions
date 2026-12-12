"""Wake the exact managed OpenCode runner and reconcile its durable prompt."""

from __future__ import annotations

import sqlite3
from contextlib import closing, nullcontext
from pathlib import Path

from ..harnesses import messaging_opencode
from ..harnesses.opencode import _connect_existing
from ..references import native_key
from .wake import WakeNotSubmitted, wake_prompt


def receiver_for(thread_id, home, storage):
    if not storage or not Path(storage).is_absolute():
        return None
    target = native_key("opencode", thread_id, home)
    matching = [
        row
        for row in messaging_opencode.store.receivers()
        if row.get("tool") == "opencode"
        and row.get("session_id") == thread_id
        and row.get("storage")
        and native_key("opencode", thread_id, row.get("home")) == target
        and Path(row["storage"]).resolve() == Path(storage).resolve()
    ]
    return matching[0] if len(matching) == 1 else None


def _request_id(token):
    return "desk-wake:" + token


class OpenCodeWakeRuntime:
    def __init__(self, home, generation, storage, *, target_current=None, dispatch_guard=None):
        self.home = home
        self.generation = generation
        self.storage = Path(storage)
        self.target_current = target_current or (lambda: True)
        self.dispatch_guard = dispatch_guard or nullcontext

    def _receiver(self, thread_id):
        receiver = receiver_for(thread_id, self.home, self.storage)
        if receiver and receiver["generation"] == self.generation:
            return receiver
        return None

    def observe(self, thread_id):
        receiver = self._receiver(thread_id) if self.target_current() else None
        state = "unavailable"
        if receiver:
            reported = messaging_opencode.wake_request(receiver, "observe").get("status")
            if reported in {"idle", "busy"}:
                state = reported
        return {"generation": self.generation if receiver else None, "state": state}

    def start(self, thread_id, claim):
        with self.dispatch_guard():
            receiver = self._receiver(thread_id)
            if not receiver or claim["generation"] != self.generation or not self.target_current():
                raise WakeNotSubmitted("coordinator runtime changed or wake was paused")
            message_id = _request_id(claim["token"])
            result = messaging_opencode.wake_request(
                receiver, "start", wake_prompt(claim), message_id
            )
            if result.get("status") in {"busy", "unavailable"}:
                raise WakeNotSubmitted("coordinator is busy or unavailable")
            turn_id = messaging_opencode.prompt_id(message_id)
            if result.get("status") == "accepted" and result.get("turn_id") == turn_id:
                return turn_id
            return None

    def find_turn(self, thread_id, token):
        turn_id = messaging_opencode.prompt_id(_request_id(token))
        try:
            with closing(_connect_existing(self.storage)) as db:
                found = db.execute(
                    "SELECT 1 FROM session_message WHERE id=? AND session_id=? AND type='user' "
                    "UNION ALL "
                    "SELECT 1 FROM session_inbox WHERE id=? AND session_id=? AND type='user' LIMIT 1",
                    (turn_id, thread_id, turn_id, thread_id),
                ).fetchone()
        except (OSError, sqlite3.Error):
            return None
        return turn_id if found else None

    def terminal_status(self, thread_id, turn_id):
        return self._finished(thread_id, turn_id)[0]

    def acknowledged(self, thread_id, turn_id, token):
        if turn_id != messaging_opencode.prompt_id(_request_id(token)):
            return False
        return self._finished(thread_id, turn_id, "DESK_WAKE_ACK:" + token) == ("completed", True)

    def _finished(self, thread_id, turn_id, marker=None):
        try:
            with closing(_connect_existing(self.storage)) as db:
                db.execute("BEGIN")
                origin = db.execute(
                    """
                    SELECT message.seq,
                           json_extract(session.revert, '$.messageID') AS revert_id,
                           revert.seq
                    FROM session_message AS message JOIN session_v2 AS session
                      ON session.id = message.session_id
                    LEFT JOIN session_message AS revert
                      ON revert.session_id = session.id
                     AND revert.id = json_extract(session.revert, '$.messageID')
                    WHERE message.session_id=? AND message.id=? AND message.type='user'
                    """,
                    (thread_id, turn_id),
                ).fetchone()
                if origin is None:
                    return None, False
                start, revert_id, revert_seq = origin
                end = db.execute(
                    """
                    SELECT seq, type, json_extract(data, '$.outcome')
                    FROM session_message
                    WHERE session_id=? AND seq>? AND type IN ('idle', 'user')
                    ORDER BY seq LIMIT 1
                    """,
                    (thread_id, start),
                ).fetchone()
                if (
                    end is None
                    or end[1] != "idle"
                    or (revert_id and (revert_seq is None or revert_seq <= end[0]))
                ):
                    return None, False
                status = {
                    "succeeded": "completed",
                    "interrupted": "interrupted",
                    "failed": "failed",
                }.get(end[2])
                if status != "completed" or marker is None:
                    return status, False
                seen = db.execute(
                    """
                    SELECT 1 FROM session_message AS message
                    WHERE message.session_id=? AND message.type='assistant'
                      AND message.seq>? AND message.seq<?
                      AND (
                        EXISTS (
                            SELECT 1 FROM session_part AS part
                            WHERE part.session_id=message.session_id AND part.message_id=message.id
                              AND part.type='text' AND instr(json_extract(part.data, '$.text'), ?)>0
                        ) OR EXISTS (
                            SELECT 1 FROM json_each(message.data, '$.content') AS part
                            WHERE json_extract(part.value, '$.type')='text'
                              AND instr(json_extract(part.value, '$.text'), ?)>0
                        )
                      )
                    LIMIT 1
                    """,
                    (thread_id, start, end[0], marker, marker),
                ).fetchone()
                return status, bool(seen)
        except (OSError, sqlite3.Error):
            return None, False
