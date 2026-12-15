"""Google Colab (prepaid compute units) as a paid GPU provider for the job queue.

A machines.json entry ``{"kind": "colab", ...}`` (see ``DEFAULT_ENTRY``) is scheduled
like Modal (jobqueue/scheduler.py): only for jobs that opt in or need a GPU no free
machine has. When both qualify, Colab goes first: its units are already paid for and
expire. This module answers the runner operations for it on this PC.

**Launch.** A small Python script is written into the job folder (``aisq_colab.py``)
and ``colab run --gpu TYPE -s cw-ID --timeout SECONDS aisq_colab.py`` runs it in a
fresh Colab VM, without ``--keep``, so the CLI releases the VM when the script ends.
The script clones the repo (``--clone``/``--ref``) or unpacks the small inputs it
carries (``--input``, at most ``MAX_INPUT_MB``), runs the command with ``bash -lc``
and streams its output, which the hidden ``colab`` process writes to the job's
``output.log``. Files the command writes to ``$AISQ_OUTPUTS`` (at most
``MAX_OUTPUT_MB``) come back in the log as one marked block, which is unpacked into
the job folder's ``results`` and removed from the log. The exit code comes back as a
``[aisq] command exited N`` line.

**Pools.** Each machines.json entry of kind colab is one pool: one Google account,
named by its ``profile`` ("default" = the plain ``colab`` sign-in; any other name runs
the CLI through ``colab_profile.py PROFILE`` with the colab tool's own Python, which
keeps a separate token and session state per profile). Each pool has its own balance,
floor, max_concurrent and sweep; the ledger and session registry are shared files
whose rows name the pool and profile. ``--where colab`` (the kind) means any pool;
``--where colab-b`` pins one. The scheduler picks the pool with the most room.

**Hard stop.** The dispatcher kills our own ``colab`` client at 1.5x ``--minutes``
(plus startup time). After every job (done, failed, cancelled or timed out) the
session is stopped with ``colab stop -s cw-ID`` and then checked gone in the pool's
``colab sessions`` (the server's list); the stop is retried with backoff, and a
session still listed raises an alert to the job's owner naming the pool and session.
``colab run`` without ``--keep`` is not trusted to release the VM.

**Budget.** ``gate`` reads the balance from ``colab usage`` (cached two minutes) and
holds a start when balance - running jobs' worst case - this job's worst case would
fall below ``floor_units``. Worst case = the GPU's units per hour x the hard timeout.
The ledger (``colab_ledger.json``) records the balance before and after each job, so
its actual use is known when it ends; that is also a ``"event": "cost"`` line in
history.jsonl.

**Teardown.** Every dispatcher pass ``sweep``s each pool's ``colab sessions`` and stops
any session named ``cw-...`` that we started on that profile (``colab_sessions.json``)
whose job ended, is gone or is past its deadline. It never stops a session it did not
start: sessions with other names belong to other users of the account. A server
assignment with no local name (``[?]`` in ``colab sessions``, or more active
assignments in ``colab usage`` than sessions listed) raises an alert; it is not stopped.

``AI_SESSIONS_COLAB_CLI`` (a JSON list, or a command line) replaces the CLI command,
for tests with a fake ``colab`` (a non-default profile then gets ``--config
sessions-PROFILE.json`` first, as the wrapper passes). ``AI_SESSIONS_COLAB_PYTHON``
names the colab tool's Python when it is not in uv's usual tool folder. Signing in is the CLI's own (Windows Credential
Manager); no secret passes through here.
"""

from __future__ import annotations

import base64
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import tarfile
import time
from pathlib import Path

from . import modal_provider as common
from .scheduler import Gate, Machine

# Units per hour. Colab does not publish them; these are the higher of the measured
# figures found on December 10, 2026 (mccormickml.com/2024/04/23/colab-gpus-features-
# and-pricing, updated March 2026: T4 1.19, L4 1.71, A100 5.40; a 2026 Colab CLI guide
# on dev.to: T4 about 1.76, A100 about 15), rounded up so the gate errs on the safe
# side. H100 had no measured figure: 25 is a guess. The ledger records the real use.
GPU_UNITS = {"T4": 1.8, "L4": 2.0, "A100": 15.0, "H100": 25.0}
GPU_VRAM_GB = {"T4": 16, "L4": 24, "A100": 40, "H100": 80, "G4": 96}
CPU_UNITS = 0.1  # a CPU-only runtime

DEFAULT_ENTRY = {
    "kind": "colab",
    "profile": "default",
    "gpu_types": dict(GPU_UNITS),
    "cpu_units_hour": CPU_UNITS,
    "floor_units": 50,
    "max_concurrent": 1,
    "max_minutes": 720,
    "rank": 0,
    "rates_checked": "2026-12-10",
    "rates_source": "measured figures (mccormickml.com, dev.to Colab CLI guide), rounded up",
    "note": "Colab Pro compute units (prepaid, expire after 90 days); opt-in only",
}

