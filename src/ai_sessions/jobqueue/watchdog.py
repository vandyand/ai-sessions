"""The watchdog: notices heavy work that bypasses the job queue on one machine.

Every ~30 seconds it takes one pass over the process table, groups processes
into trees (the command an agent session started, with everything below it),
and tracks each tree's CPU and memory. A tree is *heavy* when it averages more
than ``cpu`` CPUs over ``minutes`` minutes, or holds more than ``mem`` RSS for
``mem_minutes``. For a heavy tree that is not exempt it:

1. finds the agent session that started it (the session ids its harness puts in
   the environment, or the nearest Claude/Codex/Grok ancestor),
2. tells that session once, over sessions messaging, to use ``cloudwork run``,
3. records it in ``state.json`` (shown by ``cloudwork machines`` and counted in
   the machine's load) and its CPU use in ``heavy.jsonl`` (the compliance
   summary of ``cloudwork watchdog status``),
4. only with ``cap: true`` (EXPERIMENTAL, off by default): caps the tree without
   killing it. Windows: a named Job Object with a CPU rate cap and below-normal
   priority. Linux: a transient systemd scope with a CPU quota, else renice.

It never terminates, suspends or signals a process. Exempt: processes the user
started outside any agent session (by default), queue jobs, ai-sessions'
background loops, the harnesses themselves, configured patterns, system
processes and other users' processes.

Like ``runner.py`` this file runs on every queue machine: ``remote.call`` sends
its source over SSH, and the ``start`` operation copies it into the machine's
job folder and starts the loop there with no window. It needs only the standard
library (psutil is used when installed; otherwise /proc on Linux and the Win32
API on Windows) and Python 3.11+. Where ai-sessions is installed (this PC) it
also maps a harness process to its session and handle.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

IS_WINDOWS = os.name == "nt"
MARK = "AISQ-JSON:"
NO_WINDOW = 0x08000000  # CREATE_NO_WINDOW
DIRNAME = ".watchdog"  # inside the machine's job folder; not a valid job id
LEDGER_DAYS = 7
ENDED_KEEP = 24 * 3600

DEFAULTS = {
    "enabled": False,
    "cap": False,  # EXPERIMENTAL: message-only unless true
    "cpu": 4.0,  # CPUs averaged over `minutes`
    "minutes": 5.0,
    "mem": "8G",  # RSS held for `mem_minutes`
    "mem_minutes": 1.0,
    "cap_cpu": 2.0,
    "priority": "below_normal",  # or "idle"; only with cap
    "exempt": [],
    "exempt_user": True,
    "notify": True,
    "interval": 30.0,
}

HARNESSES = {
    "claude": "claude",
    "claude.exe": "claude",
    "codex": "codex",
    "codex.exe": "codex",
    "grok": "grok",
    "grok.exe": "grok",
    "opencode": "opencode",
    "opencode.exe": "opencode",
}
# A tree never reaches above these: they are desktops, terminals and service hosts.
BOUNDARIES = frozenset(
    {
        "explorer.exe",
        "windowsterminal.exe",
        "openconsole.exe",
        "conhost.exe",
        "services.exe",
        "svchost.exe",
        "wininit.exe",
        "winlogon.exe",
        "userinit.exe",
        "sshd.exe",
        "sshd",
        "sshd-session",
        "systemd",
        "init",
        "login",
        "tmux: server",
        "screen",
    }
)
SYSTEM_NAMES = frozenset({"system", "system idle process", "registry", "memory compression"})
# Environment keys that name the session which started a process. Nothing else is read.
SESSION_KEYS = (
    "AI_SESSIONS_MESSAGE_FROM",
    "CLAUDE_CODE_SESSION_ID",
    "CODEX_THREAD_ID",
    "GROK_SESSION_ID",
    "OPENCODE_SESSION_ID",
)
SESSION_HINTS = ("CLAUDECODE", "CLAUDE_PID")
# Command-line fragments of the queue's own processes and ai-sessions' background loops.
OWN_MARKERS = (
    "ai_sessions.jobqueue",
    "ai_sessions.desk.runtime",
    "ai-sessions-jobs",
    "watchdog.py",
)
USER_EXEMPT = "started by the user outside any agent session"
SIZE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([kmgt]?)i?b?\s*$", re.I)


def parse_size(value) -> float:
    """MB from 512M / 8G / a bare number of MB."""
    if isinstance(value, (int, float)):
        return float(value)
    match = SIZE.match(str(value or "0"))
    if not match:
        raise ValueError(f"not a size: {value!r} (use 512M or 8G)")
    unit = match[2].lower()
    return float(match[1]) * {"": 1, "k": 1 / 1024, "m": 1, "g": 1024, "t": 1024 * 1024}[unit]


def settings(raw) -> dict:
    """The machine's watchdog settings: machines.json's "watchdog" (true/false or an
    object) over the defaults, then AI_SESSIONS_WATCHDOG_* environment overrides."""
    out = dict(DEFAULTS)
    if isinstance(raw, bool):
        out["enabled"] = raw
    elif isinstance(raw, dict):
        out.update({k: v for k, v in raw.items() if k in DEFAULTS})
        out["enabled"] = bool(raw.get("enabled", True))
    env = os.environ
    for key, cast in (
        ("cpu", float),
        ("minutes", float),
        ("mem_minutes", float),
        ("cap_cpu", float),
        ("interval", float),
    ):
        value = env.get(f"AI_SESSIONS_WATCHDOG_{key.upper()}")
        if value:
            out[key] = cast(value)
    if env.get("AI_SESSIONS_WATCHDOG_MEM"):
        out["mem"] = env["AI_SESSIONS_WATCHDOG_MEM"]
    for key in ("cap", "notify", "exempt_user"):
        value = env.get(f"AI_SESSIONS_WATCHDOG_{key.upper()}")
        if value in ("0", "1"):
            out[key] = value == "1"
    if env.get("AI_SESSIONS_WATCHDOG_NO_SEND") == "1":
        out["notify"] = False
    only = env.get("AI_SESSIONS_WATCHDOG_ONLY_PIDS", "")
    out["only_pids"] = sorted({int(p) for p in re.split(r"[,\s]+", only) if p.isdigit()})
    out["mem_mb"] = parse_size(out["mem"])
    out["interval"] = max(1.0, float(out["interval"]))
    return out


# ---------------------------------------------------------------- the process table


@dataclass
class Proc:
    pid: int
    ppid: int
    name: str
    started: float
    cpu: float  # CPU seconds, user + kernel
    rss_mb: float
    mine: bool = True  # same user as the watchdog (checked lazily, for heavy trees only)
    session: int = -1  # Windows logon session; a tree never crosses one


def _psutil():
    if os.environ.get("AI_SESSIONS_WATCHDOG_NO_PSUTIL") == "1":
        return None
    try:
        import psutil

        return psutil
    except ImportError:
        return None


def snapshot() -> dict[int, Proc]:
    """One pass over every process: pid, parent, name, start, CPU seconds, RSS.

    Windows: a single NtQuerySystemInformation call returns every process at once
    (psutil asks per process and, for processes it may not open, takes a full system
    snapshot each time: seconds of CPU per pass). Linux: one read of /proc/PID/stat each.
    """
    return _windows_snapshot() if IS_WINDOWS else _proc_snapshot()


def _proc_snapshot() -> dict[int, Proc]:  # pragma: no cover - Linux
    ticks = os.sysconf("SC_CLK_TCK")
    page = os.sysconf("SC_PAGE_SIZE")
    with open("/proc/stat", encoding="ascii") as handle:
        boot = next(float(line.split()[1]) for line in handle if line.startswith("btime"))
    uid = os.getuid()
    out = {}
    for entry in os.scandir("/proc"):
        if not entry.name.isdigit():
            continue
        try:
            raw = Path(entry.path, "stat").read_text(encoding="utf-8", errors="replace")
            name = raw[raw.find("(") + 1 : raw.rfind(")")]
            rest = raw[raw.rfind(")") + 2 :].split()
            out[int(entry.name)] = Proc(
                pid=int(entry.name),
                ppid=int(rest[1]),
                name=name,
                started=boot + int(rest[19]) / ticks,
                cpu=(int(rest[11]) + int(rest[12])) / ticks,
                rss_mb=int(rest[21]) * page / 2**20,
                mine=entry.stat().st_uid == uid,
            )
        except (OSError, ValueError, IndexError):
            continue
    return out


_BUFFER: list = []  # the Windows snapshot buffer, reused between passes


def _windows_snapshot() -> dict[int, Proc]:  # pragma: no cover - Windows
    import ctypes
    import struct

    ntdll = ctypes.WinDLL("ntdll")
    ntdll.NtQuerySystemInformation.restype = ctypes.c_long
    size = len(_BUFFER[0]) if _BUFFER else 4 * 2**20
    for _ in range(8):
        buffer = _BUFFER[0] if _BUFFER and len(_BUFFER[0]) >= size else None
        if buffer is None:
            buffer = ctypes.create_string_buffer(size)
            _BUFFER[:] = [buffer]
        needed = ctypes.c_ulong()
        status = ntdll.NtQuerySystemInformation(5, buffer, size, ctypes.byref(needed))
        if status == 0:
            break
        if status & 0xFFFFFFFF != 0xC0000004:  # STATUS_INFO_LENGTH_MISMATCH
            raise OSError(f"NtQuerySystemInformation failed: {status & 0xFFFFFFFF:#x}")
        size = max(size * 2, needed.value + 2**20)
    else:
        raise OSError("NtQuerySystemInformation: the process list kept growing")
    raw = buffer.raw
    base = ctypes.addressof(buffer)
    out: dict[int, Proc] = {}
    offset = 0
    # SYSTEM_PROCESS_INFORMATION (64-bit): CreateTime 32, UserTime 40, KernelTime 48,
    # ImageName 56 (Length, MaxLength, Buffer at 64), UniqueProcessId 80, parent 88,
    # SessionId 100, WorkingSetSize 144.
    while True:
        next_offset = struct.unpack_from("<I", raw, offset)[0]
        created, user, kernel = struct.unpack_from("<qqq", raw, offset + 32)
        length = struct.unpack_from("<H", raw, offset + 56)[0]
        pointer = struct.unpack_from("<Q", raw, offset + 64)[0]
        pid, ppid = struct.unpack_from("<QQ", raw, offset + 80)
        session = struct.unpack_from("<I", raw, offset + 100)[0]
        working = struct.unpack_from("<Q", raw, offset + 144)[0]
        name = ""
        if pointer and length:
            start = pointer - base
            if 0 <= start < len(raw):
                name = raw[start : start + length].decode("utf-16-le", "replace")
        out[pid] = Proc(
            pid=pid,
            ppid=ppid,
            name=name or ("System Idle Process" if pid == 0 else ""),
            started=(created - 116444736000000000) / 1e7 if created else 0.0,
            cpu=(user + kernel) / 1e7,
            rss_mb=working / 2**20,
            session=session,
        )
        if not next_offset:
            break
        offset += next_offset
    return out


def _windows_owner_is_me(pid: int) -> bool:  # pragma: no cover - Windows
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel.OpenProcess.restype = wintypes.HANDLE
    advapi.GetLengthSid.argtypes = [ctypes.c_void_p]

    def user_sid(handle) -> bytes:
        token = wintypes.HANDLE()
        if not advapi.OpenProcessToken(handle, 0x0008, ctypes.byref(token)):  # TOKEN_QUERY
            return b""
        try:
            buffer = ctypes.create_string_buffer(256)
            size = wintypes.DWORD()
            if not advapi.GetTokenInformation(token, 1, buffer, 256, ctypes.byref(size)):
                return b""
            sid = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_void_p))[0]
            return ctypes.string_at(sid, advapi.GetLengthSid(sid))
        finally:
            kernel.CloseHandle(token)

    handle = kernel.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
    if not handle:
        return False
    try:
        theirs = user_sid(handle)
    finally:
        kernel.CloseHandle(handle)
    me = user_sid(wintypes.HANDLE(-1))
    return bool(me) and theirs == me


class Reader:
    """Per-process details read only for heavy trees: owner, command line, environment
    keys, working folder, cgroup. Every method answers empty when the process is gone."""

    def owner_is_me(self, pid: int) -> bool:
        if not IS_WINDOWS:
            try:
                return os.stat(f"/proc/{pid}").st_uid == os.getuid()
            except OSError:
                return False
        return _windows_owner_is_me(pid)

    def cmdline(self, pid: int) -> list[str]:
        psutil = _psutil()
        try:
            if psutil is not None:
                return list(psutil.Process(pid).cmdline())
            if not IS_WINDOWS:
                raw = Path(f"/proc/{pid}/cmdline").read_bytes()
                return [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]
        except Exception:
            return []
        try:  # Windows without psutil: ask CIM for this one process (rare: heavy trees only)
            result = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}').CommandLine",
                ],
                capture_output=True,
                text=True,
                timeout=30,
                creationflags=NO_WINDOW,
            )
            text = result.stdout.strip()
            return text.split() if text else []
        except (OSError, subprocess.SubprocessError):
            return []

    def session_env(self, pid: int) -> dict[str, str]:
        """Only the SESSION_KEYS and SESSION_HINTS of the process's environment."""
        wanted = (*SESSION_KEYS, *SESSION_HINTS)
        env: dict = {}
        psutil = _psutil()
        try:
            if psutil is not None:
                env = psutil.Process(pid).environ()
            elif not IS_WINDOWS:
                raw = Path(f"/proc/{pid}/environ").read_bytes()
                env = dict(
                    part.decode("utf-8", "replace").split("=", 1)
                    for part in raw.split(b"\0")
                    if b"=" in part
                )
        except Exception:
            return {}
        return {key: str(env[key]) for key in wanted if env.get(key)}

    def cwd(self, pid: int) -> str:
        psutil = _psutil()
        try:
            if psutil is not None:
                return psutil.Process(pid).cwd()
            if not IS_WINDOWS:
                return os.readlink(f"/proc/{pid}/cwd")
        except Exception:
            pass
        return ""

    def cgroup(self, pid: int) -> str:
        if IS_WINDOWS:
            return ""
        try:
            return Path(f"/proc/{pid}/cgroup").read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""


