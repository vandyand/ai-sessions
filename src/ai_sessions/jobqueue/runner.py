"""The job runner: starts, limits, watches and reports queue jobs on one machine.

The dispatcher sends this file's source over SSH (``python -``) with a call
appended, and the same file is copied into every job folder, so it must import
nothing outside the standard library and must run on Python 3.11+.

Linux runs each job as a ``systemd-run --user`` transient unit with a CPU quota,
a memory ceiling, Nice=10 and its output in a log file. Windows runs each job
in a Job Object with a hard CPU rate cap, a job memory limit, below-normal
priority and no console window; a small detached supervisor process watches
the Job Object and writes the final status. In both cases a job that goes past
its memory ceiling is stopped by the OS and reported as "exceeded memory".

Every job folder holds spec.json (what to run), status.json (state, exit
code, peak memory, CPU seconds), output.log and, for agent tasks, result.json.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

IS_WINDOWS = os.name == "nt"
UNIT_PREFIX = "aisq-"
FINAL = frozenset({"done", "failed", "stopped", "cancelled", "lost"})
JOB_ID = re.compile(r"^[a-z0-9][a-z0-9\-]{0,40}$")
MARK = "AISQ-JSON:"
OUT = "AISQ-OUT:"  # a base64 chunk of job output, streamed by the follow operation
WATCHDOG_DIR = ".watchdog"
MEMORY_HEADROOM = 1.5  # the OS limit is this many times the job's estimate
NO_WINDOW = 0x08000000  # CREATE_NO_WINDOW
CPU_REPORT_SECONDS = 5  # how often a Windows supervisor records live CPU seconds
TAIL_LINES, TAIL_BYTES, TAIL_WIDTH = 5, 4096, 240  # log tail returned with a running status
# A job reports progress by printing lines such as "PROGRESS 40/120 fitting models";
# the newest one within the last PROGRESS_BYTES of the log is returned with the status.
PROGRESS_BYTES = 65536
PROGRESS_LINE = re.compile(r"^\s*PROGRESS\b[:\s]*(.*)$")


def default_base() -> Path:
    if IS_WINDOWS:
        local = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(local) / "ai-sessions-jobs"
    data = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(data) / "ai-sessions-jobs"


def _base(payload: dict) -> Path:
    return Path(payload.get("base") or default_base())


def _check_id(job_id: str) -> str:
    if not isinstance(job_id, str) or not JOB_ID.match(job_id):
        raise ValueError(f"bad job id {job_id!r}")
    return job_id


def _write_json(path: Path, data: dict) -> None:
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    for attempt in range(20):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:  # a reader holds it open on Windows
            time.sleep(0.05 * (attempt + 1))
    os.replace(tmp, path)


def _read_json(path: Path) -> dict:
    for attempt in range(5):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (PermissionError, ValueError):
            time.sleep(0.05 * (attempt + 1))
    return {}


def _update_status(folder: Path, **changes) -> dict:
    status = _read_json(folder / "status.json")
    status.update(changes)
    _write_json(folder / "status.json", status)
    return status


def _quiet(**kwargs) -> dict:
    """subprocess options that never open a window on Windows."""
    if IS_WINDOWS:
        kwargs.setdefault("creationflags", NO_WINDOW)
    return kwargs


def _scope() -> list[str]:
    """root runs system transient units, which need no user linger to outlive the SSH login."""
    return [] if not IS_WINDOWS and os.geteuid() == 0 else ["--user"]


def mem_limit_mb(mem_mb: float) -> int:
    return int(round(float(mem_mb) * MEMORY_HEADROOM))


# ---------------------------------------------------------------- probing


def _linux_probe() -> dict:
    cpus = os.cpu_count() or 1
    with open("/proc/loadavg", encoding="ascii") as handle:
        load1 = float(handle.read().split()[0])
    info = {}
    with open("/proc/meminfo", encoding="ascii") as handle:
        for line in handle:
            key, _, rest = line.partition(":")
            info[key] = int(rest.split()[0]) // 1024
    out = {
        "cpu_free": round(max(0.0, cpus - load1), 2),
        "mem_total_mb": info.get("MemTotal", 0),
        "mem_free_mb": info.get("MemAvailable", 0),
    }
    user = os.environ.get("USER") or ""
    try:
        linger = subprocess.run(
            ["loginctl", "show-user", user, "-p", "Linger", "--value"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        out["linger"] = linger.stdout.strip()
        out["root"] = os.geteuid() == 0  # root uses system units: linger does not matter
        state = subprocess.run(
            ["systemctl", *_scope(), "is-system-running"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        out["systemd_user"] = state.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        out["linger"] = out["systemd_user"] = "unknown"
    return out


def _windows_probe() -> dict:
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)

    def times():
        idle, kern, user = wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME()
        kernel.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kern), ctypes.byref(user))
        value = [(t.dwHighDateTime << 32) | t.dwLowDateTime for t in (idle, kern, user)]
        return value

    first = times()
    time.sleep(0.5)
    second = times()
    idle = second[0] - first[0]
    total = (second[1] - first[1]) + (second[2] - first[2])  # kernel time includes idle
    busy = 0.0 if total <= 0 else max(0.0, min(1.0, 1 - idle / total))

    class MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [
            ("dwLength", wintypes.DWORD),
            ("dwMemoryLoad", wintypes.DWORD),
            ("ullTotalPhys", ctypes.c_ulonglong),
            ("ullAvailPhys", ctypes.c_ulonglong),
            ("ullTotalPageFile", ctypes.c_ulonglong),
            ("ullAvailPageFile", ctypes.c_ulonglong),
            ("ullTotalVirtual", ctypes.c_ulonglong),
            ("ullAvailVirtual", ctypes.c_ulonglong),
            ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]

    memory = MEMORYSTATUSEX()
    memory.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
    kernel.GlobalMemoryStatusEx(ctypes.byref(memory))
    cpus = os.cpu_count() or 1
    return {
        "cpu_free": round(cpus * (1 - busy), 2),
        "mem_total_mb": memory.ullTotalPhys // 2**20,
        "mem_free_mb": memory.ullAvailPhys // 2**20,
    }


def watchdog_summary(payload: dict) -> dict:
    """The watchdog's view of this machine: whether its loop reported recently and the
    heavy trees it is tracking outside the queue (they count in the machine's load)."""
    state = _read_json(_base(payload) / WATCHDOG_DIR / "state.json")
    if not state:
        return {}
    loop = state.get("loop", {})
    fresh = time.time() - float(loop.get("at") or 0) < 3 * float(loop.get("interval") or 30)
    trees = [
        {
            k: record.get(k)
            for k in (
                "key",
                "pid",
                "display",
                "handle",
                "address",
                "state",
                "capped",
                "cap_cpu",
                "avg_cpu",
                "cpu_now",
                "rss_mb",
                "reason",
                "notified",
            )
        }
        for record in state.get("trees", {}).values()
        if not record.get("ended") and record.get("state") in ("flagged", "released")
    ]
    return {"running": fresh, "cap": bool(loop.get("cap")), "trees": trees}


def _sampler(payload: dict):
    """The watchdog's source as a module, when the caller sent it (``remote.call`` does for
    probes): its process snapshot names who is using the CPU. None otherwise."""
    source = payload.get("sampler")
    if not source:
        return None
    import types

    module = types.ModuleType("aisq_sampler")
    sys.modules[module.__name__] = module  # dataclasses look their module up
    exec(compile(source, "watchdog.py", "exec"), module.__dict__)
    return module


def probe(payload: dict) -> dict:
    """Free CPU and memory now, and (with a sampler) the top CPU consumers over the same
    half second: one process-table snapshot before and one after the measurement."""
    sampler, first, began = None, None, 0.0
    try:
        sampler = _sampler(payload)
        if sampler is not None:
            first, began = sampler.snapshot(), time.monotonic()
    except Exception:
        sampler = None
    out = _windows_probe() if IS_WINDOWS else _linux_probe()
    if sampler is not None and first is not None:
        try:
            if not IS_WINDOWS:
                time.sleep(0.5)  # the Windows measurement already spans half a second
            second = sampler.snapshot()
            cpus = os.cpu_count() or 1
            used = max(0.0, cpus - float(out.get("cpu_free") or 0))
            top = sampler.top_consumers(first, second, time.monotonic() - began, used)
            out["consumers"] = top["consumers"]
        except Exception as exc:  # naming the load must never break a probe
            out["consumers_error"] = str(exc)[:200]
    out.update(
        os="windows" if IS_WINDOWS else "linux",
        cpus=os.cpu_count() or 1,
        python=sys.version.split()[0],
        claude=bool(shutil.which("claude")),
        at=time.time(),
    )
    try:
        out["watchdog"] = watchdog_summary(payload)
    except Exception:  # the watchdog's state must never break a probe
        out["watchdog"] = {}
    return out


# ---------------------------------------------------------------- launching


def launch(payload: dict) -> dict:
    """Start one job; a second call for the same id reports it instead of starting it twice."""
    job_id = _check_id(payload["id"])
    folder = _base(payload) / job_id
    if (folder / "spec.json").exists():
        previous = _read_json(folder / "spec.json")
        status = status_of(payload, job_id)
        replaced = payload.get("created") and previous.get("created") != payload["created"]
        if not (replaced and status.get("state") in FINAL):
            return status
        # `--replace` reuses a finished job's name: keep the old run's folder for the
        # record, under a new name, and start the new job in a fresh one.
        stamp = int(previous.get("created") or (folder / "spec.json").stat().st_mtime)
        folder.rename(folder.with_name(f"{job_id}.replaced-{stamp}"))
    folder.mkdir(parents=True, exist_ok=True)
    source = payload.get("runner_source") or Path(__file__).read_text(encoding="utf-8")
    (folder / "runner.py").write_text(source, encoding="utf-8")
    secret = payload.get("cuebook_token") or ""
    spec = {k: v for k, v in payload.items() if k not in ("runner_source", "cuebook_token")}
    spec["folder"] = str(folder)
    _write_json(folder / "spec.json", spec)
    _write_json(folder / "status.json", {"id": job_id, "state": "starting", "at": time.time()})
    try:
        if IS_WINDOWS:
            return _launch_windows(folder, spec, secret)
        _hand_over_token(job_id, secret)
        return _launch_linux(folder, spec)
    except Exception as exc:
        return _update_status(folder, state="failed", reason=f"launch failed: {exc}")


def systemd_argv(folder: Path, spec: dict, python: str, scope=("--user",)) -> list[str]:
    """The transient-unit command that runs one Linux job under its limits."""
    job_id = spec["id"]
    log = folder / "output.log"
    inner = f"exec {shlex.quote(python)} -u {shlex.quote(str(folder / 'runner.py'))} run " + (
        shlex.quote(str(folder))
    )
    return [
        "systemd-run",
        *scope,
        "--quiet",
        "--unit",
        UNIT_PREFIX + job_id,
        "--description",
        f"ai-sessions queue job {job_id}",
        "--working-directory",
        str(folder),
        "-p",
        f"CPUQuota={max(1, int(round(float(spec['cpu']) * 100)))}%",
        "-p",
        f"MemoryMax={mem_limit_mb(spec['mem_mb'])}M",
        "-p",
        "MemorySwapMax=0",
        "-p",
        "OOMPolicy=stop",
        "-p",
        "Nice=10",
        "-p",
        "RemainAfterExit=yes",
        "-p",
        f"StandardOutput=append:{log}",
        "-p",
        f"StandardError=append:{log}",
        "/bin/bash",
        "-lc",
        inner,
    ]


def _launch_linux(folder: Path, spec: dict) -> dict:
    argv = systemd_argv(folder, spec, sys.executable or "python3", _scope())
    result = subprocess.run(argv, capture_output=True, text=True, timeout=60)
    if result.returncode != 0:
        return _update_status(
            folder,
            state="failed",
            reason="systemd-run failed: " + (result.stderr or result.stdout).strip()[:500],
        )
    return _update_status(
        folder,
        state="running",
        started=time.time(),
        unit=UNIT_PREFIX + spec["id"],
        mem_limit_mb=mem_limit_mb(spec["mem_mb"]),
        cpu_quota=f"{int(round(float(spec['cpu']) * 100))}%",
    )


CUEBOOK_ENV = "AISQ_CUEBOOK_TOKEN"


def _token_file(job_id: str) -> Path | None:
    """Linux: a RAM-backed handover file the job reads and deletes at start."""
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return Path(runtime) / f"aisq-cuebook-{job_id}" if os.path.isdir(runtime) else None


def _hand_over_token(job_id: str, secret: str) -> None:
    path = _token_file(job_id) if secret else None
    if path is None:
        return  # no RAM-backed folder: the job runs without Cuebook rather than write a key to disk
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(secret)


def _take_token(job_id: str) -> None:
    """Move the handed-over token into this process's environment and delete the file."""
    if IS_WINDOWS or os.environ.get(CUEBOOK_ENV):
        return
    path = _token_file(job_id)
    if path is None or not path.exists():
        return
    try:
        os.environ[CUEBOOK_ENV] = path.read_text(encoding="utf-8").strip()
    finally:
        path.unlink(missing_ok=True)


def cuebook_mcp_args() -> list[str]:
    """Claude's --mcp-config for the project's ledger, when this job has a token and
    ai-sessions is installed here. The token itself is in the environment, not argv."""
    token = os.environ.get(CUEBOOK_ENV)
    ses = shutil.which("ses") or shutil.which("sessions")
    if not token or not ses:
        return []
    server = {"type": "stdio", "command": ses, "args": ["cuebook", "mcp"]}
    return ["--mcp-config", json.dumps({"mcpServers": {"cuebook": server}})]


def _task_env() -> dict:
    env = dict(os.environ)
    token = env.pop(CUEBOOK_ENV, "")
    if token:
        env["CUEBOOK_TOKEN"] = token
    return env


def _command_env() -> dict:
    env = dict(os.environ)
    env.pop(CUEBOOK_ENV, None)
    return env


def _launch_windows(folder: Path, spec: dict, secret: str = "") -> dict:
    argv = [sys.executable, "-u", str(folder / "runner.py"), "supervise", str(folder)]
    env = dict(os.environ, **({CUEBOOK_ENV: secret} if secret else {}))
    base_flags = NO_WINDOW | 0x00000200  # CREATE_NEW_PROCESS_GROUP
    breakaway = 0x01000000  # CREATE_BREAKAWAY_FROM_JOB: survive the SSH session's job
    log = open(folder / "supervisor.log", "ab")
    try:
        for flags in (base_flags | breakaway, base_flags):
            try:
                subprocess.Popen(
                    argv,
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=log,
                    cwd=str(folder),
                    creationflags=flags,
                    close_fds=True,
                    env=env,
                )
                _update_status(folder, breakaway=bool(flags & breakaway))
                break
            except OSError:
                if not flags & breakaway:
                    raise
    finally:
        log.close()
    deadline = time.time() + 20
    while time.time() < deadline:
        status = _read_json(folder / "status.json")
        if status.get("state") != "starting":
            return status
        time.sleep(0.1)
    return _read_json(folder / "status.json")


# ---------------------------------------------------------------- Windows supervisor


def supervise(folder: Path) -> int:  # pragma: no cover - Windows only, exercised live
    import ctypes
    from ctypes import wintypes

    spec = _read_json(folder / "spec.json")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    ntdll = ctypes.WinDLL("ntdll")
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.CreateIoCompletionPort.restype = wintypes.HANDLE
    kernel.CreateIoCompletionPort.argtypes = [
        wintypes.HANDLE,
        wintypes.HANDLE,
        ctypes.c_size_t,
        wintypes.DWORD,
    ]
    kernel.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    kernel.QueryInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_void_p,
    ]
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel.GetQueuedCompletionStatus.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(ctypes.c_size_t),
        ctypes.POINTER(ctypes.c_void_p),
        wintypes.DWORD,
    ]
    ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]

    class BASIC_LIMIT(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class IO_COUNTERS(ctypes.Structure):
        _fields_ = [(name, ctypes.c_uint64) for name in ("r", "w", "o", "rb", "wb", "ob")]

    class EXTENDED_LIMIT(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", BASIC_LIMIT),
            ("IoInfo", IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    class CPU_RATE(ctypes.Structure):
        _fields_ = [("ControlFlags", wintypes.DWORD), ("CpuRate", wintypes.DWORD)]

    class COMPLETION_PORT(ctypes.Structure):
        _fields_ = [("CompletionKey", ctypes.c_void_p), ("CompletionPort", wintypes.HANDLE)]

    class ACCOUNTING(ctypes.Structure):
        _fields_ = [
            ("TotalUserTime", ctypes.c_int64),
            ("TotalKernelTime", ctypes.c_int64),
            ("ThisPeriodTotalUserTime", ctypes.c_int64),
            ("ThisPeriodTotalKernelTime", ctypes.c_int64),
            ("TotalPageFaultCount", wintypes.DWORD),
            ("TotalProcesses", wintypes.DWORD),
            ("ActiveProcesses", wintypes.DWORD),
            ("TotalTerminatedProcesses", wintypes.DWORD),
        ]

    # No Windows Error Reporting or "insert disk" dialogs for this tree.
    kernel.SetErrorMode(0x0001 | 0x0002 | 0x8000)
    job = kernel.CreateJobObjectW(None, None)
    if not job:
        _update_status(folder, state="failed", reason="CreateJobObject failed")
        return 1
    limit_bytes = mem_limit_mb(spec["mem_mb"]) * 2**20
    limits = EXTENDED_LIMIT()
    limits.BasicLimitInformation.LimitFlags = (
        0x0200  # JOB_OBJECT_LIMIT_JOB_MEMORY
        | 0x0020  # JOB_OBJECT_LIMIT_PRIORITY_CLASS
        | 0x0400  # JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION (no crash dialogs)
        | 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE: nothing outlives the supervisor
    )
    limits.BasicLimitInformation.PriorityClass = 0x4000  # BELOW_NORMAL_PRIORITY_CLASS
    limits.JobMemoryLimit = limit_bytes
    ok = kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits))
    cpus = os.cpu_count() or 1
    rate = max(1, min(10000, int(round(float(spec["cpu"]) / cpus * 10000))))
    cpu = CPU_RATE(0x1 | 0x4, rate)  # ENABLE | HARD_CAP; units of 1/100 percent of the machine
    ok = ok and kernel.SetInformationJobObject(job, 15, ctypes.byref(cpu), ctypes.sizeof(cpu))
    port = kernel.CreateIoCompletionPort(wintypes.HANDLE(-1), None, 0, 1)
    association = COMPLETION_PORT(None, port)
    ok = ok and kernel.SetInformationJobObject(
        job, 7, ctypes.byref(association), ctypes.sizeof(association)
    )
    if not ok:
        _update_status(
            folder, state="failed", reason=f"job limits failed: {ctypes.get_last_error()}"
        )
        return 1
    output = open(folder / "output.log", "ab")
    child = subprocess.Popen(
        [sys.executable, "-u", str(folder / "runner.py"), "run", str(folder)],
        stdin=subprocess.DEVNULL,
        stdout=output,
        stderr=subprocess.STDOUT,
        cwd=str(folder),
        # CREATE_SUSPENDED | CREATE_NO_WINDOW | BELOW_NORMAL_PRIORITY_CLASS
        creationflags=0x4 | NO_WINDOW | 0x4000,
        close_fds=True,
    )
    if not kernel.AssignProcessToJobObject(job, int(child._handle)):
        child.kill()
        _update_status(folder, state="failed", reason="could not apply the job limits")
        return 1
    ntdll.NtResumeProcess(int(child._handle))
    _update_status(
        folder,
        state="running",
        started=time.time(),
        pid=child.pid,
        supervisor_pid=os.getpid(),
        mem_limit_mb=mem_limit_mb(spec["mem_mb"]),
        cpu_rate_percent=rate / 100,
    )
    exceeded = cancelled = False
    message, key, overlapped = wintypes.DWORD(), ctypes.c_size_t(), ctypes.c_void_p()
    accounting = ACCOUNTING()
    reported = time.monotonic()
    while True:
        got = kernel.GetQueuedCompletionStatus(
            port, ctypes.byref(message), ctypes.byref(key), ctypes.byref(overlapped), 1000
        )
        if got and message.value in (9, 10):  # PROCESS_ / JOB_MEMORY_LIMIT
            exceeded = True
            kernel.TerminateJobObject(job, 0xE0000001)
        if got and message.value == 4:  # ACTIVE_PROCESS_ZERO
            break
        if not cancelled and (folder / "cancel").exists():
            cancelled = True
            kernel.TerminateJobObject(job, 0xE0000002)
        kernel.QueryInformationJobObject(
            job, 1, ctypes.byref(accounting), ctypes.sizeof(accounting), None
        )
        if child.poll() is not None and accounting.ActiveProcesses == 0:
            break
        if time.monotonic() - reported >= CPU_REPORT_SECONDS:
            # Live CPU use for the dispatcher's stall and heartbeat messages.
            reported = time.monotonic()
            used = (accounting.TotalUserTime + accounting.TotalKernelTime) / 1e7
            _update_status(folder, cpu_seconds=round(used, 2))
    exit_code = child.wait()
    output.close()
    kernel.QueryInformationJobObject(
        job, 1, ctypes.byref(accounting), ctypes.sizeof(accounting), None
    )
    kernel.QueryInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits), None)
    peak = limits.PeakJobMemoryUsed
    if exit_code != 0 and peak >= 0.97 * limit_bytes:
        exceeded = True  # allocations failed at the ceiling even if the message was missed
    _finish(
        folder,
        exit_code=exit_code,
        exceeded=exceeded,
        cancelled=cancelled,
        peak_mem_mb=round(peak / 2**20, 1),
        cpu_seconds=round((accounting.TotalUserTime + accounting.TotalKernelTime) / 1e7, 2),
    )
    return 0


