import json
import sqlite3
from contextlib import ExitStack
from threading import Event
from types import SimpleNamespace

import pytest

from ai_sessions import new_session, retention
from ai_sessions.deletion import DeletionError
from ai_sessions.desk.decision_context import _scan_opencode
from ai_sessions.desk.observer import _source
from ai_sessions.discovery import HarnessContext
from ai_sessions.handles import HandleStore
from ai_sessions.harnesses import opencode, opencode_client
from ai_sessions.harnesses.deletion_opencode import plan_delete
from ai_sessions.harnesses.opencode_v2 import ARCHIVE_TABLE
from ai_sessions.messaging import install
from ai_sessions.model import Availability, NativeRef, Session
from ai_sessions.opencode_loop import PromptLoop
from ai_sessions.team_policy import team_rule

SESSION_ID = "ses_d949fac30ffe9pBjgIKgtLWS65"
MODEL = "openrouter/qwen/qwen4-35b-a3b"


def test_managed_opencode_launch_scopes_team_rules_to_the_assigned_worker(tmp_path, monkeypatch):
    monkeypatch.setattr(install, "settings", lambda: {})
    monkeypatch.delenv("AI_SESSIONS_SUPERVISOR", raising=False)
    monkeypatch.delenv("AI_SESSIONS_TEAM_RULE", raising=False)
    session = Session(
        "opencode",
        SESSION_ID,
        "Worker",
        str(tmp_path),
        0,
        0,
        "",
        True,
        "",
        session_role="wrk",
    )
    argv = ["opencode", "--standalone", "--session", SESSION_ID]
    with ExitStack() as resources:
        _, env, _ = opencode_client.attach("opencode", session, str(tmp_path), argv, {}, resources)
        assert env["AI_SESSIONS_OPENCODE_TEAM_SESSION"] == SESSION_ID
        assert env["AI_SESSIONS_OPENCODE_TEAM_RULE"] == team_rule()
        assert json.loads(env["OPENCODE_CONFIG_CONTENT"])["plugins"]
        session.session_role = "ses"
        _, env, _ = opencode_client.attach("opencode", session, str(tmp_path), argv, env, resources)
        assert "AI_SESSIONS_OPENCODE_TEAM_SESSION" not in env
        assert "AI_SESSIONS_OPENCODE_TEAM_RULE" not in env
        monkeypatch.setattr(
            HandleStore, "metadata_for", lambda _, keys: {keys[0]: {"session_role": "mgr"}}
        )
        session.session_role = ""
        _, env, _ = opencode_client.attach("opencode", session, str(tmp_path), argv, env, resources)
        assert env["AI_SESSIONS_OPENCODE_TEAM_SESSION"] == SESSION_ID


def test_opencode_v2_launch_keeps_prompt_and_restarts_with_exact_identity(tmp_path, monkeypatch):
    ref = NativeRef(SESSION_ID, str(tmp_path / "opencode.db"))
    calls = []

    def create(**kwargs):
        calls.append(kwargs)
        return ref

    monkeypatch.setattr(opencode, "create_session", create)
    monkeypatch.setattr(new_session, "_commands", lambda _: frozenset({"run"}))
    spec = new_session.option_specs("""
        --standalone            Run with a private server
        --session, -s string    Session ID to continue
        --prompt string         Prompt to use
    """)
    command, seeded = new_session._prepare_initial(
        opencode.ADAPTER,
        "opencode",
        ["--prompt", "Hi there"],
        spec,
        str(tmp_path),
        ["--session", "identity"],
        model=MODEL,
    )
    assert calls == [{"cwd": str(tmp_path), "name": "", "model": MODEL}]
    assert command == ["opencode", "--standalone", "--session", SESSION_ID, "--prompt", "Hi there"]
    assert seeded.session_id == SESSION_ID
    assert new_session.restart_options(
        command[1:], spec, opencode.ADAPTER.restart_discard_options
    ) == ["--standalone"]
    for arguments in (["--session", SESSION_ID], ["run", "Hi there"]):
        with pytest.raises(ValueError, match="--model"):
            new_session._prepare_initial(
                opencode.ADAPTER,
                "opencode",
                arguments,
                spec,
                str(tmp_path),
                ["--session", "identity"],
                model=MODEL,
            )
    assert len(calls) == 1


def test_new_model_option_reaches_managed_launcher(monkeypatch):
    def run(tool, native, *, model):
        assert (tool, native, model) == ("opencode", ["--prompt", "Hi"], MODEL)
        return 0

    monkeypatch.setattr(new_session, "run", run)
    assert new_session.main(["opencode", "--model", MODEL, "--", "--prompt", "Hi"]) == 0


