"""Codex cloud driver over the `codex-cloud` tool (tools/codex-cloud, built on openai/codex's
codex-cloud-client crate). It reaches the same cloud conversations as the Codex TUI's Cloud mode and
the new environment-configs (asenvcfg_...), which `codex cloud exec` cannot see.

Every tool call prints one JSON line: {"ok": true, "result": ...} or {"ok": false, "error": ...}.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path

MARKER = re.compile(r"CLOUDWORK:\s*(DONE|QUESTION|BLOCKED)\b[:\s-]*(.*)", re.IGNORECASE)
THREAD = re.compile(r"^[A-Za-z0-9_\-]{8,}$")


def tool_exe() -> str:
    override = os.environ.get("CODEX_CLOUD_EXE")
    if override:
        return override
    built = Path.home() / ".cache" / "codex-cloud-target" / "release" / "codex-cloud.exe"
    if built.exists():
        return str(built)
    found = shutil.which("codex-cloud")
    if not found:
        raise RuntimeError("codex-cloud tool not built; see tools/codex-cloud/README.md")
    return found


def _call(args: list[str], run=subprocess.run, timeout: int = 180) -> dict | list:
    result = run([tool_exe(), *args], capture_output=True, text=True, encoding="utf-8", timeout=timeout,
                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    lines = (result.stdout or "").strip().splitlines()
    try:
        payload = json.loads(lines[-1])
    except (ValueError, IndexError):
        raise RuntimeError(f"codex-cloud {args[0]}: no JSON output: {(result.stderr or '')[-400:]}") from None
    if not payload.get("ok"):
        raise RuntimeError(f"codex-cloud {args[0]}: {payload.get('error')}")
    return payload["result"]


def _with_text(text: str, fn):
    fd, path = tempfile.mkstemp(suffix=".txt", prefix="cloudwork-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        return fn(path)
    finally:
        os.unlink(path)


def environments(run=subprocess.run) -> list[dict]:
    return _call(["envs"], run)["environments"]


def start(brief: str, env: str, message_id: str | None = None, run=subprocess.run) -> str:
    """Create a thread in saved environment `env`, send the brief, return the thread id."""
    message_id = message_id or str(uuid.uuid4())
    result = _with_text(brief, lambda p: _call(["start", "--env", env, "--message-id", message_id,
                                                 "--text-file", p], run))
    return result["thread_id"]


def send(thread_id: str, message: str, mode: str = "queue", run=subprocess.run) -> dict:
    """Queue (default), steer or start a follow-up. Queue starts at once when the thread is idle."""
    if not THREAD.match(thread_id):
        raise ValueError(f"not a thread id: {thread_id!r}")
    message_id = str(uuid.uuid4())
    return _with_text(message, lambda p: _call(["send", "--thread", thread_id, "--message-id", message_id,
                                                 "--text-file", p, "--mode", mode], run))


def turns(thread_id: str, run=subprocess.run) -> list[dict]:
    return _call(["turns", "--thread", thread_id, "--limit", "5"], run)["turns"]


def items(thread_id: str, turn_id: str | None = None, limit: int = 40, run=subprocess.run) -> list[dict]:
    args = ["items", "--thread", thread_id, "--limit", str(limit)]
    if turn_id:
        args += ["--turn", turn_id]
    return _call(args, run)["items"]


def classify(turn_list: list[dict], item_list: list[dict]) -> tuple[str, str]:
    """Map the latest turn (and its final agent message) to a cloudwork state."""
    if not turn_list:
        return "starting", "no turns yet"
    latest = turn_list[0]  # descending order
    status = latest.get("status", "")
    if status == "InProgress":
        return "running", f"turn {latest['id']} in progress"
    if status == "Failed":
        return "error", latest.get("error") or "turn failed"
    if status == "Interrupted":
        return "idle", "turn interrupted"
    agent = [i["item"] for i in item_list if i.get("turn_id") == latest["id"] and i["item"].get("kind") == "agent"]
    text = agent[0].get("text", "") if agent else ""  # items are newest first
    if agent and agent[0].get("questions"):
        return "question", text[:300]
    found = list(MARKER.finditer(text))
    if found:
        word, detail = found[-1].group(1).lower(), found[-1].group(2).strip()
        return {"done": "done", "question": "question", "blocked": "blocked"}[word], detail[:300] or text[:300]
    return "idle", text.strip()[:300] or "turn completed"


def status(thread_id: str, run=subprocess.run) -> tuple[str, str]:
    turn_list = turns(thread_id, run)
    item_list = items(thread_id, turn_list[0]["id"], 20, run) if turn_list else []
    return classify(turn_list, item_list)


def log(thread_id: str, run=subprocess.run) -> str:
    lines = []
    for entry in reversed(items(thread_id, None, 60, run)):
        item = entry["item"]
        kind = item.get("kind")
        if kind in ("user", "agent", "reasoning"):
            lines.append(f"{kind}: {item.get('text', '')}")
        elif kind == "command":
            lines.append(f"$ {item.get('command')}  (exit {item.get('exit_code')})")
        elif kind == "files":
            lines.append("files: " + ", ".join(item.get("paths", [])))
    return "\n".join(lines)