def _finish(folder: Path, *, exit_code, exceeded, cancelled, peak_mem_mb, cpu_seconds) -> dict:
    status = _read_json(folder / "status.json")
    result = _read_json(folder / "result.json")
    if cancelled or (folder / "cancel").exists():
        state, reason = "cancelled", "cancelled"
    elif exceeded:
        state, reason = "stopped", "exceeded memory"
    elif exit_code == 0:
        state, reason = "done", ""
    else:
        state, reason = "failed", result.get("reason") or f"exit code {exit_code}"
    if peak_mem_mb is None:
        peak_mem_mb = result.get("peak_mem_mb") or status.get("peak_mem_mb")
    if exceeded and status.get("mem_limit_mb"):
        peak_mem_mb = max(peak_mem_mb or 0, status["mem_limit_mb"])
    ended = time.time()
    status.update(
        state=state,
        reason=reason,
        exit_code=exit_code,
        ended=ended,
        elapsed=round(ended - float(status.get("started") or ended), 1),
        peak_mem_mb=peak_mem_mb,
        cpu_seconds=cpu_seconds,
    )
    for key in ("summary", "branch", "pushed", "commit"):
        if key in result:
            status[key] = result[key]
    _write_json(folder / "status.json", status)
    return status


# ---------------------------------------------------------------- the job itself


