"""Transactional shared history; external transports never run inside a transaction."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from ..references import native_key
from . import store


def identity(row: dict) -> dict:
    key = native_key(row["tool"], row["session_id"], row.get("home"))
    return {"tool": key.tool, "session_id": key.session_id, "home": key.home}


def _encoded(row: dict) -> str:
    return json.dumps(identity(row), sort_keys=True)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS threads (
    thread_id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE COLLATE NOCASE, created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS members (
    thread_id TEXT NOT NULL REFERENCES threads, identity TEXT NOT NULL,
    PRIMARY KEY (thread_id, identity)
);
CREATE TABLE IF NOT EXISTS member_events (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT, thread_id TEXT NOT NULL REFERENCES threads,
    identity TEXT NOT NULL, action TEXT NOT NULL, created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS posts (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT, post_id TEXT NOT NULL UNIQUE,
    thread_id TEXT NOT NULL REFERENCES threads, sender TEXT NOT NULL, text TEXT NOT NULL,
    created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS deliveries (
    post_id TEXT NOT NULL REFERENCES posts(post_id), recipient TEXT NOT NULL,
    outcome TEXT NOT NULL, PRIMARY KEY (post_id, recipient)
);
CREATE INDEX IF NOT EXISTS posts_by_thread ON posts(thread_id, sequence);
"""
_UNCONFIRMED = {
    "status": "uncertain",
    "reason": "Notification not confirmed; process may still be running or stopped. Do not resend automatically.",
}