# ---------------------------------------------------------------- who is using the CPU

# Kernel work: Windows' System process and its relatives, Linux kernel threads.
KERNEL_NAMES = SYSTEM_NAMES | {"secure system", "interrupts", "system interrupts"}
INTERPRETERS = frozenset(
    {"python", "python3", "pythonw", "py", "node", "bun", "deno", "pwsh", "powershell", "java",
     "ruby", "perl", "bash", "sh", "uv", "uvx", "dotnet", "cmd", "julia", "rscript"}
)  # fmt: skip
BACKGROUND = "background (not visible)"
CONSUMER_MIN = 0.05  # CPUs; slower processes go to "other" without reading their details
CONSUMER_LOOKUPS = 40  # at most this many command lines read per sample


def quick_cmdline(pid: int) -> list[str] | None:
    """A process's command line when it is cheap to read: [] when unknown (no psutil on
    Windows, or the process is gone), None when this user may not see it (another user's
    or a session-0 service's process)."""
    psutil = _psutil()
    if psutil is not None:
        try:
            return list(psutil.Process(pid).cmdline())
        except psutil.AccessDenied:
            return None
        except Exception:
            return []
    if IS_WINDOWS:
        return []
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except PermissionError:
        return None
    except OSError:
        return []
    return [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]


def consumer_label(proc: Proc, argv: list[str] | None) -> tuple[str, str]:
    """(kind, label) of one process for the busy-machine summary. Kinds: wsl, system,
    harness, queue, process, hidden (details not visible: counted as background)."""
    name = proc.name.casefold()
    if name.startswith("vmmem"):
        return "wsl", "WSL"
    if proc.pid == 4 or name in KERNEL_NAMES or (not IS_WINDOWS and 2 in (proc.pid, proc.ppid)):
        return "system", "System"
    harness = harness_name(proc.name)
    if harness:
        return "harness", harness
    if argv is None:
        return "hidden", proc.name
    text = " ".join(argv)
    job = "runner.py" in text and (" supervise " in text or " run " in text)
    if job or any(marker in text for marker in OWN_MARKERS):
        return "queue", "ai-sessions queue"
    first = re.split(r"[\\/]", argv[0] if argv else proc.name)[-1]
    exe = re.sub(r"\.exe$", "", first, flags=re.I).casefold() or name
    if re.sub(r"[\d.]+$", "", exe) not in INTERPRETERS:
        return "process", exe
    script, rest = "", list(argv[1:])
    while rest:
        arg = rest.pop(0)
        if arg in ("-m", "-c", "-Command", "-File", "-jar") and rest:
            script = rest.pop(0) if arg != "-c" else "-c"
            break
        if not arg.startswith("-"):
            script = arg
            break
    parts = re.split(r"[\\/]", script.split(" -")[0].strip().strip("\"'"))
    project = parts[-2] if len(parts) > 1 else ""
    stem = re.sub(r"\.(py|js|mjs|ts|ps1|sh|jar|bat|cmd|exe)$", "", parts[-1], flags=re.I)
    return "process", " ".join(p for p in (re.sub(r"[\d.]+$", "", exe), project, stem) if p)


