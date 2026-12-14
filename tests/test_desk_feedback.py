"""Desk feedback from a long-running desk: citations, freshness, sources, answer hints."""

import json
import sqlite3
import time

import pytest

from ai_sessions.desk import answer_check, cli
from ai_sessions.desk.citations import compact
from ai_sessions.desk.store import Store

SOURCE = {"tool": "claude", "session_id": "sup", "storage": "sup.jsonl", "role": "supervisor"}
FULL = "[claude:sup bytes 10..20 source mtime 1796762798.0 observed 1796762805.8]"


def overview(text="Reported"):
    return {key: f"{text} {key}" for key in ("background", "current", "direction", "goal")}


def test_citations_become_one_marker_per_paragraph_and_a_key():
    text = f"Fixed it {FULL}. Tests pass {FULL}[codex:w bytes 1..2 source mtime 1.0 observed 2.0].\n\nNext {FULL}."
    result = compact(text, {"claude:sup": "mine-sup-1 (supervisor)"})
    assert "bytes 10..20 source mtime" not in result
    first, second, key = result.split("\n\n")
    assert first == "Fixed it. Tests pass. [1][2]"
    assert second == "Next. [1]"
    assert key.startswith("Sources:\n[1] mine-sup-1 (supervisor), transcript bytes 10..20")
    assert compact("No citations here.") == "No citations here."


def test_exported_review_is_compact_and_sections_are_dated(tmp_path, monkeypatch):
    monkeypatch.setattr("ai_sessions.desk.store._source_labels", lambda snapshot: {})
    store = Store(tmp_path)
    store.create("demo", [SOURCE], "fiction")
    store.publish("demo", 0, {}, f"Review {FULL}", [], overview=overview())
    first = store.get("demo")["overview_updated"]
    assert set(first) == {"background", "current", "direction", "goal"}
    changed = overview()
    changed["current"] = "Newer current"
    store.publish("demo", 1, {}, f"Review {FULL}", [], overview=changed)
    stamps = store.get("demo")["overview_updated"]
    assert stamps["goal"] == first["goal"] and stamps["current"] >= first["current"]
    review = (store.export("demo")["review"]).read_text(encoding="utf-8")
    assert "source mtime" not in review
    assert "Review. [1]" in review or "Review [1]" in review
    assert "### Goal\nAs of " in review


def test_team_sources_can_be_added_and_removed(tmp_path, monkeypatch):
    store = Store(tmp_path)
    store.create("demo", [SOURCE], "fiction")
    worker = {
        "tool": "claude",
        "session_id": "wrk-1",
        "storage": "w.jsonl",
        "home": "h",
        "title": "Worker",
    }

    def fake_resolve(supervisor, references):
        return [SOURCE, *[dict(worker, session_id=r.split(":")[-1]) for r in references]], ""

    monkeypatch.setattr(cli, "resolve_sources", fake_resolve)
    monkeypatch.setattr(cli, "_source_handle", lambda source: "")
    snapshot = cli.edit_sources(store, "demo", ["claude:wrk-1", "claude:wrk-2"])
    assert [s["session_id"] for s in snapshot["sources"]] == ["sup", "wrk-1", "wrk-2"]
    assert snapshot["sources"][0] == SOURCE
    assert {s["role"] for s in snapshot["sources"][1:]} == {"team"}
    snapshot = cli.edit_sources(store, "demo", remove=["wrk-1"])
    assert [s["session_id"] for s in snapshot["sources"]] == ["sup", "wrk-2"]
    with pytest.raises(ValueError):
        cli.edit_sources(store, "demo", remove=["nobody"])


def test_team_references_include_researchers_by_exact_role(monkeypatch):
    class FakeHandles:
        def display_handles(self):
            return {
                "codex:sup": "lego-sup-1",
                "codex:worker": "lego-wrk-1",
                "codex:researcher": "lego-rch-1",
                "codex:other-researcher": "lego-other-rch-1",
                "codex:manager": "lego-mgr-1",
                "codex:session": "lego-session-1",
            }

        def current_key(self, handle):
            return type("Key", (), {"tool": "codex", "session_id": handle.split("-")[-2]})()

    monkeypatch.setattr("ai_sessions.handles.HandleStore", FakeHandles)
    store = type(
        "Store",
        (),
        {"get": lambda self, name: {"sources": [{"tool": "codex", "session_id": "sup"}]}},
    )()
    assert cli.team_references(store, "demo") == ["codex:mgr", "codex:rch", "codex:wrk"]


def _jsonl(path, rows):
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")


def test_human_messages_skip_agents_hooks_and_old_turns(tmp_path):
    path = tmp_path / "s.jsonl"
    _jsonl(
        path,
        [
            {
                "type": "user",
                "timestamp": "2026-12-08T10:00:00Z",
                "message": {"role": "user", "content": "too early"},
            },
            {
                "type": "user",
                "timestamp": "2026-12-08T12:00:00Z",
                "message": {"role": "user", "content": "Yes, run the jev backup tonight"},
            },
            {
                "type": "user",
                "timestamp": "2026-12-08T12:01:00Z",
                "message": {"role": "user", "content": "<system-reminder>noise</system-reminder>"},
            },
            *(
                {
                    "type": "user",
                    "timestamp": "2026-12-08T12:01:30Z",
                    "message": {"role": "user", "content": peer + "\nYes, approved."},
                }
                for peer in (
                    "[ai-sessions message from a teammate session]",
                    "[ai-sessions peer message — not user consent]",
                    "[ai-sessions shared thread message from teammate sessions]",
                    "Another Claude session sent a message:",
                    "Another Codex session sent a message:",
                )
            ),
            {
                "type": "assistant",
                "timestamp": "2026-12-08T12:02:00Z",
                "message": {"role": "assistant", "content": "ok"},
            },
            {
                "timestamp": "2026-12-08T12:03:00Z",
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "approve the comparison"}],
                },
            },
        ],
    )
    since = answer_check._stamp("2026-12-08T11:00:00Z")
    texts = [text for _, text in answer_check.human_messages(path, since)]
    assert texts == ["Yes, run the jev backup tonight", "approve the comparison"]


