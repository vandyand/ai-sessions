"""Modal as a paid GPU provider for the job queue.

A machines.json entry ``{"kind": "modal", ...}`` (see ``DEFAULT_ENTRY``) is a machine
the scheduler uses only for jobs that opt in or need a GPU no free machine has
(jobqueue/scheduler.py). This module answers the runner operations for it (probe,
launch, status, cancel, log, follow) on this PC, so the dispatcher, ``cloudwork
run``, ``status``, ``log`` and ``cancel`` treat it like any other machine.

**Launch.** The repo (``--clone``/``--ref``) is cloned here, a small Modal app is
written into the job folder (``aisq_app.py``: one function with the job's CPU,
memory, GPU type and a hard ``timeout`` of 1.5x ``--minutes``, never warm, short
scaledown) and ``modal run --detach`` starts it as an ephemeral app in a hidden
process whose output is the job's ``output.log``, so stall, heartbeat and overdue
alerts work as for SSH machines. Inputs (``--input``) go up to a per-job Volume
``aisq-ID``; files the command writes to ``$AISQ_OUTPUTS`` come back into the
job folder's ``results``.

**Secrets.** The Modal CLI runs through ``modal_env.ps1``, which reads the entry's
``secrets`` (MODAL_TOKEN_ID, MODAL_TOKEN_SECRET) from the DevSecrets vault into
that one process's environment. Python never sees the values; they are never in
job commands, files or logs, and never reach the container.

**Spend.** ``gate`` holds paid starts when month-to-date spend (the larger of
Modal's billing report, cached 10 minutes, and our own ledger) plus the worst case
of running jobs plus this job's worst case would pass ``stop_at_usd``. Worst case =
rates x requested resources x the hard timeout + a build allowance, which the
timeout makes a real bound. The ledger (``modal_ledger.json``) keeps every job's
estimate and, once the billing report has it, its actual cost by app id; each
change is also a ``"event": "cost"`` line in history.jsonl.

**Teardown.** At the end of a job its app is stopped (``modal app stop``) and its
Volume deleted. Every dispatcher pass ``sweep``s the app ids we launched
(``modal_apps.json``) and stops any that should be dead; it never touches an app
id it did not launch.

``AI_SESSIONS_MODAL_CLI`` (a JSON list, or a command line) replaces the CLI
command, for tests with a fake ``modal``.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from ..cloudwork import store as cloud_store
from .scheduler import Gate, Machine

# Verified at https://modal.com/pricing on December 10, 2026 (per second x 3600).
GPU_RATES = {
    "T4": 0.54,
    "L4": 0.7416,
    "A10G": 0.99,
    "L40S": 1.9908,
    "A100-40GB": 2.1888,
    "A100-80GB": 2.6892,
    "H100": 4.2912,
}
GPU_VRAM_GB = {
    "T4": 16,
    "L4": 24,
    "A10G": 24,
    "L40S": 48,
    "A100-40GB": 40,
    "A100-80GB": 80,
    "H100": 80,
    "H200": 141,
    "B200": 180,
}
CPU_CORE_HOUR = 0.04716  # $0.0000131 per physical core per second
MEM_GIB_HOUR = 0.007992  # $0.00000222 per GiB per second

DEFAULT_ENTRY = {
    "kind": "modal",
    "gpu_types": dict(GPU_RATES),
    "cpu_core_hour": CPU_CORE_HOUR,
    "mem_gib_hour": MEM_GIB_HOUR,
    "build_usd": 0.02,
    "stop_at_usd": 25,
    "max_concurrent": 2,
    "max_minutes": 240,
    "secrets": ["MODAL_TOKEN_ID", "MODAL_TOKEN_SECRET"],
    "rates_checked": "2026-12-10",
    "note": "Modal (paid, per second); opt-in only: --where modal or --allow-paid",
}

TIMEOUT_FACTOR = 1.5  # the container is killed at this many times --minutes
BILLING_MAX_AGE = 600.0  # seconds a billing report is reused
SWEEP_EVERY = 60.0  # seconds between sweeps of our app ids
STOP_GRACE = 600.0  # an app still alive this long past its timeout is stopped
APP_ID = re.compile(r"\bap-[A-Za-z0-9]{10,}\b")
SECRET_NAME = re.compile(r"^[A-Z_][A-Z0-9_]*$")
FINAL = frozenset({"done", "failed", "stopped", "cancelled", "lost"})
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
PWSH = r"C:\Program Files\PowerShell\7\pwsh.exe"


class ModalError(RuntimeError):
    pass


# ---------------------------------------------------------------- machine and prices


def rates(entry: dict) -> dict:
    gpus = entry.get("gpu_types") or {}
    return {
        "gpu": {str(k): float(v) for k, v in gpus.items()},
        "cpu": float(entry.get("cpu_core_hour", CPU_CORE_HOUR)),
        "mem": float(entry.get("mem_gib_hour", MEM_GIB_HOUR)),
        "build": float(entry.get("build_usd", 0.02)),
    }


def machine(name: str, entry: dict) -> Machine:
    """The scheduler's view: Linux containers, room for max_concurrent jobs, the largest
    VRAM among its GPU types."""
    types = tuple(str(t) for t in (entry.get("gpu_types") or {}))
    jobs = int(entry.get("max_concurrent", 2) or 0)
    vram = max((GPU_VRAM_GB.get(t, 0) for t in types), default=0) * 1024
    return Machine(
        name=name,
        os="linux",
        cpus=float(entry.get("cpus", 64)),
        mem=float(entry.get("mem_mb", 256 * 1024)),
        gpus=jobs or 64,
        vram=float(vram),
        budget=1.0,
        ceiling=1.0,
        paid=True,
        gpu_types=types,
        max_jobs=jobs,
        max_minutes=float(entry.get("max_minutes", 0) or 0),
        paid_rank=int(entry.get("rank", 1)),
        currency="usd",
        group="modal",
    )


def resolve_gpu(entry: dict, gpu: int, gpu_type: str, vram_mb: float) -> str:
    """The GPU type to ask Modal for: the one named, or the cheapest with enough VRAM;
    "" for a CPU-only job."""
    prices = rates(entry)["gpu"]
    if gpu_type:
        if gpu_type not in prices:
            raise ValueError(
                f"--gpu-type {gpu_type} is not offered; choose one of {', '.join(prices)}"
            )
        if vram_mb > GPU_VRAM_GB.get(gpu_type, 0) * 1024:
            raise ValueError(f"{gpu_type} has {GPU_VRAM_GB.get(gpu_type, 0)}G; --vram is larger")
        return gpu_type
    if not gpu:
        return ""
    fitting = [t for t in prices if GPU_VRAM_GB.get(t, 0) * 1024 >= vram_mb]
    if not fitting:
        raise ValueError(f"no GPU type has {vram_mb / 1024:g}G of VRAM")
    return min(fitting, key=lambda t: prices[t])


def timeout_minutes(entry: dict, minutes: float) -> float:
    limit = float(entry.get("max_minutes", 0) or 0)
    wanted = minutes * TIMEOUT_FACTOR
    return max(1.0, min(wanted, limit) if limit else wanted)


def hourly(entry: dict, cpu: float, mem_mb: float, gpu_type: str) -> float:
    r = rates(entry)
    return r["gpu"].get(gpu_type, 0.0) + cpu * r["cpu"] + mem_mb / 1024 * r["mem"]


def estimate(entry: dict, cpu: float, mem_mb: float, gpu_type: str, minutes: float) -> dict:
    """{"expected": run for --minutes, "worst": run until the hard timeout}, in USD,
    each with the build allowance."""
    per_hour = hourly(entry, cpu, mem_mb, gpu_type)
    build = rates(entry)["build"]
    return {
        "hourly": round(per_hour, 4),
        "expected": round(per_hour * minutes / 60 + build, 4),
        "worst": round(per_hour * timeout_minutes(entry, minutes) / 60 + build, 4),
    }


def job_estimate(entry: dict, job) -> tuple[str, dict]:
    """(GPU type, estimate) for a store or scheduler-side job record."""
    gpu_type = resolve_gpu(entry, int(job.gpu), job.gpu_type, float(job.vram_mb))
    return gpu_type, estimate(entry, float(job.cpu), float(job.mem_mb), gpu_type, job.minutes)


def describe_rates(entry: dict) -> str:
    r = rates(entry)
    gpus = ", ".join(f"{t} ${v:.2f}" for t, v in r["gpu"].items())
    return f"per hour: {gpus}; CPU core ${r['cpu']:.4f}, GiB ${r['mem']:.4f}"


# ---------------------------------------------------------------- the Modal CLI


def wrapper() -> Path:
    return Path(__file__).with_name("modal_env.ps1")


def cli_argv() -> list[str]:
    """How to run the Modal CLI. On Windows: pwsh with modal_env.ps1, which loads the
    tokens from the vault into that process only."""
    override = os.environ.get("AI_SESSIONS_MODAL_CLI")
    if override:
        text = override.strip()
        return (
            json.loads(text) if text.startswith("[") else shlex.split(text, posix=os.name != "nt")
        )
    if os.name == "nt":
        pwsh = PWSH if Path(PWSH).exists() else "pwsh"
        return [pwsh, "-NoProfile", "-NonInteractive", "-File", str(wrapper())]
    return ["modal"]


def cli_env(entry: dict) -> dict:
    names = [str(n) for n in entry.get("secrets") or [] if SECRET_NAME.match(str(n))]
    from .providers import tool_env

    return tool_env(
        AISQ_MODAL_SECRETS=",".join(names), PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1"
    )


def run_cli(entry: dict, args: list[str], timeout: float = 120) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            [*cli_argv(), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=cli_env(entry),
            stdin=subprocess.DEVNULL,
            creationflags=NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ModalError(f"modal {' '.join(args[:2])}: {exc}") from exc


def _json_out(result: subprocess.CompletedProcess, what: str):
    if result.returncode != 0:
        err = " ".join((result.stderr or result.stdout or "").split())[-300:]
        raise ModalError(f"modal {what} failed (exit {result.returncode}): {err}")
    text = result.stdout or ""
    start = min([i for i in (text.find("["), text.find("{")) if i >= 0], default=-1)
    if start < 0:
        raise ModalError(f"modal {what}: no JSON in the reply")
    return json.loads(text[start:])


# ---------------------------------------------------------------- files


def folder() -> Path:
    return cloud_store.store_dir()


def job_folder(host, job_id: str) -> Path:
    base = Path(host.base) if getattr(host, "base", "") else folder() / "jobs"
    return base / job_id


def _read(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {} if default is None else default


def _write(path: Path, data) -> None:
    # A per-thread temporary name and a retried replace: several processes (status calls,
    # the dispatcher, controllers that read usage) write these files at once on Windows.
    from ..fastjson import write_atomic

    write_atomic(path, data, indent=True)


def _month(ts: float | None = None) -> str:
    moment = datetime.fromtimestamp(time.time() if ts is None else ts, timezone.utc)
    return moment.strftime("%Y-%m")


# ---------------------------------------------------------------- app registry and sweep


def _apps_path() -> Path:
    return folder() / "modal_apps.json"


def register_app(app_id: str, job_id: str, deadline: float) -> None:
    apps = _read(_apps_path())
    if app_id not in apps:
        apps[app_id] = {"job": job_id, "at": time.time(), "deadline": deadline, "stopped": False}
        _write(_apps_path(), apps)


def stop_app(entry: dict, app_id: str, job_id: str = "") -> bool:
    """Stop one app we launched (and delete its job's Volume). Refuses ids we did not."""
    apps = _read(_apps_path())
    if app_id not in apps:
        raise ModalError(f"{app_id} was not launched by the job queue; not stopping it")
    result = run_cli(entry, ["app", "stop", app_id, "-y"], timeout=120)
    ok = result.returncode == 0
    job_id = job_id or apps[app_id].get("job", "")
    if job_id:
        run_cli(entry, ["volume", "delete", f"aisq-{job_id}", "-y"], timeout=120)
    apps = _read(_apps_path())
    if ok and app_id in apps:
        apps[app_id].update(stopped=True, stopped_at=time.time())
        _write(_apps_path(), apps)
    return ok


_SWEPT = {"at": 0.0}


def sweep(entry: dict, jobs: dict, now: float | None = None, log=print, force=False) -> list:
    """Stop any app we launched that should be dead: its job ended or is gone, or it is
    past its deadline. One `modal app list` call; at most every SWEEP_EVERY seconds."""
    now = time.time() if now is None else now
    apps = _read(_apps_path())
    open_ids = [a for a, rec in apps.items() if not rec.get("confirmed")]
    orphans = [
        j
        for j, r in ledger().items()
        if not r.get("app_id") and now - float(r.get("started") or 0) < 2 * 86400
    ]
    if not (open_ids or orphans) or (not force and now - _SWEPT["at"] < SWEEP_EVERY):
        return []
    _SWEPT["at"] = now
    listed = _json_out(run_cli(entry, ["app", "list", "--json"], timeout=120), "app list")
    states = {row.get("app_id"): str(row.get("state") or "") for row in listed}
    # An app whose id never reached us (the client died first) is still ours by its name,
    # aisq-<job id>, for a job in our ledger.
    book = ledger()
    for row in listed:
        app_id, name = row.get("app_id") or "", str(row.get("description") or "")
        job_id = name.removeprefix("aisq-")
        if name.startswith("aisq-") and job_id in book and app_id not in apps:
            deadline = float(book[job_id].get("deadline") or 0)
            apps[app_id] = {"job": job_id, "at": now, "deadline": deadline, "stopped": False}
            register_app(app_id, job_id, deadline)
            open_ids.append(app_id)
    stopped = []
    for app_id in open_ids:
        rec = apps[app_id]
        state = states.get(app_id)
        if state is None or state.startswith("stopped"):
            if rec.get("stopped") or state is not None or now - rec.get("at", now) > 86400:
                rec["confirmed"] = True
            continue
        job = jobs.get(rec.get("job"))
        ended = job is None or job.state in FINAL
        if ended or now > float(rec.get("deadline") or 0) + STOP_GRACE:
            try:
                if stop_app(entry, app_id, rec.get("job", "")):
                    stopped.append(app_id)
                    log(f"modal sweep: stopped {app_id} (job {rec.get('job')}: still {state})")
            except ModalError as exc:
                log(f"modal sweep: {exc}")
    current = _read(_apps_path())
    for app_id in open_ids:
        if apps[app_id].get("confirmed") and app_id in current:
            current[app_id]["confirmed"] = True
    _write(_apps_path(), current)
    return stopped


# ---------------------------------------------------------------- billing, ledger, gate


def _billing_path() -> Path:
    return folder() / "modal_billing.json"


def billing(entry: dict, now: float | None = None, max_age: float = BILLING_MAX_AGE) -> dict:
    """Month-to-date spend from Modal's billing report: {"at", "month", "total",
    "by_app"}, reused for max_age seconds. Raises ModalError when it cannot be read and
    no report for this month is cached."""
    now = time.time() if now is None else now
    cached = _read(_billing_path())
    month = _month(now)
    if cached.get("month") == month and now - float(cached.get("at") or 0) < max_age:
        return cached
    try:
        rows = _json_out(
            run_cli(entry, ["billing", "report", "--for", "this month", "--json"], timeout=120),
            "billing report",
        )
    except (ModalError, ValueError) as exc:
        if cached.get("month") == month:
            return dict(cached, stale=str(exc))
        raise ModalError(str(exc)) from exc
    by_app: dict[str, float] = {}
    for row in rows:
        app_id = row.get("object_id") or ""
        by_app[app_id] = by_app.get(app_id, 0.0) + float(row.get("cost") or 0)
    report = {
        "at": now,
        "month": month,
        "total": round(sum(by_app.values()), 6),
        "by_app": {k: round(v, 6) for k, v in by_app.items()},
    }
    _write(_billing_path(), report)
    return report


def _ledger_path() -> Path:
    return folder() / "modal_ledger.json"


def ledger() -> dict:
    return _read(_ledger_path())


def ledger_update(job_id: str, **changes) -> dict:
    book = ledger()
    row = book.setdefault(job_id, {})
    row.update(changes)
    _write(_ledger_path(), book)
    return row


def cost_of(row: dict) -> float:
    """A finished job's cost: actual when billing has it, else its expected estimate."""
    if row.get("actual") is not None:
        return float(row["actual"])
    return float(row.get("expected") or 0.0) if row.get("ended") else 0.0


def ledger_total(month: str) -> float:
    return round(sum(cost_of(r) for r in ledger().values() if r.get("month") == month), 4)


def rollup(month: str | None = None) -> dict[str, float]:
    """Spend per project this month (finished jobs; actual where billed)."""
    month = month or _month()
    out: dict[str, float] = {}
    for row in ledger().values():
        if row.get("month") == month and row.get("ended"):
            key = row.get("project") or "-"
            out[key] = round(out.get(key, 0.0) + cost_of(row), 4)
    return out


def reconcile(report: dict) -> list[tuple[str, float]]:
    """Put billed actuals on ledger rows (by app id); returns the rows that changed and
    appends one history.jsonl cost line for each."""
    by_app = report.get("by_app") or {}
    book = ledger()
    changed = []
    for job_id, row in book.items():
        app_id = row.get("app_id")
        if not app_id or app_id not in by_app or row.get("month") != report.get("month"):
            continue
        actual = round(float(by_app[app_id]), 6)
        if row.get("actual") is None or abs(float(row["actual"]) - actual) > 1e-6:
            row["actual"] = actual
            changed.append((job_id, actual))
    if changed:
        _write(_ledger_path(), book)
        with open(folder() / "history.jsonl", "a", encoding="utf-8") as handle:
            for job_id, actual in changed:
                row = book[job_id]
                line = dict(
                    event="cost",
                    id=job_id,
                    app_id=row.get("app_id"),
                    project=row.get("project"),
                    cost_usd=actual,
                    estimate_usd=row.get("expected"),
                    at=time.time(),
                )
                handle.write(json.dumps(line) + "\n")
    return changed


SETTLE_DAYS = 3  # how long after a job ends its actual cost is looked up


def settle(entry: dict, now: float | None = None) -> list[tuple[str, float]]:
    """Fill in actual costs for jobs that ended this month: until one is found (up to
    SETTLE_DAYS; billing lags), and for a day after the job ended in case the billed
    amount still grows. The report is cached, so this reads it at most every 10 minutes,
    and the dispatcher runs only while the queue has work."""
    now = time.time() if now is None else now
    month = _month(now)
    pending = [
        r
        for r in ledger().values()
        if r.get("ended")
        and r.get("app_id")
        and r.get("month") == month
        and now - float(r["ended"]) < (SETTLE_DAYS if r.get("actual") is None else 1) * 86400
    ]
    if not pending:
        return []
    try:
        return reconcile(billing(entry, now))
    except ModalError:
        return []


def gate(entry: dict, running_worst: float, now: float | None = None, log=print) -> Gate:
    """Spend room for new paid jobs. Holds everything (room 0) when billing cannot be read
    and nothing is cached: no spending blind."""
    now = time.time() if now is None else now
    stop = float(entry.get("stop_at_usd", 25))
    own = ledger_total(_month(now))
    try:
        report = billing(entry, now)
        billed = float(report.get("total") or 0.0)
        reconcile(report)
        own = ledger_total(_month(now))
    except Exception as exc:  # unreadable billing: hold, never spend blind
        detail = str(exc) or type(exc).__name__
        detail = detail if len(detail) <= 240 else "..." + detail[-240:]
        log(f"modal billing unreadable: {detail}")
        return Gate(0.0, f"Modal billing unreadable ({detail}); holding paid jobs")
    spent = max(billed, own)
    room = stop - spent - running_worst
    text = (
        f"month-to-date ${spent:.2f} (billing ${billed:.2f}, ledger ${own:.2f}) + running "
        f"jobs up to ${running_worst:.2f}, stop at ${stop:g}"
    )
    return Gate(round(room, 4), text)


# ---------------------------------------------------------------- the generated app

APP_TEMPLATE = '''"""Job-queue job {job_id} on Modal (generated by ai-sessions; safe to delete)."""

import json
import os
import subprocess
import time
from pathlib import Path

import modal

SPEC = json.loads({spec!r})
FOLDER = Path(SPEC["folder"])
app = modal.App(SPEC["app_name"])
volume = modal.Volume.from_name(SPEC["volume"], create_if_missing=True)
IGNORE = [".git", ".venv", "node_modules", "__pycache__", ".mypy_cache", ".pytest_cache"]


def _image():
    if not modal.is_local():
        return modal.Image.debian_slim()
    src = SPEC["src"]
    custom = Path(src, ".cloudwork", "modal_image.py") if src else None
    if custom is not None and custom.exists():
        import runpy

        made = runpy.run_path(str(custom))["image"]
        image = made(modal) if callable(made) else made
        return image.add_local_dir(src, "/work", ignore=IGNORE)
    image = modal.Image.debian_slim(python_version="3.12").apt_install("git").pip_install("uv")
    if src:
        image = image.add_local_dir(src, "/work", copy=True, ignore=IGNORE)
        image = image.run_commands("cd /work && if [ -f pyproject.toml ]; then uv sync; fi")
    return image


@app.function(
    image=_image(),
    gpu=SPEC["gpu"] or None,
    cpu=SPEC["cpu"],
    memory=(SPEC["mem"], SPEC["mem_limit"]),
    timeout=SPEC["timeout"],
    volumes={{"/aisq": volume}},
    min_containers=0,
    max_containers=1,
    scaledown_window=2,
    retries=0,
)
def job(command: str, cwd: str) -> int:
    os.makedirs("/aisq/outputs", exist_ok=True)
    env = dict(os.environ, AISQ_INPUTS="/aisq/inputs", AISQ_OUTPUTS="/aisq/outputs")
    env["PYTHONUNBUFFERED"] = "1"
    if os.path.isdir("/work/.venv/bin"):
        env["PATH"] = "/work/.venv/bin:" + env.get("PATH", "")
        env["VIRTUAL_ENV"] = "/work/.venv"
    print("[aisq] command started", flush=True)
    code = subprocess.call(["bash", "-lc", command], cwd=cwd, env=env)
    print(f"[aisq] command exited {{code}}", flush=True)
    volume.commit()
    time.sleep(3)  # let the last log lines reach the detached client before it exits
    return code


def _save(name, data):
    tmp = FOLDER / (name + ".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(tmp, FOLDER / name)


@app.local_entrypoint()
def main():
    _save("app.json", {{"app_id": app.app_id}})
    if SPEC["inputs"]:
        with volume.batch_upload(force=True) as batch:
            for item in SPEC["inputs"]:
                target = "/inputs/" + Path(item).name
                if Path(item).is_dir():
                    batch.put_directory(item, target)
                else:
                    batch.put_file(item, target)
    try:
        result = {{"exit_code": job.remote(SPEC["command"], "/work" if SPEC["src"] else "/aisq")}}
    except modal.exception.FunctionTimeoutError:
        minutes = SPEC["timeout"] / 60
        result = {{"exit_code": None, "timeout": True,
                  "reason": f"hit the hard timeout ({{minutes:g}} min = 1.5x --minutes)"}}
    except Exception as exc:
        result = {{"exit_code": None, "reason": f"{{type(exc).__name__}}: {{exc}}"[:300]}}
    try:
        results = FOLDER / "results"
        for entry in volume.listdir("/outputs", recursive=True):
            if entry.type == modal.volume.FileEntryType.FILE:
                name = entry.path.lstrip("/").removeprefix("outputs").lstrip("/")
                local = results / name
                local.parent.mkdir(parents=True, exist_ok=True)
                with open(local, "wb") as handle:
                    for chunk in volume.read_file(entry.path):
                        handle.write(chunk)
    except Exception as exc:
        result["outputs_error"] = f"{{type(exc).__name__}}: {{exc}}"[:300]
    _save("result.json", result)
'''


def app_source(spec: dict) -> str:
    return APP_TEMPLATE.format(job_id=spec["id"], spec=json.dumps(spec))


def _clone(repo: str, ref: str, dest: Path) -> None:
    from .runner import git_env

    env = git_env()

    def git(*args, cwd=None):
        result = subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=600,
            env=env,
            creationflags=NO_WINDOW,
        )
        if result.returncode != 0:
            raise ModalError(f"git {args[0]}: {' '.join(result.stderr.split())[-300:]}")

    git("clone", "--quiet", repo, str(dest))
    if ref:
        git("checkout", "--quiet", ref, cwd=str(dest))


