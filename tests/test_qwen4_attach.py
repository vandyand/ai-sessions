import os
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock

import pytest

from ai_sessions import app, detached, launch_backends, new_session, qwen4_attach
from ai_sessions.harnesses import claude
from ai_sessions.platforms.windows import KillOnCloseJob


def ready(generation="g"):
    return dict(schema=1, state="ready", health="ok", generation=generation, model={"id": "qwen4"})


@pytest.fixture
def endpoint(monkeypatch, tmp_path):
    approved = tmp_path / "approved"
    root = approved / "work"
    root.mkdir(parents=True)
    monkeypatch.setenv("AI_SESSIONS_QWEN4_ROOT", str(approved))
    api = Mock()
    api.Refused = type("Refused", (Exception,), {})
    api.public_status.return_value = ready()
    api.acquire.return_value = (
        dict(
            schema=1,
            root=str(root),
            generation="g",
            lease_id="l",
            sandboxed=False,
            expires=2000,
            base_url="http://127.0.0.1:9000",
        ),
        "fake-token",
    )
    monkeypatch.setattr(qwen4_attach, "_load", lambda: api)
    monkeypatch.setattr(qwen4_attach.time, "time", lambda: 1000)
    return api, root


def test_generation_pinned_lease_released_on_spawn_failure(endpoint):
    api, root = endpoint
    with pytest.raises(OSError, match="spawn"):
        with qwen4_attach.acquire(root) as lease:
            assert lease.token == "fake-token"
            raise OSError("spawn")
    api.acquire.assert_called_once_with(str(root), ttl=600, label="ai-sessions", generation="g")
    api.release.assert_called_once_with("l", generation="g")


def test_lease_refuses_unapproved_root_and_unsupported_resume(endpoint):
    api, root = endpoint
    with pytest.raises(ValueError, match="root_not_allowed"):
        with qwen4_attach.acquire(root.parent):
            pytest.fail("acquired")
    api.acquire.assert_not_called()
    record = launch_backends.prepare("claude", "qwen4", cwd=root)
    with pytest.raises(ValueError, match="managed launcher"):
        launch_backends.environment("claude", record)


def test_renew_pins_generation_and_stops_on_replacement(endpoint):
    api, root = endpoint
    api.renew.return_value = dict(
        schema=1, generation="g2", lease_id="l", expires=5000, capped=False
    )
    with pytest.raises(ValueError, match="invalid_renewal"):
        with qwen4_attach.acquire(root) as lease:
            lease.next_renewal = 0
            lease.refresh()
    api.renew.assert_called_once_with("l", 600, generation="g")
    api.release.assert_called_once_with("l", generation="g")


def test_never_attaches_to_unready_endpoint_or_nonlocal_grant(endpoint):
    api, root = endpoint
    api.public_status.return_value = dict(schema=1, state="starting", health="not_ready")
    with pytest.raises(ValueError, match="not_ready"):
        with qwen4_attach.acquire(root):
            pytest.fail("acquired")
    api.acquire.assert_not_called()
    api.public_status.return_value = {**ready(), "model": {"id": "other"}}
    with pytest.raises(ValueError, match="unexpected_model"):
        with qwen4_attach.acquire(root):
            pytest.fail("acquired")
    api.acquire.assert_not_called()
    api.public_status.return_value = ready()
    meta, token = api.acquire.return_value
    api.acquire.return_value = ({**meta, "base_url": "https://api.anthropic.com"}, token)
    with pytest.raises(ValueError, match="invalid_lease"):
        with qwen4_attach.acquire(root):
            pytest.fail("acquired")
    api.release.assert_called_once_with("l", generation="g")


def test_relay_api_is_verified_before_executing(monkeypatch, tmp_path):
    monkeypatch.setenv("AI_SESSIONS_QWEN4_RELAY", str(tmp_path))
    (tmp_path / "endpoint2.py").write_text("raise SystemExit(99)", encoding="utf-8")
    with pytest.raises(ValueError, match="relay_revision_mismatch"):
        qwen4_attach._load()


