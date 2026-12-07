"""Claude Code cloud driver: start (via a pseudo-console), steer, fetch the session log."""

from __future__ import annotations

import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

ANSI = re.compile(
    r"\x1b\[[0-9;?<>=]*[A-Za-z~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[()][A-Z0-9]|\x1b[=>78]"
)
# Interactive --cloud launches print session_...; routine runs return cse_... ids. Both steer and log the same way.
SESSION = re.compile(r"((?:session|cse)_[A-Za-z0-9]{16,})")
URL = re.compile(r"(https://claude\.ai/code/(?:session|cse)_[A-Za-z0-9]+)")

LOG_PROMPT = (
    "Call the RemoteTrigger tool with action get_run_log and session_id {sid}. "
    "Output the tool result verbatim and nothing else."
)


def claude_exe() -> str:
    """The native claude.exe behind npm's claude.cmd shim, so arguments never pass through cmd.exe."""
    shim = shutil.which("claude.cmd")
    if shim:
        native = (
            Path(shim).parent
            / "node_modules"
            / "@anthropic-ai"
            / "claude-code"
            / "bin"
            / "claude.exe"
        )
        if native.exists():
            return str(native)
    exe = shutil.which("claude.exe") or shutil.which("claude")
    if not exe or exe.lower().endswith((".cmd", ".bat")):
        raise RuntimeError("native claude executable not found")
    return exe


def strip_ansi(text: str) -> str:
    return ANSI.sub("", text)


def parse_session(text: str) -> tuple[str, str] | None:
    clean = strip_ansi(text)
    if "Created cloud session" not in clean and "Resume with" not in clean:
        return None
    match = SESSION.search(clean)
    if not match:
        return None
    url = URL.search(clean)
    return match.group(1), url.group(1) if url else f"https://claude.ai/code/{match.group(1)}"


def clean_env(base: dict[str, str] | None = None) -> dict[str, str]:
    """The environment minus the calling Claude session's identity and messaging token.

    When cloudwork runs inside a Claude Code session, the child would otherwise inherit
    CLAUDECODE / CLAUDE_CODE_SESSION_ID / CLAUDE_CODE_MESSAGING_TOKEN and act as a nested child.
    """
    env = dict(os.environ if base is None else base)
    for key in list(env):
        if key == "CLAUDECODE" or key == "CLAUDE_PID" or key.startswith("CLAUDE_CODE_"):
            env.pop(key)
    return env


def _default_spawn(argv: list[str], cwd: str):
    from winpty import PtyProcess  # Windows only; imported lazily

    return PtyProcess.spawn(argv, cwd=cwd, env=clean_env(), dimensions=(50, 220))


def start(brief: str, cwd: str, timeout: float = 120, spawn=None) -> tuple[str, str]:
    """Create a cloud session and return (session_id, url). The local process is stopped afterwards."""
    spawn = spawn or _default_spawn
    argv = [claude_exe(), "--cloud", brief]
    proc = spawn(argv, cwd)
    chunks: queue.Queue[str | None] = queue.Queue()

    def pump() -> None:
        # pywinpty's read() blocks, so it runs on a daemon thread and the timeout stays honest.
        try:
            while True:
                chunks.put(proc.read(4096))
        except Exception:
            chunks.put(None)

    threading.Thread(target=pump, daemon=True).start()
    buffer = ""
    deadline = time.monotonic() + timeout
    try:
        while (left := deadline - time.monotonic()) > 0:
            try:
                chunk = chunks.get(timeout=min(left, 1.0))
            except queue.Empty:
                continue
            if chunk is None:
                break
            buffer += chunk
            found = parse_session(buffer)
            if found:
                return found
        tail = strip_ansi(buffer)[-600:]
        raise RuntimeError(f"no cloud session id within {timeout:.0f}s; output tail:\n{tail}")
    finally:
        # Only the process this call spawned, by its own handle.
        try:
            if proc.isalive():
                proc.terminate(force=True)
        except OSError:
            pass  # already exited between the check and the kill


def steer(session_id: str, message: str, cwd: str, run=subprocess.run) -> None:
    result = run(
        [claude_exe(), "-p", message, "--cloud", session_id, "--output-format", "json"],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        env=clean_env(),
    )
    try:
        payload = json.loads((result.stdout or "").strip().splitlines()[-1])
    except (ValueError, IndexError):
        payload = {}
    if not payload.get("ok"):
        raise RuntimeError(
            f"steer failed: {(result.stdout or '')[-300:]} {(result.stderr or '')[-300:]}"
        )


def fetch_log(session_id: str, cwd: str, run=subprocess.run) -> str:
    if not SESSION.fullmatch(session_id):
        raise ValueError(f"not a cloud session id: {session_id!r}")
    result = run(
        [
            claude_exe(),
            "-p",
            LOG_PROMPT.format(sid=session_id),
            "--model",
            "haiku",
            "--allowedTools",
            "RemoteTrigger",
            "--output-format",
            "text",
        ],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=300,
        env=clean_env(),
    )
    if result.returncode != 0 or "HTTP 200" not in (result.stdout or ""):
        raise RuntimeError(
            f"log fetch failed: {(result.stdout or '')[-300:]} {(result.stderr or '')[-300:]}"
        )
    return result.stdout
