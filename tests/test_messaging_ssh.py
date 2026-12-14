import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

from ai_sessions.messaging import cli, store

A = dict(machine="alpha", tool="codex", session_id="a", home="/a", generation="1")
B = dict(machine="beta", tool="claude", session_id="b", home="/b", generation="2")


def _successful_ssh(*args, stdout, **kwargs):
    stdout.write(b'{"status":"ok"}')
    return type("Result", (), {"returncode": 0})()


def test_local_config_applies_codex_executable_for_sender_discovery(tmp_path, monkeypatch):
    import json

    from ai_sessions.messaging import ssh_transport as ssh

    monkeypatch.setattr(store, "ROOT", tmp_path)
    # Record the variable so the value config() sets is removed after the test.
    monkeypatch.setenv("AI_SESSIONS_CODEX_RPC_EXECUTABLE", "unset")
    monkeypatch.delenv("AI_SESSIONS_CODEX_RPC_EXECUTABLE")
    (tmp_path / "ssh.json").write_text(
        json.dumps({"machine": "alpha", "hosts": {}, "codex_rpc_executable": "/opt/codex"})
    )
    ssh.config()
    import os

    assert os.environ["AI_SESSIONS_CODEX_RPC_EXECUTABLE"] == "/opt/codex"


def test_local_config_selects_ssh_client(tmp_path, monkeypatch):
    import json

    from ai_sessions.messaging import ssh_transport as ssh

    monkeypatch.setattr(store, "ROOT", tmp_path)
    # Record the variable so the value config() sets is removed after the test.
    monkeypatch.setenv("AI_SESSIONS_SSH_EXECUTABLE", "unset")
    monkeypatch.delenv("AI_SESSIONS_SSH_EXECUTABLE")
    (tmp_path / "ssh.json").write_text(
        json.dumps(
            {"machine": "alpha", "hosts": {}, "ssh_executable": "C:/Program Files/Git/ssh.exe"}
        )
    )
    ssh.config()
    with patch.object(ssh.subprocess, "run", side_effect=_successful_ssh) as run:
        ssh.request({"alias": "host", "helper": "/usr/bin/sessions"}, {"action": "discover"})
    assert run.call_args.args[0][0] == "C:/Program Files/Git/ssh.exe"


@pytest.mark.parametrize(
    "helper", ["C:/Program Files/ai-sessions/sessions.exe", "/home/my user/bin/sessions"]
)
def test_helper_path_with_spaces_is_quoted_as_one_command(helper):
    from ai_sessions.messaging import ssh_transport as ssh

    with patch.object(ssh.subprocess, "run", side_effect=_successful_ssh) as run:
        assert (
            ssh.request({"alias": "host", "helper": helper}, {"action": "discover"})["status"]
            == "ok"
        )
    assert run.call_args.args[0][-1] == f'"{helper}" messaging ssh-helper'


def test_powershell_remote_uses_call_operator_for_path_with_spaces():
    from ai_sessions.messaging import ssh_transport as ssh

    host = {"alias": "host", "helper": "C:/Program Files/sessions.exe", "shell": "powershell"}
    with patch.object(ssh.subprocess, "run", side_effect=_successful_ssh) as run:
        ssh.request(host, {"action": "discover"})
    assert run.call_args.args[0][-1] == '& "C:/Program Files/sessions.exe" messaging ssh-helper'


def test_request_is_newline_framed():
    from ai_sessions.messaging import ssh_transport as ssh

    with patch.object(ssh.subprocess, "run", side_effect=_successful_ssh) as run:
        ssh.request({"alias": "host", "helper": "/usr/bin/sessions"}, {"action": "discover"})
    assert run.call_args.kwargs["input"].endswith(b"\n")


def test_helper_reads_one_frame_without_waiting_for_eof(monkeypatch, capsys):
    import io

    from ai_sessions.messaging import ssh_transport as ssh

    class FramedInput(io.BytesIO):
        def read(self, *args):
            raise AssertionError("must not wait for EOF")

    class Input:
        buffer = FramedInput(b'{"version":1,"action":"discover"}\n')

    monkeypatch.setattr(ssh.sys, "stdin", Input())
    monkeypatch.setattr(ssh, "config", lambda: {"machine": "alpha", "hosts": {}})
    monkeypatch.setattr(ssh, "handle", lambda request, cfg: {"status": request["action"]})
    assert ssh.helper() == 0
    assert '"status": "discover"' in capsys.readouterr().out