def top_consumers(
    before: dict[int, Proc],
    after: dict[int, Proc],
    seconds: float,
    total: float,
    limit: int = 6,
    cmdline=quick_cmdline,
    own_pid: int | None = None,
    cgroup=None,
) -> dict:
    """What is using the CPU between two snapshots, grouped: WSL, System, the harnesses
    (codex x2), processes by command and project ("python sc2 collector"), "other" for
    the many small ones, and "background (not visible)": ``total`` (the machine's
    measured CPUs in use) minus everything attributed, which holds other users' and
    session-0 processes whose details this user may not read, plus kernel time no
    process carries. CPUs, rounded to 0.1."""
    own = os.getpid() if own_pid is None else own_pid
    rates = []
    for pid, proc in after.items():
        old = before.get(pid)
        if old is None or pid in (0, own) or abs(old.started - proc.started) > 1:
            continue
        rate = max(0.0, proc.cpu - old.cpu) / max(seconds, 1e-3)
        if rate > 0:
            rates.append((rate, proc))
    rates.sort(key=lambda item: -item[0])
    seen: dict[int, list[str] | None] = {}

    def argv_of(pid: int) -> list[str] | None:
        if pid not in seen:
            seen[pid] = cmdline(pid)
        return seen[pid]

    def queued(proc: Proc) -> bool:
        """A queue job's process: in an aisq-* systemd unit (Linux), or below the
        runner's supervisor (Windows), up to 8 ancestors."""
        if not IS_WINDOWS:
            reader = cgroup or Reader().cgroup
            return "aisq-" in reader(proc.pid)
        current = proc
        for _ in range(8):
            current = _parent(after, current)
            if current is None:
                return False
            text = " ".join(argv_of(current.pid) or [])
            if "runner.py" in text and " supervise " in f"{text} ":
                return True
        return False

    groups: dict[str, dict] = {}
    other = other_n = 0.0
    for index, (rate, proc) in enumerate(rates):
        if rate < CONSUMER_MIN or index >= CONSUMER_LOOKUPS:
            other, other_n = other + rate, other_n + 1
            continue
        kind, _ = consumer_label(proc, [])
        if kind not in ("wsl", "system", "harness"):
            kind, label = consumer_label(proc, argv_of(proc.pid))
            if kind == "process" and queued(proc):
                kind, label = "queue", "ai-sessions queue"
        else:
            label = consumer_label(proc, [])[1]
        if kind == "hidden":
            continue  # its CPU stays in the background remainder
        group = groups.setdefault(label, dict(label=label, kind=kind, cpu=0.0, n=0, pids=[]))
        group["cpu"] += rate
        group["n"] += 1
        group["pids"].append(proc.pid)
    named = sum(g["cpu"] for g in groups.values())
    background = max(0.0, total - named - other)
    rows = sorted(groups.values(), key=lambda g: -g["cpu"])
    out = [dict(g, cpu=round(g["cpu"], 1), pids=g["pids"][:20]) for g in rows if g["cpu"] >= 0.1]
    out = out[:limit]
    if other >= 0.1:
        out.append(dict(label="other", kind="other", cpu=round(other, 1), n=int(other_n), pids=[]))
    if background >= 0.1:
        out.append(
            dict(label=BACKGROUND, kind="background", cpu=round(background, 1), n=0, pids=[])
        )
    return {"total": round(total, 2), "consumers": out}


def describe_consumers(consumers: list[dict], limit: int = 5) -> str:
    """'WSL 3.5, System 3.3, python sc2 collector 2.6, codex x2 2.0, ...' (CPUs)."""
    parts = []
    for row in sorted(consumers, key=lambda r: -float(r.get("cpu") or 0))[:limit]:
        count = f" x{row['n']}" if row.get("n", 0) > 1 and row.get("kind") != "other" else ""
        parts.append(f"{row['label']}{count} {float(row['cpu']):.1f}")
    return ", ".join(parts)


# ---------------------------------------------------------------- trees


@dataclass
class Tree:
    key: str
    root: int
    kind: str  # "session" (below a harness), "user" (no harness above) or "harness"
    harness: int = 0  # the nearest harness ancestor's pid, for "session" trees
    pids: list[int] = field(default_factory=list)
    rss_mb: float = 0.0


def harness_name(name: str) -> str:
    base = name.casefold()
    if base in HARNESSES:
        return HARNESSES[base]
    if base.startswith("grok-") and base.endswith(".exe"):
        return "grok"
    return ""


def _parent(procs: dict[int, Proc], proc: Proc) -> Proc | None:
    parent = procs.get(proc.ppid)
    if parent is None or parent.pid == proc.pid or proc.ppid in (0, 4):
        return None
    if parent.started and proc.started and parent.started > proc.started + 1:
        return None  # the parent's pid was reused by a younger process
    return parent


