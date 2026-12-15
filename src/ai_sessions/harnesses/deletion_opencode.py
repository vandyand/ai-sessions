"""OpenCode bound-database deletion, without invoking its CLI or shared daemon."""

import os
import sqlite3
from pathlib import Path

from ..deletion import DeletePlan, DeletionError
from ..model import NativeRef
from ..registry import REGISTRY
from . import opencode_v2
from .deletion_storage import checked_database, scoped_database

V2_SCOPES = (
    ("event", "aggregate_id"),
    ("event_sequence", "aggregate_id"),
    ("session_part", "session_id"),
    ("session_message", "session_id"),
    ("session_inbox", "session_id"),
    ("instruction_entry", "session_id"),
    ("instruction_state", "session_id"),
    ("blob_ref", "session_id"),
    ("automation", "session_id"),
    ("job", "session_id"),
    ("session_v2", "id"),
)


def resolve_delete(session_id):
    """Use a proven binding or the explicit OPENCODE_DB setting; never probe CLI."""
    from . import opencode

    home = REGISTRY.get("opencode").home.absolute()
    with opencode._BINDING_LOCK:
        binding = opencode._LAST_BINDING
    explicit = os.environ.get("OPENCODE_DB", "")
    if explicit:
        if "\0" in explicit or explicit.casefold().startswith(("file:", ":memory:")):
            raise DeletionError("OpenCode explicit database path is not persistent")
        path = Path(explicit).expanduser()
        if not path.is_absolute():
            path = home / path
        # An explicit native database override owns only this exact DB, not an
        # arbitrary transcript/catalog path. Its parent is the storage boundary.
        boundary = path.parent
        if binding is not None and binding.authoritative and binding.path != path:
            raise DeletionError("OpenCode explicit database conflicts with authoritative discovery")
    elif binding is not None and binding.authoritative:
        path = binding.path
        boundary = _database_boundary(path, home, opencode)
    else:
        return None
    checked_database(boundary, path)
    if not path.is_file():
        return None
    with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as connection:
        if opencode_v2.contains(connection, session_id):
            return NativeRef(session_id, str(path))
        tables = opencode_v2.tables(connection)
        if "session_v2" in tables and "session" not in tables:
            return None
        opencode._schema_columns(connection, semantic=True)
        present = connection.execute("SELECT id FROM session WHERE id=?", (session_id,)).fetchone()
    return NativeRef(session_id, str(path)) if present and present[0] == session_id else None


def plan_delete(ref):
    from . import opencode

    adapter = REGISTRY.get("opencode")
    home = _database_boundary(Path(ref.storage), adapter.home.absolute(), opencode)
    if resolve_delete(ref.session_id) != ref:
        raise DeletionError("OpenCode authoritative database binding is unavailable; refresh first")
    if os.environ.get("OPENCODE_DB"):
        home = Path(ref.storage).parent
    checked_database(home, Path(ref.storage))
    # Legacy JSON stores may hold an additional copy outside the bound DB.
    if (home / "storage").exists():
        raise DeletionError("OpenCode legacy filesystem storage requires further deletion review")
    path = Path(ref.storage)
    with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as connection:
        tables = opencode_v2.tables(connection)
        v2 = opencode_v2.contains(connection, ref.session_id)
        legacy = bool(
            v2
            and "session" in tables
            and connection.execute("SELECT 1 FROM session WHERE id=?", (ref.session_id,)).fetchone()
        )
    if v2:
        return _plan_v2(ref, home, tables, adapter, legacy=legacy)
    guards = []
    if "event" in tables:
        # aggregate_id is the native session aggregate. A payload that disagrees
        # must not cause either a cross-session delete or orphaned selected history.
        ownership = ("$.sessionID", "$.info.sessionID", "$.part.sessionID")
        conflict = " OR ".join(
            f"(json_extract(data,'{key}') IS NOT NULL AND json_extract(data,'{key}')<>?)"
            for key in ownership
        )
        stray = " OR ".join(f"json_extract(data,'{key}')=?" for key in ownership)
        query = (
            "SELECT id FROM {schema}.event WHERE CASE WHEN json_valid(data) THEN "
            f"(aggregate_id=? AND (json_extract(data,'$.sessionID') IS NOT ? OR {conflict})) "
            f"OR (aggregate_id<>? AND ({stray})) ELSE aggregate_id=? END"
        )
        guards.append(
            (
                query,
                (ref.session_id,) * 10,
                "OpenCode event payload/aggregate ownership is inconsistent",
            )
        )
    db = scoped_database(
        home,
        path,
        ref.session_id,
        root="session",
        scopes=(
            ("event", "aggregate_id"),
            ("event_sequence", "aggregate_id"),
            ("part", "session_id"),
            ("message", "session_id"),
            ("session_context_epoch", "session_id"),
            ("session_input", "session_id"),
            ("session_message", "session_id"),
            ("todo", "session_id"),
            ("session_share", "session_id"),
        ),
        neutral=(
            "project",
            "workspace",
            "data_migration",
            "migration",
            "__drizzle_migrations",
            "account_state",
            "account",
            "control_account",
            "credential",
            "permission",
            "project_directory",
        ),
        child_column="parent_id",
        guards=tuple(guards),
    )
    return DeletePlan("opencode", ref, adapter.checkpoint(ref), (), (db,))


