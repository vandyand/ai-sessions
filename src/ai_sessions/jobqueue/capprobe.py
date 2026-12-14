"""Machine capability check and harness setup, run on the target machine.

Sent over SSH like the runner (``python -`` with a call appended), so it uses
only the standard library and runs on Python 3.11+. Two operations:

``check`` gathers, in one round trip: OS, CPUs, RAM, free disk on the job
volume, GPU and VRAM (nvidia-smi), the agent harnesses (claude, codex, grok,
sessions/ai-sessions: installed, version, how installed, signed in), git
(version, GitHub read, push credential) and python/uv/node versions.

Nothing here reads or prints a secret. "Signed in" comes from the harness's own
status command (``claude auth status``: only loggedIn and the method are kept;
``codex login status``: only its exit code and whether it says ChatGPT or API
key) or from whether an auth file exists and when it changed, never its
contents. Push access is tested with ``git push --dry-run`` of a deletion of a
ref that does not exist, from an empty scratch repository: it authenticates
and changes nothing. Every git call runs with prompts off (GIT_TERMINAL_PROMPT=0,
GCM_INTERACTIVE=never, credential.interactive=never, ssh BatchMode), so no
login window or prompt can appear; every child gets CREATE_NO_WINDOW on Windows.

``exec`` runs setup steps (install or update commands) one after another,
headless, each with a timeout, and reports exit codes and the output's tail.
"""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

MARK = "AISQ-JSON:"
IS_WINDOWS = os.name == "nt"
NO_WINDOW = 0x08000000  # CREATE_NO_WINDOW
CHECK_REPO = "https://github.com/vandyand/ai-sessions.git"
PROBE_REF = "refs/heads/aisq-capcheck-never-created"
VERSION = re.compile(r"(\d+\.\d+(?:\.\d+)?(?:[-.+][0-9A-Za-z.]+)?)")
HARNESSES = ("claude", "codex", "grok", "ai-sessions", "opencode")
TAIL = 1500  # characters of output kept per setup step


def _home() -> Path:
    return Path.home()


def quiet_env(path: str | None = None) -> dict:
    """The environment for every child: no prompts, no login windows, no colour."""
    env = dict(os.environ)
    if path:
        env["PATH"] = path
    count = int(env.get("GIT_CONFIG_COUNT") or 0)
    env.update(
        {
            "GIT_TERMINAL_PROMPT": "0",
            "GCM_INTERACTIVE": "never",
            "GIT_ASKPASS": "",
            "SSH_ASKPASS": "",
            "GIT_SSH_COMMAND": "ssh -o BatchMode=yes -o ConnectTimeout=10 "
            "-o StrictHostKeyChecking=yes",
            "GH_PROMPT_DISABLED": "1",
            "NO_COLOR": "1",
            "NPM_CONFIG_UPDATE_NOTIFIER": "false",
            f"GIT_CONFIG_KEY_{count}": "credential.interactive",
            f"GIT_CONFIG_VALUE_{count}": "never",
            "GIT_CONFIG_COUNT": str(count + 1),
        }
    )
    return env


def run(argv, timeout=20, env=None, cwd=None) -> tuple[int | None, str, str]:
    """(exit code or None on timeout/error, stdout, stderr), hidden, no stdin."""
    kwargs = {"creationflags": NO_WINDOW} if IS_WINDOWS else {}
    try:
        result = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
            cwd=cwd,
            **kwargs,
        )
    except subprocess.TimeoutExpired:
        return None, "", f"timed out after {timeout}s"
    except (OSError, ValueError) as exc:
        return None, "", str(exc)
    return result.returncode, result.stdout or "", result.stderr or ""


def version_of(text: str) -> str:
    match = VERSION.search(text or "")
    return match.group(1) if match else ""


# ---------------------------------------------------------------- PATH


def search_path() -> str:
    """PATH as a login shell sees it, plus the usual per-user install folders.

    ``ssh host python3 -`` gets a non-login PATH, which on Linux usually lacks
    ~/.local/bin; jobs themselves run under ``bash -l``."""
    parts: list[str] = []
    if not IS_WINDOWS:
        code, out, _ = run(["bash", "-lc", 'printf "\\n%s" "$PATH"'], timeout=10)
        if code == 0 and out.strip():
            parts += out.strip().splitlines()[-1].split(os.pathsep)
    parts += (os.environ.get("PATH") or "").split(os.pathsep)
    home = _home()
    extra = [home / ".local" / "bin", home / ".grok" / "bin", home / ".npm-global" / "bin"]
    if IS_WINDOWS:
        appdata = os.environ.get("APPDATA") or str(home / "AppData" / "Roaming")
        local = os.environ.get("LOCALAPPDATA") or str(home / "AppData" / "Local")
        extra += [
            Path(appdata) / "npm",
            Path(local) / "Programs" / "ai-sessions" / "Scripts",
            home / ".cargo" / "bin",
        ]
    seen, out = set(), []
    for part in [*parts, *map(str, extra)]:
        key = os.path.normcase(part)
        if part and key not in seen:
            seen.add(key)
            out.append(part)
    return os.pathsep.join(out)