def git_env() -> dict:
    """git never prompts and never opens a login window (Git Credential Manager included):
    a missing credential fails at once instead of hanging a headless job."""
    env = dict(os.environ)
    count = int(env.get("GIT_CONFIG_COUNT") or 0)
    env.update(
        {
            "GIT_TERMINAL_PROMPT": "0",
            "GCM_INTERACTIVE": "never",
            "GIT_ASKPASS": "",
            "SSH_ASKPASS": "",
            "GIT_SSH_COMMAND": env.get("GIT_SSH_COMMAND")
            or "ssh -o BatchMode=yes -o ConnectTimeout=15",
            f"GIT_CONFIG_KEY_{count}": "credential.interactive",
            f"GIT_CONFIG_VALUE_{count}": "never",
            "GIT_CONFIG_COUNT": str(count + 1),
        }
    )
    return env


def _git(args, cwd, check=True, timeout=None):
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=git_env(),
            timeout=timeout,
            **_quiet(),
        )
    except subprocess.TimeoutExpired:
        result = subprocess.CompletedProcess(["git", *args], 124, "", f"timed out after {timeout}s")
    print(f"$ git {' '.join(args)}\n{result.stdout}{result.stderr}".rstrip(), flush=True)
    if check and result.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed: {result.stderr.strip()[:300]}")
    return result