def launch(host, payload: dict, popen=subprocess.Popen) -> dict:
    entry = host.entry
    job_id = payload["id"]
    if payload.get("kind") == "task":
        raise ModalError("agent tasks do not run on paid providers; use --command")
    work = job_folder(host, job_id)
    work.mkdir(parents=True, exist_ok=True)
    gpu_type = resolve_gpu(
        entry,
        int(payload.get("gpu") or 0),
        payload.get("gpu_type") or "",
        payload.get("vram_mb") or 0,
    )
    minutes = float(payload.get("minutes") or 10)
    cost = estimate(entry, float(payload["cpu"]), float(payload["mem_mb"]), gpu_type, minutes)
    src = ""
    if payload.get("repo"):
        _clone(payload["repo"], payload.get("ref") or "", work / "src")
        src = str(work / "src")
    command = payload.get("command") or ""
    if not command and payload.get("argv"):
        command = shlex.join(payload["argv"])
    mem = max(128, int(payload["mem_mb"]))
    spec = dict(
        id=job_id,
        app_name=f"aisq-{job_id}",
        volume=f"aisq-{job_id}",
        folder=str(work),
        src=src,
        command=command,
        cpu=max(0.125, float(payload["cpu"])),
        mem=mem,
        mem_limit=int(mem * 1.5),
        gpu=gpu_type,
        timeout=int(timeout_minutes(entry, minutes) * 60),
        inputs=[str(p) for p in payload.get("inputs") or []],
    )
    app_file = work / "aisq_app.py"
    app_file.write_text(app_source(spec), encoding="utf-8")
    for name in ("result.json", "app.json", "cancel"):
        (work / name).unlink(missing_ok=True)
    started = time.time()
    log = open(work / "output.log", "ab")
    flags = NO_WINDOW | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    breakaway = 0x01000000 if os.name == "nt" else 0  # outlive a caller's job object
    try:
        for extra in (breakaway, 0) if breakaway else (0,):
            try:
                process = popen(
                    [*cli_argv(), "run", "--detach", "--quiet", str(app_file)],
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    cwd=str(work),
                    env=cli_env(entry),
                    creationflags=flags | extra,
                    start_new_session=os.name != "nt",
                )
                break
            except OSError:
                if not extra:
                    raise
    finally:
        log.close()
    status = dict(
        id=job_id,
        state="running",
        started=started,
        at=started,
        pid=process.pid,
        folder=str(work),
        gpu_type=gpu_type,
        timeout=spec["timeout"],
        deadline=started + spec["timeout"] + 300,  # + image build and startup
        cost_estimate=cost["worst"],
        cost_expected=cost["expected"],
    )
    _write(work / "status.json", status)
    ledger_update(
        job_id,
        month=_month(started),
        project=payload.get("project") or "",
        owner=payload.get("owner") or "",
        gpu_type=gpu_type,
        expected=cost["expected"],
        worst=cost["worst"],
        started=started,
        deadline=status["deadline"],
        ended=None,
        actual=None,
    )
    return status