def place(procs: dict[int, Proc], pid: int) -> tuple[int, str, int]:
    """(tree root, kind, harness pid) for one process. Below the nearest harness the root is
    that harness's child on the path; with no harness above, the topmost own-user ancestor
    below a desktop, terminal or service host. A harness is a tree of its own."""
    path = [pid]
    current = procs[pid]
    if harness_name(current.name):
        return pid, "harness", 0
    for _ in range(64):
        parent = _parent(procs, current)
        if (
            parent is None
            or not parent.mine
            or parent.session != current.session
            or parent.name.casefold() in BOUNDARIES
        ):
            return path[-1], "user", 0
        if harness_name(parent.name):
            return path[-1], "session", parent.pid
        path.append(parent.pid)
        current = parent
    return path[-1], "user", 0


def ident(proc: Proc) -> str:
    return f"{proc.pid}-{int(proc.started)}"


def build_trees(procs: dict[int, Proc], previous: dict[str, str] | None = None) -> dict:
    """Group own-user processes into trees. ``previous`` maps member idents to the tree
    key they had last pass, so a tree keeps its key (and history) when its root exits."""
    groups: dict[int, Tree] = {}
    for pid, proc in procs.items():
        if not proc.mine or proc.name.casefold() in SYSTEM_NAMES or pid in (0, 4):
            continue
        root, kind, harness = place(procs, pid)
        tree = groups.get(root)
        if tree is None:
            tree = groups[root] = Tree(ident(procs[root]), root, kind, harness)
        tree.pids.append(pid)
        tree.rss_mb += proc.rss_mb
    trees: dict[str, Tree] = {}
    for tree in groups.values():
        if previous:
            olds = [previous[ident(procs[p])] for p in tree.pids if ident(procs[p]) in previous]
            if olds:
                old = max(set(olds), key=olds.count)
                if old not in trees:
                    tree.key = old
        if tree.key in trees:  # two trees claimed one old key; keep both apart
            tree.key = ident(procs[tree.root])
        trees[tree.key] = tree
    return trees


class Tracker:
    """Per-tree CPU seconds per pass, to average over a window. Memory only, no files."""

    def __init__(self):
        self.last: dict[str, float] = {}  # member ident -> CPU seconds last pass
        self.member_of: dict[str, str] = {}  # member ident -> tree key
        self.delta: dict[str, float] = {}  # member ident -> CPU seconds in the last pass
        self.history: dict[str, list[tuple[float, float, float]]] = {}  # (t, cpu s, rss MB)
        self.last_time: float | None = None

    def update(self, procs: dict[int, Proc], trees: dict[str, Tree], now: float, keep: float):
        seen, member_of, deltas = {}, {}, {}
        for tree in trees.values():
            total = 0.0
            for pid in tree.pids:
                proc = procs[pid]
                key = ident(proc)
                before = self.last.get(key)
                if before is not None:
                    delta = max(0.0, proc.cpu - before)
                elif self.last_time is not None and proc.started >= self.last_time - 1:
                    delta = proc.cpu  # born since the last pass
                else:
                    delta = 0.0  # already running when first seen: baseline
                total += delta
                seen[key], member_of[key], deltas[key] = proc.cpu, tree.key, delta
            rows = self.history.setdefault(tree.key, [])
            rows.append((now, total, tree.rss_mb))
            while len(rows) > 2 and rows[1][0] < now - keep:
                rows.pop(0)
        for key in list(self.history):
            if key not in trees:
                del self.history[key]
        self.last, self.member_of, self.delta, self.last_time = seen, member_of, deltas, now

    def cpu(self, key: str, now: float, window: float) -> tuple[float, float]:
        """(average CPUs, seconds covered) over the last ``window`` seconds."""
        rows = self.history.get(key) or []
        index = next((i for i, row in enumerate(rows) if row[0] > now - window), len(rows))
        index = max(index, 1)  # the first row is a baseline: its CPU time has no known span
        if index >= len(rows):
            return 0.0, 0.0
        start = rows[index - 1][0]
        span = now - start
        used = sum(row[1] for row in rows[index:])
        return (used / span if span > 0 else 0.0), span

    def last_cpu(self, key: str) -> float:
        rows = self.history.get(key) or []
        if len(rows) < 2 or rows[-1][0] <= rows[-2][0]:
            return 0.0
        return rows[-1][1] / (rows[-1][0] - rows[-2][0])

    def mem_held(self, key: str, now: float, window: float, limit_mb: float) -> bool:
        rows = self.history.get(key) or []
        if not rows or now - rows[0][0] < window:
            return False
        recent = [row for row in rows if row[0] >= now - window]
        return bool(recent) and min(row[2] for row in recent) > limit_mb


def heavy_reason(avg_cpu: float, span: float, mem_held: bool, rss_mb: float, cfg: dict) -> str:
    """Why a tree is heavy, or "" when it is not. CPU needs a full window of evidence."""
    window = cfg["minutes"] * 60
    if span >= window * 0.9 and avg_cpu > cfg["cpu"]:
        return f"cpu {avg_cpu:.1f} > {cfg['cpu']:g} over {cfg['minutes']:g} min"
    if mem_held:
        return f"memory {rss_mb / 1024:.1f}G > {cfg['mem_mb'] / 1024:.1f}G"
    return ""


# ---------------------------------------------------------------- classification


def address_from_env(env: dict[str, str]) -> str:
    if env.get("AI_SESSIONS_MESSAGE_FROM"):
        return env["AI_SESSIONS_MESSAGE_FROM"]
    for key, tool in (
        ("CLAUDE_CODE_SESSION_ID", "claude"),
        ("CODEX_THREAD_ID", "codex"),
        ("GROK_SESSION_ID", "grok"),
        ("OPENCODE_SESSION_ID", "opencode"),
    ):
        if env.get(key):
            return f"{tool}:{env[key]}"
    return ""


def _hooks():
    """ai-sessions' session and handle lookup, where it is installed (this PC)."""
    try:
        from ai_sessions.jobqueue import attribution

        return attribution
    except Exception:
        return None


def matches(pattern: str, pids: list[int], commands: list[str]) -> bool:
    pattern = str(pattern).strip()
    if not pattern:
        return False
    if pattern.isdigit():
        return int(pattern) in pids
    lowered = pattern.casefold()
    for command in commands:
        text = command.casefold()
        if any(ch in lowered for ch in "*?["):
            if fnmatch.fnmatch(text, lowered):
                return True
        elif lowered in text:
            return True
    return False


def ancestors(procs: dict[int, Proc], pid: int) -> list[int]:
    out, current = [], procs.get(pid)
    while current is not None and len(out) < 64:
        parent = _parent(procs, current)
        if parent is None:
            break
        out.append(parent.pid)
        current = parent
    return out


def heaviest(tree: Tree, procs: dict[int, Proc], tracker: Tracker) -> int:
    def weight(pid):
        return tracker.delta.get(ident(procs[pid]), 0.0), procs[pid].rss_mb

    return max(tree.pids, key=weight) if tree.pids else tree.root


def short_command(argv: list[str], name: str) -> str:
    if not argv:
        return name.removesuffix(".exe")
    first = re.split(r"[\\/]", argv[0])[-1]
    first = re.sub(r"\.exe$", "", first, flags=re.I)
    rest = [re.split(r"[\\/]", a)[-1] if ("/" in a or "\\" in a) else a for a in argv[1:]]
    text = " ".join([first, *rest])
    return text if len(text) <= 80 else text[:77] + "..."


