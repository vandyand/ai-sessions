import json
import sqlite3
import time
from unittest.mock import Mock

import pytest

from ai_sessions.desk import wake, wake_cli
from ai_sessions.desk.store import Store
from ai_sessions.harnesses import messaging_opencode


def test_owner_declines_wake_without_writing_busy_or_reverting_session():
    owner = messaging_opencode.Owner("", "", "ses_target", None, None)
    owner._request = Mock()
    for session in (
        {"time": {"busy": 4, "idle": 3}},
        {"time": {"busy": 4, "idle": 5}, "revert": {"messageID": "msg_previous"}},
    ):
        owner._request.reset_mock()
        owner._request.return_value = (200, json.dumps({"data": session}).encode())
        assert owner.wake_request("start", "Check the tracker", "wake:1")["status"] == "busy"
        owner._request.assert_called_once_with("")


def test_open_code_wake_owner_drops_an_expired_request(monkeypatch):
    owner = messaging_opencode.Owner("", "", "ses_target", None, None)
    owner._request = Mock(
        side_effect=[
            (200, b'{"data":{"time":{"idle":5}}}'),
            (200, b'{"data":[]}'),
        ]
    )
    submit = Mock()
    monkeypatch.setattr(owner, "submit", submit)
    result = owner.wake_request("start", "Check the tracker", "wake:1", time.monotonic() - 1)
    assert result["status"] == "unavailable"
    submit.assert_not_called()


def test_configure_opencode_wake_pins_the_live_launcher_and_baseline(tmp_path, monkeypatch):
    database = tmp_path / "opencode.db"
    home = tmp_path / "opencode"
    store = Store(tmp_path / "desk")
    store.create(
        "demo",
        [
            {
                "tool": "opencode",
                "session_id": "ses_target",
                "storage": str(database),
                "home": str(home),
            }
        ],
        "demo",
    )
    row = {
        "tool": "opencode",
        "session_id": "ses_target",
        "storage": str(database),
        "home": str(home),
        "generation": "123:456",
    }
    monkeypatch.setattr(messaging_opencode.store, "receivers", lambda: [row])
    request = Mock(return_value={"status": "idle"})
    monkeypatch.setattr(messaging_opencode, "wake_request", request, raising=False)

    class TrackerHTTP:
        def __init__(self, url, token_provider):
            pass

        def get(self, path, params):
            if path.endswith("/events"):
                assert params["after"] == "latest"
                return {"next": 32, "events": []}
            return {"steps": []}

    monkeypatch.setattr(wake_cli, "CuebookHTTP", TrackerHTTP)
    observer = Mock()
    assert (
        wake_cli.main(
            [
                "configure",
                "demo",
                "--url",
                "https://cue.example",
                "--space",
                "s",
                "--plan",
                "p",
                "--event-prefix",
                "team/",
                "--task",
                "work/a",
                "--vault-name",
                "CUEBOOK_TEST",
            ],
            store=store,
            start_observer=observer,
        )
        == 0
    )
    request.assert_called_once_with(row, "observe")
    observer.assert_called_once_with(store, "demo")
    config = wake.WakeStore(store).status("demo")
    assert config["tool"] == "opencode"
    assert config["generation"] == row["generation"]
    assert config["storage"] == str(database)
    assert wake.WakeStore(store).cursor("demo", "cuebook:s:p") == 32


@pytest.fixture
def timeline(tmp_path, monkeypatch):
    from ai_sessions.harnesses.desk_wake_opencode import OpenCodeWakeRuntime

    path = tmp_path / "opencode.db"
    row = {
        "tool": "opencode",
        "home": str(tmp_path),
        "session_id": "ses_target",
        "storage": str(path),
        "generation": "1:2",
    }
    monkeypatch.setattr(messaging_opencode.store, "receivers", lambda: [row])
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE session_v2 (id TEXT, revert TEXT);
            INSERT INTO session_v2 VALUES ('ses_target', NULL);
            CREATE TABLE session_message (session_id TEXT, id TEXT, seq INTEGER, type TEXT, data TEXT);
            CREATE TABLE session_part (session_id TEXT, message_id TEXT, type TEXT, data TEXT);
            CREATE TABLE session_inbox (session_id TEXT, id TEXT, type TEXT);
        """)
    return row, OpenCodeWakeRuntime(str(tmp_path), "1:2", str(path))


def test_open_code_wake_reconciles_only_the_exact_prompt_and_successful_assistant(timeline):
    row, runtime = timeline
    token = "token-1"
    prompt_id = messaging_opencode.prompt_id("desk-wake:" + token)
    other = "ses_other"
    session = row["session_id"]
    marker = "DESK_WAKE_ACK:" + token
    with sqlite3.connect(row["storage"]) as db:
        db.executemany(
            "INSERT INTO session_inbox VALUES (?, ?, ?)",
            [(other, prompt_id, "user"), (session, prompt_id, "user")],
        )
    assert runtime.find_turn(session, token) == prompt_id
    assert runtime.terminal_status(session, prompt_id) is None

    with sqlite3.connect(row["storage"]) as db:
        db.executemany(
            "INSERT INTO session_message VALUES (?, ?, ?, ?, ?)",
            [
                (session, prompt_id, 10, "user", json.dumps({"text": marker})),
                (session, "assistant", 11, "assistant", "{}"),
                (session, "idle", 12, "idle", '{"outcome":"succeeded"}'),
                (session, "user-later", 13, "user", "{}"),
                (session, "assistant-later", 14, "assistant", "{}"),
                (session, "idle-later", 15, "idle", '{"outcome":"succeeded"}'),
            ],
        )
        db.executemany(
            "INSERT INTO session_part VALUES (?, ?, ?, ?)",
            [
                (other, "assistant", "text", json.dumps({"text": marker})),
                (session, "assistant", "reasoning", json.dumps({"text": marker})),
                (session, "assistant-later", "text", json.dumps({"text": marker})),
            ],
        )
    assert runtime.terminal_status(session, prompt_id) == "completed"
    assert not runtime.acknowledged(session, prompt_id, token)
    with sqlite3.connect(row["storage"]) as db:
        db.execute(
            "INSERT INTO session_part VALUES (?, ?, 'text', ?)",
            (session, "assistant", json.dumps({"text": marker})),
        )
    assert runtime.acknowledged(session, prompt_id, token)
    with sqlite3.connect(row["storage"]) as db:
        db.execute(
            "UPDATE session_v2 SET revert=? WHERE id=?",
            (json.dumps({"messageID": prompt_id}), session),
        )
    assert not runtime.acknowledged(session, prompt_id, token)


def test_open_code_wake_rechecks_generation_and_pause_before_send(timeline, monkeypatch):
    row, runtime = timeline
    session = row["session_id"]
    claim = {"generation": row["generation"], "ready": ["work/a"], "token": "one"}
    deliver = Mock(return_value={"status": "busy"})
    monkeypatch.setattr(messaging_opencode, "wake_request", deliver)
    with pytest.raises(wake.WakeNotSubmitted):
        runtime.start(session, claim)
    assert deliver.call_args.args[:2] == (row, "start")
    deliver.reset_mock()
    runtime.target_current = lambda: False
    with pytest.raises(wake.WakeNotSubmitted):
        runtime.start(session, claim)
    deliver.assert_not_called()
    runtime.target_current = lambda: True
    row["generation"] = "replacement"
    with pytest.raises(wake.WakeNotSubmitted):
        runtime.start(session, claim)
    deliver.assert_not_called()