TASK_BRIEF = """You are queue job {id}, running headless on a shared machine with no human watching.

TASK
{task}

HOW TO WORK
- You are in a fresh clone on branch {branch}. Work and commit only on that branch; never push to
  main or master, never force-push. The runner pushes {branch} when you finish.
- Decide reversible choices yourself; do not ask questions (nobody can answer).
- Stay inside this folder. Do not open windows, browsers or GUI programs.
- Run the project's relevant tests and report exact pass and fail counts.
- End with a one-line summary of what you did and the test result.
"""


def run_job(folder: Path) -> int:
    """Runs inside the limits: clone if asked, then the command or the agent task."""
    for stream in (sys.stdout, sys.stderr):  # the log is UTF-8 whatever the locale says
        stream.reconfigure(encoding="utf-8", errors="replace")
    spec = _read_json(folder / "spec.json")
    _take_token(spec["id"])
    work = Path(spec.get("cwd") or folder)
    if spec.get("kind") == "task":
        failure = preflight_read(spec, folder)
        if failure:
            return failure
    if spec.get("repo"):
        work = folder / "work"
        if not work.exists():
            _git(["clone", "--quiet", spec["repo"], str(work)], folder)
        if spec.get("ref") and spec.get("kind") != "task":
            _git(["checkout", "--quiet", spec["ref"]], work)
    code = _run_task(spec, folder, work) if spec.get("kind") == "task" else _run_command(spec, work)
    if not IS_WINDOWS:
        # systemd drops MemoryPeak with the cgroup, so keep the largest child's peak.
        import resource

        peak = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss / 1024
        result = _read_json(folder / "result.json")
        result["peak_mem_mb"] = round(peak, 1)
        _write_json(folder / "result.json", result)
    return code