def _database_boundary(path, home, opencode):
    v2_home = opencode._v2_home().resolve()
    return v2_home if path.parent.resolve() == v2_home else home


def _archive_guard(tables, session_id):
    archive = opencode_v2.ARCHIVE_TABLE
    if archive not in tables:
        # Detect an archive created before the deletion planner's read transaction.
        return (
            "SELECT 1 FROM {schema}.sqlite_master WHERE type='table' AND name=?",
            (archive,),
            "The OpenCode archive state changed while preparing removal",
        )
    return (
        f"SELECT 1 FROM {{schema}}.{archive} AS archived WHERE "
        "CASE WHEN json_valid(archived.summary) THEN "
        "json_type(archived.summary,'$.archive_dependencies') IS NOT 'array' OR "
        "EXISTS (SELECT 1 FROM json_each(archived.summary,'$.archive_dependencies') WHERE value=?) "
        "ELSE 1 END LIMIT 1",
        (session_id,),
        "Restore the dependent or older OpenCode archive before removing this session",
    )


def _plan_v2(ref, home, tables, adapter, *, legacy=False):
    id = ref.session_id
    guards = [
        _archive_guard(tables, id),
        (
            "SELECT 1 FROM {schema}.session_v2 WHERE fork_session_id=? AND id<>? LIMIT 1",
            (id, id),
            "Another OpenCode session forks this conversation",
        ),
    ]
    if legacy:
        guards.append(
            (
                "SELECT 1 FROM {schema}.session WHERE parent_id=? AND id<>? LIMIT 1",
                (id, id),
                "Another legacy OpenCode child depends on this session",
            )
        )
        if "event" in tables:
            ownership = ("$.sessionID", "$.info.sessionID", "$.part.sessionID")
            conflict = " OR ".join(
                f"(json_extract(data,'{key}') IS NOT NULL AND json_extract(data,'{key}')<>?)"
                for key in ownership
            )
            stray = " OR ".join(f"json_extract(data,'{key}')=?" for key in ownership)
            query = (
                "SELECT id FROM {schema}.event WHERE CASE WHEN json_valid(data) THEN "
                f"(aggregate_id=? AND (json_extract(data,'$.sessionID') IS NOT ? OR {conflict})) "
                f"OR (aggregate_id<>? AND ({stray})) ELSE aggregate_id=? END"
            )
            guards.append(
                (query, (id,) * 10, "OpenCode event payload/aggregate ownership is inconsistent")
            )
    if "space" in tables:
        guards.append(
            (
                "SELECT 1 FROM {schema}.space WHERE space<>'' OR key<>'epoch' LIMIT 1",
                (),
                "Unreviewed OpenCode space state prevents deletion",
            )
        )
    for table, column, reason in (
        ("job", "child_session_id", "An OpenCode job uses this session as its child"),
        ("blob_ref", "session_id", "OpenCode stores media for this session"),
        ("artifact", "session_id", "OpenCode stores artifacts for this session"),
        ("blob_v2", "session_id", "OpenCode stores media for this session"),
        ("codemode_repl_blob_ref", "session_id", "OpenCode stores code mode data for this session"),
        ("codemode_repl_session", "session_id", "OpenCode stores code mode data for this session"),
        (
            "instruction_entry",
            "session_id",
            "OpenCode stores standalone instruction blobs for this session",
        ),
    ):
        if table in tables:
            guards.append(
                (f"SELECT 1 FROM {{schema}}.{table} WHERE {column}=? LIMIT 1", (id,), reason)
            )
    if "env_secret" in tables:
        guards.append(
            (
                "SELECT 1 FROM {schema}.env_secret WHERE scope_key=? LIMIT 1",
                (id,),
                "OpenCode stores environment secrets for this session",
            )
        )
    db = scoped_database(
        home,
        Path(ref.storage),
        id,
        root="session_v2",
        child_column="parent_id",
        scopes=V2_SCOPES[:-1]
        + (("codemode_repl_blob_ref", "session_id"), ("codemode_repl_session", "session_id"))
        + (
            (
                ("part", "session_id"),
                ("message", "session_id"),
                ("todo", "session_id"),
                ("session_share", "session_id"),
                ("session", "id"),
            )
            if legacy
            else ()
        ),
        neutral=(
            opencode_v2.ARCHIVE_TABLE,
            "account",
            "account_state",
            "blob",
            "control_account",
            "credential",
            "instruction_blob",
            "kv",
            "machine",
            "permission",
            "project",
            "project_directory",
            "migration",
            "workspace",
            "worktree",
            "session",
            "message",
            "part",
            "todo",
            "session_share",
            "space",
            "artifact",
            "blob_v2",
            "codemode_repl_blob",
            "env_secret",
        ),
        guards=tuple(guards),
    )
    return DeletePlan("opencode", ref, adapter.checkpoint(ref), (), (db,))