def _alive(pid) -> bool:
    """Whether our `modal run` client still runs. On Linux an exited child of this process
    stays a zombie until reaped, so reap it first."""
    from .runner import _pid_alive

    if not pid:
        return False
    if os.name != "nt":
        try:
            done, _ = os.waitpid(int(pid), os.WNOHANG)
            if done:
                return False
        except OSError:  # not our child (another process launched it): ask the OS
            pass
    return _pid_alive(pid)


def _kill_tree(pid) -> None:
    """Stop the `modal run` client we started (only that PID and its children)."""
    if not pid or not _alive(pid):
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(int(pid)), "/T", "/F"],
            capture_output=True,
            timeout=30,
            creationflags=NO_WINDOW,
        )
    else:
        import signal

        try:
            os.killpg(int(pid), signal.SIGTERM)
        except OSError:
            pass
    deadline = time.time() + 10
    while time.time() < deadline and _alive(pid):
        time.sleep(0.1)


def _app_id(work: Path, status: dict) -> str:
    app_id = status.get("app_id") or _read(work / "app.json").get("app_id") or ""
    if not app_id:
        try:
            with open(work / "output.log", "rb") as handle:
                found = APP_ID.search(handle.read(65536).decode("utf-8", "replace"))
            app_id = found.group(0) if found else ""
        except OSError:
            pass
    return app_id