def test_incoming_is_reserved_once_and_reply_correlates():
    from ai_sessions.messaging import ssh_transport as ssh

    with tempfile.TemporaryDirectory() as d, patch.object(store, "ROOT", Path(d)):
        config = {
            "machine": "beta",
            "hosts": {"alpha": {"alias": "alpha-ssh", "helper": "/bin/sessions"}},
        }
        req = {
            "version": 1,
            "action": "send",
            "message_id": "12345678-1234-4234-8234-123456789abc",
            "sender": A,
            "recipient": B,
            "text": "hi",
        }
        local = {k: v for k, v in B.items() if k != "machine"}
        with (
            patch.object(cli, "reachable", return_value=[local]),
            patch.object(cli, "deliver", return_value={"status": "submitted"}) as delivery,
        ):
            assert ssh.handle(req, config)["status"] == "submitted"
            assert ssh.handle(req, config)["status"] == "uncertain"
            assert delivery.call_count == 1
        assert store.receipt(req["message_id"])["sender"] == A


def test_alias_and_sender_machine_validation():
    from ai_sessions.messaging import ssh_transport as ssh

    with pytest.raises(ValueError):
        ssh.validate_config({"machine": "alpha", "hosts": {"beta": "-oProxyCommand=bad"}})
    with pytest.raises(ValueError):
        ssh.handle(
            {"version": 1, "action": "send", "sender": {**A, "machine": "evil"}},
            {"machine": "beta", "hosts": {"alpha": {"alias": "host", "helper": "/bin/sessions"}}},
        )


def test_remote_send_failure_never_retries():
    from ai_sessions.messaging import ssh_transport as ssh

    with patch.object(ssh.subprocess, "run", side_effect=TimeoutError) as run:
        result = ssh.request(
            {"alias": "host", "helper": "/usr/bin/sessions"}, {"version": 1, "action": "send"}
        )
    assert result["status"] == "uncertain"
    assert run.call_count == 1


def test_remote_cli_send_and_reply_use_pinned_addresses():
    from ai_sessions.messaging import ssh_transport as ssh

    local = {k: v for k, v in A.items() if k != "machine"}
    cfg = {"machine": "alpha", "hosts": {"beta": {"alias": "beta", "helper": "/usr/bin/sessions"}}}
    calls = []

    def request(host, payload):
        calls.append(payload)
        if payload["action"] == "discover":
            return {"status": "ok", "machine": "beta", "receivers": [B]}
        return {"status": "accepted"}

    with (
        tempfile.TemporaryDirectory() as d,
        patch.object(store, "ROOT", Path(d)),
        patch.object(cli, "reachable", return_value=[local]),
        patch.object(ssh, "config", return_value=cfg),
        patch.object(ssh, "request", side_effect=request),
    ):
        code, row = cli.send_message("beta::claude:b", "hello", "codex:a")
        assert code == 0
        assert row["sender"] == A and row["recipient"] == B
        assert calls[-1]["recipient"] == B
        assert store.receipt(row["message_id"])["recipient"] == B


def test_remote_reply_is_correlated_on_original_machine():
    from ai_sessions.messaging import ssh_transport as ssh

    cfg = {"machine": "alpha", "hosts": {"beta": {"alias": "beta", "helper": "/bin/sessions"}}}
    original = "12345678-1234-4234-8234-123456789abc"
    reply = "12345678-1234-4234-8234-123456789abd"
    req = {
        "version": 1,
        "action": "send",
        "message_id": reply,
        "sender": B,
        "recipient": A,
        "reply_to": original,
        "text": "response",
    }
    local = {k: v for k, v in A.items() if k != "machine"}
    with tempfile.TemporaryDirectory() as d, patch.object(store, "ROOT", Path(d)):
        store.save_receipt(
            {"message_id": original, "sender": A, "recipient": B, "status": "accepted"}
        )
        with (
            patch.object(cli, "reachable", return_value=[local]),
            patch.object(cli, "deliver", return_value={"status": "accepted"}),
        ):
            assert ssh.handle(req, cfg)["status"] == "accepted"
        assert store.receipt(original)["acknowledged_by"] == reply
        assert store.receipt(reply)["reply_to"] == original


