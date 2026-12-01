import json

from ai_sessions.messaging import cli, ssh_transport


def test_default_status_includes_local_and_remote_hosts(monkeypatch, capsys):
    local = {"tool": "codex", "session_id": "local-id", "home": "/home", "generation": "1"}
    remote = {"tool": "claude", "session_id": "remote-id", "endpoint": "claude:remote-id@h"}
    monkeypatch.setattr(cli, "reachable", lambda: [local])
    monkeypatch.setattr(cli.install, "settings", lambda: {"enabled": True})
    monkeypatch.setattr(
        ssh_transport, "config", lambda: {"machine": "home", "hosts": {"pro": {}, "elite": {}}}
    )

    def discover(machine, cfg, **kwargs):
        if machine == "elite":
            return {"status": "unavailable", "reason": "offline"}
        return {"status": "ok", "machine": machine, "receivers": [remote]}

    monkeypatch.setattr(ssh_transport, "discover", discover)
    assert cli.main(["messaging", "status", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["receivers"] == [local]
    assert result["hosts"]["pro"]["receivers"] == [remote]
    assert result["hosts"]["elite"]["status"] == "unavailable"
    assert cli.main(["messaging", "status"]) == 0
    output = capsys.readouterr().out
    assert "pro::claude:remote-id@h" in output
    assert "elite" in output and "unavailable" in output.lower()


def test_local_only_skips_remote_queries(monkeypatch, capsys):
    monkeypatch.setattr(cli, "reachable", lambda: [])
    monkeypatch.setattr(cli.install, "settings", lambda: {"enabled": True})
    monkeypatch.setattr(ssh_transport, "config", lambda: (_ for _ in ()).throw(AssertionError()))
    assert cli.main(["messaging", "status", "--local", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["receivers"] == []


def test_missing_config_preserves_local_status(monkeypatch, capsys):
    monkeypatch.setattr(cli, "reachable", lambda: [])
    monkeypatch.setattr(cli.install, "settings", lambda: {"enabled": False})
    monkeypatch.setattr(ssh_transport, "config", lambda: (_ for _ in ()).throw(FileNotFoundError()))
    assert cli.main(["messaging", "status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"enabled": False, "receivers": []}


def test_bad_config_reports_error_without_hiding_local_sessions(monkeypatch, capsys):
    monkeypatch.setattr(cli, "reachable", lambda: [{"session_id": "local"}])
    monkeypatch.setattr(cli.install, "settings", lambda: {"enabled": True})
    monkeypatch.setattr(ssh_transport, "config", lambda: (_ for _ in ()).throw(ValueError()))
    assert cli.main(["messaging", "status", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["receivers"] == [{"session_id": "local"}]
    assert "configuration" in result["hosts_error"]


def test_explicit_host_remains_remote_only(monkeypatch, capsys):
    monkeypatch.setattr(ssh_transport, "discover", lambda host: {"status": "ok", "machine": host})
    monkeypatch.setattr(cli, "reachable", lambda: (_ for _ in ()).throw(AssertionError()))
    assert cli.main(["messaging", "status", "--host", "local", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["machine"] == "local"


def test_local_and_remote_discovery_overlap(monkeypatch, capsys):
    import threading

    remote_started = threading.Event()

    def local():
        assert remote_started.wait(2), "remote discovery did not start while local was running"
        return []

    def remote(name, cfg, **kwargs):
        remote_started.set()
        return {"status": "ok", "machine": name, "receivers": []}

    monkeypatch.setattr(cli, "reachable", local)
    monkeypatch.setattr(cli.install, "settings", lambda: {"enabled": True})
    monkeypatch.setattr(ssh_transport, "config", lambda: {"machine": "home", "hosts": {"pro": {}}})
    monkeypatch.setattr(ssh_transport, "discover", remote)
    assert cli.main(["messaging", "status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["hosts"]["pro"]["status"] == "ok"
