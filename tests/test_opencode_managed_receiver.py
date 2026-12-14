from contextlib import ExitStack, contextmanager
from types import SimpleNamespace

import psutil
import pytest

from ai_sessions import new_session
from ai_sessions.harnesses import messaging_opencode, opencode_client
from ai_sessions.messaging import install, store


@pytest.fixture
def managed_client(monkeypatch, tmp_path):
    monkeypatch.setattr(install, "settings", lambda: {"enabled": True})
    monkeypatch.delenv("AI_SESSIONS_SUPERVISOR", raising=False)
    monkeypatch.setattr(
        new_session,
        "_specs",
        lambda *_: new_session.option_specs("""
            --standalone
            --server string
            --prompt string
            --model string
            --session, -s string
        """),
    )
    return SimpleNamespace(session_id="ses_fixture", cwd=str(tmp_path), session_role="ses")


@pytest.mark.parametrize("server", [["--server", "http://other"], ["--server=http://other"]])
def test_seeded_launch_rejects_server_before_starting_owner(monkeypatch, managed_client, server):
    monkeypatch.setattr(
        messaging_opencode, "launch_owner", lambda *_: pytest.fail("owner must not start")
    )
    argv = ["opencode", "--standalone", *server, "--session", managed_client.session_id]
    with ExitStack() as resources, pytest.raises(ValueError, match="local server"):
        opencode_client.attach("opencode", managed_client, managed_client.cwd, argv, {}, resources)


@pytest.mark.parametrize("prompt", ["--server", "--server=http://other", "--standalone"])
@pytest.mark.parametrize("explicit_standalone", [True, False])
def test_seeded_launch_preserves_flag_shaped_prompt(
    monkeypatch, managed_client, prompt, explicit_standalone
):
    @contextmanager
    def launch_owner(*_):
        yield SimpleNamespace(url="http://127.0.0.1:12345"), {}

    monkeypatch.setattr(messaging_opencode, "launch_owner", launch_owner)
    args = ["--prompt", prompt, "--model", "test/model", "--session", managed_client.session_id]
    client_args = [*args, "--standalone"] if explicit_standalone else args
    server = ["--server", "http://127.0.0.1:12345"]
    with ExitStack() as resources:
        argv, _, _ = opencode_client.attach(
            "opencode",
            managed_client,
            managed_client.cwd,
            ["opencode", *client_args],
            {},
            resources,
        )
    assert argv == ["opencode", *(args + server if explicit_standalone else server + args)]


@pytest.mark.parametrize(
    ("owner_started", "owner_status", "live"),
    [
        (None, psutil.STATUS_RUNNING, False),
        (3.0, psutil.STATUS_RUNNING, False),
        (2.0, psutil.STATUS_ZOMBIE, False),
        (2.0, psutil.STATUS_RUNNING, True),
    ],
)
def test_managed_receiver_checks_owner_generation_for_discovery_and_delivery(
    monkeypatch, tmp_path, owner_started, owner_status, live
):
    monkeypatch.setattr(store, "ROOT", tmp_path)
    address = (
        r"\\.\pipe\ais-opencode-0123456789abcdef0123456789abcdef"
        if messaging_opencode.os.name == "nt"
        else str(tmp_path / "ais-opencode.sock")
    )
    row = dict(
        tool="opencode",
        session_id="ses_fixture",
        pid=101,
        started=1.0,
        owner_pid=102,
        owner_started=2.0,
        address=address,
    )
    store.save_receiver(row)

    def process(pid):
        started = {101: 1.0, 102: owner_started}[pid]
        if started is None:
            raise psutil.NoSuchProcess(pid)
        return SimpleNamespace(
            is_running=lambda: True, create_time=lambda: started, status=lambda: owner_status
        )

    monkeypatch.setattr(psutil, "Process", process)
    if live:
        assert [receiver["session_id"] for receiver in store.receivers()] == ["ses_fixture"]
    else:
        assert store.receivers() == []
        monkeypatch.setattr(
            messaging_opencode,
            "Client",
            lambda *_: pytest.fail("stale owner must not be contacted"),
        )
        assert messaging_opencode.send(row, "fixture", "message", {})["status"] == "unavailable"

    assert store.is_live({"tool": "claude", "pid": 101, "started": 1.0})
    assert store.is_live({**row, "tool": "fixture-harness"}) is live
    assert not store.is_live({"pid": 101, "started": 1.0, "owner_pid": 101})
    assert not store.is_live({"pid": 101, "started": 1.0, "owner_started": 1.0})
