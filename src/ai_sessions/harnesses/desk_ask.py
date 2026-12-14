"""Codex backend for the inbox's read-only "Ask" assistant (one ephemeral run per question)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess

MODEL = os.environ.get("AI_SESSIONS_ASK_MODEL", "gpt-6.1-terra")
TIMEOUT = int(os.environ.get("AI_SESSIONS_ASK_TIMEOUT", "600"))


def context_runner():
    default = "opencode" if os.environ.get("AI_SESSIONS_DESK_BACKEND") == "opencode" else "codex"
    backend = os.environ.get("AI_SESSIONS_ASK_BACKEND", default)
    if backend == "codex":
        return None
    if backend == "opencode":
        from ..desk.ask_opencode import answer

        return answer
    raise ValueError("AI_SESSIONS_ASK_BACKEND must be codex or opencode")


def _codex() -> str:
    return shutil.which("codex") or "codex"


def run_model(text: str, cwd: str) -> str:
    command = [
        _codex(),
        "exec",
        "--json",
        "--ephemeral",
        "--ignore-user-config",
        "--skip-git-repo-check",
        "-m",
        MODEL,
        "-s",
        "read-only",
        "-c",
        'web_search="live"',
        "-",
    ]
    options = {}
    if os.name == "nt":
        # The default Windows sandbox blocks even read-only shell commands; "elevated"
        # allows reads and still refuses writes.
        command[-1:-1] = ["-c", 'windows.sandbox="elevated"']
        options["creationflags"] = subprocess.CREATE_NO_WINDOW
    process = subprocess.Popen(
        command,
        cwd=cwd if cwd and os.path.isdir(cwd) else None,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
        **options,
    )
    try:
        out, _ = process.communicate(text, timeout=TIMEOUT)
    except subprocess.TimeoutExpired:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                capture_output=True,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        else:
            process.kill()
        process.communicate()
        raise RuntimeError(f"no answer within {TIMEOUT // 60} minutes") from None
    messages, error = [], None
    for line in out.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        item = event.get("item") or {}
        if event.get("type") == "item.completed" and item.get("type") == "agent_message":
            messages.append(item.get("text", ""))
        elif event.get("type") in ("turn.failed", "error"):
            error = (event.get("error") or {}).get("message") or event.get("message")
    if messages:
        return messages[-1].strip()
    raise RuntimeError(
        error or f"the assistant stopped without answering (exit {process.returncode})"
    )