def classify(tree, procs, reader, cfg, exempts, own_pid, tracker) -> dict:
    """Who a heavy tree belongs to and whether it is exempt: a record for state.json."""
    top = heaviest(tree, procs, tracker)
    argv = reader.cmdline(top)
    out = dict(
        key=tree.key,
        root=tree.root,
        pid=top,
        display=short_command(argv, procs[top].name),
        kind=tree.kind,
        harness_pid=tree.harness,
        address="",
        handle="",
        project="",
        exempt="",
    )
    only = cfg.get("only_pids") or []
    if only and not set(only) & set(tree.pids):
        out["exempt"] = "outside AI_SESSIONS_WATCHDOG_ONLY_PIDS"
        return out
    if own_pid in tree.pids:
        out["exempt"] = "the watchdog itself"
        return out
    if tree.kind == "harness":
        out["exempt"] = "an agent harness"
        return out
    if any(not procs[p].mine for p in tree.pids) or not all(
        reader.owner_is_me(p) for p in sorted(tree.pids, key=lambda p: p != top)[:20]
    ):
        out["exempt"] = "another user's process"
        return out
    first = sorted(tree.pids, key=lambda p: p != top)[:20]
    cgroup = " ".join(reader.cgroup(p) for p in first)
    if "system.slice" in cgroup or "init.scope" in cgroup:
        out["exempt"] = "a system service"
        return out
    if "aisq-" in cgroup:
        out["exempt"] = "a queue job"
        return out
    members = sorted(tree.pids, key=lambda p: p != top)[:40]
    commands = [" ".join(argv)] + [" ".join(reader.cmdline(p)) for p in members if p != top]
    chain = [" ".join(reader.cmdline(p)) for p in ancestors(procs, tree.root)[:8]]
    for text in commands + chain:
        if ("runner.py" in text and (" supervise " in text or " run " in text)) or any(
            marker in text for marker in OWN_MARKERS
        ):
            out["exempt"] = "a queue job or ai-sessions background loop"
            return out
    for pattern in [*cfg.get("exempt", []), *exempts]:
        if matches(pattern, tree.pids, commands):
            out["exempt"] = f"exempt pattern {pattern!r}"
            return out
    env = {}
    for pid in [top, tree.root, *first][:6]:  # a few members; most share the session env
        env = reader.session_env(pid)
        if env:
            break
    out["address"] = address_from_env(env)
    hooks = _hooks()
    if not out["address"] and tree.kind == "session" and hooks is not None:
        try:
            harness = procs[tree.harness]
            out["address"] = hooks.address_for_harness(harness.pid, harness.started)
        except Exception:
            pass
    if out["address"] and hooks is not None:
        try:
            out["handle"] = hooks.handle_for(out["address"])
        except Exception:
            pass
    folder = next((f for f in (reader.cwd(p) for p in [top, *first][:6]) if f), "")
    out["project"] = project_of(folder)
    from_session = tree.kind == "session" or bool(env)
    if not from_session and cfg.get("exempt_user", True):
        out["exempt"] = USER_EXEMPT
    return out


def project_of(folder: str) -> str:
    """The last folder name of a Windows or POSIX path, on either OS."""
    return re.split(r"[\\/]", folder.rstrip("\\/"))[-1] if folder else ""


def message(record: dict, capped: bool) -> str:
    what = f"Your process `{record['display']}` (PID {record['pid']})"
    if record.get("reason", "").startswith("memory"):
        usage = f"has held {record['rss_mb'] / 1024:.1f}G of memory"
    else:
        minutes = record["minutes"]
        span = f"{minutes:.0f} min" if minutes >= 1 else f"{minutes * 60:.0f} s"
        verb = "used" if capped else "has used"
        usage = f"{verb} {record['avg_cpu']:.0f} CPUs for {span}"
    if capped:
        return (
            f"{what} {usage} outside the job queue and has been capped at "
            f"{record['cap_cpu']:g} CPUs. Run heavy work with `cloudwork run --cpu N --mem SIZE "
            "-- <command>` (see `cloudwork run --help`)."
        )
    return (
        f"{what} {usage} outside the job queue. Heavy work should go through the queue: "
        "`cloudwork run --cpu N --mem SIZE -- <command>` (see `cloudwork run --help`)."
    )


# ---------------------------------------------------------------- capping (EXPERIMENTAL)

PRIORITY = {"below_normal": 0x4000, "idle": 0x40, "normal": 0x20}


def job_name(key: str) -> str:
    return "Local\\aisq-watchdog-" + re.sub(r"[^A-Za-z0-9\-]", "-", key)


def _win():  # pragma: no cover - Windows only
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.OpenJobObjectW.restype = wintypes.HANDLE
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]

    class BASIC(ctypes.Structure):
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

    class EXTENDED(ctypes.Structure):  # BREAKAWAY_OK is valid only in the extended class
        _fields_ = [
            ("BasicLimitInformation", BASIC),
            ("IoInfo", IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    class RATE(ctypes.Structure):
        _fields_ = [("ControlFlags", wintypes.DWORD), ("CpuRate", wintypes.DWORD)]

    return ctypes, kernel, EXTENDED, RATE


def _win_limits(job, cap_cpu: float | None, priority: int | None) -> bool:  # pragma: no cover
    ctypes, kernel, EXTENDED, RATE = _win()
    limits = EXTENDED()
    # BREAKAWAY_OK: a program that asks to leave its job still can, so nothing breaks.
    # Never KILL_ON_JOB_CLOSE: closing a handle must not end anything.
    limits.BasicLimitInformation.LimitFlags = 0x0800 | (0x0020 if priority else 0)
    limits.BasicLimitInformation.PriorityClass = priority or 0
    ok = kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits))
    if cap_cpu:
        rate = max(1, min(10000, int(round(cap_cpu / (os.cpu_count() or 1) * 10000))))
        cpu = RATE(0x1 | 0x4, rate)  # ENABLE | HARD_CAP
    else:
        cpu = RATE(0, 0)  # no CPU rate control
    return bool(ok) and bool(
        kernel.SetInformationJobObject(job, 15, ctypes.byref(cpu), ctypes.sizeof(cpu))
    )


def _set_priority(pid: int, priority: int) -> bool:
    if IS_WINDOWS:  # pragma: no cover
        _, kernel, _, _ = _win()
        handle = kernel.OpenProcess(0x0200, False, pid)  # PROCESS_SET_INFORMATION
        if not handle:
            return False
        try:
            return bool(kernel.SetPriorityClass(handle, priority))
        finally:
            kernel.CloseHandle(handle)
    try:
        os.setpriority(os.PRIO_PROCESS, pid, 19 if priority != PRIORITY["normal"] else 0)
        return True
    except (OSError, AttributeError):
        return False


_JOBS: dict[str, int] = {}  # tree key -> open Job Object handle, kept for the loop's life


def cap_windows(key: str, pids: list[int], cap_cpu: float, priority: int) -> dict:
    """Put the processes in a named Job Object with a CPU rate cap and a priority class.
    Nested jobs work on Windows 8+; a process that cannot join gets the priority only."""
    _, kernel, _, _ = _win()
    job = _JOBS.get(key) or kernel.CreateJobObjectW(None, job_name(key))
    if not job:
        return {"method": "priority", "failed": list(pids), "note": "CreateJobObject failed"}
    _JOBS[key] = job
    limited = _win_limits(job, cap_cpu, priority)
    assigned, failed = [], []
    for pid in pids:
        # Joining a job needs PROCESS_SET_QUOTA | PROCESS_TERMINATE access; nothing here
        # ever terminates. QUERY_LIMITED and SET_INFORMATION are for the priority.
        handle = kernel.OpenProcess(0x0100 | 0x0001 | 0x1000 | 0x0200, False, pid)
        ok = bool(handle) and limited and bool(kernel.AssignProcessToJobObject(job, handle))
        if handle:
            kernel.SetPriorityClass(handle, priority)
            kernel.CloseHandle(handle)
        (assigned if ok else failed).append(pid)
    method = "job" if assigned else "priority"
    return {"method": method, "assigned": assigned, "failed": failed, "job": job_name(key)}