TIMEOUT_FACTOR = common.TIMEOUT_FACTOR
STARTUP_SECONDS = 300  # VM assignment before the script runs
STOP_GRACE = 300.0
USAGE_MAX_AGE = 120.0
SWEEP_EVERY = 60.0
MAX_INPUT_MB = 20  # inputs travel inside the script
MAX_OUTPUT_MB = 20  # outputs travel back in the log
HIGH_MEM_MB = 12 * 1024  # more than this asks for --high-mem
FINAL = common.FINAL
NO_WINDOW = common.NO_WINDOW
END_MARK = "[aisq] command exited "
OUT_BEGIN, OUT_END = "[aisq-outputs-begin]", "[aisq-outputs-end]"
# Colab could not give this attempt a runtime (HTTP 503, no capacity): nothing ran, so the
# dispatcher may try the other pool or the next --gpu-type (dispatcher.retry_allocation).
ALLOC_FAILED = re.compile(
    r"^\[colab\][^\n]*(?:while allocating|allocation refused|no (?:available )?capacity|"
    r"resources? "
    r"(?:exhausted|unavailable))",
    re.IGNORECASE | re.MULTILINE,
)
START_MARK = "[aisq] command started"
SESSION_LINE = re.compile(r"^\[([^\]]+)\]\s+(\S+)")
STOP_BACKOFF = (3.0, 10.0, 30.0)  # waits between stop attempts while a session is still listed
SWEEP_ALERT_TRIES = 3  # sweeps that found a stopped session still listed before an alert
ORPHAN_ALERT_EVERY = 3600.0


class ColabError(RuntimeError):
    pass


# ---------------------------------------------------------------- machine and prices


def rates(entry: dict) -> dict:
    gpus = entry.get("gpu_types") or {}
    return {
        "gpu": {str(k): float(v) for k, v in gpus.items()},
        "cpu": float(entry.get("cpu_units_hour", CPU_UNITS)),
    }


def machine(name: str, entry: dict) -> Machine:
    types = tuple(str(t) for t in (entry.get("gpu_types") or {}))
    jobs = int(entry.get("max_concurrent", 1) or 0)
    vram = max((GPU_VRAM_GB.get(t, 0) for t in types), default=0) * 1024
    return Machine(
        name=name,
        os="linux",
        # Each job gets its own VM (8 CPUs, ~51G on a high-memory runtime), so the pool's
        # capacity grows with how many may run at once.
        cpus=float(entry.get("cpus", 8)) * max(jobs, 1),
        mem=float(entry.get("mem_mb", 50 * 1024)) * max(jobs, 1),
        gpus=jobs or 1,
        vram=float(vram),
        budget=1.0,
        ceiling=1.0,
        paid=True,
        gpu_types=types,
        max_jobs=jobs,
        max_rate=float(entry.get("max_units_hour", 0) or 0),
        max_minutes=float(entry.get("max_minutes", 0) or 0),
        paid_rank=int(entry.get("rank", 0)),
        currency="units",
        group="colab",
        # --where colab means any Colab pool, so the pool named colab needs its own name.
        alias=f"{name}-a" if name == "colab" else "",
    )


def resolve_gpu(entry: dict, gpu: int, gpu_type: str, vram_mb: float) -> str:
    """The Colab GPU to ask for: the one named, or the cheapest with enough VRAM; "" for
    a CPU runtime."""
    prices = rates(entry)["gpu"]
    if gpu_type:
        if gpu_type not in prices:
            raise ValueError(
                f"--gpu-type {gpu_type} is not offered on Colab; choose one of {', '.join(prices)}"
            )
        if vram_mb > GPU_VRAM_GB.get(gpu_type, 0) * 1024:
            raise ValueError(f"{gpu_type} has {GPU_VRAM_GB.get(gpu_type, 0)}G; --vram is larger")
        return gpu_type
    if not gpu:
        return ""
    fitting = [t for t in prices if GPU_VRAM_GB.get(t, 0) * 1024 >= vram_mb]
    if not fitting:
        raise ValueError(f"no Colab GPU has {vram_mb / 1024:g}G of VRAM")
    return min(fitting, key=lambda t: prices[t])


def timeout_minutes(entry: dict, minutes: float) -> float:
    return common.timeout_minutes(entry, minutes)


def hourly(entry: dict, gpu_type: str) -> float:
    r = rates(entry)
    return r["gpu"].get(gpu_type, 0.0) if gpu_type else r["cpu"]