@pytest.mark.parametrize("variant", [None, "low"])
def test_create_session_sets_and_verifies_native_model(tmp_path, monkeypatch, variant):
    database = tmp_path / "opencode.db"
    model = {"providerID": "openrouter", "id": "qwen/qwen4-35b-a3b"}
    selection = MODEL
    if variant:
        model["variant"] = variant
        selection += f"#{variant}"
    returned = {"id": SESSION_ID, "model": model.copy()}
    monkeypatch.setattr(opencode, "_command_database_path", lambda *_: database)
    monkeypatch.setattr(opencode, "_availability", lambda _: Availability.AVAILABLE)

    def maintain(_command, args, **kwargs):
        assert args[:-1] == ("api", "--standalone", "POST", "/api/session", "--data")
        assert json.loads(args[-1]) == {"title": "Worker", "model": model}
        return SimpleNamespace(
            returncode=0,
            truncated=False,
            stdout=json.dumps({"data": returned}),
        )

    monkeypatch.setattr(opencode, "run_maintenance", maintain)
    assert opencode.create_session(cwd=str(tmp_path), name="Worker", model=selection) == NativeRef(
        SESSION_ID, str(database)
    )
    if variant:
        returned["model"]["variant"] = "default"
    else:
        del returned["model"]
    with pytest.raises(ValueError, match="did not confirm"):
        opencode.create_session(cwd=str(tmp_path), name="Worker", model=selection)
    with pytest.raises(ValueError, match="provider/model"):
        opencode.create_session(cwd=str(tmp_path), name="Worker", model="qwen")
    for invalid in (f"{MODEL}#", f"{MODEL}#low#high"):
        with pytest.raises(ValueError, match="#variant"):
            opencode.create_session(cwd=str(tmp_path), name="Worker", model=invalid)


def _create_v2_schema(db):
    db.executescript("""
            CREATE TABLE session_v2 (
                id TEXT PRIMARY KEY, parent_id TEXT REFERENCES session_v2(id),
                directory TEXT, title TEXT,
                agent TEXT, time_created INTEGER, time_updated INTEGER,
                time_archived INTEGER, time_busy INTEGER, time_idle INTEGER, revert TEXT,
                time_compacting INTEGER, fork_session_id TEXT REFERENCES session_v2(id)
            );
            CREATE TABLE session_message (
                id TEXT PRIMARY KEY, session_id TEXT, type TEXT, seq INTEGER,
                time_created INTEGER, time_updated INTEGER, data TEXT
            );
            CREATE TABLE session_part (
                message_id TEXT, session_id TEXT, ordinal INTEGER, type TEXT,
                call_id TEXT, time_created INTEGER, time_updated INTEGER, data TEXT
            );
        """)


def test_v2_discovery_and_read_agree_on_a_native_session(tmp_path, monkeypatch):
    database = tmp_path / "opencode.db"
    with sqlite3.connect(database) as db:
        _create_v2_schema(db)
        db.execute(
            "INSERT INTO session_v2 VALUES (?, NULL, ?, NULL, 'build', ?, ?, "
            "NULL, NULL, NULL, NULL, NULL, NULL)",
            (SESSION_ID, str(tmp_path), 1797097804770, 1797097814770),
        )
        db.executemany(
            "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    "prompt",
                    SESSION_ID,
                    "user",
                    1,
                    1797097804770,
                    1797097804770,
                    json.dumps({"text": "What is two plus two?", "files": []}),
                ),
                (
                    "answer",
                    SESSION_ID,
                    "assistant",
                    2,
                    1797097814770,
                    1797097814770,
                    json.dumps({"content": [], "finish": "stop"}),
                ),
            ],
        )
        db.execute(
            "INSERT INTO session_part VALUES ('answer', ?, 0, 'text', NULL, ?, ?, ?)",
            (
                SESSION_ID,
                1797097814770,
                1797097814770,
                json.dumps({"type": "text", "text": "Four."}),
            ),
        )
    binding = opencode.DatabaseBinding(database, ("opencode",), True, str(tmp_path))
    monkeypatch.setattr(opencode, "_binding", lambda context: binding)
    ref = NativeRef(SESSION_ID, str(database))

    discovered = opencode.ADAPTER.discover(HarnessContext.create(), use_cache=False)
    assert [(row.session_id, row.title, row.prompt_count) for row in discovered] == [
        (SESSION_ID, "What is two plus two?", 1)
    ]
    assert opencode.ADAPTER.availability(ref) is Availability.AVAILABLE
    snapshot = opencode.ADAPTER.read(ref)
    assert [(turn.role, turn.text) for turn in snapshot.transcript.turns] == [
        ("user", "What is two plus two?"),
        ("assistant", "Four."),
    ]
    assert opencode.ADAPTER.change_status(ref, snapshot.checkpoint) == "unchanged"
    assert not opencode.ADAPTER.read_since(ref, snapshot.checkpoint).transcript.turns
    source = {"tool": "opencode", "session_id": SESSION_ID, "storage": str(database)}
    coverage, text = _source(source, {}, 0)
    assert coverage["unit"] == "messages" and coverage["checkpoint"] == 2
    assert text == "user: What is two plus two?\nassistant: Four."
    assert not _source(source, coverage, 0)[1]

    with sqlite3.connect(database) as db:
        db.execute(
            "UPDATE session_part SET data = ? WHERE message_id = 'answer'",
            (json.dumps({"type": "text", "text": "4."}),),
        )
    assert opencode.ADAPTER.change_status(ref, snapshot.checkpoint) == "changed"
    assert opencode.ADAPTER.read_since(ref, snapshot.checkpoint) is None
    updated, text = _source(source, coverage, 0)
    assert updated["partial"] and text.endswith("assistant: 4.")
    evidence = _scan_opencode(source, {"four"}, set(), 2048, None, [0])
    assert any("assistant: 4." in row["text"] for row in evidence["current"])

    with sqlite3.connect(database) as db:
        db.execute(
            "INSERT INTO session_message VALUES ('compact', ?, 'compaction', 3, 0, 0, ?)",
            (
                SESSION_ID,
                json.dumps(
                    {
                        "status": "completed",
                        "summary": "We answered a math question.",
                        "metadata": {"keepID": "answer", "recent": "outdated fallback"},
                    }
                ),
            ),
        )
    compacted = opencode.ADAPTER.read(ref)
    assert compacted.transcript.turns[0].compaction
    assert compacted.transcript.turns[0].text.endswith("assistant: 4.")
    assert len(compacted.transcript.turns) == 1

    with sqlite3.connect(database) as db:
        db.execute(
            "UPDATE session_v2 SET revert = ? WHERE id = ?",
            (json.dumps({"messageID": "answer"}), SESSION_ID),
        )
    reverted = opencode.ADAPTER.read(ref)
    assert [(turn.role, turn.text) for turn in reverted.transcript.turns] == [
        ("user", "What is two plus two?")
    ]
    assert opencode.ADAPTER.read_since(ref, compacted.checkpoint) is None

    monkeypatch.setenv("OPENCODE_DB", str(database))
    monkeypatch.setattr(opencode, "_LAST_BINDING", binding)
    monkeypatch.setattr(retention, "note_opened", lambda *_: None)
    session = Session("opencode", SESSION_ID, "", "", 0, 0, "", False, str(database))
    retention.compress_session(session)
    assert session.compressed and retention.needs_restore(session)
    listed = opencode.ADAPTER.discover(HarnessContext.create())
    assert len(listed) == 1 and listed[0].compressed
    retention.decompress_session(session)
    assert not session.compressed and not retention.needs_restore(session)
    assert opencode.ADAPTER.read(ref) == reverted