def release_windows(key: str, pids: list[int]) -> dict:
    """A Job Object cannot be taken away: lift its CPU cap and priority instead."""
    _, kernel, _, _ = _win()
    job = _JOBS.get(key) or kernel.OpenJobObjectW(
        0x0002 | 0x0004, False, job_name(key)
    )  # SET_ATTRIBUTES, QUERY
    lifted = bool(job) and _win_limits(job, None, None)
    restored = [pid for pid in pids if _set_priority(pid, PRIORITY["normal"])]
    return {"lifted": lifted, "restored": restored}


def _systemd_scope() -> list[str]:
    return [] if not IS_WINDOWS and os.geteuid() == 0 else ["--user"]


def scope_argv(key: str, pids: list[int], cap_cpu: float, scope: list[str]) -> list[str]:
    """busctl call that moves running PIDs into a new transient scope with a CPU quota."""
    unit = f"aisq-watchdog-{key}.scope"
    return [
        "busctl",
        *scope,
        "call",
        "org.freedesktop.systemd1",
        "/org/freedesktop/systemd1",
        "org.freedesktop.systemd1.Manager",
        "StartTransientUnit",
        "ssa(sv)a(sa(sv))",
        unit,
        "fail",
        "3",
        "PIDs",
        "au",
        str(len(pids)),
        *[str(p) for p in pids],
        "CPUQuotaPerSecUSec",
        "t",
        str(int(cap_cpu * 1_000_000)),
        "Description",
        "s",
        "ai-sessions watchdog cap",
        "0",
    ]