def estimate(entry: dict, cpu: float, mem_mb: float, gpu_type: str, minutes: float) -> dict:
    """{"expected", "worst"} in compute units (the machine shape is Colab's; CPU and
    memory only decide --high-mem)."""
    per_hour = hourly(entry, gpu_type)
    return {
        "hourly": round(per_hour, 4),
        "expected": round(per_hour * minutes / 60, 4),
        "worst": round(per_hour * (timeout_minutes(entry, minutes) + STARTUP_SECONDS / 60) / 60, 4),
    }


def job_estimate(entry: dict, job) -> tuple[str, dict]:
    gpu_type = resolve_gpu(entry, int(job.gpu), job.gpu_type, float(job.vram_mb))
    return gpu_type, estimate(entry, float(job.cpu), float(job.mem_mb), gpu_type, job.minutes)


def describe_rates(entry: dict) -> str:
    r = rates(entry)
    gpus = ", ".join(f"{t} {v:g}" for t, v in r["gpu"].items())
    return f"compute units per hour: {gpus}; CPU runtime {r['cpu']:g}"


# ---------------------------------------------------------------- the colab CLI


def profile_of(entry: dict | None) -> str:
    return str((entry or {}).get("profile") or "default")


def _tag(profile: str) -> str:
    return "" if profile == "default" else "_" + re.sub(r"[^A-Za-z0-9-]+", "-", profile)


def colab_python() -> str:
    """The colab tool's own Python (it has ``colab_cli``; ai-sessions' Python does not)."""
    named = os.environ.get("AI_SESSIONS_COLAB_PYTHON")
    if named:
        return named
    if os.name == "nt":
        base = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
        found = base / "uv" / "tools" / "google-colab-cli" / "Scripts" / "python.exe"
    else:
        data = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
        found = Path(data) / "uv" / "tools" / "google-colab-cli" / "bin" / "python"
    if not found.exists():
        raise ColabError(
            f"the colab tool's Python is not at {found}; install google-colab-cli with uv "
            "or set AI_SESSIONS_COLAB_PYTHON"
        )
    return str(found)


def cli_argv(profile: str = "default") -> list[str]:
    """The colab command for a profile: plain ``colab`` for "default", else the vendored
    ``colab_profile.py PROFILE`` wrapper run with the colab tool's Python."""
    override = os.environ.get("AI_SESSIONS_COLAB_CLI")
    if override:
        text = override.strip()
        argv = (
            json.loads(text) if text.startswith("[") else shlex.split(text, posix=os.name != "nt")
        )
        if profile != "default":
            argv += ["--config", f"sessions-{profile}.json"]
        return argv
    if profile == "default":
        return [shutil.which("colab") or "colab"]
    return [colab_python(), str(Path(__file__).with_name("colab_profile.py")), profile]


