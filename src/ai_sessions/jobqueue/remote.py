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


def watchdog_source() -> str:
    from . import watchdog

    return Path(watchdog.__file__).read_text(encoding="utf-8")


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


def script(op: str, payload: dict, source: str | None = None) -> str:
    text = json.dumps(payload, ensure_ascii=True)
    body = runner_source() if source is None else source
    return body + f"\nraise SystemExit(call({op!r}, json.loads({text!r})))\n"


def _payload(host: Host, payload: dict) -> dict:
    payload = dict(payload)
    if host.base:
        payload.setdefault("base", host.base)
    elif host.local:
        payload.setdefault("base", local_base())
    return payload


def bounded_run(argv, *, input=None, timeout=None, **kwargs):
    """subprocess.run(capture_output=True) that returns or raises within about timeout+15 s.

    subprocess.run kills the child on timeout and then waits for its pipes with no limit;
    on Windows a stuck ssh (or anything holding its pipes) can make that wait forever, which
    once froze the dispatcher for 30 minutes. Here the whole process tree is ended and the
    final wait is bounded."""
    process = subprocess.Popen(
        argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs
    )
    try:
        out, err = process.communicate(input, timeout=timeout)
    except subprocess.TimeoutExpired:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                capture_output=True,
                timeout=15,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        process.kill()
        try:
            process.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            for pipe in (process.stdin, process.stdout, process.stderr):
                try:
                    pipe and pipe.close()
                except OSError:
                    pass
        raise subprocess.TimeoutExpired(argv, timeout) from None
    return subprocess.CompletedProcess(argv, process.returncode, out, err)


def call(
    host: Host,
    op: str,
    payload: dict,
    timeout: float = 120,
    run=bounded_run,
    source: str | None = None,
) -> dict:
    """Run one operation of the runner (or of ``source``, e.g. the watchdog) on a machine.
    A paid provider (Colab, Modal) is answered on this PC (jobqueue/providers.py)."""
    if getattr(host, "paid", False):
        from . import providers

        return providers.module(host).call(host, op, payload, timeout)
    payload = _payload(host, payload)
    if op == "launch":
        payload["runner_source"] = runner_source()
    if op == "probe" and source is None and "sampler" not in payload:
        payload["sampler"] = watchdog_source()  # names the top CPU consumers, same call
    kwargs = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
    try:
        result = run(
            argv_for(host),
            input=script(op, payload, source).encode("utf-8"),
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


def stream(host: Host, op: str, payload: dict, popen=subprocess.Popen):
    """Run a streaming runner operation; yields ("out", bytes) chunks, then ("end", reply).

    The operation prints ``runner.OUT`` lines (base64 chunks) and ends with one
    ``runner.MARK`` reply, over one SSH connection for the whole stream.
    """
    import base64

    if getattr(host, "paid", False):
        from . import providers

        yield from providers.module(host).follow(host, payload)
        return
    payload = _payload(host, payload)
    kwargs = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
    process = popen(
        argv_for(host),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        **kwargs,
    )
    try:
        process.stdin.write(script(op, payload).encode("utf-8"))
        process.stdin.close()
        for raw in process.stdout:
            line = raw.decode("utf-8", "replace").strip()
            if line.startswith(runner.OUT):
                yield "out", base64.b64decode(line[len(runner.OUT) :])
            elif line.startswith(runner.MARK):
                reply = json.loads(line[len(runner.MARK) :])
                if not reply.get("ok"):
                    raise RemoteError(f"{host.name}: {reply.get('error')}")
                yield "end", reply["result"]
                return
        raise RemoteError(f"{host.name}: the log stream ended without a result")
    finally:
        if process.poll() is None:
            process.stdout.close()
        process.wait(timeout=30)