@pytest.fixture
def managed(monkeypatch, tmp_path, endpoint):
    api, root = endpoint
    monkeypatch.chdir(root)
    flags = {"--bare": None, "--tools": "Read,Edit", "--model": "qwen4"}
    monkeypatch.setitem(claude.LAUNCH_BACKENDS["qwen4"], "attach", lambda _sid: (flags, {}))
    monkeypatch.setattr(new_session, "_interactive_executable", lambda _: "native.exe")
    monkeypatch.setattr(
        new_session, "_specs", lambda *_: dict.fromkeys([*flags, "--resume", "--session-id"], 0)
    )
    monkeypatch.setattr(new_session, "_started", lambda _: 15)
    monkeypatch.setattr(new_session, "_workspace_context", lambda *_: nullcontext())
    monkeypatch.setattr(new_session, "_remember", Mock())
    monkeypatch.setattr(launch_backends, "RECORDS", tmp_path / "records.json")
    monkeypatch.setattr(new_session, "apply_rules", Mock(side_effect=AssertionError("rules")))
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "parent-value")
    return api, root


def test_managed_restart_releases_before_reacquiring(monkeypatch, managed):
    api, root = managed
    meta, _ = api.acquire.return_value
    api.public_status.side_effect = [ready("g"), ready("g2")]
    api.acquire.side_effect = [
        (meta, "first"),
        ({**meta, "generation": "g2", "lease_id": "l2"}, "second"),
    ]
    processes = [Mock(pid=11), Mock(pid=12)]
    for process in processes:
        process.wait.return_value = 0
    commands = []

    def spawn(argv, *, cwd, env):
        commands.append((argv, cwd, dict(env)))
        process = processes[len(commands) - 1]
        return (process, Mock()) if os.name == "nt" else process

    monkeypatch.setattr(KillOnCloseJob, "start", spawn)
    monkeypatch.setattr(new_session.subprocess, "Popen", spawn)
    monkeypatch.setattr(new_session, "_closed", Mock(side_effect=["", None]))
    record = launch_backends.prepare("claude", "qwen4", cwd=root)
    assert new_session.run("claude", [], backend=record) == 0
    first, second = commands
    assert first[1] == second[1] == str(root)
    assert first[0][-2] == "--session-id"
    assert second[0][-2:] == ["--resume", first[0][-1]]
    for (_, _, env), token in zip(commands, ("first", "second"), strict=True):
        assert env["ANTHROPIC_AUTH_TOKEN"] == token
        assert env["ANTHROPIC_API_KEY"] == ""
        assert env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:9000"
    assert os.environ["ANTHROPIC_AUTH_TOKEN"] == "parent-value"
    assert all(secret not in launch_backends.RECORDS.read_text() for secret in ("first", "second"))
    assert [call[0] for call in api.mock_calls] == [
        "public_status",
        "acquire",
        "release",
        "public_status",
        "acquire",
        "release",
    ]


def test_managed_refuses_unsafe_native_args_and_releases_on_failed_spawn(monkeypatch, managed):
    api, root = managed
    failed = Mock(side_effect=OSError("spawn"))
    monkeypatch.setattr(KillOnCloseJob, "start", failed)
    monkeypatch.setattr(new_session.subprocess, "Popen", failed)
    record = launch_backends.prepare("claude", "qwen4", cwd=root)
    with pytest.raises(ValueError, match="no native arguments"):
        new_session.run("claude", ["--tools", "Bash"], backend=record)
    api.acquire.assert_not_called()
    with pytest.raises(OSError, match="spawn"):
        new_session.run("claude", [], backend=record)
    api.release.assert_called_once_with("l", generation="g")