def cli_env() -> dict:
    """os.environ for the colab tool, without the caller's venv/uv/conda Python variables
    (providers.tool_env): the tool has its own Python and packages."""
    from .providers import tool_env

    return tool_env(PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")


def run_cli(
    args: list[str], timeout: float = 120, profile: str = "default"
) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            [*cli_argv(profile), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=cli_env(),
            stdin=subprocess.DEVNULL,
            creationflags=NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ColabError(f"colab {' '.join(args[:1])}: {exc}") from exc


def _folder() -> Path:
    return common.folder()


def _read(path: Path):
    return common._read(path)


def _write(path: Path, data) -> None:
    common._write(path, data)


def _usage_path(profile: str = "default") -> Path:
    return _folder() / f"colab_usage{_tag(profile)}.json"


USAGE_RETRY_WAITS = (5.0, 15.0)  # the CLI sometimes exits 1 with no output; try again


def usage(
    now: float | None = None, max_age: float = USAGE_MAX_AGE, profile="default", sleep=time.sleep
) -> dict:
    """{"at", "balance", "rate", "assignments"} from `colab usage` on a profile, reused for
    max_age seconds. Raises ColabError when it cannot be read."""
    now = time.time() if now is None else now
    cached = _read(_usage_path(profile))
    if cached and now - float(cached.get("at") or 0) < max_age:
        return cached
    for wait in (*USAGE_RETRY_WAITS, None):
        result = run_cli(["usage"], timeout=60, profile=profile)
        if result.returncode == 0 or wait is None:
            break
        sleep(wait)
    text = (result.stdout or "") + "\n" + (result.stderr or "")
    found = {}
    for key, pattern in (
        ("balance", r"Current balance:\s*([-\d.]+)"),
        ("rate", r"Usage rate:\s*([-\d.]+)"),
        ("assignments", r"Active assignments:\s*([-\d.]+)"),
    ):
        match = re.search(pattern, text)
        if match:
            found[key] = float(match.group(1))
    if result.returncode != 0 or "balance" not in found:
        tail = output_tail(result) or "no output"
        raise ColabError(f"colab usage failed (exit {result.returncode}): {tail}")
    report = dict(found, at=now)
    _write(_usage_path(profile), report)
    return report


def output_tail(result, limit: int = 200) -> str:
    """The end of a CLI's stderr (else stdout), one line: where a traceback's error is."""
    text = " ".join((result.stderr or "").split()) or " ".join((result.stdout or "").split())
    return text if len(text) <= limit else "..." + text[-limit:]


def session_name(job_id: str) -> str:
    return "cw-" + re.sub(r"[^A-Za-z0-9-]+", "-", job_id).strip("-")[:48]


def session_list(profile: str = "default") -> tuple[list[str], list[str]]:
    """(names, unnamed endpoints) of the server's active assignments on a profile, from
    `colab sessions`; an unnamed one ("[?] endpoint") has no local session state."""
    result = run_cli(["sessions"], timeout=60, profile=profile)
    if result.returncode != 0:
        err = " ".join(((result.stderr or "") + (result.stdout or "")).split())[-300:]
        raise ColabError(f"colab sessions failed (exit {result.returncode}): {err}")
    names, unnamed = [], []
    for line in (result.stdout or "").splitlines():
        match = SESSION_LINE.match(line.strip())
        if not match or match.group(1) == "colab":
            continue
        if match.group(1) == "?":
            unnamed.append(match.group(2))
        else:
            names.append(match.group(1))
    return names, unnamed


def sessions(profile: str = "default") -> list[str]:
    """Names of the active sessions `colab sessions` lists ("?" lines skipped)."""
    return session_list(profile)[0]


# ---------------------------------------------------------------- registry, ledger, sweep


def _sessions_path() -> Path:
    return _folder() / "colab_sessions.json"


def _ledger_path() -> Path:
    return _folder() / "colab_ledger.json"


def ledger() -> dict:
    return _read(_ledger_path())


def ledger_update(job_id: str, **changes) -> dict:
    from ..desk.runtime import serialized
    from ..fastjson import read, write_atomic

    path = _ledger_path()
    with serialized(path.with_suffix(".lock"), busy="the Colab ledger is busy; retry shortly"):
        try:
            book = read(path)
        except FileNotFoundError:
            book = {}
        row = book.setdefault(job_id, {})
        row.update(changes)
        write_atomic(path, book, indent=True)
        return row


def cost_of(row: dict) -> float:
    """Units a job used: the balance drop when it ran alone, else its run time at the
    hourly rate (``estimate``), else (older rows) its expected cost once it ended."""
    actual = row.get("actual")
    if actual is not None:
        return float(actual)
    if not row.get("ended"):
        return 0.0
    if row.get("estimate") is not None:
        return float(row["estimate"])
    return float(row.get("expected") or 0.0)


def overlapped(book: dict, job_id: str, now: float) -> bool:
    """Whether another job ran on the same pool while this one did: then the balance
    drop over this job's run is shared and cannot be its own cost."""
    row = book.get(job_id) or {}
    start, pool = float(row.get("started") or 0), row.get("pool", "colab")
    for other_id, other in book.items():
        if other_id == job_id or other.get("pool", "colab") != pool:
            continue
        begun = float(other.get("started") or 0)
        ended = float(other.get("ended") or now)
        if begun < now and ended > start:
            return True
    return False


def _in_pool(row: dict, pool: str | None) -> bool:
    return pool is None or row.get("pool", "colab") == pool


def ledger_total(month: str, pool: str | None = None) -> float:
    return round(
        sum(cost_of(r) for r in ledger().values() if r.get("month") == month and _in_pool(r, pool)),
        4,
    )


def rollup(month: str | None = None, pool: str | None = None) -> dict[str, float]:
    month = month or common._month()
    out: dict[str, float] = {}
    for row in ledger().values():
        if row.get("month") == month and _in_pool(row, pool):
            key = row.get("project") or "(none)"
            out[key] = round(out.get(key, 0.0) + cost_of(row), 4)
    return out


def _profile_of_session(name: str) -> str:
    return str((_read(_sessions_path()).get(name) or {}).get("profile") or "default")


def stop_session(name: str) -> bool:
    """`colab stop -s NAME` for a session we started (on the profile it was started on).
    Refuses names we did not start."""
    known = _read(_sessions_path())
    if name not in known:
        raise ColabError(f"{name} was not started by the job queue; not stopping it")
    result = run_cli(["stop", "-s", name], timeout=120, profile=_profile_of_session(name))
    known = _read(_sessions_path())
    if name in known:
        known[name].update(stopped=True, stopped_at=time.time())
        _write(_sessions_path(), known)
    return result.returncode == 0


def stop_and_verify(name: str, sleep=time.sleep, backoff=None) -> tuple[bool, str]:
    """Stop a session we started, then check the server's list (`colab sessions` on its
    profile) that it is gone, retrying the stop with backoff. (gone, what was seen)."""
    backoff = STOP_BACKOFF if backoff is None else backoff
    seen = ""
    for attempt in range(len(backoff) + 1):
        try:
            stop_session(name)
        except ColabError as exc:
            seen = str(exc)[:200]
        try:
            listed = sessions(_profile_of_session(name))
        except ColabError as exc:
            seen = f"could not list sessions: {str(exc)[:200]}"
        else:
            if name not in listed:
                known = _read(_sessions_path())
                if name in known:
                    known[name].update(confirmed=True, verified_at=time.time())
                    _write(_sessions_path(), known)
                return True, ""
            seen = "still listed by colab sessions"
        if attempt < len(backoff):
            sleep(backoff[attempt])
    return False, seen


def leak_text(pool: str, profile: str, name: str, job_id: str, seen: str) -> str:
    return (
        f"cloudwork: Colab session {name} (job {job_id}) on pool {pool} (profile {profile}) "
        f"may still be running and using compute units: {seen}. Stop it by hand: "
        f"colab{'' if profile == 'default' else '-profile ' + profile} stop -s {name}"
    )


_SWEPT: dict[str, float] = {}
_ORPHAN_ALERTED: dict[str, float] = {}


def sweep(
    entry: dict,
    jobs: dict,
    now: float | None = None,
    log=print,
    force=False,
    alerts: list | None = None,
    pool: str = "colab",
) -> list:
    """Stop any cw-* session we started on this pool's profile whose job ended, is gone, or
    is past its deadline. One `colab sessions` call (the server's list), at most every
    SWEEP_EVERY seconds per pool, while a session of ours is not yet confirmed gone or the
    last `colab usage` showed active assignments. Never stops a session we did not start.

    ``alerts`` (a list) collects {"job", "text"}: a session still listed after
    SWEEP_ALERT_TRIES stops, and unnamed server assignments (once an hour per pool)."""
    now = time.time() if now is None else now
    profile = profile_of(entry)
    alerts = [] if alerts is None else alerts
    known = _read(_sessions_path())
    open_names = [
        n
        for n, rec in known.items()
        if not rec.get("confirmed") and str(rec.get("profile") or "default") == profile
    ]
    cached = _read(_usage_path(profile))
    busy = float(cached.get("assignments") or 0) > 0
    if not (open_names or busy) or (not force and now - _SWEPT.get(profile, 0.0) < SWEEP_EVERY):
        return []
    _SWEPT[profile] = now
    names, unnamed = session_list(profile)
    listed = set(names)
    stopped = []
    for name in open_names:
        rec = known[name]
        job = jobs.get(rec.get("job", ""))
        over = now > float(rec.get("deadline") or now) + STOP_GRACE
        done = job is None or job.state in FINAL
        if name not in listed:
            if done:
                rec["confirmed"] = True
            continue
        if name.startswith("cw-") and (done or over):
            tries = int(rec.get("sweep_stops") or 0)
            if tries >= SWEEP_ALERT_TRIES and not rec.get("leak_alerted"):
                rec["leak_alerted"] = now
                alerts.append(
                    dict(
                        job=rec.get("job", ""),
                        text=leak_text(
                            pool,
                            profile,
                            name,
                            rec.get("job", ""),
                            f"still listed after {tries} stops",
                        ),
                    )
                )
            log(f"colab ({pool}): stopping leftover session {name} (job {rec.get('job')})")
            run_cli(["stop", "-s", name], timeout=120, profile=profile)
            rec.update(stopped=True, stopped_at=now, sweep_stops=tries + 1)
            stopped.append(name)
    fresh = now - float(cached.get("at") or 0) < USAGE_MAX_AGE
    extra = int(float(cached.get("assignments") or 0)) - len(names) - len(unnamed)
    if (unnamed or (fresh and extra > 0)) and (
        now - _ORPHAN_ALERTED.get(profile, 0.0) >= ORPHAN_ALERT_EVERY
    ):
        _ORPHAN_ALERTED[profile] = now
        what = ", ".join(unnamed) if unnamed else f"{extra} more than `colab sessions` names"
        alerts.append(
            dict(
                job="",
                text=(
                    f"cloudwork: Colab pool {pool} (profile {profile}) has active assignments "
                    f"with no session name ({what}); the queue does not stop them. Check "
                    "`colab sessions` on that account and stop any that are not needed."
                ),
            )
        )
    latest = _read(_sessions_path())
    for name in open_names:
        if name in latest:
            latest[name].update({k: known[name][k] for k in known[name]})
    _write(_sessions_path(), latest)
    return stopped


def settle(entry: dict, now: float | None = None) -> list:
    """Actual use is known when a job ends (balance before and after); nothing to do."""
    return []


def gate(entry: dict, running_worst: float, now: float | None = None, log=print) -> Gate:
    floor = float(entry.get("floor_units", 50))
    try:
        report = usage(now, profile=profile_of(entry))
        balance = float(report["balance"])
    except Exception as exc:  # unreadable balance: hold, never spend blind
        detail = str(exc) or type(exc).__name__
        detail = detail if len(detail) <= 240 else "..." + detail[-240:]
        log(f"colab usage unreadable ({profile_of(entry)}): {detail}")
        return Gate(0.0, f"Colab balance unreadable ({detail}); holding Colab jobs", "units")
    room = balance - floor - running_worst
    text = (
        f"balance {balance:.2f} CU - running jobs up to {running_worst:.2f} CU, floor {floor:g} CU"
    )
    return Gate(round(room, 4), text, "units", report.get("rate"))


# ---------------------------------------------------------------- the generated script

SCRIPT_TEMPLATE = '''"""Job-queue job {job_id} on Colab (generated by ai-sessions; safe to delete)."""
import base64, io, json, os, subprocess, sys, tarfile

SPEC = json.loads({spec!r})
INPUTS = {inputs!r}
BASE = "/content/aisq"
work = BASE + "/src"
os.makedirs(BASE + "/inputs", exist_ok=True)
os.makedirs(BASE + "/outputs", exist_ok=True)


def run(argv, **kw):
    return subprocess.run(argv, check=True, **kw)


if SPEC["repo"]:
    run(["git", "clone", "--quiet", SPEC["repo"], work])
    if SPEC["ref"]:
        run(["git", "checkout", "--quiet", SPEC["ref"]], cwd=work)
else:
    os.makedirs(work, exist_ok=True)
if INPUTS:
    with tarfile.open(fileobj=io.BytesIO(base64.b64decode(INPUTS)), mode="r:gz") as tar:
        tar.extractall(BASE + "/inputs")
env = dict(os.environ, AISQ_INPUTS=BASE + "/inputs", AISQ_OUTPUTS=BASE + "/outputs")
env["PYTHONUNBUFFERED"] = "1"
print("[aisq] command started", flush=True)
proc = subprocess.Popen(
    ["bash", "-lc", SPEC["command"]], cwd=work, env=env,
    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
)
for raw in iter(proc.stdout.readline, b""):
    sys.stdout.write(raw.decode("utf-8", "replace"))
    sys.stdout.flush()
code = proc.wait()
buffer = io.BytesIO()
with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
    tar.add(BASE + "/outputs", arcname=".")
packed = base64.b64encode(buffer.getvalue()).decode()
if len(packed) > SPEC["max_output"]:
    print(f"[aisq] outputs are over {{SPEC['max_output'] // 1048576}}M; not returned", flush=True)
elif os.listdir(BASE + "/outputs"):
    print("{begin}", flush=True)
    for i in range(0, len(packed), 76):
        print(packed[i : i + 76])
    print("{end}", flush=True)
print(f"[aisq] command exited {{code}}", flush=True)
if code:
    sys.exit(code)
'''


def pack_inputs(paths: list[str]) -> str:
    if not paths:
        return ""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for item in paths:
            tar.add(item, arcname=os.path.basename(os.path.normpath(item)))
    data = buffer.getvalue()
    if len(data) > MAX_INPUT_MB * 1024 * 1024:
        raise ColabError(f"--input packs to more than {MAX_INPUT_MB}M; too large for Colab")
    return base64.b64encode(data).decode()


def script_source(spec: dict, inputs: str = "") -> str:
    return SCRIPT_TEMPLATE.format(
        job_id=spec["id"],
        spec=json.dumps(spec),
        inputs=inputs,
        begin=OUT_BEGIN,
        end=OUT_END,
    )


# ---------------------------------------------------------------- lifecycle


def job_folder(host, job_id: str) -> Path:
    return common.job_folder(host, job_id)


def launch(host, payload: dict, popen=subprocess.Popen) -> dict:
    entry = host.entry
    job_id = payload["id"]
    if payload.get("kind") == "task":
        raise ColabError("agent tasks do not run on paid providers; use --command")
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
    command = payload.get("command") or ""
    if not command and payload.get("argv"):
        command = shlex.join(payload["argv"])
    limit = int(timeout_minutes(entry, minutes) * 60)
    spec = dict(
        id=job_id,
        repo=payload.get("repo") or "",
        ref=payload.get("ref") or "",
        command=command,
        max_output=MAX_OUTPUT_MB * 1024 * 1024 * 4 // 3,
    )
    script = work / "aisq_colab.py"
    script.write_text(
        script_source(spec, pack_inputs(list(payload.get("inputs") or []))), encoding="utf-8"
    )
    profile = profile_of(entry)
    try:
        before = usage(max_age=0, profile=profile).get("balance")
    except ColabError:
        before = None
    name = session_name(job_id)
    argv = [*cli_argv(profile), "run"]
    if gpu_type:
        argv += ["--gpu", gpu_type]
    if float(payload["mem_mb"]) > HIGH_MEM_MB:
        argv.append("--high-mem")
    argv += ["-s", name, "--timeout", str(limit), str(script)]
    started = time.time()
    try:  # a retried job appends to the same log; judge each attempt by its own part
        log_start = (work / "output.log").stat().st_size
    except OSError:
        log_start = 0
    deadline = started + limit + STARTUP_SECONDS
    known = _read(_sessions_path())
    known[name] = {
        "job": job_id,
        "at": started,
        "deadline": deadline,
        "stopped": False,
        "profile": profile,
        "pool": host.name,
    }
    _write(_sessions_path(), known)
    log = open(work / "output.log", "ab")
    flags = NO_WINDOW | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    breakaway = 0x01000000 if os.name == "nt" else 0
    try:
        for extra in (breakaway, 0) if breakaway else (0,):
            try:
                process = popen(
                    argv,
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    cwd=str(work),
                    env=cli_env(),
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
        session=name,
        timeout=limit,
        deadline=deadline,
        cost_estimate=cost["worst"],
        cost_expected=cost["expected"],
        app_id=name,
        pool=host.name,
        profile=profile,
        log_start=log_start,
    )
    _write(work / "status.json", status)
    ledger_update(
        job_id,
        month=common._month(started),
        project=payload.get("project") or "",
        owner=payload.get("owner") or "",
        pool=host.name,
        profile=profile,
        gpu_type=gpu_type,
        session=name,
        expected=cost["expected"],
        worst=cost["worst"],
        started=started,
        deadline=deadline,
        ended=None,
        balance_before=before,
        balance_after=None,
        actual=None,
    )
    return status


def exit_code_in(text: str):
    found = None
    for line in text.splitlines():
        if line.startswith(END_MARK):
            try:
                found = int(line[len(END_MARK) :].strip())
            except ValueError:
                pass
    return found


def unpack_outputs(work: Path) -> int:
    """Move the marked outputs block from output.log into results/; returns file count."""
    path = work / "output.log"
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return 0
    start, end = text.find(OUT_BEGIN), text.find(OUT_END)
    if start < 0 or end < start:
        return 0
    packed = "".join(text[start + len(OUT_BEGIN) : end].split())
    count = 0
    try:
        data = base64.b64decode(packed)
        dest = work / "results"
        dest.mkdir(exist_ok=True)
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
            members = [m for m in tar.getmembers() if m.isfile() or m.isdir()]
            tar.extractall(dest, members=members, filter="data")
            count = sum(1 for m in members if m.isfile())
        note = f"[aisq] {count} output file(s) saved to {dest}\n"
    except (ValueError, OSError, tarfile.TarError) as exc:
        note = f"[aisq] could not unpack the outputs: {exc}\n"
    after = text[end + len(OUT_END) :].lstrip("\r\n")
    path.write_text(text[:start] + note + after, encoding="utf-8")
    return count


def allocation_failure(text: str) -> str:
    """The Colab client's line when it could not allocate a runtime before the job's script
    started, else ''."""
    if START_MARK in text:
        return ""
    found = ALLOC_FAILED.search(text)
    if not found:
        if "Connection was lost" in text:
            return "Colab: the connection dropped before the command started"
        return ""
    line = text[found.start() :].splitlines()[0]
    return "Colab: " + line[len("[colab] ") :].split(". ")[0].strip()


def _finish(
    host,
    work: Path,
    status: dict,
    state: str,
    reason: str,
    exit_code=None,
    sleep=None,
    retry: str = "",
) -> dict:
    now = time.time()
    name = status.get("session") or session_name(status["id"])
    profile = profile_of(host.entry)
    gone, seen = stop_and_verify(name, sleep=sleep or time.sleep)
    if not gone:  # the sweep keeps trying; the owner hears now
        status["leak"] = leak_text(host.name, profile, name, status["id"], seen)
    unpack_outputs(work)
    try:
        after = usage(max_age=0, profile=profile).get("balance")
    except ColabError:
        after = None
    book = ledger()
    row = book.get(status["id"], {})
    before = row.get("balance_before")
    actual = None
    shared = overlapped(book, status["id"], now)
    if before is not None and after is not None and not shared:
        used = round(float(before) - float(after), 4)
        # The balance lags a few minutes: no drop yet means unknown, not free.
        actual = used if used > 0 else None
    ran = max(0.0, now - float(row.get("started") or status.get("started") or now))
    estimate = round(hourly(host.entry, row.get("gpu_type") or "") * ran / 3600, 4)
    status.update(
        state=state,
        reason=reason,
        exit_code=exit_code,
        ended=now,
        elapsed=round(now - float(status.get("started") or now), 1),
        cost_actual=actual,
    )
    if retry:
        status["retry"] = retry
    _write(work / "status.json", status)
    ledger_update(
        status["id"],
        ended=now,
        state=state,
        balance_after=after,
        actual=actual,
        estimate=estimate,
        shared=shared,
    )
    if actual is not None:
        with open(_folder() / "history.jsonl", "a", encoding="utf-8") as handle:
            line = dict(
                event="cost",
                id=status["id"],
                app_id=name,
                project=row.get("project"),
                cost_units=actual,
                estimate_units=row.get("expected"),
                at=now,
            )
            handle.write(json.dumps(line) + "\n")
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
    if common._alive(status.get("pid")):
        if now <= float(status.get("deadline") or now):
            return dict(status, **log_activity(work))
        common._kill_tree(status.get("pid"))
        return _finish(host, work, status, "failed", "past its hard timeout; session stopped")
    time.sleep(0.5)
    try:
        text = (work / "output.log").read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    text = text[int(status.get("log_start") or 0) :]
    code = exit_code_in(text)
    if code == 0:
        return _finish(host, work, status, "done", "", 0)
    if code is not None:
        return _finish(host, work, status, "failed", f"exit code {code}", code)
    failed = allocation_failure(text)
    if failed:
        return _finish(host, work, status, "failed", failed, retry="allocation")
    return _finish(host, work, status, "failed", "the colab client exited without a result")


def cancel(host, job_id: str) -> dict:
    work = job_folder(host, job_id)
    status = _read(work / "status.json")
    if not status:
        return {"id": job_id, "state": "cancelled", "reason": "never started here"}
    if status.get("state") in FINAL:
        return status
    common._kill_tree(status.get("pid"))
    return _finish(host, work, status, "cancelled", "cancelled")


def log(host, payload: dict) -> dict:
    return common.log(host, payload)


def follow(host, payload: dict, sleep=time.sleep):
    yield from common.follow(host, payload, sleep=sleep, status_fn=status_of)


def quote(entry: dict, cpu: float, mem_mb: float, gpu: int, gpu_type: str, vram_mb, minutes):
    """(estimate, line shown at submission) in compute units; raises ValueError when the
    job alone would take the last known balance below floor_units."""
    chosen = resolve_gpu(entry, gpu, gpu_type, vram_mb)
    cost = estimate(entry, float(cpu), mem_mb, chosen, float(minutes))
    shown = (
        f"{chosen or 'CPU'} {cost['hourly']:g} CU/h: about {cost['expected']:.2f} CU, at most "
        f"{cost['worst']:.2f} CU (hard stop at {timeout_minutes(entry, float(minutes)):g} min)"
    )
    known = _read(_usage_path(profile_of(entry)))
    floor = float(entry.get("floor_units", 50))
    if known.get("balance") is not None and float(known["balance"]) - cost["worst"] < floor:
        raise ValueError(
            f"{shown}; that would take the balance ({float(known['balance']):.2f} CU) below "
            f"floor_units {floor:g}"
        )
    return cost, shown


def summary(name: str, entry: dict, jobs, fresh: bool = False) -> list[str]:
    profile = profile_of(entry)
    try:
        report = usage(profile=profile) if fresh else _read(_usage_path(profile))
    except ColabError as exc:
        report = {"error": str(exc)}
    if report.get("balance") is not None:
        when = time.strftime("%I:%M %p", time.localtime(float(report.get("at") or 0))).lstrip("0")
        balance = f"balance {float(report['balance']):.2f} CU as of {when}"
    else:
        balance = "balance " + ("unreadable" if report.get("error") else "not read yet")
    month = common._month()
    running = [j for j in jobs if j.machine == name and j.state in ("starting", "running")]
    worst = sum(float(j.cost_estimate or 0) for j in running)
    account = "" if profile == "default" else f" (profile {profile})"
    lines = [
        f"{name}{account}: {balance}; this month {ledger_total(month, name):.2f} CU by the "
        f"queue; {len(running)} running (up to {worst:.2f} CU); floor "
        f"{float(entry.get('floor_units', 50)):g} CU"
    ]
    projects = rollup(month, name)
    if projects:
        lines.append(
            "  by project: "
            + ", ".join(f"{k} {v:.2f} CU" for k, v in sorted(projects.items(), key=lambda i: -i[1]))
        )
    return lines


def probe(host) -> dict:
    return common.probe(host)


def call(host, op: str, payload: dict, timeout: float = 120, **_ignored) -> dict:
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
    except (ColabError, ValueError) as exc:
        from .remote import RemoteError

        raise RemoteError(f"{host.name}: {exc}") from exc
    raise ColabError(f"{op} is not supported on {host.name} (a paid provider)")