def resolve_argv(argv: list[str], cwd: str, path: str | None) -> list[str]:
    """argv with its program found the way a shell in ``cwd`` would find it: a path with a
    folder in it is relative to ``cwd``; a bare name is looked up on PATH (with PATHEXT on
    Windows). CreateProcess would otherwise resolve relative paths against our own folder."""
    program = argv[0]
    if os.path.isabs(program):
        return list(argv)
    if "/" in program or "\\" in program:
        candidate = os.path.join(cwd, program)
        if IS_WINDOWS and not os.path.splitext(candidate)[1]:
            for ext in os.environ.get("PATHEXT", ".EXE").split(";"):
                if ext and os.path.exists(candidate + ext.lower()):
                    candidate += ext.lower()
                    break
        return [candidate, *argv[1:]]
    found = shutil.which(program, path=path)
    return [found or program, *argv[1:]]


def _run_command(spec: dict, work: Path) -> int:
    command = spec["command"]
    # Hand our own (log file) handles down explicitly: on Windows a child given no
    # handles would write to its own hidden console instead of the log.
    streams = dict(
        stdin=subprocess.DEVNULL,
        stdout=sys.stdout,
        stderr=sys.stderr,
        cwd=str(work),
        env=_command_env(),
    )
    if spec.get("argv"):  # cloudwork run: exactly as given, no shell, in the caller's environment
        argv = resolve_argv(spec["argv"], str(work), os.environ.get("PATH"))
        try:
            if IS_WINDOWS:
                return subprocess.run(argv, creationflags=NO_WINDOW, **streams).returncode
            return subprocess.run(argv, **streams).returncode
        except FileNotFoundError:
            if not IS_WINDOWS:
                print(f"cloudwork run: command not found: {argv[0]}", file=sys.stderr, flush=True)
                return 127
            # A cmd.exe built-in (dir, echo, ...): run it the way a terminal would.
            return subprocess.run(
                subprocess.list2cmdline(spec["argv"]),
                shell=True,
                creationflags=NO_WINDOW,
                **streams,
            ).returncode
    if IS_WINDOWS:
        return subprocess.run(command, shell=True, creationflags=NO_WINDOW, **streams).returncode
    return subprocess.run(["/bin/bash", "-lc", command], **streams).returncode