class ThreadStore:
    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path is not None else store.ROOT / "threads.sqlite3"

    @contextmanager
    def _connection(self, *, write=False):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        db = None
        try:
            db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.executescript(_SCHEMA)
            for table in ("posts", "member_events"):
                for action in ("UPDATE", "DELETE"):
                    db.execute(
                        f"CREATE TRIGGER IF NOT EXISTS immutable_{table}_{action} "
                        f"BEFORE {action} ON {table} BEGIN "
                        "SELECT RAISE(ABORT, 'append-only history'); END"
                    )
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()
        except sqlite3.Error as error:
            raise RuntimeError(f"thread database unavailable: {error}") from None
        finally:
            if db is not None:
                db.close()  # Also rolls back failed transactions.

    @staticmethod
    def _thread(db, reference):
        row = db.execute(
            "SELECT * FROM threads WHERE name=? COLLATE NOCASE OR thread_id=?",
            (reference, reference),
        ).fetchone()
        if row is None:
            raise ValueError(f"unknown thread {reference!r}")
        return dict(row)

    @staticmethod
    def _members(db, tid):
        return [
            json.loads(r[0])
            for r in db.execute(
                "SELECT identity FROM members WHERE thread_id=? ORDER BY identity", (tid,)
            )
        ]

    @staticmethod
    def _add(db, tid, row):
        encoded = _encoded(row)
        inserted = db.execute("INSERT OR IGNORE INTO members VALUES (?, ?)", (tid, encoded))
        if inserted.rowcount:
            db.execute(
                "INSERT INTO member_events(thread_id, identity, action, created) VALUES (?, ?, 'join', ?)",
                (tid, encoded, time.time()),
            )

    def create(self, name: str, members: list[dict]) -> dict:
        if re.fullmatch(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*", name) is None or len(name) > 100:
            raise ValueError(
                "thread name must be 1-100 ASCII letters/digits separated by single hyphens"
            )
        try:
            uuid.UUID(name)
        except ValueError:
            pass
        else:
            raise ValueError("thread names cannot be UUIDs")
        if not members:
            raise ValueError("at least one member is required")
        with self._connection(write=True) as db:
            if db.execute("SELECT 1 FROM threads WHERE name=?", (name,)).fetchone():
                raise ValueError(f"thread {name!r} already exists")
            tid = str(uuid.uuid4())
            db.execute("INSERT INTO threads VALUES (?, ?, ?)", (tid, name, time.time()))
            for row in members:
                self._add(db, tid, row)
            return {**self._thread(db, tid), "members": self._members(db, tid)}

    def add(self, reference: str, members: list[dict]) -> dict:
        with self._connection(write=True) as db:
            thread = self._thread(db, reference)
            for row in members:
                self._add(db, thread["thread_id"], row)
            return {**thread, "members": self._members(db, thread["thread_id"])}

    def leave(self, reference: str, member: dict) -> dict:
        with self._connection(write=True) as db:
            thread = self._thread(db, reference)
            tid, encoded = thread["thread_id"], _encoded(member)
            removed = db.execute(
                "DELETE FROM members WHERE thread_id=? AND identity=?", (tid, encoded)
            )
            if not removed.rowcount:
                raise ValueError("session is not a current thread member")
            db.execute(
                "INSERT INTO member_events(thread_id, identity, action, created) VALUES (?, ?, 'leave', ?)",
                (tid, encoded, time.time()),
            )
            return {**thread, "members": self._members(db, tid)}

    @staticmethod
    def _post(db, row):
        post = dict(row)
        post["sender"] = json.loads(post["sender"])
        post["deliveries"] = [
            {**json.loads(d["outcome"]), "recipient": json.loads(d["recipient"])}
            for d in db.execute(
                "SELECT * FROM deliveries WHERE post_id=? ORDER BY recipient", (post["post_id"],)
            )
        ]
        return post

    def append(self, reference: str, sender: dict, text: str, post_id: str) -> tuple[dict, bool]:
        if not text.strip() or len(text.encode("utf-8")) > 65536:
            raise ValueError("message must contain text and be at most 65536 UTF-8 bytes")
        with self._connection(write=True) as db:
            thread = self._thread(db, reference)
            tid, encoded = thread["thread_id"], _encoded(sender)
            if not db.execute(
                "SELECT 1 FROM members WHERE thread_id=? AND identity=?", (tid, encoded)
            ).fetchone():
                raise ValueError("sender is not a current thread member")
            old = db.execute("SELECT * FROM posts WHERE post_id=?", (post_id,)).fetchone()
            if old is not None:
                if (old["thread_id"], _encoded(json.loads(old["sender"])), old["text"]) != (
                    tid,
                    encoded,
                    text,
                ):
                    raise ValueError("post ID already used for different thread, sender or text")
                return {**self._post(db, old), "name": thread["name"]}, False
            db.execute(
                "INSERT INTO posts(post_id, thread_id, sender, text, created) VALUES (?, ?, ?, ?, ?)",
                (
                    post_id,
                    tid,
                    json.dumps(
                        {
                            **identity(sender),
                            **(
                                {"generation": sender["generation"]}
                                if "generation" in sender
                                else {}
                            ),
                        }
                    ),
                    text,
                    time.time(),
                ),
            )
            db.execute(
                "INSERT INTO deliveries SELECT ?, identity, ? FROM members WHERE thread_id=? AND identity<>?",
                (post_id, json.dumps(_UNCONFIRMED), tid, encoded),
            )
            row = db.execute("SELECT * FROM posts WHERE post_id=?", (post_id,)).fetchone()
            return {**self._post(db, row), "name": thread["name"]}, True

    def record_delivery(self, post_id: str, recipient: dict, outcome: dict) -> None:
        # Whitelist transport fields: a transport cannot rewrite identities/history.
        data = {
            k: v
            for k, v in outcome.items()
            if k in ("status", "reason", "transport", "turn_id", "generation", "notification_id")
        }
        data["updated"] = time.time()
        with self._connection(write=True) as db:
            db.execute(
                "UPDATE deliveries SET outcome=? WHERE post_id=? AND recipient=?",
                (json.dumps(data), post_id, _encoded(recipient)),
            )

    def read(self, reference: str, *, after: int = 0, limit: int = 100) -> dict:
        if after < 0 or not 1 <= limit <= 1000:
            raise ValueError("after must be nonnegative and limit must be 1-1000")
        with self._connection() as db:
            thread = self._thread(db, reference)
            rows = db.execute(
                "SELECT * FROM posts WHERE thread_id=? AND sequence>? ORDER BY sequence LIMIT ?",
                (thread["thread_id"], after, limit),
            ).fetchall()
            return {
                **thread,
                "members": self._members(db, thread["thread_id"]),
                "posts": [self._post(db, row) for row in rows],
                "next_after": rows[-1]["sequence"] if rows else after,
            }

    def list(self) -> list[dict]:
        with self._connection() as db:
            return [
                dict(row)
                for row in db.execute(
                    "SELECT threads.*, (SELECT COUNT(*) FROM members WHERE members.thread_id=threads.thread_id) AS member_count, "
                    "(SELECT COUNT(*) FROM posts WHERE posts.thread_id=threads.thread_id) AS post_count "
                    "FROM threads ORDER BY name COLLATE NOCASE"
                )
            ]