def test_cross_host_reply_updates_both_incoming_and_origin_receipts():
    from ai_sessions.messaging import ssh_transport as ssh

    local = {k: v for k, v in B.items() if k != "machine"}
    cfg = {"machine": "beta", "hosts": {"alpha": {"alias": "alpha", "helper": "/usr/bin/sessions"}}}
    original = "12345678-1234-4234-8234-123456789abc"

    def request(host, payload):
        if payload["action"] == "discover":
            return {"status": "ok", "machine": "alpha", "receivers": [A]}
        return {"status": "accepted"}

    with (
        tempfile.TemporaryDirectory() as d,
        patch.object(store, "ROOT", Path(d)),
        patch.object(cli, "reachable", return_value=[local]),
        patch.object(ssh, "config", return_value=cfg),
        patch.object(ssh, "request", side_effect=request),
    ):
        store.save_receipt(
            {"message_id": original, "sender": A, "recipient": B, "status": "submitted"}
        )
        code, row = cli.reply_message(original, "reply", "claude:b")
        assert code == 0
        assert store.receipt(original)["acknowledged_by"] == row["message_id"]


def test_stale_generation_and_mismatched_reply_never_deliver():
    from ai_sessions.messaging import ssh_transport as ssh

    cfg = {"machine": "beta", "hosts": {"alpha": {"alias": "alpha", "helper": "/usr/bin/sessions"}}}
    mid = "12345678-1234-4234-8234-123456789abc"
    req = {
        "version": 1,
        "action": "send",
        "message_id": mid,
        "sender": A,
        "recipient": B,
        "text": "hi",
    }
    replaced = {**{k: v for k, v in B.items() if k != "machine"}, "generation": "new"}
    with (
        tempfile.TemporaryDirectory() as d,
        patch.object(store, "ROOT", Path(d)),
        patch.object(cli, "reachable", return_value=[replaced]),
        patch.object(cli, "deliver") as delivery,
    ):
        assert ssh.handle(req, cfg)["status"] == "unavailable"
        with pytest.raises(ValueError, match="reply does not match"):
            ssh.handle({**req, "reply_to": mid}, cfg)
        delivery.assert_not_called()


def test_invalid_remote_helper_and_host_identity_rejected():
    from ai_sessions.messaging import ssh_transport as ssh

    with pytest.raises(ValueError):
        ssh.validate_config(
            {
                "machine": "alpha",
                "hosts": {"beta": {"alias": "beta", "helper": "/bin/sessions;evil"}},
            }
        )
    cfg = {"machine": "alpha", "hosts": {"beta": {"alias": "beta", "helper": "/bin/sessions"}}}
    with patch.object(
        ssh, "request", return_value={"status": "ok", "machine": "other", "receivers": []}
    ):
        assert ssh.discover("beta", cfg)["status"] == "unavailable"


def test_generic_harness_address_is_not_restricted_to_codex_and_claude():
    from ai_sessions.messaging import ssh_transport as ssh

    grok = {**B, "tool": "grok"}
    assert ssh._address(grok) == grok


def test_harness_without_messaging_adapter_is_explicitly_unavailable():
    from dataclasses import replace

    from ai_sessions.messaging import ssh_transport as ssh
    from ai_sessions.registry import REGISTRY

    cfg = {"machine": "beta", "hosts": {"alpha": {"alias": "alpha", "helper": "/bin/sessions"}}}
    req = {
        "version": 1,
        "action": "send",
        "message_id": "12345678-1234-4234-8234-123456789abc",
        "sender": A,
        "recipient": {**B, "tool": "opencode"},
        "text": "hi",
    }
    with REGISTRY.temporary(replace(REGISTRY.get("opencode"), messaging=None)):
        result = ssh.handle(req, cfg)
    assert result["status"] == "unavailable"
    assert "adapter" in result["reason"].lower()