START_MARK, END_MARK = "[aisq] command started", "[aisq] command exited"


def repair_log(entry: dict, work: Path, app_id: str) -> int:
    """A detached client can exit before the last function logs reach it. When the local
    log lacks the end marker, append what it missed from `modal app logs`; returns the
    number of lines added."""
    path = work / "output.log"
    try:
        local = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        local = ""
    if END_MARK in local:
        return 0
    result = run_cli(entry, ["app", "logs", app_id, "--tail", "5000"], timeout=120)
    remote = (result.stdout or "").rstrip().splitlines() if result.returncode == 0 else []
    starts = [i for i, line in enumerate(remote) if line.strip() == START_MARK]
    if not starts:
        return 0
    missed = remote[starts[-1] :]
    seen = [line for line in local.splitlines() if line.strip()]
    if START_MARK in local and seen:
        last = seen[-1]
        hits = [i for i, line in enumerate(missed) if line == last]
        missed = missed[hits[-1] + 1 :] if hits else missed
    if not missed:
        return 0
    with open(path, "a", encoding="utf-8") as handle:
        handle.write("\n[aisq] lines the live stream missed, from `modal app logs`:\n")
        handle.write("\n".join(missed) + "\n")
    return len(missed)


def _finish(host, work: Path, status: dict, state: str, reason: str, exit_code=None) -> dict:
    now = time.time()
    app_id = status.get("app_id") or ""
    if app_id:
        try:
            stop_app(host.entry, app_id, status["id"])
        except ModalError:
            pass  # the sweep retries
        try:
            repair_log(host.entry, work, app_id)  # after the stop, so `app logs` returns
        except (ModalError, OSError, subprocess.TimeoutExpired):
            pass
    status.update(
        state=state,
        reason=reason,
        exit_code=exit_code,
        ended=now,
        elapsed=round(now - float(status.get("started") or now), 1),
    )
    _write(work / "status.json", status)
    ledger_update(status["id"], ended=now, app_id=app_id, state=state)
    return status


