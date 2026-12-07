"""JSON store of cloud workers, one record per worker name."""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass, fields
from pathlib import Path

from ..paths import APP_CONFIG_DIR, env_path


@dataclass
class Worker:
    name: str
    harness: str  # "claude" or "codex"
    remote_id: str  # Claude session_... id or Codex task id
    cwd: str
    branch: str
    task: str
    owner: str | None
    created: float
    state: str = "starting"
    summary: str = ""
    env: str | None = None
    url: str = ""
    notified_state: str = ""


def store_dir() -> Path:
    return env_path("AI_SESSIONS_CLOUDWORK_DIR", APP_CONFIG_DIR / "cloudwork")


def _file() -> Path:
    return store_dir() / "workers.json"


def load() -> dict[str, Worker]:
    path = _file()
    if not path.exists():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8") or "{}")
    known = {f.name for f in fields(Worker)}
    return {
        name: Worker(**{k: v for k, v in rec.items() if k in known}) for name, rec in raw.items()
    }


def _write(workers: dict[str, Worker]) -> None:
    path = _file()
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps({n: asdict(w) for n, w in workers.items()}, indent=2)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".workers-", suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(data)
    os.replace(tmp, path)


def save(worker: Worker, replace: bool = False) -> None:
    workers = load()
    if worker.name in workers and not replace:
        raise ValueError(f"worker {worker.name!r} already exists; pass --replace to overwrite")
    workers[worker.name] = worker
    _write(workers)


def update(name: str, **changes) -> Worker:
    workers = load()
    if name not in workers:
        raise KeyError(name)
    for key, value in changes.items():
        setattr(workers[name], key, value)
    _write(workers)
    return workers[name]


def remove(name: str) -> None:
    workers = load()
    workers.pop(name, None)
    _write(workers)
