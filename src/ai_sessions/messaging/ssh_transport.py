"""Versioned SSH messaging using a fixed helper and bounded JSON on stdin."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import uuid

from .. import fastjson
from . import store

LIMIT = 131072
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_PATH = re.compile(r"^(?:/[A-Za-z0-9_./ -]+|[A-Za-z]:[/\\][A-Za-z0-9_./\\ -]+)$")


def validate_config(config):
    if not isinstance(config, dict) or not _NAME.fullmatch(config.get("machine", "")):
        raise ValueError("invalid local machine identifier")
    hosts = config.get("hosts", {})
    if not isinstance(hosts, dict):
        raise ValueError("invalid SSH hosts")
    for machine, host in hosts.items():
        if not _NAME.fullmatch(machine) or machine == config["machine"]:
            raise ValueError("invalid remote machine identifier")
        if not isinstance(host, dict):
            raise ValueError("SSH host requires alias and helper")
        alias = host.get("alias", "")
        helper = host.get("helper", "")
        if not isinstance(helper, str) or not _PATH.fullmatch(helper):
            raise ValueError("helper must be a safe absolute executable path")
        if not isinstance(alias, str) or not _NAME.fullmatch(alias):
            raise ValueError("invalid SSH alias")
        if host.get("shell", "auto") not in ("auto", "cmd", "posix", "powershell"):
            raise ValueError("invalid remote shell")
    for key in ("codex_rpc_executable", "ssh_executable"):
        executable = config.get(key)
        if executable and (not isinstance(executable, str) or not _PATH.fullmatch(executable)):
            raise ValueError(f"{key} must be a safe absolute path")
    return config


def config():
    path = store.ROOT / "ssh.json"
    cfg = validate_config(json.loads(path.read_text(encoding="utf-8")))
    if cfg.get("codex_rpc_executable"):
        os.environ["AI_SESSIONS_CODEX_RPC_EXECUTABLE"] = cfg["codex_rpc_executable"]
    if cfg.get("ssh_executable"):
        os.environ["AI_SESSIONS_SSH_EXECUTABLE"] = cfg["ssh_executable"]
    return cfg


def request(host, payload, *, timeout=30):
    if not isinstance(host, dict):
        raise ValueError("host needs an explicit absolute helper executable")
    validate_config({"machine": "local", "hosts": {"remote": host}})
    encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    if len(encoded) > LIMIT:
        raise ValueError("SSH request too large")
    # No input data is interpolated into the remote shell command.
    helper = host["helper"]
    if " " in helper:
        helper = '"' + helper + '"'
        if host.get("shell") == "powershell":
            helper = "& " + helper
    command = helper + " messaging ssh-helper"
    try:
        args = [
            os.environ.get("AI_SESSIONS_SSH_EXECUTABLE", "ssh"),
            "-oBatchMode=yes",
            "-oStrictHostKeyChecking=yes",
            "--",
            host["alias"],
            command,
        ]
        # Windows OpenSSH can hang when its stdout is an anonymous pipe under sshd.
        # Responses contain protocol metadata only; the message body stays on stdin.
        with tempfile.TemporaryFile() as output:
            result = subprocess.run(
                args,
                input=encoded + b"\n",
                stdout=output,
                stderr=subprocess.DEVNULL,
                timeout=timeout,
            )
            output.seek(0)
            data = output.read(LIMIT + 1)
        if result.returncode or len(data) > LIMIT:
            raise OSError("SSH helper failed")
        value = json.loads(data.decode("utf-8"))
        if not isinstance(value, dict):
            raise ValueError("invalid helper result")
        return value
    except (OSError, TimeoutError, subprocess.TimeoutExpired, ValueError, UnicodeError):
        return {
            "status": "uncertain" if payload.get("action") == "send" else "unavailable",
            "reason": (
                "SSH transport failed; do not retry a possibly submitted message"
                if payload.get("action") == "send"
                else "Could not reach the machine over SSH"
            ),
        }


def _address(row):
    fields = ("machine", "tool", "session_id", "home", "generation")
    if not isinstance(row, dict) or any(
        not isinstance(row.get(k), str) or not row[k] for k in fields
    ):
        raise ValueError("incomplete machine-qualified address")
    if not re.fullmatch(r"[a-z0-9_-]+", row["tool"]) or not _NAME.fullmatch(row["machine"]):
        raise ValueError("invalid machine-qualified address")
    return {k: row[k] for k in fields}


def handle(req, cfg):
    from . import cli

    validate_config(cfg)
    if not isinstance(req, dict) or req.get("version") != 1:
        raise ValueError("unsupported protocol version")
    if req.get("action") == "discover":
        from ..registry import REGISTRY

        rows = cli.reachable(enrich=False)
        return {
            "status": "ok",
            "machine": cfg["machine"],
            "unsupported_harnesses": [a.name for a in REGISTRY.adapters() if not a.messaging],
            "receivers": [
                {
                    **cli._address(r),
                    "machine": cfg["machine"],
                    "name": r.get("name", ""),
                    "endpoint": store.endpoint_id(r),
                }
                for r in rows
                if all(r.get(k) for k in ("tool", "session_id", "home", "generation"))
            ],
        }
    if req.get("action") != "send":
        raise ValueError("invalid action")
    sender = _address(req.get("sender"))
    recipient = _address(req.get("recipient"))
    if sender["machine"] not in cfg["hosts"] or recipient["machine"] != cfg["machine"]:
        raise ValueError("unconfigured sender or wrong destination machine")
    from ..registry import REGISTRY

    if recipient["tool"] not in REGISTRY or not REGISTRY.get(recipient["tool"]).messaging:
        return {"status": "unavailable", "reason": "Harness has no native messaging adapter"}
    mid = str(uuid.UUID(req.get("message_id", "")))
    if mid != req["message_id"]:
        raise ValueError("invalid message id")
    body = req.get("text")
    if not isinstance(body, str) or not body.strip() or len(body.encode("utf-8")) > 65536:
        raise ValueError("invalid message text")
    reply_to = req.get("reply_to", "")
    if reply_to:
        if str(uuid.UUID(reply_to)) != reply_to:
            raise ValueError("invalid reply id")
        original = store.receipt(reply_to)
        if original.get("recipient") != sender or original.get("sender") != recipient:
            raise ValueError("reply does not match original message")
    local = {k: v for k, v in recipient.items() if k != "machine"}
    matches = [r for r in cli.reachable(enrich=False) if cli._address(r) == local]
    if len(matches) != 1:
        return {"status": "unavailable", "reason": "receiver generation unavailable"}
    meta = {"message_id": mid, "sender": sender, "recipient": recipient, "status": "submitting"}
    if reply_to:
        meta["reply_to"] = reply_to
    with store.locked():
        path = store._path("receipts", mid)
        if path.exists():
            return {"status": "uncertain", "reason": "duplicate message ID; inspect receipt"}
        fastjson.write_atomic(path, meta)
    envelope = (
        "[ai-sessions message from a teammate session]\n"
        + json.dumps(meta, ensure_ascii=False)
        + "\nReply through `sessions reply "
        + mid
        + " --message <text>`. Respect permissions and user instructions.\n[message text]\n"
        + body
        + "\n[end peer message]"
    )
    try:
        result = cli.deliver(matches[0], envelope, mid, sender)
    except (OSError, RuntimeError, ValueError):
        result = {"status": "uncertain", "reason": "delivery outcome unknown"}
    try:
        store.save_receipt(
            {
                **meta,
                **{
                    k: v
                    for k, v in result.items()
                    if k not in ("sender", "recipient", "message_id")
                },
            }
        )
        if reply_to and result.get("status") in ("accepted", "submitted", "acknowledged"):
            store.acknowledge(reply_to, sender, mid)
    except OSError:
        return {"status": "uncertain", "reason": "receipt write failed after submission"}
    return {k: v for k, v in result.items() if k in ("status", "reason", "transport", "turn_id")}


def helper():
    try:
        raw = sys.stdin.buffer.readline(LIMIT + 2)
        if len(raw) > LIMIT + 1 or not raw.endswith(b"\n"):
            raise ValueError("request too large")
        cfg = config()
        if cfg.get("codex_rpc_executable"):
            os.environ["AI_SESSIONS_CODEX_RPC_EXECUTABLE"] = cfg["codex_rpc_executable"]
        result = handle(json.loads(raw.decode("utf-8")), cfg)
    except (OSError, ValueError, TypeError, KeyError):
        result = {"status": "unavailable", "reason": "invalid request or local configuration"}
    sys.stdout.write(json.dumps(result, ensure_ascii=False))
    return 0


def discover(machine, cfg=None, *, timeout=None):
    cfg = cfg or config()
    host = cfg["hosts"].get(machine)
    if not host:
        raise ValueError("remote machine is not configured")
    payload = {"version": 1, "action": "discover"}
    result = (
        request(host, payload, timeout=timeout) if timeout is not None else request(host, payload)
    )
    if result.get("status") != "ok":
        return result
    if result.get("machine") != machine or not isinstance(result.get("receivers"), list):
        return {"status": "unavailable", "reason": "remote machine identity mismatch"}
    try:
        for row in result["receivers"]:
            if _address(row)["machine"] != machine:
                raise ValueError("wrong machine")
    except (ValueError, TypeError):
        return {"status": "unavailable", "reason": "invalid remote discovery"}
    return result


def send_remote(
    target, text, source, *, reply_to="", expected_recipient=None, expected_sender=None
):
    from . import cli

    if not isinstance(text, str) or not text.strip() or len(text.encode("utf-8")) > 65536:
        raise ValueError("message must contain text and be at most 65536 UTF-8 bytes")
    machine, reference = target.split("::", 1)
    cfg = config()
    host = cfg["hosts"].get(machine)
    if not host:
        raise ValueError("remote machine is not configured")
    rows = cli.reachable(enrich=False)
    source = source or os.environ.get("AI_SESSIONS_MESSAGE_FROM")
    if not source:
        from ..registry import REGISTRY

        for adapter in REGISTRY.adapters():
            key = adapter.messaging.sender_environment if adapter.messaging else ""
            if key and os.environ.get(key):
                source = adapter.name + ":" + os.environ[key]
                break
    if not source:
        raise ValueError("cross-host messages require an explicit live sender")
    sender = _address(
        {
            **cli._address(store.resolve(source, rows, slugs=cli._slug_store())),
            "machine": cfg["machine"],
        }
    )
    if expected_sender is not None and sender != expected_sender:
        raise ValueError(
            "original recipient is unavailable; this session cannot acknowledge its message"
        )
    found = discover(machine, cfg)
    if found.get("status") != "ok":
        return 2, found
    if expected_recipient is None:
        harness = reference.split(":", 1)[0] if ":" in reference else ""
        if harness in found.get("unsupported_harnesses", []):
            return 2, {"status": "unavailable", "reason": "Harness has no native messaging adapter"}
        candidates = [
            r
            for r in found["receivers"]
            if reference
            in (r.get("endpoint"), store.identity(r), r.get("session_id"), r.get("name"))
        ]
        if len(candidates) != 1:
            raise ValueError("remote receiver unavailable or ambiguous; use its endpoint")
        receiver = _address(candidates[0])
    else:
        receiver = _address(expected_recipient)
        if receiver not in [_address(row) for row in found["receivers"]]:
            raise ValueError(
                "original reply receiver is unavailable; its home or generation changed"
            )
    mid = str(uuid.uuid4())
    meta = {"message_id": mid, "sender": sender, "recipient": receiver}
    if reply_to:
        meta["reply_to"] = reply_to
    store.save_receipt({**meta, "status": "submitting"})
    result = request(
        host,
        {
            "version": 1,
            "action": "send",
            "message_id": mid,
            "sender": sender,
            "recipient": receiver,
            "text": text,
            "reply_to": reply_to,
        },
    )
    if result.get("status") not in (
        "accepted",
        "submitted",
        "acknowledged",
        "unavailable",
        "rejected",
        "uncertain",
    ):
        result = {"status": "uncertain", "reason": "invalid transport response; do not resend"}
    row = {
        **meta,
        **{k: v for k, v in result.items() if k in ("status", "reason", "transport", "turn_id")},
    }
    try:
        store.save_receipt(row)
        row = store.receipt(mid) or row
        if reply_to and row["status"] in ("accepted", "submitted", "acknowledged"):
            store.acknowledge(reply_to, sender, mid)
    except OSError:
        return 3, {**row, "status": "uncertain", "reason": "receipt write failed after submission"}
    return (
        0
        if row["status"] in ("accepted", "submitted", "acknowledged")
        else 3
        if row["status"] == "uncertain"
        else 2
    ), row