def cap_linux(key: str, pids: list[int], cap_cpu: float) -> dict:  # pragma: no cover
    scope = _systemd_scope()
    try:
        result = subprocess.run(
            scope_argv(key, pids, cap_cpu, scope), capture_output=True, text=True, timeout=30
        )
        if result.returncode == 0:
            return {"method": "cgroup", "assigned": list(pids), "unit": f"aisq-watchdog-{key}"}
        note = (result.stderr or result.stdout).strip()[:200]
    except (OSError, subprocess.SubprocessError) as exc:
        note = str(exc)[:200]
    reniced = [pid for pid in pids if _set_priority(pid, PRIORITY["below_normal"])]
    for pid in reniced:
        try:
            subprocess.run(["ionice", "-c3", "-p", str(pid)], capture_output=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            pass
    return {"method": "renice", "assigned": reniced, "note": note}


def release_linux(record: dict, pids: list[int]) -> dict:  # pragma: no cover
    lifted = False
    if record.get("cap_method") == "cgroup":
        unit = f"aisq-watchdog-{record['key']}.scope"
        result = subprocess.run(
            ["systemctl", *_systemd_scope(), "set-property", "--runtime", unit, "CPUQuota="],
            capture_output=True,
            timeout=30,
        )
        lifted = result.returncode == 0
    restored = [pid for pid in pids if _set_priority(pid, PRIORITY["normal"])]
    return {"lifted": lifted, "restored": restored}


def cap(key: str, pids: list[int], cfg: dict) -> dict:
    priority = PRIORITY.get(str(cfg.get("priority")), PRIORITY["below_normal"])
    if IS_WINDOWS:
        return cap_windows(key, pids, float(cfg["cap_cpu"]), priority)
    return cap_linux(key, pids, float(cfg["cap_cpu"]))


def release(record: dict, pids: list[int]) -> dict:
    if IS_WINDOWS:
        return release_windows(record["key"], pids)
    return release_linux(record, pids)


# ---------------------------------------------------------------- files


def folder(payload: dict) -> Path:
    base = payload.get("base")
    if not base:
        if IS_WINDOWS:
            local = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
            base = str(Path(local) / "ai-sessions-jobs")
        else:
            data = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
            base = str(Path(data) / "ai-sessions-jobs")
    return Path(base) / DIRNAME


@contextmanager
def claim(path: Path):
    """Nonblocking OS lock; process death releases it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        stream.seek(0)
        try:
            if IS_WINDOWS:
                import msvcrt

                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            stream.seek(0)
            if IS_WINDOWS:
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream, fcntl.LOCK_UN)


@contextmanager
def locked(path: Path, seconds: float = 20):
    deadline = time.monotonic() + seconds
    while True:
        with claim(path) as acquired:
            if acquired:
                yield
                return
        if time.monotonic() >= deadline:
            raise RuntimeError("the watchdog state is busy; retry shortly")
        time.sleep(0.05)


def read_json(path: Path, default):
    for attempt in range(5):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return default
        except (PermissionError, ValueError):
            time.sleep(0.05 * (attempt + 1))
    return default


def write_json(path: Path, data) -> None:
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    for attempt in range(20):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            time.sleep(0.05 * (attempt + 1))
    os.replace(tmp, path)


def log_line(where: Path, text: str) -> None:
    path = where / "watchdog.log"
    try:
        if path.exists() and path.stat().st_size > 1_000_000:
            keep = path.read_bytes()[-500_000:]
            path.write_bytes(keep[keep.find(b"\n") + 1 :])
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(time.strftime("%Y-%m-%d %H:%M:%S ") + text + "\n")
    except OSError:
        pass


def append_ledger(where: Path, rows: list[dict]) -> None:
    if not rows:
        return
    path = where / "heavy.jsonl"
    try:
        if path.exists() and path.stat().st_size > 5_000_000:
            cutoff = time.time() - LEDGER_DAYS * 86400
            kept = [
                line
                for line in path.read_text(encoding="utf-8").splitlines()
                if line and json.loads(line).get("at", 0) >= cutoff
            ]
            path.write_text("\n".join(kept) + ("\n" if kept else ""), encoding="utf-8")
        with open(path, "a", encoding="utf-8") as handle:
            for row in rows:
                handle.write(json.dumps(row) + "\n")
    except (OSError, ValueError):
        pass


# ---------------------------------------------------------------- one pass


def send(record: dict, text: str) -> str:
    sessions = shutil.which("sessions")
    if not sessions:
        return "not sent: the sessions command is not installed here"
    kwargs = {"creationflags": NO_WINDOW} if IS_WINDOWS else {}
    try:
        result = subprocess.run(
            [sessions, "send", record["address"], "--from", record["address"], "--message", text],
            capture_output=True,
            text=True,
            timeout=60,
            **kwargs,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return f"not sent: {exc}"[:200]
    if result.returncode == 0:
        return "sent"
    return f"not sent: {(result.stderr or result.stdout).strip()[:200]}"


class Watchdog:
    """The loop's memory between passes; pass() does one sweep."""

    def __init__(self, where: Path, cfg: dict, reader=None, sender=send, capper=cap):
        self.where, self.cfg = where, cfg
        self.reader = reader or Reader()
        self.sender, self.capper = sender, capper
        self.tracker = Tracker()
        self.classes: dict[str, dict] = {}  # tree key -> classify() result
        self.exempt_stamp = None
        self.own_pid = os.getpid()

    def _exempts(self) -> list[str]:
        path = self.where / "exempt.json"
        try:
            stamp = path.stat().st_mtime
        except OSError:
            stamp = None
        if stamp != self.exempt_stamp:
            self.exempt_stamp = stamp
            self.classes.clear()  # patterns changed: decide again
        return list(read_json(path, []))

    def pass_(self, procs: dict[int, Proc] | None = None, now: float | None = None) -> dict:
        cfg = self.cfg
        now = time.time() if now is None else now
        procs = snapshot() if procs is None else procs
        trees = build_trees(procs, self.tracker.member_of)
        window = cfg["minutes"] * 60
        keep = max(window, cfg["mem_minutes"] * 60) + 3 * cfg["interval"]
        self.tracker.update(procs, trees, now, keep)
        for key in [k for k in self.classes if k not in trees]:
            del self.classes[key]
        exempts = self._exempts()
        ledger, actions = [], []
        with locked(self.where / "state.lock"):
            state = read_json(self.where / "state.json", {})
            records: dict[str, dict] = state.get("trees", {})
            for key, tree in trees.items():
                record = records.get(key)
                avg, span = self.tracker.cpu(key, now, window)
                if record is None:
                    held = self.tracker.mem_held(key, now, cfg["mem_minutes"] * 60, cfg["mem_mb"])
                    reason = heavy_reason(avg, span, held, tree.rss_mb, cfg)
                    if not reason:
                        continue
                    info = self.classes.get(key)
                    if info is None:
                        info = self.classes[key] = classify(
                            tree, procs, self.reader, cfg, exempts, self.own_pid, self.tracker
                        )
                    if info["exempt"] and info["exempt"].startswith(
                        ("outside AI_SESSIONS", "the watchdog", "another user", "a system")
                    ):
                        continue  # never recorded: not ours to look at
                    record = records[key] = dict(
                        info,
                        reason=reason,
                        first=now,
                        state="exempt" if info["exempt"] else "flagged",
                        capped=False,
                        notified="",
                        minutes=max(span, 0) / 60,
                        avg_cpu=avg,
                        cap_cpu=cfg["cap_cpu"],
                    )
                    actions.append(f"{key}: {record['state']} ({reason}) {record['display']}")
                record.update(
                    last=now,
                    ended=0,
                    cpu_now=round(self.tracker.last_cpu(key), 2),
                    rss_mb=round(tree.rss_mb, 1),
                    pids=sorted(tree.pids)[:200],
                    root=tree.root,
                )
                if record["state"] == "flagged":
                    record["avg_cpu"] = round(max(record.get("avg_cpu", 0), avg), 2)
                    record["minutes"] = round(max(record.get("minutes", 0), span / 60), 1)
                    self._enforce(record, tree, cfg, actions)
                rows = self.tracker.history.get(key) or []
                counted = not record.get("exempt", "").startswith(("a queue job", "an agent"))
                if rows and rows[-1][1] > 0 and counted:
                    ledger.append(
                        dict(
                            at=round(now, 1),
                            key=key,
                            address=record.get("address", ""),
                            handle=record.get("handle", ""),
                            project=record.get("project", ""),
                            cpu_s=round(rows[-1][1], 2),
                            user=record.get("exempt", "").startswith("started by"),
                            state=record["state"],
                        )
                    )
            for key, record in list(records.items()):
                if key in trees:
                    continue
                if not record.get("ended"):
                    record.update(ended=now, cpu_now=0.0)
                    actions.append(f"{key}: ended ({record.get('display')})")
                elif now - record["ended"] > ENDED_KEEP:
                    del records[key]
            own = os.times()
            started = state.get("loop", {}).get("started") or now
            state = dict(
                trees=records,
                loop=dict(
                    pid=self.own_pid,
                    at=now,
                    started=started,
                    interval=cfg["interval"],
                    cap=bool(cfg["cap"]),
                    version=cfg.get("version", ""),
                    generation=cfg.get("generation", ""),
                    cpu_seconds=round(own.user + own.system, 2),
                    processes=len(procs),
                ),
            )
            write_json(self.where / "state.json", state)
        append_ledger(self.where, ledger)
        for line in actions:
            log_line(self.where, line)
        return state

    def _enforce(self, record: dict, tree: Tree, cfg: dict, actions: list[str]) -> None:
        if cfg["cap"]:
            known = set(record.get("assigned", []))
            fresh = [pid for pid in tree.pids if pid not in known]
            if fresh:
                result = self.capper(record["key"], fresh, cfg)
                record["assigned"] = sorted(known | set(result.get("assigned", [])))[:500]
                record["cap_failed"] = sorted(
                    set(record.get("cap_failed", [])) | set(result.get("failed", []))
                )[:200]
                if not record["capped"]:
                    record.update(capped=True, cap_method=result.get("method", ""))
                    record["cap_note"] = result.get("note", "")
                    actions.append(
                        f"{record['key']}: capped at {cfg['cap_cpu']:g} CPU via "
                        f"{record['cap_method']} (pids {fresh[:20]}"
                        + (
                            f", priority only for {result['failed'][:20]}"
                            if result.get("failed")
                            else ""
                        )
                        + ")"
                    )
                else:
                    actions.append(f"{record['key']}: re-included new pids {fresh[:20]}")
        if record["notified"]:
            return
        text = message(record, record["capped"])
        record["message"] = text
        if not record.get("address"):
            record["notified"] = "unattributed: no session found"
        elif not cfg["notify"]:
            record["notified"] = "dry run: not sent"
        else:
            record["notified"] = self.sender(record, text)
        actions.append(f"{record['key']}: {record['notified']} -> {record.get('address') or '-'}")


# ---------------------------------------------------------------- loop and operations


def loop(where: Path) -> int:
    config = read_json(where / "config.json", {})
    cfg = settings(config.get("watchdog", True))
    cfg.update(version=config.get("version", ""), generation=config.get("generation", ""))
    with claim(where / "loop.lock") as acquired:
        if not acquired:
            return 0
        log_line(where, f"watchdog started (pid {os.getpid()}, cap={cfg['cap']})")
        dog = Watchdog(where, cfg)
        stop = where / "stop"
        while True:
            try:
                dog.pass_()
            except Exception as exc:  # keep watching; record why the pass failed
                log_line(where, f"pass failed: {type(exc).__name__}: {exc}")
            deadline = time.monotonic() + cfg["interval"]
            while time.monotonic() < deadline:
                # One stat every 5 s: cheap, and stop answers within seconds.
                if stop.exists():
                    wanted = stop.read_text(encoding="utf-8").strip() if stop.exists() else ""
                    if not wanted or wanted == cfg["generation"]:
                        stop.unlink(missing_ok=True)
                        log_line(where, "asked to stop; exiting")
                        return 0
                time.sleep(min(5.0, max(0.0, deadline - time.monotonic())))


def running(where: Path) -> dict:
    state = read_json(where / "state.json", {})
    loop_row = state.get("loop", {})
    with claim(where / "loop.lock") as free:
        if free:
            return {"running": False, **{k: loop_row.get(k) for k in ("version", "at")}}
    if not loop_row.get("version"):  # started, first pass not written yet
        loop_row = dict(loop_row, version=read_json(where / "config.json", {}).get("version"))
    return {"running": True, **loop_row}


def _clean_env(payload: dict) -> dict:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("CLAUDE", "CODEX_", "GROK_"))
        and key not in ("AI_SESSIONS_MESSAGE_FROM", "AI_SESSIONS_SUPERVISOR")
    }
    if payload.get("pythonpath"):
        env["PYTHONPATH"] = os.pathsep.join(
            filter(None, [payload["pythonpath"], env.get("PYTHONPATH", "")])
        )
    return env