PREFLIGHT_FAILED = 3  # exit code of a task stopped before its agent ran
PREFLIGHT_FIX = (
    "run `gh auth login` and `gh auth setup-git` on this machine, or add a GitHub SSH key"
)


def _fail_preflight(folder: Path, reason: str, code: int = PREFLIGHT_FAILED, **extra) -> int:
    print(f"preflight: {reason}", flush=True)
    result = {"pushed": False, "summary": reason, "reason": reason, **extra}
    _write_json(folder / "result.json", result)
    return code


def _short(text: str) -> str:
    lines = [line for line in (text or "").splitlines() if line.strip()]
    return " ".join(lines[-2:])[-240:]


def _task_executable(harness: str) -> str | None:
    if harness not in ("claude", "opencode"):
        return None
    executable = shutil.which(harness)
    if executable and harness == "opencode" and IS_WINDOWS:
        path = Path(executable)
        if path.name.casefold() == "opencode.cmd":
            binary = path.parent / "node_modules" / "@opencode" / "cli" / "bin" / "opencode.exe"
            if binary.is_file():
                return str(binary)
    return executable


def preflight_read(spec: dict, folder: Path) -> int:
    """Check that the target can read the repo and run the task before cloning."""
    harness = spec.get("task_harness") or "claude"
    executable = _task_executable(harness)
    if harness == "opencode" and executable:
        try:
            help_result = subprocess.run(
                [executable, "run", "--help"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                **_quiet(),
            )
        except (OSError, subprocess.TimeoutExpired):
            return _fail_preflight(folder, "could not check the installed OpenCode CLI")
        if help_result.returncode or not re.search(
            r"(?m)^[ \t]*--standalone(?:[ \t]|$)", help_result.stdout
        ):
            return _fail_preflight(
                folder, "queued tasks require OpenCode 2 with 'opencode run --standalone'"
            )
    probe = _git(["ls-remote", spec["repo"], "HEAD"], folder, check=False, timeout=60)
    if probe.returncode != 0:
        return _fail_preflight(
            folder,
            f"repo preflight: cannot read {spec['repo']}: {_short(probe.stderr)}",
        )
    if not executable:
        return _fail_preflight(
            folder, f"{harness} is not installed or not on PATH on this machine", code=127
        )
    return 0


def ssh_push_url(repo: str) -> str:
    match = re.match(r"^https://github\.com/([\w.\-]+/[\w.\-]+?)(?:\.git)?/?$", repo or "")
    return f"git@github.com:{match.group(1)}.git" if match else ""


def preflight_push(spec: dict, folder: Path, work: Path, branch: str) -> int:
    """Before the agent runs: can this machine push the job branch? A dry-run push
    authenticates and changes nothing. If https has no usable credential but a GitHub SSH
    key works, the clone pushes over SSH instead."""
    target = f"HEAD:refs/heads/{branch}"
    https = _git(["push", "--dry-run", "--porcelain", "origin", target], work, False, 90)
    if https.returncode == 0:
        return 0
    ssh = ssh_push_url(spec.get("repo", ""))
    if ssh:
        over_ssh = _git(["push", "--dry-run", "--porcelain", ssh, target], work, False, 90)
        if over_ssh.returncode == 0:
            _git(["remote", "set-url", "--push", "origin", ssh], work, check=False)
            return 0
    return _fail_preflight(
        folder,
        f"repo preflight: cannot push {branch} to {spec.get('repo')}: "
        f"{_short(https.stderr)}. Fix: {PREFLIGHT_FIX}",
        branch=branch,
    )


def _invoke_task(spec: dict, work: Path, prompt: str):
    harness = spec.get("task_harness") or "claude"
    executable = _task_executable(harness)
    if not executable:
        raise FileNotFoundError(f"{harness} is not installed or not on PATH on this machine")
    env = _task_env()
    if harness == "opencode":
        argv = [executable, "run", "--standalone"]
        model = spec.get("task_model")
        if model:
            if not re.fullmatch(r"[\w.-]+/[\w.:/\-]+(?:#[\w.-]+)?", model, re.ASCII):
                raise ValueError("OpenCode --model needs PROVIDER/MODEL or PROVIDER/MODEL#VARIANT")
            argv += ["--model", model]
        ses = shutil.which("ses") or shutil.which("sessions")
        if os.environ.get(CUEBOOK_ENV) and ses:
            overlay = json.loads(env.get("OPENCODE_CONFIG_CONTENT") or "{}")
            if not isinstance(overlay, dict) or not isinstance(overlay.get("mcp", {}), dict):
                raise ValueError("OpenCode's inline config needs a JSON object with an MCP map")
            servers = overlay.setdefault("mcp", {}).setdefault("servers", {})
            if not isinstance(servers, dict):
                raise ValueError("OpenCode's inline config needs an object for mcp.servers")
            servers.setdefault("cuebook", {"type": "local", "command": [ses, "cuebook", "mcp"]})
            env["OPENCODE_CONFIG_CONTENT"] = json.dumps(overlay, ensure_ascii=False)
        prompt_input = {"input": prompt}
    else:
        argv = [executable, "-p", "--dangerously-skip-permissions", *cuebook_mcp_args(), prompt]
        prompt_input = {"stdin": subprocess.DEVNULL}
    return subprocess.run(
        argv,
        cwd=str(work),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        **prompt_input,
        **_quiet(),
    )


def _run_task(spec: dict, folder: Path, work: Path) -> int:
    branch = f"job/{spec['id']}"
    if spec.get("ref"):
        _git(["checkout", "--quiet", spec["ref"]], work)
    _git(["checkout", "--quiet", "-B", branch], work)
    base = _git(["rev-parse", "HEAD"], work).stdout.strip()
    result = {"branch": branch, "pushed": False, "summary": ""}
    failure = preflight_push(spec, folder, work, branch)
    if failure:
        return failure
    prompt = TASK_BRIEF.format(id=spec["id"], task=spec["task"].strip(), branch=branch)
    try:
        run = _invoke_task(spec, work, prompt)
    except FileNotFoundError as error:
        return _fail_preflight(folder, str(error), code=127, branch=branch)
    except ValueError as error:
        return _fail_preflight(folder, str(error), branch=branch)
    print(run.stdout, flush=True)
    print(run.stderr, file=sys.stderr, flush=True)
    result["summary"] = " ".join((run.stdout or run.stderr).split())[-1500:]
    identity = []
    if spec.get("author_name") and spec.get("author_email"):
        identity = [
            "-c",
            f"user.name={spec['author_name']}",
            "-c",
            f"user.email={spec['author_email']}",
        ]
    _git(["add", "-A"], work)
    if _git(["diff", "--cached", "--quiet"], work, check=False).returncode:
        title = spec["task"].strip().splitlines()[0][:60]
        _git(
            [*identity, "commit", "--quiet", "-m", f"job {spec['id']}: {title}"], work, check=False
        )
    ahead = _git(["rev-list", "--count", f"{base}..HEAD"], work).stdout.strip()
    code = run.returncode
    if ahead not in ("", "0"):
        result["commit"] = _git(["rev-parse", "HEAD"], work).stdout.strip()
        push = _git(["push", "--quiet", "-u", "origin", branch], work, check=False)
        result["pushed"] = push.returncode == 0
        if push.returncode != 0:
            result["summary"] = ("push failed: " + push.stderr.strip()[:300] + " | ")[:400] + (
                result["summary"]
            )
            code = code or push.returncode
    _write_json(folder / "result.json", result)
    return code


# ---------------------------------------------------------------- status, cancel, log


def parse_show(text: str) -> dict:
    out = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            out[key.strip()] = value.strip()
    return out


def _number(value, scale=1.0):
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    if number < 0 or number >= 2**63 - 1:  # systemd's "infinity"/unset
        return None
    return round(number / scale, 2)


def linux_outcome(show: dict) -> tuple[str, int | None, bool] | None:
    """(state, exit code, exceeded memory) for a finished unit, or None while it runs."""
    active, sub = show.get("ActiveState", ""), show.get("SubState", "")
    if active in ("active", "activating", "reloading", "deactivating") and sub != "exited":
        return None
    result = show.get("Result", "")
    code = _number(show.get("ExecMainStatus"))
    code = None if code is None else int(code)
    if result == "oom-kill":
        return "stopped", code, True
    if result == "success" and (code or 0) == 0:
        return "done", 0, False
    return "failed", code, False


def _linux_status(folder: Path, status: dict) -> dict:
    unit = status.get("unit") or UNIT_PREFIX + status.get("id", folder.name)
    show = parse_show(
        subprocess.run(
            [
                "systemctl",
                *_scope(),
                "show",
                unit,
                "-p",
                "LoadState,ActiveState,SubState,Result,ExecMainStatus,MemoryPeak,MemoryCurrent,"
                "CPUUsageNSec",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        ).stdout
    )
    if show.get("LoadState") in ("not-found", ""):
        status.update(state="lost", reason="the unit disappeared before its result was read")
        _write_json(folder / "status.json", status)
        return status
    peak = _number(show.get("MemoryPeak"), 2**20)
    cpu_seconds = _number(show.get("CPUUsageNSec"), 1e9)
    outcome = linux_outcome(show)
    if outcome is None:
        status.update(
            mem_now_mb=_number(show.get("MemoryCurrent"), 2**20),
            peak_mem_mb=peak,
            cpu_seconds=cpu_seconds,
        )
        return status
    state, code, exceeded = outcome
    final = _finish(
        folder,
        exit_code=code,
        exceeded=exceeded,
        cancelled=False,
        peak_mem_mb=peak,
        cpu_seconds=cpu_seconds,
    )
    subprocess.run(["systemctl", *_scope(), "stop", unit], capture_output=True, timeout=30)
    subprocess.run(["systemctl", *_scope(), "reset-failed", unit], capture_output=True, timeout=30)
    return final


def _pid_alive(pid) -> bool:
    if not pid:
        return False
    if not IS_WINDOWS:
        try:
            os.kill(int(pid), 0)
            return True
        except OSError:
            return False
    import ctypes

    kernel = ctypes.WinDLL("kernel32")
    handle = kernel.OpenProcess(0x1000, False, int(pid))  # QUERY_LIMITED_INFORMATION
    if not handle:
        return False
    code = ctypes.c_ulong()
    kernel.GetExitCodeProcess(handle, ctypes.byref(code))
    kernel.CloseHandle(handle)
    return code.value == 259  # STILL_ACTIVE


def log_activity(folder: Path) -> dict:
    """The output log's size, last few lines and newest PROGRESS line (one small read)."""
    try:
        with open(folder / "output.log", "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - PROGRESS_BYTES))
            chunk = handle.read().decode("utf-8", "replace")
    except OSError:
        return {"log_size": 0, "log_tail": []}
    lines = [line.rstrip() for line in chunk.replace("\r", "\n").splitlines() if line.strip()]
    if size > PROGRESS_BYTES and lines:
        lines = lines[1:]  # the first line is probably cut
    result = {"log_size": size, "log_tail": [line[:TAIL_WIDTH] for line in lines[-TAIL_LINES:]]}
    for line in reversed(lines):
        match = PROGRESS_LINE.match(line)
        if match:
            result["progress"] = " ".join(match.group(1).split())[:TAIL_WIDTH]
            break
    return result


def status_of(payload: dict, job_id: str) -> dict:
    folder = _base(payload) / _check_id(job_id)
    status = _status_of(folder, job_id, _read_json(folder / "status.json"))
    if status.get("state") == "running":
        status = dict(status, **log_activity(folder))
    return status


def _status_of(folder: Path, job_id: str, status: dict) -> dict:
    if not status:
        return {"id": job_id, "state": "lost", "reason": "no job folder on this machine"}
    status.setdefault("id", job_id)
    if status.get("state") in FINAL or status.get("state") == "starting":
        if status.get("state") == "starting" and time.time() - status.get("at", 0) > 120:
            status.update(state="lost", reason="never started")
            _write_json(folder / "status.json", status)
        return status
    if IS_WINDOWS:
        if not _pid_alive(status.get("supervisor_pid")):
            status = _read_json(folder / "status.json")  # it may have just finished
            if status.get("state") not in FINAL:
                status.update(state="lost", reason="the supervisor exited without a result")
                _write_json(folder / "status.json", status)
        return status
    return _linux_status(folder, status)


def statuses(payload: dict) -> dict:
    return {job_id: status_of(payload, job_id) for job_id in payload.get("ids", [])}


def cancel(payload: dict) -> dict:
    job_id = _check_id(payload["id"])
    folder = _base(payload) / job_id
    if not folder.exists():
        return {"id": job_id, "state": "cancelled", "reason": "never started here"}
    (folder / "cancel").write_text("cancel", encoding="utf-8")
    status = _read_json(folder / "status.json")
    if status.get("state") in FINAL:
        return status
    if IS_WINDOWS:
        deadline = time.time() + 10
        while (
            time.time() < deadline and _read_json(folder / "status.json").get("state") not in FINAL
        ):
            time.sleep(0.2)
        return status_of(payload, job_id)
    unit = status.get("unit") or UNIT_PREFIX + job_id
    show = parse_show(
        subprocess.run(
            ["systemctl", *_scope(), "show", unit, "-p", "MemoryPeak,CPUUsageNSec"],
            capture_output=True,
            text=True,
            timeout=30,
        ).stdout
    )
    subprocess.run(["systemctl", *_scope(), "stop", unit], capture_output=True, timeout=60)
    subprocess.run(["systemctl", *_scope(), "reset-failed", unit], capture_output=True, timeout=30)
    return _finish(
        folder,
        exit_code=None,
        exceeded=False,
        cancelled=True,
        peak_mem_mb=_number(show.get("MemoryPeak"), 2**20),
        cpu_seconds=_number(show.get("CPUUsageNSec"), 1e9),
    )


def log(payload: dict) -> dict:
    folder = _base(payload) / _check_id(payload["id"])
    path = folder / "output.log"
    tail = int(payload.get("tail") or 20000)
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - tail))
            text = handle.read().decode("utf-8", "replace")
    except FileNotFoundError:
        text = ""
    return {"id": payload["id"], "log": text, "folder": str(folder)}


def follow(payload: dict) -> dict:
    """Stream a job's output log until the job ends, then return its final status.

    Prints OUT lines (base64 chunks) as the log grows: one file read every half
    second, one status check every two seconds.
    """
    import base64

    job_id = _check_id(payload["id"])
    folder = _base(payload) / job_id
    path = folder / "output.log"
    offset = int(payload.get("offset") or 0)
    checked = 0.0
    status: dict = {}

    def drain() -> None:
        nonlocal offset
        try:
            with open(path, "rb") as handle:
                handle.seek(offset)
                while True:
                    chunk = handle.read(48 * 1024)
                    if not chunk:
                        break
                    offset += len(chunk)
                    sys.stdout.write(OUT + base64.b64encode(chunk).decode("ascii") + "\n")
            sys.stdout.flush()
        except FileNotFoundError:
            pass

    while True:
        drain()
        if time.monotonic() - checked >= 2:
            checked = time.monotonic()
            status = status_of(payload, job_id)
            if status.get("state") in FINAL:
                drain()
                return dict(status, offset=offset)
        time.sleep(0.5)


OPS = {
    "probe": probe,
    "follow": follow,
    "launch": launch,
    "status": statuses,
    "cancel": cancel,
    "log": log,
}


def call(op: str, payload: dict) -> int:
    """Entry point for `python -` with this source and a call appended: prints one JSON line."""
    try:
        result = {"ok": True, "result": OPS[op](payload)}
    except Exception as exc:  # report, never hang the dispatcher
        result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    sys.stdout.write(MARK + json.dumps(result) + "\n")
    sys.stdout.flush()
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) == 2 and argv[0] == "supervise":
        return supervise(Path(argv[1]))
    if len(argv) == 2 and argv[0] == "run":
        return run_job(Path(argv[1]))
    if len(argv) == 2 and argv[0] in OPS:
        return call(argv[0], json.loads(argv[1]))
    print("usage: runner.py supervise|run FOLDER, or OP JSON", file=sys.stderr)
    return 2


if __name__ == "__main__" and sys.argv[0] != "-":  # `python -` runs an appended call()
    raise SystemExit(main())