# ---------------------------------------------------------------- system


def _memory_mb() -> int:
    if IS_WINDOWS:
        import ctypes
        from ctypes import wintypes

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
        ctypes.WinDLL("kernel32").GlobalMemoryStatusEx(ctypes.byref(memory))
        return int(memory.ullTotalPhys // 2**20)
    try:
        with open("/proc/meminfo", encoding="ascii") as handle:
            for line in handle:
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) // 1024
    except OSError:
        pass
    return 0


def _os_name() -> str:
    if IS_WINDOWS:
        release, build = platform.release(), platform.version()
        return f"Windows {release} ({build})"
    try:
        with open("/etc/os-release", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("PRETTY_NAME="):
                    return line.split("=", 1)[1].strip().strip('"')
    except OSError:
        pass
    return platform.platform()


def job_base(payload: dict) -> Path:
    if payload.get("base"):
        return Path(payload["base"])
    if IS_WINDOWS:
        local = os.environ.get("LOCALAPPDATA") or str(_home() / "AppData" / "Local")
        return Path(local) / "ai-sessions-jobs"
    data = os.environ.get("XDG_DATA_HOME") or str(_home() / ".local" / "share")
    return Path(data) / "ai-sessions-jobs"


def disk(path: Path) -> dict:
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        usage = shutil.disk_usage(str(probe))
    except OSError:
        return {"path": str(path)}
    return {
        "path": str(path),
        "free_gb": round(usage.free / 2**30, 1),
        "total_gb": round(usage.total / 2**30, 1),
    }


def gpus(path: str) -> list[dict]:
    smi = shutil.which("nvidia-smi", path=path)
    if not smi:
        return []
    code, out, _ = run(
        [smi, "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"], timeout=15
    )
    found = []
    for line in out.splitlines() if code == 0 else []:
        name, _, vram = line.rpartition(",")
        if name.strip():
            try:
                found.append({"name": name.strip(), "vram_mb": int(float(vram))})
            except ValueError:
                found.append({"name": name.strip(), "vram_mb": 0})
    return found


# ---------------------------------------------------------------- harnesses


def _resolved(path: str) -> str:
    try:
        return str(Path(path).resolve())
    except OSError:
        return path


def _auth_file(path: Path) -> dict:
    """Whether an auth file exists and how old it is; never its contents."""
    try:
        stat = path.stat()
    except OSError:
        return {"auth_file": False}
    return {"auth_file": True, "auth_age_days": round((time.time() - stat.st_mtime) / 86400, 1)}


def install_method(name: str, resolved: str) -> str:
    low = resolved.replace("\\", "/").lower()
    if "node_modules" in low or "/npm/" in low or "/.npm-global/" in low:
        return "npm"
    if name == "claude" and (".local/share/claude" in low or low.endswith(".local/bin/claude.exe")):
        return "native"
    if name == "codex" and ".codex/packages/standalone" in low:
        return "standalone"
    if name == "grok" and "/.grok/" in low:
        return "grok-installer"
    if name == "ai-sessions":
        if "/pipx/" in low:
            return "pipx"
        if "/uv/tools/" in low:
            return "uv-tool"
        return "venv" if _venv_of(resolved) else "pip"
    return "other"


def _venv_of(resolved: str) -> str:
    """The virtual environment folder a console script lives in, or ""."""
    folder = Path(resolved).parent.parent
    return str(folder) if (folder / "pyvenv.cfg").exists() else ""


def claude_signed_in(exe: str, env: dict) -> dict:
    code, out, _ = run([exe, "auth", "status", "--json"], timeout=25, env=env)
    if code is not None:
        try:
            data = json.loads(out[out.find("{") :])
            return {
                "signed_in": bool(data.get("loggedIn")),
                "auth_method": str(data.get("authMethod") or ""),
                "plan": str(data.get("subscriptionType") or ""),
                "signin_source": "claude auth status",
            }
        except ValueError:
            pass
    info = _auth_file(_home() / ".claude" / ".credentials.json")
    info.update(signed_in=info["auth_file"] or None, signin_source="credentials file present")
    return info


def codex_signed_in(exe: str, env: dict) -> dict:
    code, out, err = run([exe, "login", "status"], timeout=25, env=env)
    text = (out + err).lower()
    if code is not None and ("logged in" in text or "not logged" in text):
        method = "chatgpt" if "chatgpt" in text else "api key" if "api key" in text else ""
        return {
            "signed_in": code == 0 and "not logged" not in text,
            "auth_method": method,
            "signin_source": "codex login status",
        }
    info = _auth_file(_home() / ".codex" / "auth.json")
    info.update(signed_in=info["auth_file"] or None, signin_source="auth file present")
    return info


def grok_details(exe: str, env: dict) -> dict:
    info = _auth_file(_home() / ".grok" / "auth.json")
    info.update(signed_in=info["auth_file"] or None, signin_source="auth file present")
    code, out, _ = run([exe, "update", "--check", "--json"], timeout=25, env=env)
    if code == 0:
        try:
            data = json.loads(out[out.find("{") :])
            info["latest"] = str(data.get("latestVersion") or "")
        except ValueError:
            pass
    return info


def harness(name: str, path: str, env: dict) -> dict:
    command = "sessions" if name == "ai-sessions" else name
    exe = shutil.which(command, path=path)
    if not exe:
        return {"installed": False}
    resolved = _resolved(exe)
    code, out, err = run([exe, "--version"], timeout=30, env=env)
    info = {
        "installed": True,
        "path": exe,
        "version": version_of(out or err) if code == 0 else "",
        "method": install_method(name, resolved),
        "limits": "unknown",  # no cheap usage-limit signal for any harness yet
    }
    if name == "ai-sessions":
        info["venv"] = _venv_of(resolved)
    elif name == "claude":
        info.update(claude_signed_in(exe, env))
    elif name == "codex":
        info.update(codex_signed_in(exe, env))
    elif name == "grok":
        info.update(grok_details(exe, env))
    return info


# ---------------------------------------------------------------- git


def _helper_kind(value: str) -> str:
    """manager, gh, store, cache, ... from a helper setting, dropping its arguments."""
    import shlex

    if "auth git-credential" in value:
        return "gh"
    try:
        first = shlex.split(value.lstrip("!"))[0]
    except (ValueError, IndexError):
        first = value.lstrip("!").split()[0]
    return Path(first).stem.lower().removeprefix("git-credential-") or "other"


def _helper_names(git: str, env: dict) -> list[str]:
    """Credential helper kinds (manager, gh, store, ...), never their arguments."""
    names = []
    for key in ("credential.helper", "credential.https://github.com.helper"):
        _, out, _ = run([git, "config", "--get-all", key], timeout=10, env=env)
        for value in out.splitlines():
            value = value.strip()
            if not value:
                continue
            kind = _helper_kind(value)
            if kind not in names:
                names.append(kind)
    return names


def _push_failure(text: str) -> str:
    low = text.lower()
    if "could not resolve host" in low or "failed to connect" in low:
        return "network: cannot reach github.com"
    if "timed out" in low:
        return "timed out"
    if "publickey" in low:
        return "no GitHub SSH key"
    if "host key verification failed" in low:
        return "github.com is not in known_hosts"
    if "403" in low or ("permission" in low and "denied" in low):
        return "the credential has no push access to the repo"
    if any(word in low for word in ("username", "password", "authentication", "credential")):
        return "no GitHub credential for git (https)"
    return " ".join(text.split())[-160:] or "failed"


def git_details(path: str, env: dict, repo: str) -> dict:
    git = shutil.which("git", path=path)
    if not git:
        return {"installed": False, "read": False, "push": "no", "push_reason": "git missing"}
    _, out, _ = run([git, "--version"], timeout=10, env=env)
    info: dict = {"installed": True, "version": version_of(out)}
    code, _, err = run([git, "ls-remote", repo, "HEAD"], timeout=25, env=env)
    info["read"] = code == 0
    if code != 0:
        info["read_reason"] = _push_failure(err)
    info["helpers"] = _helper_names(git, env)
    _, name, _ = run([git, "config", "--global", "user.name"], timeout=10, env=env)
    info["user_name_set"] = bool(name.strip())
    gh = shutil.which("gh", path=path)
    info["gh"] = bool(gh)
    if gh:
        code, _, _ = run([gh, "auth", "status", "--hostname", "github.com"], timeout=20, env=env)
        info["gh_signed_in"] = code == 0  # exit code only: the output is never kept
    info.update(push_test(git, env, repo))
    return info


def ssh_url(repo: str) -> str:
    """git@github.com:OWNER/NAME.git for an https GitHub URL, else ""."""
    match = re.match(r"^https://github\.com/([\w.\-]+/[\w.\-]+?)(?:\.git)?/?$", repo)
    return f"git@github.com:{match.group(1)}.git" if match else ""


def push_test(git: str, env: dict, repo: str) -> dict:
    """Whether git can push to ``repo``: over https with the configured credential, else over
    SSH with a key. A dry-run deletion of a ref that does not exist authenticates and changes
    nothing. Returns push ("yes"/"no"), push_via ("https"/"ssh") and push_reason."""
    reasons = []
    with tempfile.TemporaryDirectory(prefix="aisq-capcheck-") as scratch:
        run([git, "init", "-q", scratch], timeout=15, env=env)
        for via, url in (("https", repo), ("ssh", ssh_url(repo))):
            if not url:
                continue
            code, _, err = run(
                [git, "push", "--dry-run", "--porcelain", url, ":" + PROBE_REF],
                timeout=30,
                env=env,
                cwd=scratch,
            )
            if code == 0:
                return {"push": "yes", "push_via": via}
            reasons.append(f"{via}: {_push_failure(err)}")
    return {"push": "no", "push_reason": "; ".join(reasons) or "failed"}


# ---------------------------------------------------------------- operations


def check(payload: dict) -> dict:
    started = time.time()
    path = search_path()
    env = quiet_env(path)
    repo = payload.get("repo") or CHECK_REPO
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = {name: pool.submit(harness, name, path, env) for name in HARNESSES}
        git_future = pool.submit(git_details, path, env, repo)
        gpu_future = pool.submit(gpus, path)
        tools = {}
        for tool in ("uv", "node", "npm"):
            exe = shutil.which(tool, path=path)
            tools[tool] = pool.submit(run, [exe, "--version"], 20, env) if exe else None
        python = {}
        for name in ("python3", "python"):
            exe = shutil.which(name, path=path)
            if exe and "windowsapps" not in exe.lower():  # the Store alias opens a window
                python[name] = pool.submit(run, [exe, "--version"], 15, env)
        versions = {}
        for tool, future in tools.items():
            if future is None:
                versions[tool] = ""
                continue
            code, out, err = future.result()
            versions[tool] = version_of(out or err) if code == 0 else ""
        for name, future in python.items():
            code, out, err = future.result()
            if code == 0:
                versions.setdefault("python", version_of(out or err))
        result = {
            "os": "windows" if IS_WINDOWS else "linux",
            "os_name": _os_name(),
            "cpus": os.cpu_count() or 1,
            "mem_total_mb": _memory_mb(),
            "disk": disk(job_base(payload)),
            "gpus": gpu_future.result(),
            "harnesses": {name: future.result() for name, future in futures.items()},
            "git": git_future.result(),
            "runner_python": sys.version.split()[0],
            "versions": versions,
            "root": (not IS_WINDOWS) and os.geteuid() == 0,
            "user": os.environ.get("USER") or os.environ.get("USERNAME") or "",
        }
    result["seconds"] = round(time.time() - started, 1)
    return result


def execute(payload: dict) -> dict:
    """Run setup steps in order; stop at the first failure unless ``keep_going``."""
    path = search_path()
    env = quiet_env(path)
    results = []
    for step in payload.get("steps", []):
        argv = list(step["argv"])
        if not os.path.isabs(argv[0]):  # npm is npm.cmd on Windows; find it like a shell
            argv[0] = shutil.which(argv[0], path=path) or argv[0]
        code, out, err = run(argv, timeout=float(step.get("timeout", 600)), env=env)
        text = (out + ("\n" + err if err else "")).strip()
        results.append(
            {
                "label": step.get("label", ""),
                "exit_code": code,
                "tail": text[-TAIL:],
                "ok": code == 0,
            }
        )
        if code != 0 and not payload.get("keep_going"):
            break
    return {"steps": results}


OPS = {"check": check, "exec": execute}


def call(op: str, payload: dict) -> int:
    """Entry point for `python -` with this source and a call appended: prints one JSON line."""
    try:
        result = {"ok": True, "result": OPS[op](payload)}
    except Exception as exc:  # report, never hang the caller
        result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    sys.stdout.write(MARK + json.dumps(result) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__" and sys.argv[0] != "-":
    print(json.dumps(check({}), indent=2))
