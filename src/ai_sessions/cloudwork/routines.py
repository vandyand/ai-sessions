"""Start Claude cloud workers through the official routines API (claude.ai /v1/code/triggers).

The API is reachable only through Claude Code's RemoteTrigger tool, so each call is relayed by a
small `claude -p --model haiku --allowedTools RemoteTrigger` run. To keep the relay from copying
anything that matters, every repo gets one routine whose stored prompt is fixed ("your task arrives
next; reply READY"); `start` only asks the relay to *run* it, then sends the real brief with the
deterministic `claude -p MESSAGE --cloud SESSION` steer.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import uuid
from pathlib import Path

from . import claude_cloud, store

READY_PROMPT = (
    "You are a cloudwork worker session. Your task will arrive in the next message. "
    "Reply with exactly READY and stop. Do not run any tools yet."
)
DEFAULT_ENV = "env_012tcA3ajBuEGMZ88zYurQPf"  # account's "Default" anthropic_cloud environment
FAR_FUTURE = "2099-01-01T00:00:00Z"  # routines need a schedule; this one never fires on its own
TRIGGER = re.compile(r"\btrig_[A-Za-z0-9]{10,}\b")
RUN_SESSION = re.compile(r'"session_id"\s*:\s*"((?:cse|session)_[A-Za-z0-9]{16,})"')
REPO = re.compile(r"^https://github\.com/[\w.\-]+/[\w.\-]+$")


def _routines_file() -> Path:
    return store.store_dir() / "routines.json"


def _load_ids() -> dict[str, str]:
    try:
        return json.loads(_routines_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_id(repo: str, trigger_id: str) -> None:
    ids = _load_ids()
    ids[repo] = trigger_id
    path = _routines_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(ids, handle, indent=2)
    os.replace(tmp, path)


def repo_url(remote: str) -> str:
    """https://github.com/owner/repo (no .git) from cli.github_remote's output."""
    url = remote[:-4] if remote.endswith(".git") else remote
    if not REPO.match(url):
        raise ValueError(f"not a GitHub repo URL: {remote!r}")
    return url


def create_body(repo: str, model: str = "claude-sonnet-5-5", env_id: str = DEFAULT_ENV) -> dict:
    return {
        "name": f"cloudwork: {repo.removeprefix('https://github.com/')}",
        "run_once_at": FAR_FUTURE,
        "enabled": True,
        "clear_mcp_connections": True,  # workers get no Gmail/Docs connectors
        "job_config": {
            "ccr": {
                "environment_id": env_id,
                "session_context": {
                    "model": model,
                    "sources": [{"git_repository": {"url": repo}}],
                    "allowed_tools": ["Bash", "Read", "Write", "Edit", "Glob", "Grep"],
                },
                "events": [
                    {
                        "data": {
                            "uuid": str(uuid.uuid4()),
                            "session_id": "",
                            "type": "user",
                            "parent_tool_use_id": None,
                            "message": {"role": "user", "content": READY_PROMPT},
                        }
                    }
                ],
            }
        },
    }


def relay(instruction: str, cwd: str, run=subprocess.run) -> str:
    """One RemoteTrigger call through a haiku relay; returns its stdout."""
    result = run(
        [
            claude_cloud.claude_exe(),
            "-p",
            instruction,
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
        env=claude_cloud.clean_env(),
    )
    out = result.stdout or ""
    if result.returncode != 0 or "HTTP 200" not in out:
        raise RuntimeError(f"routine call failed: {out[-400:]} {(result.stderr or '')[-300:]}")
    return out


def ensure_routine(repo: str, cwd: str, run=subprocess.run) -> str:
    """The repo's cloudwork routine id, creating the routine on first use."""
    known = _load_ids().get(repo)
    if known:
        return known
    body = json.dumps(create_body(repo))
    out = relay(
        "Call the RemoteTrigger tool with action create and exactly this JSON as body, unchanged: "
        f"{body}\nThen output the tool result verbatim and nothing else.",
        cwd,
        run,
    )
    match = TRIGGER.search(out)
    if not match:
        raise RuntimeError(f"no routine id in create result: {out[-400:]}")
    _save_id(repo, match.group(0))
    return match.group(0)


def start(brief: str, remote: str, cwd: str, run=subprocess.run) -> tuple[str, str]:
    """Run the repo's routine, send the brief, return (session_id, url)."""
    trigger_id = ensure_routine(repo_url(remote), cwd, run)
    out = relay(
        f"Call the RemoteTrigger tool with action run and trigger_id {trigger_id}. "
        "Output the tool result verbatim and nothing else.",
        cwd,
        run,
    )
    match = RUN_SESSION.search(out)
    if not match:
        raise RuntimeError(f"no session id in run result: {out[-400:]}")
    session_id = match.group(1)
    claude_cloud.steer(session_id, brief, cwd, run)
    return session_id, f"https://claude.ai/code/{session_id}"