def status_of(host, job_id: str, now: float | None = None) -> dict:
    from .runner import log_activity

    now = time.time() if now is None else now
    work = job_folder(host, job_id)
    status = _read(work / "status.json")
    if not status:
        return {"id": job_id, "state": "lost", "reason": "no job folder on this PC"}
    if status.get("state") in FINAL:
        return status
    app_id = _app_id(work, status)
    if app_id and not status.get("app_id"):
        status["app_id"] = app_id
        register_app(app_id, job_id, float(status.get("deadline") or now))
        ledger_update(job_id, app_id=app_id)
        _write(work / "status.json", status)
    result = _read(work / "result.json")
    if result:
        code = result.get("exit_code")
        if (work / "cancel").exists():
            return _finish(host, work, status, "cancelled", "cancelled", code)
        if code == 0:
            return _finish(host, work, status, "done", "", 0)
        reason = result.get("reason") or f"exit code {code}"
        return _finish(host, work, status, "failed", reason, code)
    if now > float(status.get("deadline") or now) + STOP_GRACE:
        _kill_tree(status.get("pid"))
        return _finish(host, work, status, "failed", "past its hard timeout; app stopped")
    if _alive(status.get("pid")):
        return dict(status, **log_activity(work))
    time.sleep(0.5)  # the client may be writing its result as it exits
    if _read(work / "result.json"):
        return status_of(host, job_id, now)
    return _finish(host, work, status, "failed", "the modal client exited without a result")


