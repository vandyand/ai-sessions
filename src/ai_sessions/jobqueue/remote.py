"""Run one runner operation on a machine: this PC directly, others over (chained) SSH.

The runner's source goes over stdin to ``python -`` with the call appended, so
the target needs only Python 3.11+ and SSH; no ai-sessions install or version
match. Nothing here opens a window: every child gets CREATE_NO_WINDOW.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from ..cloudwork import store as cloud_store
from . import runner
from .machines import Host

SSH_OPTIONS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=15"]


class RemoteError(RuntimeError):
    pass


def runner_source() -> str:
    return Path(runner.__file__).read_text(encoding="utf-8")


def local_base() -> str:
    return str(cloud_store.store_dir() / "jobs")


def argv_for(host: Host) -> list[str]:
    if host.ssh:
        return [*host.ssh, host.python or "python3", "-"]
    if not host.hops:
        return [host.python or sys.executable, "-"]
    ssh = os.environ.get("AI_SESSIONS_SSH_EXECUTABLE", "ssh")
    argv: list[str] = [ssh, *SSH_OPTIONS, host.hops[0]]
    for hop in host.hops[1:]:
        argv += ["ssh", *SSH_OPTIONS, hop]
    return [*argv, host.python or "python3", "-"]


def script(op: str, payload: dict) -> str:
    text = json.dumps(payload, ensure_ascii=True)
    return runner_source() + f"\nraise SystemExit(call({op!r}, json.loads({text!r})))\n"


def call(host: Host, op: str, payload: dict, timeout: float = 120, run=subprocess.run) -> dict:
    payload = dict(payload)
    if host.base:
        payload.setdefault("base", host.base)
    elif host.local:
        payload.setdefault("base", local_base())
    if op == "launch":
        payload["runner_source"] = runner_source()
    kwargs = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
    try:
        result = run(
            argv_for(host),
            input=script(op, payload).encode("utf-8"),
            capture_output=True,
            timeout=timeout,
            **kwargs,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RemoteError(f"{host.name}: {exc}") from exc
    out = (result.stdout or b"").decode("utf-8", "replace")
    for line in out.splitlines():
        if line.startswith(runner.MARK):
            reply = json.loads(line[len(runner.MARK) :])
            if reply.get("ok"):
                return reply["result"]
            raise RemoteError(f"{host.name}: {reply.get('error')}")
    err = (result.stderr or b"").decode("utf-8", "replace").strip().splitlines()
    err = [line for line in err if not line.startswith("**")]  # OpenSSH's post-quantum notice
    raise RemoteError(f"{host.name}: no reply (exit {result.returncode}): {' '.join(err)[-300:]}")
