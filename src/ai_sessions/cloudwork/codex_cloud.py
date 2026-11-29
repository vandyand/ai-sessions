"""Codex cloud driver. The `exec` output format is unverified until an environment exists."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

TASK = re.compile(r"(task_[a-z]_[0-9a-f]{8,})")
TASK_URL = re.compile(r"/codex/tasks/([A-Za-z0-9_\-]+)")


def codex_exe() -> str:
    """Prefer a native codex.exe; fall back to the npm shim (briefs then pass through cmd.exe)."""
    shim = shutil.which("codex.cmd")
    if shim:
        for native in (Path(shim).parent / "node_modules" / "@openai" / "codex").rglob("codex.exe"):
            return str(native)
    exe = shutil.which("codex.exe") or shim or shutil.which("codex")
    if not exe:
        raise RuntimeError("codex CLI not found on PATH")
    return exe


def parse_task(text: str) -> str | None:
    match = TASK.search(text) or TASK_URL.search(text)
    return match.group(1) if match else None


def _run(args: list[str], cwd: str | None, run) -> str:
    result = run([codex_exe(), "cloud", *args], cwd=cwd, capture_output=True, text=True,
                 encoding="utf-8", timeout=300)
    out = (result.stdout or "") + (result.stderr or "")
    if result.returncode != 0:
        raise RuntimeError(f"codex cloud {args[0]} failed: {out[-500:]}")
    return out


def start(brief: str, cwd: str, env: str, attempts: int = 1, branch: str | None = None,
          run=subprocess.run) -> str:
    args = ["exec", "--env", env, "--attempts", str(attempts)]
    if branch:
        args += ["--branch", branch]
    out = _run([*args, brief], cwd, run)
    task_id = parse_task(out)
    if not task_id:
        raise RuntimeError(f"no task id in codex output: {out[-500:]}")
    return task_id


def status(task_id: str, run=subprocess.run) -> str:
    return _run(["status", task_id], None, run)


def diff(task_id: str, run=subprocess.run) -> str:
    return _run(["diff", task_id], None, run)


def apply(task_id: str, cwd: str, run=subprocess.run) -> str:
    return _run(["apply", task_id], cwd, run)


def classify_status(text: str) -> tuple[str, str]:
    """Map `codex cloud status` text to a cloudwork state (best effort, format unverified)."""
    low = text.lower()
    for words, state in ((("error", "failed"), "error"), (("ready", "completed", "succeeded", "done"), "done"),
                         (("pending", "running", "in progress", "queued"), "running")):
        if any(w in low for w in words):
            return state, text.strip()[:300]
    return "idle", text.strip()[:300]