def cancel(host, job_id: str) -> dict:
    work = job_folder(host, job_id)
    status = _read(work / "status.json")
    if not status:
        return {"id": job_id, "state": "cancelled", "reason": "never started here"}
    if status.get("state") in FINAL:
        return status
    (work / "cancel").write_text("cancel", encoding="utf-8")
    status["app_id"] = _app_id(work, status)
    if status["app_id"]:
        register_app(status["app_id"], job_id, float(status.get("deadline") or time.time()))
    _kill_tree(status.get("pid"))
    return _finish(host, work, status, "cancelled", "cancelled")


def log(host, payload: dict) -> dict:
    work = job_folder(host, payload["id"])
    tail = int(payload.get("tail") or 20000)
    try:
        with open(work / "output.log", "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - tail))
            text = handle.read().decode("utf-8", "replace")
    except FileNotFoundError:
        text = ""
    return {"id": payload["id"], "log": text, "folder": str(work)}


def follow(host, payload: dict, sleep=time.sleep, status_fn=None):
    """Yield ("out", bytes) as the job's log grows, then ("end", final status)."""
    status_fn = status_fn or status_of
    job_id = payload["id"]
    path = job_folder(host, job_id) / "output.log"
    offset = int(payload.get("offset") or 0)
    checked = 0.0
    while True:
        try:
            with open(path, "rb") as handle:
                handle.seek(offset)
                chunk = handle.read()
        except FileNotFoundError:
            chunk = b""
        if chunk:
            offset += len(chunk)
            yield "out", chunk
        if time.monotonic() - checked >= 2:
            checked = time.monotonic()
            status = status_fn(host, job_id)
            if status.get("state") in FINAL:
                try:
                    with open(path, "rb") as handle:
                        handle.seek(offset)
                        rest = handle.read()
                except FileNotFoundError:
                    rest = b""
                if rest:
                    yield "out", rest
                yield "end", status
                return
        sleep(0.5)


def quote(entry: dict, cpu: float, mem_mb: float, gpu: int, gpu_type: str, vram_mb, minutes):
    """(fields for the job, the line shown at submission) for a job pinned here; raises
    ValueError when it may not run (bad GPU type, over stop_at_usd on its own)."""
    chosen = resolve_gpu(entry, gpu, gpu_type, vram_mb)
    cost = estimate(entry, float(cpu), mem_mb, chosen, float(minutes))
    shown = (
        f"{chosen or 'CPU'} ${cost['hourly']:.2f}/h: about ${cost['expected']:.2f}, at most "
        f"${cost['worst']:.2f} (hard stop at {timeout_minutes(entry, float(minutes)):g} min)"
    )
    stop = float(entry.get("stop_at_usd", 25))
    if cost["worst"] > stop:
        raise ValueError(f"{shown}; that is over its stop_at_usd {stop:g} on its own")
    return cost, shown


def summary(name: str, entry: dict, jobs, fresh: bool = False) -> list[str]:
    """This month's spend lines for `cloudwork machines` and `cloudwork queue`."""
    month = _month()
    own = ledger_total(month)
    try:
        report = billing(entry) if fresh else _read(_billing_path())
    except ModalError as exc:
        report = {"error": str(exc)}
    if report.get("month") == month:
        when = time.strftime("%I:%M %p", time.localtime(float(report.get("at") or 0))).lstrip("0")
        billed = f"billing ${float(report.get('total') or 0):.2f} as of {when}"
    else:
        billed = "billing " + ("unreadable" if report.get("error") else "not read yet")
    running = [j for j in jobs if j.machine == name and j.state in ("starting", "running")]
    worst = sum(float(j.cost_estimate or 0) for j in running)
    lines = [
        f"{name} this month: {billed}, ledger ${own:.2f}; {len(running)} running "
        f"(up to ${worst:.2f}); stop at ${float(entry.get('stop_at_usd', 25)):g}"
    ]
    projects = rollup(month)
    if projects:
        lines.append(
            "  by project: "
            + ", ".join(f"{k} ${v:.2f}" for k, v in sorted(projects.items(), key=lambda i: -i[1]))
        )
    return lines


def probe(host) -> dict:
    spec = host.spec
    return {
        "cpus": spec.cpus,
        "cpu_free": spec.cpus,
        "mem_total_mb": spec.mem,
        "mem_free_mb": spec.mem,
        "paid": True,
    }


def call(host, op: str, payload: dict, timeout: float = 120, **_ignored) -> dict:
    """The runner operations, answered on this PC for a Modal machine."""
    try:
        if op == "probe":
            return probe(host)
        if op == "launch":
            return launch(host, payload)
        if op == "status":
            return {i: status_of(host, i) for i in payload.get("ids", [])}
        if op == "cancel":
            return cancel(host, payload["id"])
        if op == "log":
            return log(host, payload)
    except ModalError as exc:
        from .remote import RemoteError

        raise RemoteError(f"{host.name}: {exc}") from exc
    raise ModalError(f"{op} is not supported on {host.name} (a paid provider)")


def main(argv=None) -> int:  # pragma: no cover - manual check
    print(json.dumps(DEFAULT_ENTRY, indent=2))
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