@pytest.mark.parametrize("dependency", ["parent_id", "fork_session_id"])
def test_v2_archive_protects_session_dependencies(tmp_path, monkeypatch, dependency):
    database = tmp_path / "opencode.db"
    child = "ses_d949fac30ffe9pBjgIKgtLWS66"
    unrelated = "ses_d949fac30ffe9pBjgIKgtLWS67"
    with sqlite3.connect(database) as db:
        _create_v2_schema(db)
        db.executemany(
            "INSERT INTO session_v2 (id,directory,time_created,time_updated) VALUES (?,?,1,2)",
            [(sid, str(tmp_path)) for sid in (SESSION_ID, child, unrelated)],
        )
        db.execute(f"UPDATE session_v2 SET {dependency}=? WHERE id=?", (SESSION_ID, child))
    monkeypatch.setenv("OPENCODE_DB", str(database))
    monkeypatch.setattr(opencode, "_LAST_BINDING", None)
    monkeypatch.setattr(retention, "note_opened", lambda *_: None)
    child_session = Session("opencode", child, "", "", 0, 0, "", False, str(database))
    root = NativeRef(SESSION_ID, str(database))
    unrelated_ref = NativeRef(unrelated, str(database))
    retention.compress_session(child_session)
    with pytest.raises(DeletionError, match="OpenCode archive"):
        plan_delete(root)
    assert plan_delete(unrelated_ref).native == unrelated_ref

    with sqlite3.connect(database) as db:
        db.execute(
            f"UPDATE {ARCHIVE_TABLE} SET summary=json_remove(summary,'$.archive_dependencies')"
        )
    with pytest.raises(DeletionError, match="OpenCode archive"):
        plan_delete(root)
    retention.decompress_session(child_session)
    with sqlite3.connect(database) as db:
        row = db.execute(f"SELECT {dependency} FROM session_v2 WHERE id=?", (child,)).fetchone()
        assert row == (SESSION_ID,)


def test_loop_skips_busy_ticks_and_can_be_stopped():
    checked, delivered = Event(), Event()
    busy = True
    prompts = []

    def check_busy():
        checked.set()
        return busy

    def submit(text, message_id):
        prompts.append((text, message_id))
        delivered.set()
        return {"status": "accepted"}

    loop = PromptLoop(submit, check_busy)
    try:
        assert loop.command("start", 1, "Check the queue")["active"]
        assert checked.wait(3)
        assert loop.command("status")["last_tick"] == "skipped while busy"
        assert not prompts
        busy = False
        assert delivered.wait(3)
        assert loop.command("status")["last_tick"] == "accepted"
        assert not loop.command("stop")["active"]
        assert len(prompts) == 1 and prompts[0][0] == "Check the queue"
    finally:
        loop.stop()
