from unittest.mock import Mock

from ai_sessions.jobqueue import dispatcher


def test_ensure_waits_for_current_version_to_publish_its_pid(tmp_path, monkeypatch):
    old = {"state": "running", "version": "old", "pid": 100, "generation": "retiring"}
    current = {"state": "running", "version": dispatcher.__version__, "pid": 200}
    monkeypatch.setattr(dispatcher, "folder", lambda: tmp_path)
    monkeypatch.setattr(
        dispatcher,
        "status",
        Mock(side_effect=[old, {"state": "stopped"}, old, current]),
    )
    monkeypatch.setattr(dispatcher.subprocess, "Popen", Mock())
    monkeypatch.setattr(dispatcher.time, "sleep", Mock())
    assert dispatcher.ensure() == current
    assert (tmp_path / "dispatcher.stop").read_text() == "retiring"
    assert dispatcher.subprocess.Popen.call_count == 1


def test_ensure_does_not_spawn_while_the_retiring_dispatcher_still_owns_the_lock(
    tmp_path, monkeypatch
):
    old = {"state": "running", "version": "old", "pid": 100, "generation": "retiring"}
    monkeypatch.setattr(dispatcher, "folder", lambda: tmp_path)
    monkeypatch.setattr(dispatcher, "status", lambda: old)
    clock = iter([0.0, 41.0])
    monkeypatch.setattr(dispatcher.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(dispatcher.time, "sleep", Mock())
    spawn = Mock()
    monkeypatch.setattr(dispatcher.subprocess, "Popen", spawn)
    assert dispatcher.ensure() == old
    assert spawn.call_count == 0
