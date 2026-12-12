"""The job queue's records: jobs.json under the cloudwork folder, changed only under a file lock.

history.jsonl gets one line per finished job (estimate against actual peak
memory, CPU seconds and run time), kept for learning better estimates later,
and one line per progress alert (``"event": "alert"``: stall, heartbeat, overdue).
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

from ..cloudwork import store as cloud_store

ACTIVE = frozenset({"queued", "starting", "running"})
FINAL = frozenset({"done", "failed", "stopped", "cancelled", "lost"})


@dataclass
class Job:
    id: str
    kind: str  # "command" or "task"
    created: float
    command: str = ""
    task: str = ""
    task_harness: str = "claude"
    task_model: str = ""
    cwd: str = ""  # where it was submitted (pull and local jobs use it)
    remote_cwd: str = ""  # folder on the target; "" = the job folder or its clone
    repo: str = ""  # clone this first (always for tasks)
    ref: str = ""
    cpu: float = 1.0
    mem_mb: float = 512.0
    minutes: float = 10.0
    gpu: int = 0
    vram_mb: float = 0.0
    priority: int = 5
    where: str = "auto"
    os: str = ""
    owner: str | None = None
    owner_handle: str = ""
    author_name: str = ""
    author_email: str = ""
    state: str = "queued"
    machine: str = ""
    started: float = 0.0
    ended: float = 0.0
    eta: float = 0.0
    eta_machine: str = ""
    effective_priority: int = 0
    waiting: str = ""  # why a queued job has not started
    reason: str = ""  # why it ended the way it did
    exit_code: int | None = None
    summary: str = ""
    branch: str = ""
    pushed: bool = False
    peak_mem_mb: float | None = None
    cpu_seconds: float | None = None
    cpu_rate: float | None = None  # CPUs used between the last two status reads (running jobs)
    cpu_read_at: float = 0.0  # when cpu_seconds was last read
    elapsed: float | None = None
    folder: str = ""
    cancel_requested: bool = False
    notified_state: str = ""
    # cloudwork run: the program and arguments exactly as given (no shell), and on this PC
    # the waiting `cloudwork run` launches it itself so it inherits the caller's environment.
    argv: list = field(default_factory=list)
    client_launch: bool = False
    # Progress alerts (jobqueue/alerts.py): thresholds in minutes, 0 = off.
    stall_min: float = 15.0
    heartbeat_min: float = 0.0
    progress: str = ""  # newest "PROGRESS ..." line the job printed, without the word
    progress_at: float = 0.0  # when that line first appeared
    progress_done: float | None = None  # fraction done from "3/10" or "30%", if given
    log_size: int = -1  # output log size at the last status read; -1 = not read yet
    log_changed: float = 0.0  # when the dispatcher last saw the log grow
    cpu_at_change: float | None = None  # cpu_seconds then, for CPU use over a silence
    stall_alerted: bool = False
    heartbeat_at: float = 0.0
    heartbeat_cpu: float | None = None
    overdue_alerted: bool = False
    alerts: list = field(default_factory=list)  # {"at", "kind", "text"} per alert
    # Capabilities the job needs (claude, git-push, gpu, ...), declared or implied by its kind.
    needs: list = field(default_factory=list)
    # Paid providers (jobqueue/modal_provider.py).
    gpu_type: str = ""  # --gpu-type, e.g. T4 or A100-40GB
    gpu_fallback: list = field(default_factory=list)  # later --gpu-type choices, in order
    avoid: list = field(default_factory=list)  # paid pools that could not allocate gpu_type
    alloc_retries: int = 0  # allocation failures retried elsewhere
    retry_after: float = 0.0  # every pool refused it: not scheduled again before this time
    allow_paid: bool = False  # --allow-paid: auto may use a paid provider
    max_usd: float = 0.0  # --max-usd: the most one job may cost (worst case); 0 = no cap
    inputs: list = field(default_factory=list)  # --input files/folders for the job's Volume
    project: str = ""  # for the spend rollup: the repo folder's name
    app_id: str = ""  # the Modal app id (or Colab session name) once known
    cost_estimate: float | None = None  # worst case, set when it starts on a paid machine
    cost_unit: str = ""  # what cost_estimate counts: "usd" (Modal) or "units" (Colab)
    cost_actual: float | None = None  # Colab: compute units used (balance before - after)


def _dir() -> Path:
    return cloud_store.store_dir()


def _file() -> Path:
    return _dir() / "jobs.json"


@contextmanager
def _locked():
    from ..desk.runtime import claim

    lock = _dir() / "jobs.lock"
    deadline = time.monotonic() + 30
    while True:
        with claim(lock) as acquired:
            if acquired:
                yield
                return
        if time.monotonic() >= deadline:
            raise RuntimeError("the job queue is busy; retry shortly")
        time.sleep(0.05)


def _read() -> dict[str, Job]:
    path = _file()
    if not path.exists():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8") or "{}")
    known = {f.name for f in fields(Job)}
    return {key: Job(**{k: v for k, v in rec.items() if k in known}) for key, rec in raw.items()}


def _write(jobs: dict[str, Job]) -> None:
    path = _file()
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps({key: asdict(job) for key, job in jobs.items()}, indent=2)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".jobs-", suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(data)
    os.replace(tmp, path)


def load() -> dict[str, Job]:
    with _locked():
        return _read()


@contextmanager
def transaction():
    """Read, change and write the jobs under one lock."""
    _dir().mkdir(parents=True, exist_ok=True)
    with _locked():
        jobs = _read()
        yield jobs
        _write(jobs)


def add(job: Job) -> Job:
    with transaction() as jobs:
        if job.id in jobs:
            raise ValueError(f"job {job.id!r} already exists")
        jobs[job.id] = job
    return job


def update(job_id: str, **changes) -> Job:
    with transaction() as jobs:
        job = jobs[job_id]
        for key, value in changes.items():
            setattr(job, key, value)
    return job


def record_alert(job: Job, kind: str, text: str, at: float) -> None:
    """One history.jsonl line per progress alert ("event": "alert"; end lines have none)."""
    line = dict(
        event="alert", id=job.id, kind=kind, machine=job.machine, owner=job.owner, text=text, at=at
    )
    with open(_dir() / "history.jsonl", "a", encoding="utf-8") as handle:
        handle.write(json.dumps(line) + "\n")
    try:
        from ..cuebook import events as _cue

        _cue.job_alert(job, kind, text, at)
    except Exception:
        pass


def record_history(job: Job) -> None:
    line = dict(
        id=job.id,
        kind=job.kind,
        what=(job.command or job.task).strip().splitlines()[0][:200]
        if (job.command or job.task)
        else "",
        machine=job.machine,
        owner=job.owner,
        owner_handle=job.owner_handle,
        cwd=job.cwd,
        state=job.state,
        reason=job.reason,
        est_cpu=job.cpu,
        est_mem_mb=job.mem_mb,
        est_minutes=job.minutes,
        peak_mem_mb=job.peak_mem_mb,
        cpu_seconds=job.cpu_seconds,
        elapsed=job.elapsed,
        at=time.time(),
    )
    if job.app_id or job.cost_estimate is not None:
        line.update(
            app_id=job.app_id,
            gpu_type=job.gpu_type,
            project=job.project,
        )
        if job.cost_unit == "units":
            line.update(cost_estimate_units=job.cost_estimate, cost_units=job.cost_actual)
        else:
            line.update(cost_estimate_usd=job.cost_estimate)
    with open(_dir() / "history.jsonl", "a", encoding="utf-8") as handle:
        handle.write(json.dumps(line) + "\n")
    try:
        from ..cuebook import events as _cue

        _cue.job_result(job, line["at"])
    except Exception:
        pass


# Holds: id prefixes whose queued jobs must not start (`cloudwork hold`). Running jobs are
# untouched, and a job submitted later with a held prefix also waits.
def _holds_file() -> Path:
    return _dir() / "holds.json"


def holds() -> dict[str, float]:
    try:
        data = json.loads(_holds_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {str(k): float(v) for k, v in data.items()} if isinstance(data, dict) else {}


def set_hold(prefix: str, on: bool) -> dict[str, float]:
    with _locked():
        current = holds()
        if on:
            current.setdefault(prefix, time.time())
        else:
            current.pop(prefix, None)
        path = _holds_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(current, indent=2), encoding="utf-8")
        os.replace(tmp, path)
        return current


def held_by(job_id: str, current: dict[str, float]) -> str:
    return next((p for p in current if job_id.startswith(p)), "")