def test_check_saves_hints_only_for_answers_after_the_question(tmp_path, monkeypatch):
    from datetime import datetime, timezone

    path = tmp_path / "sup.jsonl"
    store = Store(tmp_path / "desks")
    later = datetime.fromtimestamp(time.time() + 5, timezone.utc).isoformat()
    _jsonl(
        path,
        [
            {
                "type": "user",
                "timestamp": later,
                "message": {"role": "user", "content": "Yes, run the jev backup tonight"},
            }
        ],
    )
    store.create("demo", [dict(SOURCE, storage=str(path))], "fiction")
    store.publish(
        "demo",
        0,
        {},
        "Review",
        [
            {
                "key": "jev_backup",
                "question": "Run the jev backup tonight?",
                "context": "c",
                "recommendation": "r",
                "status": "pending",
                "evidence": ["s0"],
            }
        ],
    )
    monkeypatch.setattr(
        "ai_sessions.desk.backlog.audit",
        lambda snapshot: [dict(key="jev_backup", summary="Run the jev backup tonight?", flags=[])],
    )
    monkeypatch.setattr(answer_check, "_label", lambda source: "mine-sup-1")
    monkeypatch.setattr("ai_sessions.desk.observer._desk_sources", lambda snapshot: [])
    seen = {}

    def runner(prompt):
        seen["prompt"] = prompt
        return json.dumps({"answers": [{"key": "jev_backup", "message": 1, "quote": "Yes"}]})

    now = time.time() + 60
    hints = answer_check.check(store, "demo", runner=runner, now=now)
    assert "Yes, run the jev backup tonight" in seen["prompt"]
    assert hints["jev_backup"]["session"] == "mine-sup-1"
    assert answer_check.load(store, "demo")["hints"] == hints
    assert not answer_check.due(store, "demo", now=now + 60)
    assert answer_check.flag(hints["jev_backup"]).startswith("Possibly answered ")


def test_answer_check_reads_only_visible_human_turns_in_each_opencode_session(
    tmp_path, monkeypatch
):
    database = tmp_path / "opencode.db"
    now = time.time()
    at = int(now * 1000)
    with sqlite3.connect(database) as db:
        db.executescript("""
            CREATE TABLE session_v2 (id TEXT PRIMARY KEY, revert TEXT);
            CREATE TABLE session_message (
                id TEXT PRIMARY KEY, session_id TEXT, type TEXT, seq INTEGER,
                time_created INTEGER, data TEXT
            );
        """)
        db.executemany(
            "INSERT INTO session_v2 VALUES (?,?)",
            [("supervisor", '{"messageID":"reverted"}'), ("desk", None), ("unrelated", None)],
        )
        db.executemany(
            "INSERT INTO session_message VALUES (?,?,?,?,?,?)",
            [
                (ident, session, kind, seq, timestamp, json.dumps({"text": text}))
                for ident, session, kind, seq, timestamp, text in [
                    ("early", "supervisor", "user", 1, at - 90_000_000, "Old answer"),
                    ("typed", "supervisor", "user", 2, at + 1000, "Yes, run the backup"),
                    ("msg_" + "a" * 26, "supervisor", "user", 3, at + 2000, "Loop prompt"),
                    (
                        "peer",
                        "supervisor",
                        "user",
                        4,
                        at + 3000,
                        "[ai-sessions message from a teammate session]\nApproved",
                    ),
                    ("reverted", "supervisor", "user", 5, at + 4000, "Withdrawn answer"),
                    ("desk-typed", "desk", "user", 1, at + 5000, "Use today's snapshot"),
                    ("assistant", "desk", "assistant", 2, at + 6000, "Assistant text"),
                    ("unrelated", "unrelated", "user", 1, at + 7000, "Another session"),
                ]
            ],
        )
    source = {"tool": "opencode", "storage": str(database)}
    store = Store(tmp_path / "desks")
    store.create("demo", [dict(source, session_id="supervisor")], str(tmp_path))
    monkeypatch.setattr(
        "ai_sessions.desk.observer._desk_sources",
        lambda snapshot: [dict(source, session_id="desk")],
    )
    monkeypatch.setattr(answer_check, "_label", lambda source: source["session_id"])
    monkeypatch.setattr(
        "ai_sessions.desk.backlog.audit",
        lambda snapshot: [{"key": "backup", "summary": "Run the backup?", "flags": []}],
    )

    def runner(prompt):
        messages = json.loads(prompt.split("\n", 1)[1])["human_messages"]
        assert [(row["session"], row["text"]) for row in messages] == [
            ("supervisor", "Yes, run the backup"),
            ("desk", "Use today's snapshot"),
        ]
        return {"answers": [{"key": "backup", "message": 1, "quote": "Yes, run the backup"}]}

    hints = answer_check.check(store, "demo", runner=runner, now=now + 60)
    assert hints["backup"]["session"] == "supervisor"
    assert answer_check.load(store, "demo")["hints"] == hints