def op_start(payload: dict) -> dict:
    """Copy this source and the settings into the watchdog folder and start the loop
    hidden, unless the same version already runs. Replaces an older version."""
    where = folder(payload)
    where.mkdir(parents=True, exist_ok=True)
    source = payload.get("source") or Path(__file__).read_text(encoding="utf-8")
    version = hashlib.sha256((source + json.dumps(payload.get("watchdog"))).encode()).hexdigest()
    current = running(where)
    if current["running"] and current.get("version") == version:
        return dict(current, started=False)
    if current["running"]:
        op_stop(payload)
    generation = hashlib.sha256(f"{time.time()}-{os.getpid()}".encode()).hexdigest()[:16]
    (where / "watchdog.py").write_text(source, encoding="utf-8")
    write_json(
        where / "config.json",
        {"watchdog": payload.get("watchdog", True), "version": version, "generation": generation},
    )
    (where / "stop").unlink(missing_ok=True)
    python = payload.get("python") or sys.executable or "python3"
    argv = [python, str(where / "watchdog.py"), "loop", str(where)]
    out = open(where / "loop.out", "ab")
    try:
        if IS_WINDOWS:
            flags = NO_WINDOW | 0x00000200  # CREATE_NEW_PROCESS_GROUP
            for extra in (0x01000000, 0):  # CREATE_BREAKAWAY_FROM_JOB, then without
                try:
                    subprocess.Popen(
                        argv,
                        stdin=subprocess.DEVNULL,
                        stdout=out,
                        stderr=out,
                        cwd=str(where),
                        env=_clean_env(payload),
                        creationflags=flags | extra,
                        close_fds=True,
                    )
                    break
                except OSError:
                    if not extra:
                        raise
        else:
            unit = ["systemd-run", *_systemd_scope(), "--quiet", "--collect"]
            unit += ["--unit", f"aisq-watchdog-{generation}", "-p", "Nice=5"]
            launched = False
            if shutil.which("systemd-run"):
                env_args = [
                    f"--setenv={k}={v}"
                    for k, v in _clean_env(payload).items()
                    if k.startswith("AI_SESSIONS_") or k in ("PATH", "PYTHONPATH", "HOME")
                ]
                result = subprocess.run(
                    [*unit, *env_args, *argv], capture_output=True, text=True, timeout=30
                )
                launched = result.returncode == 0
            if not launched:
                subprocess.Popen(
                    argv,
                    stdin=subprocess.DEVNULL,
                    stdout=out,
                    stderr=out,
                    cwd=str(where),
                    env=_clean_env(payload),
                    start_new_session=True,
                    close_fds=True,
                )
    finally:
        out.close()
    deadline = time.time() + 15
    while time.time() < deadline:
        current = running(where)
        if current["running"] and current.get("generation") == generation:  # first pass in
            return dict(current, started=True)
        time.sleep(0.2)
    return dict(running(where), started=False, note="the loop did not report in 15 s; see loop.out")


def op_stop(payload: dict) -> dict:
    where = folder(payload)
    current = running(where)
    if not current["running"]:
        return {"running": False, "stopped": False}
    (where / "stop").write_text(str(current.get("generation") or ""), encoding="utf-8")
    deadline = time.time() + 30
    while time.time() < deadline and running(where)["running"]:
        time.sleep(0.25)
    return {"running": running(where)["running"], "stopped": True}


def compliance(where: Path, since: float) -> list[dict]:
    """CPU-minutes of heavy trees outside the queue since ``since``, per session and project."""
    totals: dict[tuple, dict] = {}
    path = where / "heavy.jsonl"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get("at", 0) < since:
            continue
        who = (
            row.get("handle")
            or row.get("address")
            or ("user (no session)" if row.get("user") else "unattributed")
        )
        key = (who, row.get("project", ""))
        entry = totals.setdefault(key, dict(who=who, project=key[1], cpu_minutes=0.0, trees=set()))
        entry["cpu_minutes"] += row.get("cpu_s", 0) / 60
        entry["trees"].add(row.get("key"))
    return [
        dict(v, cpu_minutes=round(v["cpu_minutes"], 1), trees=len(v["trees"]))
        for v in totals.values()
    ]


def op_status(payload: dict) -> dict:
    where = folder(payload)
    state = read_json(where / "state.json", {})
    since = time.time() - float(payload.get("hours", 24)) * 3600
    return dict(
        loop=running(where),
        trees=state.get("trees", {}),
        exempt=read_json(where / "exempt.json", []),
        outside=compliance(where, since),
        folder=str(where),
    )


def _edit_exempt(payload: dict, add: bool) -> dict:
    where = folder(payload)
    where.mkdir(parents=True, exist_ok=True)
    pattern = str(payload.get("pattern", "")).strip()
    if not pattern:
        raise ValueError("give a PID or a command-line pattern")
    with locked(where / "state.lock"):
        patterns = list(read_json(where / "exempt.json", []))
        if add and pattern not in patterns:
            patterns.append(pattern)
        if not add:
            patterns = [p for p in patterns if p != pattern]
        write_json(where / "exempt.json", patterns)
        changed = []
        state = read_json(where / "state.json", {})
        for key, record in state.get("trees", {}).items():
            if record.get("ended"):
                continue
            hit = matches(pattern, record.get("pids", []), [record.get("display", "")])
            if add and hit and record.get("state") == "flagged":
                if record.get("capped"):
                    record["release"] = release(record, record.get("pids", []))
                record.update(state="exempt", exempt=f"exempt pattern {pattern!r}", capped=False)
                changed.append(key)
            elif not add and record.get("exempt") == f"exempt pattern {pattern!r}":
                state["trees"][key] = None
                changed.append(key)
        state["trees"] = {k: v for k, v in state.get("trees", {}).items() if v is not None}
        write_json(where / "state.json", state)
    log_line(where, f"{'exempt' if add else 'unexempt'} {pattern!r}: {changed}")
    return {"exempt": patterns, "changed": changed}


def op_exempt(payload: dict) -> dict:
    return _edit_exempt(payload, True)


def op_unexempt(payload: dict) -> dict:
    return _edit_exempt(payload, False)


def op_release(payload: dict) -> dict:
    """Lift the cap on the tree holding PID and stop watching it until it ends."""
    where = folder(payload)
    pid = int(payload["pid"])
    with locked(where / "state.lock"):
        state = read_json(where / "state.json", {})
        found = None
        for record in state.get("trees", {}).values():
            if not record.get("ended") and (
                pid == record.get("root") or pid in record.get("pids", [])
            ):
                found = record
                break
        if found is None:
            raise ValueError(f"PID {pid} is not in a tree the watchdog is tracking")
        result = release(found, found.get("pids", [])) if found.get("capped") else {}
        found.update(state="released", capped=False, release=result, released=time.time())
        write_json(where / "state.json", state)
    log_line(where, f"{found['key']}: released by request {result}")
    return dict(key=found["key"], display=found.get("display"), **result)


OPS = {
    "start": op_start,
    "stop": op_stop,
    "status": op_status,
    "exempt": op_exempt,
    "unexempt": op_unexempt,
    "release": op_release,
}


def call(op: str, payload: dict) -> int:
    """Entry point for `python -` with this source and a call appended: one JSON line."""
    try:
        result = {"ok": True, "result": OPS[op](payload)}
    except Exception as exc:
        result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    sys.stdout.write(MARK + json.dumps(result, default=str) + "\n")
    sys.stdout.flush()
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) == 2 and argv[0] == "loop":
        return loop(Path(argv[1]))
    print("usage: watchdog.py loop FOLDER", file=sys.stderr)
    return 2


if __name__ == "__main__" and sys.argv[0] != "-":
    raise SystemExit(main())
