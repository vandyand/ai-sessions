import dataclasses
import json
import tempfile
import unittest
from pathlib import Path

import pytest

from ai_sessions import app, detached
from ai_sessions import handle_lookup as lookup
from ai_sessions.app import Session, UserState
from ai_sessions.registry import REGISTRY


@pytest.fixture
def sample(tmp_path, monkeypatch):
    state = UserState(tmp_path / "state.json")
    items = [Session("codex", "current", "Elevate manager", str(tmp_path), 20, 10, "", True, "x")]
    state.handles.ensure(items)
    monkeypatch.setattr(lookup, "catalog", lambda: (items, state))
    monkeypatch.setattr(lookup, "managed_session", lambda: None)
    monkeypatch.setattr(lookup, "_managed_native_session", lambda: None)
    for adapter in REGISTRY.adapters():
        if adapter.messaging and adapter.messaging.sender_environment:
            monkeypatch.delenv(adapter.messaging.sender_environment, raising=False)
    return items


def _json(command, capsys):
    assert command(["--json"]) == 0
    return json.loads(capsys.readouterr().out)


def test_whoami_and_identify_print_the_same_identity_inside_an_agent(sample, monkeypatch, capsys):
    entry = {"tool": "codex", "session_id": "current", "cwd": "C:/x", "pid": 4, "started": 1}
    monkeypatch.setattr(lookup, "terminal_session", lambda: ("tab-1", entry))
    monkeypatch.setenv(REGISTRY.get("codex").messaging.sender_environment, "current")
    first, second = _json(lookup.main, capsys), _json(lookup.identify, capsys)
    assert first == second
    assert first["handle"] == sample[0].handle and first["terminal"] == "tab-1"
    assert first["state"] == "running" and first["cwd"] == sample[0].cwd


def test_plain_shell_uses_the_terminal_record_with_handle(sample, monkeypatch, capsys):
    entry = {"tool": "codex", "session_id": "current", "closed": True, "pid": 4, "started": 1}
    monkeypatch.setattr(lookup, "terminal_session", lambda: ("tab-1", entry))
    row = _json(lookup.main, capsys)
    assert row["handle"] == sample[0].handle and row["state"] == "closed"
    assert lookup.identify([]) == 0
    text = capsys.readouterr().out
    assert "Handle:" in text and "Terminal:" in text and "--reopen" in text


def test_no_agent_and_no_record_refuses(sample, monkeypatch, capsys):
    monkeypatch.setattr(lookup, "terminal_session", lambda: ("tab-1", None))
    assert lookup.identify([]) == 2
    assert "tab-1" in capsys.readouterr().err


class DetachMemoryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "terminals.json"
        item = Session("claude", "s1", "T", "C:/w", 2, 1, "", True, "storage")
        detached.remember(item, "claude", 41, 5.0, "tab", path=self.path)

    def test_a_detached_exit_stays_reattachable(self):
        detached.request_detach("tab", path=self.path)
        self.assertIsNone(detached.mark_closed(41, path=self.path))
        self.assertTrue(detached.was_detached(41, path=self.path))
        self.assertEqual(detached.closed(path=self.path), {})
        self.assertIn("tab", detached.interrupted(path=self.path))

    def test_cancelled_detach_is_a_normal_close(self):
        detached.request_detach("tab", path=self.path)
        detached.cancel_detach("tab", path=self.path)
        detached.mark_closed(41, path=self.path)
        self.assertFalse(detached.was_detached(41, path=self.path))
        self.assertIn("tab", detached.closed(path=self.path))


def test_detach_named_session_stops_its_harness(sample, monkeypatch, capsys):
    entry = {"tool": "codex", "session_id": "current", "pid": 77, "started": 9.0}
    calls = []
    monkeypatch.setattr(app, "IS_WINDOWS", True)
    monkeypatch.setattr(detached, "live_entry", lambda tool, sid: ("tab", entry))
    monkeypatch.setattr(detached, "_turn_state", lambda item: "idle")
    monkeypatch.setattr(detached, "request_detach", lambda key: calls.append(("req", key)))
    monkeypatch.setattr(
        detached, "stop_for_restart", lambda pid, started, names: calls.append(("stop", pid)) or ""
    )
    assert app._main(["detach", sample[0].handle]) == 0
    assert calls == [("req", "tab"), ("stop", 77)]
    assert f"ses open {sample[0].handle}" in capsys.readouterr().out


def test_detach_refuses_a_working_session_without_force(sample, monkeypatch, capsys):
    entry = {"tool": "codex", "session_id": "current", "pid": 77, "started": 9.0}
    monkeypatch.setattr(app, "IS_WINDOWS", True)
    monkeypatch.setattr(detached, "live_entry", lambda tool, sid: ("tab", entry))
    monkeypatch.setattr(detached, "_turn_state", lambda item: "working")
    monkeypatch.setattr(detached, "stop_for_restart", lambda *a: pytest.fail("stopped"))
    assert app._main(["detach", sample[0].handle]) == 1
    assert "--force" in capsys.readouterr().err


def test_detach_not_running(sample, monkeypatch, capsys):
    monkeypatch.setattr(app, "IS_WINDOWS", True)
    monkeypatch.setattr(detached, "live_entry", lambda tool, sid: None)
    assert app._main(["detach", sample[0].handle]) == 1
    assert "nothing to detach" in capsys.readouterr().err


def test_plain_shell_finds_a_session_not_yet_in_the_catalog(sample, monkeypatch, capsys, tmp_path):
    """Right after `ses new`, the handle filed at launch shows before any catalog refresh."""
    from ai_sessions import new_session
    from ai_sessions.model import NativeRef

    items, state = sample, lookup.catalog()[1]
    monkeypatch.setattr(lookup, "catalog", lambda: ([], state))
    fresh = Session("codex", "fresh", "Codex session", str(tmp_path), 1, 1, "", False, "f")
    state.handles.ensure([fresh])
    real = REGISTRY.get("codex")
    adapter = dataclasses.replace(real, resolve=lambda ident: NativeRef(ident, "f"))
    monkeypatch.setattr(lookup.REGISTRY, "get", lambda name: adapter if name == "codex" else real)
    monkeypatch.setattr(new_session, "_from_ref", lambda adapter, ref, cwd: fresh)
    entry = {
        "tool": "codex",
        "session_id": "fresh",
        "cwd": r"\\?\C:\work",
        "closed": True,
        "pid": 4,
        "started": 1,
    }
    monkeypatch.setattr(lookup, "terminal_session", lambda: ("tab-1", entry))
    fresh.cwd = r"\\?\C:\work"
    row = _json(lookup.main, capsys)
    assert row["handle"] and row["handle"] == fresh.handle
    assert row["cwd"] == r"C:\work"
    del items


def test_remembered_directory_drops_the_extended_length_prefix(tmp_path):
    path = tmp_path / "terminals.json"
    item = Session("codex", "s1", "T", r"\\?\C:\work", 2, 1, "", True, "storage")
    detached.remember(item, "codex", 41, 5.0, "tab", path=path)
    assert json.loads(path.read_text(encoding="utf-8"))["tab"]["cwd"] == r"C:\work"
