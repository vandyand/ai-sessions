import sqlite3
from types import SimpleNamespace

import pytest

from ai_sessions.deletion import DeletionError, commit_plan
from ai_sessions.harnesses import deletion_opencode as d
from ai_sessions.model import NativeRef


@pytest.fixture
def dual(tmp_path, monkeypatch):
    path = tmp_path / "fixture.db"
    with sqlite3.connect(path) as c:
        c.executescript("""
        CREATE TABLE session(id TEXT PRIMARY KEY,parent_id TEXT);
        CREATE TABLE session_v2(id TEXT PRIMARY KEY,parent_id TEXT,fork_session_id TEXT);
        CREATE TABLE message(id TEXT PRIMARY KEY,session_id TEXT REFERENCES session(id));
        CREATE TABLE part(id TEXT PRIMARY KEY,session_id TEXT REFERENCES session(id),message_id TEXT REFERENCES message(id));
        CREATE TABLE session_message(id TEXT PRIMARY KEY,session_id TEXT REFERENCES session_v2(id));
        CREATE TABLE session_part(id TEXT PRIMARY KEY,session_id TEXT REFERENCES session_v2(id),message_id TEXT REFERENCES session_message(id));
        CREATE TABLE space(space TEXT,key TEXT,value TEXT);
        INSERT INTO space VALUES ('','epoch','fixture');
        INSERT INTO session VALUES ('chosen',NULL),('other',NULL);
        INSERT INTO session_v2 VALUES ('chosen',NULL,NULL),('other',NULL,NULL);
        INSERT INTO message VALUES ('m1','chosen'),('m2','other');
        INSERT INTO part VALUES ('p1','chosen','m1'),('p2','other','m2');
        INSERT INTO session_message VALUES ('v1','chosen'),('v2','other');
        INSERT INTO session_part VALUES ('q1','chosen','v1'),('q2','other','v2');
        """)
    ref = NativeRef("chosen", str(path))
    monkeypatch.setenv("OPENCODE_DB", str(path))
    monkeypatch.setattr(d, "resolve_delete", lambda _: ref)
    monkeypatch.setattr(
        d.REGISTRY, "get", lambda _: SimpleNamespace(home=tmp_path, checkpoint=lambda _: None)
    )
    return path, ref


def test_dual_store_deletes_only_chosen(dual):
    path, ref = dual
    commit_plan(d.plan_delete(ref))
    with sqlite3.connect(path) as c:
        for table in (
            "session",
            "session_v2",
            "message",
            "part",
            "session_message",
            "session_part",
        ):
            assert c.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 1


def test_dual_store_refuses_legacy_child(dual):
    path, ref = dual
    with sqlite3.connect(path) as c:
        c.execute("UPDATE session SET parent_id='chosen' WHERE id='other'")
    with pytest.raises(DeletionError, match="child"):
        d.plan_delete(ref)


def test_dual_store_refuses_unknown_space(dual):
    path, ref = dual
    with sqlite3.connect(path) as c:
        c.execute("INSERT INTO space VALUES ('unknown','key','value')")
    with pytest.raises(DeletionError, match="space"):
        d.plan_delete(ref)