def test_restart_exact_pilot_id_uses_existing_managed_restart_path(monkeypatch, tmp_path):
    monkeypatch.setattr(launch_backends, "RECORDS", tmp_path / "records.json")
    launch_backends.remember("claude", "sid", {"backend": "qwen4", "model": "qwen4"})
    monkeypatch.setattr(
        detached,
        "remembered",
        lambda: {
            "owned": {
                "tool": "claude",
                "session_id": "sid",
                "new_launcher": True,
                "pid": 11,
                "started": 15,
            }
        },
    )
    monkeypatch.setattr(detached, "_live_remembered", lambda _: True)
    request, stop = Mock(), Mock(return_value="")
    monkeypatch.setattr(detached, "request_restart", request)
    monkeypatch.setattr(detached, "stop_for_restart", stop)
    assert app.restart_here(reference="claude:sid") == 0
    request.assert_called_once_with("owned", "")
    assert stop.call_args.args[:2] == (11, 15.0)


def test_ordinary_resume_refuses_before_bridging(monkeypatch, tmp_path):
    monkeypatch.setattr(launch_backends, "RECORDS", tmp_path / "records.json")
    launch_backends.remember("claude", "sid", {"backend": "qwen4", "model": "qwen4"})
    session = app.Session("claude", "sid", "pilot", str(tmp_path), 0, 0, "", False, "")
    monkeypatch.setattr(app, "prepare_launch", Mock(side_effect=AssertionError("bridged")))
    assert app.launch(session, None) == 2


@pytest.mark.skipif(os.name != "nt", reason="native Windows pilot")
def test_pilot_flags_and_environment_disable_local_customization(monkeypatch, tmp_path):
    import winreg

    monkeypatch.setattr(claude, "APP_CONFIG_DIR", tmp_path)
    monkeypatch.setattr(winreg, "OpenKey", Mock(side_effect=FileNotFoundError))
    for key in ("ProgramFiles", "ProgramW6432"):
        monkeypatch.setenv(key, str(tmp_path))
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "unrelated")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://example.invalid")
    flags, env = claude.qwen4_launch_settings("sid")
    assert {"--bare", "--safe-mode", "--restricted", "--strict-mcp-config"} <= flags.keys()
    assert flags["--tools"].split(",") == ["Read", "Write", "Edit", "Glob", "Grep"]
    assert flags["--settings"] == '{"disableAllHooks":true}'
    assert flags["--mcp-config"] == '{"mcpServers":{}}'
    assert flags["--setting-sources"] == ""
    assert flags["--permission-mode"] == "default"
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in env and "ANTHROPIC_BASE_URL" not in env
    assert env["CLAUDE_CONFIG_DIR"] == str(tmp_path / "qwen4-native" / "sid")
    policy = tmp_path / "ClaudeCode" / "managed-settings.json"
    policy.parent.mkdir()
    policy.touch()
    with pytest.raises(ValueError, match="cannot isolate"):
        claude.qwen4_launch_settings("sid")


def test_pinned_fake_endpoint():
    relay = os.environ.get("AI_SESSIONS_QWEN4_TEST_RELAY")
    if not relay:
        pytest.skip("Set AI_SESSIONS_QWEN4_TEST_RELAY to an archive of ba967e3 endpoint-v2.")
    program = """
import os
import sys
from ai_sessions import qwen4_attach

os.environ["AI_SESSIONS_QWEN4_RELAY"] = sys.argv[1]
qwen4_attach._load()
sys.path.insert(0, sys.argv[1])
from fake_endpoint import FakeEndpoint

with FakeEndpoint() as endpoint:
    os.environ["AI_SESSIONS_QWEN4_ROOT"] = str(endpoint.allowed)
    root = endpoint.root("pilot")
    with qwen4_attach.acquire(root) as first:
        assert first.generation == endpoint.generation
        assert endpoint.endpoint2.public_status()["active_leases"] == 1
        first.next_renewal = 0
        first.refresh()
    assert endpoint.endpoint2.public_status()["active_leases"] == 0
    endpoint.replace()
    with qwen4_attach.acquire(root) as second:
        assert second.generation == endpoint.generation != first.generation
    assert endpoint.endpoint2.public_status()["active_leases"] == 0
"""
    subprocess.run(
        [sys.executable, "-B", "-c", program, str(Path(relay).resolve(strict=True))],
        check=True,
        timeout=60,
    )
