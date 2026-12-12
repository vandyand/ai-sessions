"""Move closed OpenCode 2 sessions into compressed, reversible SQLite records."""

from __future__ import annotations

import gzip
import io
import json
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import asdict
from pathlib import Path

from ..compression import CompressionError
from ..deletion import DeletionError, database_fingerprint
from ..discovery import HarnessContext
from ..model import NativeRef, NativeSession, SourceKind
from . import opencode, opencode_v2
from .deletion_opencode import V2_SCOPES, plan_delete
from .deletion_storage import checked_database

TABLE = opencode_v2.ARCHIVE_TABLE
MAX_PAYLOAD = 64 * 1024 * 1024
ACTIVE_TABLES = {"automation", "job", "session_inbox"}


def contains(db, session_id):
    return (
        TABLE in opencode_v2.tables(db)
        and db.execute(f"SELECT 1 FROM {TABLE} WHERE session_id=?", (session_id,)).fetchone()
        is not None
    )


def discover(db, context, storage, session_id=None):
    if TABLE not in opencode_v2.tables(db):
        return []
    where = " WHERE session_id=?" if session_id is not None else ""
    parameters = (session_id,) if session_id is not None else ()
    sessions = []
    for ident, summary in db.execute(f"SELECT session_id,summary FROM {TABLE}{where}", parameters):
        item = json.loads(summary)
        item.pop("archive_dependencies", None)
        item.update(
            session_id=ident,
            storage=storage,
            source=SourceKind(item["source"]),
            compressed=True,
        )
        sessions.append(NativeSession(**item))
        context.publish("opencode", ident, context.accumulator())
        context.index_native("opencode", ident, storage)
    return sessions


def state(session):
    """Return the archive state, or None for storage outside OpenCode 2."""
    ref = NativeRef(session.session_id, session.storage)
    if not ref.storage:
        return None
    try:
        with closing(opencode._connect_existing(Path(ref.storage))) as db:
            if contains(db, ref.session_id):
                return True
            if opencode_v2.contains(db, ref.session_id):
                return False
    except (OSError, sqlite3.Error, ValueError):
        pass
    return None


@contextmanager
def _transaction(path):
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=1)) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE")
            yield db
    except (EOFError, OSError, sqlite3.Error, KeyError, TypeError, ValueError) as error:
        raise CompressionError(str(error)) from error


def _columns(db, table):
    return [row[1] for row in db.execute(f'PRAGMA table_info("{table}")')]


def compress(session, still_idle):
    if session.is_open:
        raise CompressionError("Close the OpenCode session before compressing it.")
    ref = NativeRef(session.session_id, session.storage)
    try:
        change = plan_delete(ref).databases[0]
    except (DeletionError, OSError, sqlite3.Error, ValueError) as error:
        raise CompressionError(str(error)) from error
    with _transaction(change.path) as db:
        checked_database(change.home, change.path)
        info = change.path.stat()
        if (info.st_dev, info.st_ino) != change.identity or (
            database_fingerprint(db, queries=change.queries) != change.fingerprint
        ):
            raise CompressionError("The OpenCode store changed while preparing compression.")
        if contains(db, ref.session_id):
            raise CompressionError("The OpenCode database already holds this archive.")
        tables = opencode_v2.tables(db)
        pending = db.execute(
            "SELECT (coalesce(time_busy,0)>coalesce(time_idle,0) OR time_compacting IS NOT NULL) "
            "FROM session_v2 WHERE id=?",
            (ref.session_id,),
        ).fetchone()
        if not pending or pending[0]:
            raise CompressionError("OpenCode has an unfinished turn or compaction.")
        ids = (ref.session_id,)
        stored = {}
        for table, scope in V2_SCOPES:
            if table not in tables:
                continue
            rows = db.execute(f'SELECT * FROM "{table}" WHERE "{scope}"=?', ids).fetchall()
            if rows:
                if table in ACTIVE_TABLES:
                    raise CompressionError(f"OpenCode still has queued work or state in {table}.")
                stored[table] = (_columns(db, table), rows)
        raw = json.dumps(stored, ensure_ascii=False, allow_nan=False).encode("utf-8")
        if len(raw) > MAX_PAYLOAD:
            raise CompressionError("This OpenCode session exceeds the compression size limit.")
        item = opencode_v2.discover(
            db, HarnessContext.create(), ref.storage, session_id=ref.session_id
        )[0]
        references = db.execute(
            "SELECT parent_id, fork_session_id FROM session_v2 WHERE id=?", ids
        ).fetchone()
        summary = json.dumps(
            {**asdict(item), "archive_dependencies": [value for value in references if value]},
            ensure_ascii=False,
        )
        payload = gzip.compress(raw, compresslevel=6)
        if still_idle is not None and not still_idle():
            raise CompressionError("The OpenCode session became active.")
        db.execute(
            f"CREATE TABLE IF NOT EXISTS {TABLE} "
            "(session_id TEXT PRIMARY KEY,summary TEXT NOT NULL,payload BLOB NOT NULL)"
        )
        db.execute(f"INSERT INTO {TABLE} VALUES (?,?,?)", (ref.session_id, summary, payload))
        for sql, parameters in change.statements:
            db.execute(sql.replace("{schema}", '"main"'), parameters)
    session.compressed = True


def restore(session):
    path = Path(session.storage).absolute()
    sid = session.session_id
    with _transaction(path) as db:
        if not contains(db, sid):
            if opencode_v2.contains(db, sid):
                session.compressed = False
            return
        if opencode_v2.contains(db, sid):
            raise CompressionError("An active OpenCode session already uses the archived ID.")
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='trigger'").fetchone():
            raise CompressionError("The OpenCode database now has unreviewed triggers.")
        (payload,) = db.execute(
            f"SELECT payload FROM {TABLE} WHERE session_id=?", (sid,)
        ).fetchone()
        with gzip.GzipFile(fileobj=io.BytesIO(payload)) as stream:
            raw = stream.read(MAX_PAYLOAD + 1)
        if len(raw) > MAX_PAYLOAD:
            raise CompressionError("The OpenCode archive exceeds the restore size limit.")
        stored = json.loads(raw)
        allowed = dict(V2_SCOPES)
        if set(stored) - set(allowed) or "session_v2" not in stored:
            raise CompressionError("The OpenCode archive has an unexpected session scope.")
        for table, scope in reversed(V2_SCOPES):
            if table not in stored:
                continue
            columns, rows = stored[table]
            if columns != _columns(db, table) or scope not in columns:
                raise CompressionError(f"The OpenCode schema for {table} has changed.")
            index = columns.index(scope)
            if any(len(row) != len(columns) or row[index] != sid for row in rows):
                raise CompressionError("The OpenCode archive contains another session's data.")
            slots = ",".join("?" for _ in columns)
            db.executemany(f'INSERT INTO "{table}" VALUES ({slots})', rows)
        db.execute(f"DELETE FROM {TABLE} WHERE session_id=?", (sid,))
    session.compressed = False
