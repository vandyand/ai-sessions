"""Machine capabilities: check, cache, needs for scheduling, and harness setup plans.

``cloudwork machines --check`` sends ``capprobe.py`` to each machine (one SSH
round trip per machine, all machines in parallel) and caches the replies in
``capabilities.json`` in the cloudwork folder with the time of the check. The
latest released versions of the harnesses are looked up on this PC (npm view,
GitHub, grok's own update check) at most once a day and cached in
``latest_versions.json``.

The cache feeds scheduling: a job's ``needs`` (``--needs claude,git-push,gpu``;
agent tasks add claude, git and git-push themselves) are matched against what
each machine was last seen to have. A machine never checked is not held back.
The dispatcher refreshes entries older than 24 hours in a background thread.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from ..cloudwork import store as cloud_store
from . import remote

MAX_AGE = 24 * 3600.0  # seconds before the dispatcher refreshes a machine's entry
LATEST_MAX_AGE = 24 * 3600.0
CHECK_TIMEOUT = 120.0
DEFAULT_HARNESSES = ("claude", "codex", "grok", "ai-sessions")
HARNESSES = (*DEFAULT_HARNESSES, "opencode")
NEEDS = (*HARNESSES, "git", "git-push", "gpu", "uv", "node")
NPM_PACKAGES = {
    "claude": "@anthropic-ai/claude-code",
    "codex": "@openai/codex",
    "opencode": "@opencode/cli",
}
AI_SESSIONS_REPO = "https://github.com/vandyand/ai-sessions.git"
AI_SESSIONS_SPEC = f"git+{AI_SESSIONS_REPO}"
AI_SESSIONS_VERSION_URL = (
    "https://raw.githubusercontent.com/vandyand/ai-sessions/main/src/ai_sessions/__init__.py"
)
CLAUDE_INSTALL = {
    "linux": ["bash", "-c", "curl -fsSL https://claude.ai/install.sh | bash"],
    "windows": [
        "powershell",
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-Command",
        "irm https://claude.ai/install.ps1 | iex",
    ],
}
GROK_INSTALL_LINUX = ["bash", "-c", "curl -fsSL https://x.ai/cli/install.sh | bash"]


def source() -> str:
    from . import capprobe

    return Path(capprobe.__file__).read_text(encoding="utf-8")


def cache_path() -> Path:
    return cloud_store.store_dir() / "capabilities.json"


def latest_path() -> Path:
    return cloud_store.store_dir() / "latest_versions.json"


def _read(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8") or "{}")
    except (OSError, ValueError):
        return {}


def _write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, path)


_CACHE_LOCK = threading.Lock()


def load_cache() -> dict[str, dict]:
    return _read(cache_path())


def save_entries(entries: dict[str, dict]) -> dict[str, dict]:
    with _CACHE_LOCK:
        cache = load_cache()
        cache.update(entries)
        _write(cache_path(), cache)
        return cache


# ---------------------------------------------------------------- checking


def check_one(host, call=remote.call, timeout: float = CHECK_TIMEOUT) -> dict:
    """One machine's capabilities (one SSH round trip), stamped with the time."""
    started = time.time()
    try:
        result = call(host, "check", {}, timeout=timeout, source=source())
        return {"at": started, "ok": True, **result}
    except Exception as exc:
        return {"at": started, "ok": False, "error": str(exc)[-400:]}


def check_machines(hosts: dict, call=remote.call, timeout: float = CHECK_TIMEOUT) -> dict:
    """Check the given machines in parallel and cache the replies; returns name -> entry.
    Paid providers are skipped: they have no machine to check."""
    hosts = {n: h for n, h in hosts.items() if not getattr(h, "paid", False)}
    if not hosts:
        return {}
    with ThreadPoolExecutor(max_workers=max(1, len(hosts))) as pool:
        futures = {
            name: pool.submit(check_one, host, call, timeout) for name, host in hosts.items()
        }
        entries = {name: future.result() for name, future in futures.items()}
    save_entries(entries)
    return entries


def _opencode_unprobed(entry: dict) -> bool:
    return bool(entry.get("ok")) and "opencode" not in (entry.get("harnesses") or {})


def stale(hosts: dict, cache: dict | None = None, now: float | None = None) -> list[str]:
    cache = load_cache() if cache is None else cache
    now = time.time() if now is None else now
    return [
        n
        for n, h in hosts.items()
        if not getattr(h, "paid", False)
        and (
            now - float((cache.get(n) or {}).get("at") or 0) > MAX_AGE
            or _opencode_unprobed(cache.get(n) or {})
        )
    ]


_REFRESH = {"thread": None, "tried": 0.0}


def refresh_stale_async(hosts: dict, log=print, call=remote.call) -> bool:
    """Refresh stale or pre-OpenCode entries off the dispatcher's hot path.

    Run at most one refresh at a time and one attempt per 10 minutes.
    """
    thread = _REFRESH["thread"]
    if thread is not None and thread.is_alive():
        return False
    if time.time() - _REFRESH["tried"] < 600:
        return False
    names = stale(hosts)
    if not names:
        return False
    _REFRESH["tried"] = time.time()

    def work():
        try:
            entries = check_machines({n: hosts[n] for n in names}, call)
            log(
                "capabilities refreshed: "
                + ", ".join(
                    f"{n} {'ok' if e.get('ok') else 'unreachable'}" for n, e in entries.items()
                )
            )
        except Exception as exc:  # never break the dispatcher
            log(f"capabilities refresh failed: {exc}")

    thread = threading.Thread(target=work, name="capabilities-refresh", daemon=True)
    _REFRESH["thread"] = thread
    thread.start()
    return True


# ---------------------------------------------------------------- latest versions


def _npm_latest(package: str) -> str:
    npm = shutil.which("npm")
    if not npm:
        return ""
    try:
        result = subprocess.run(
            [npm, "view", package, "version"],
            capture_output=True,
            text=True,
            timeout=40,
            stdin=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return (
        result.stdout.strip().splitlines()[-1].strip()
        if result.returncode == 0 and result.stdout.strip()
        else ""
    )


def _ai_sessions_latest() -> str:
    try:
        with urllib.request.urlopen(AI_SESSIONS_VERSION_URL, timeout=15) as response:
            text = response.read(4096).decode("utf-8", "replace")
    except OSError:
        return ""
    match = re.search(r'__version__\s*=\s*"([^"]+)"', text)
    return match.group(1) if match else ""


def _grok_latest() -> str:
    grok = shutil.which("grok")
    if not grok:
        return ""
    try:
        result = subprocess.run(
            [grok, "update", "--check", "--json"],
            capture_output=True,
            text=True,
            timeout=30,
            stdin=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        data = json.loads(result.stdout[result.stdout.find("{") :])
        return str(data.get("latestVersion") or "")
    except (OSError, subprocess.SubprocessError, ValueError):
        return ""


FETCHERS = {
    "claude": lambda: _npm_latest(NPM_PACKAGES["claude"]),
    "codex": lambda: _npm_latest(NPM_PACKAGES["codex"]),
    "opencode": lambda: _npm_latest(NPM_PACKAGES["opencode"]),
    "grok": _grok_latest,
    "ai-sessions": _ai_sessions_latest,
}


def latest_versions(force: bool = False, fetchers=None) -> dict:
    """Latest released versions per harness, looked up at most once a day."""
    cached = _read(latest_path())
    if not force and time.time() - float(cached.get("at") or 0) < LATEST_MAX_AGE:
        return cached
    fetchers = fetchers or FETCHERS
    with ThreadPoolExecutor(max_workers=len(fetchers)) as pool:
        futures = {name: pool.submit(fn) for name, fn in fetchers.items()}
        found = {name: (future.result() or "") for name, future in futures.items()}
    versions = {name: found.get(name) or cached.get(name, "") for name in fetchers}
    data = {"at": time.time(), **versions}
    _write(latest_path(), data)
    return data


def _parts(version: str) -> tuple:
    return tuple(int(p) for p in re.findall(r"\d+", version.split("+")[0])[:4])


def behind(version: str, latest: str) -> bool:
    return bool(version and latest) and _parts(version) < _parts(latest)


def latest_for(name: str, info: dict, latest: dict) -> str:
    return (info or {}).get("latest") or latest.get(name, "")


def _legacy_opencode(info: dict) -> bool:
    version = _parts(info.get("version") or "")
    return bool(version and version[0] < 2)


# ---------------------------------------------------------------- what a machine can do


def satisfied(entry: dict | None) -> frozenset | None:
    """Capabilities a cached probe allows for routing, or None for an unknown machine.

    A pre-OpenCode probe leaves that harness eligible until a refreshed check or
    the runner's preflight establishes whether it can run managed tasks.
    """
    if not entry or not entry.get("ok"):
        return None
    have = {"opencode"} if _opencode_unprobed(entry) else set()
    for name in HARNESSES:
        info = (entry.get("harnesses") or {}).get(name) or {}
        if name == "opencode" and _legacy_opencode(info):
            continue
        if info.get("installed") and info.get("signed_in") is not False:
            have.add(name)
    git = entry.get("git") or {}
    if git.get("read"):
        have.add("git")
    if git.get("push") == "yes":
        have.add("git-push")
    if entry.get("gpus"):
        have.add("gpu")
    for tool in ("uv", "node"):
        if (entry.get("versions") or {}).get(tool):
            have.add(tool)
    return frozenset(have)


def capability_map(names, cache: dict | None = None) -> dict[str, frozenset | None]:
    cache = load_cache() if cache is None else cache
    return {name: satisfied(cache.get(name)) for name in names}


def parse_needs(text: str | None) -> list[str]:
    needs = []
    for item in (text or "").replace(" ", ",").split(","):
        item = item.strip().lower()
        if not item:
            continue
        if item == "sessions":
            item = "ai-sessions"
        if item not in NEEDS:
            raise ValueError(f"unknown need {item!r}; use any of: {', '.join(NEEDS)}")
        if item not in needs:
            needs.append(item)
    return needs


def job_needs(
    declared: list[str], kind: str, clone: bool = False, *, task_harness: str = "claude"
) -> list[str]:
    """An agent task needs its selected harness and git to push its branch.
    A --clone command needs git. (--gpu is matched by the scheduler
    from machines.json, not from the check.)"""
    needs = list(declared)
    implied = [task_harness, "git", "git-push"] if kind == "task" else ["git"] if clone else []
    for item in implied:
        if item not in needs:
            needs.append(item)
    return needs


def why_missing(name: str, need: str, entry: dict | None) -> str:
    """A one-line reason and fix for one missing capability."""
    entry = entry or {}
    if need in HARNESSES:
        info = (entry.get("harnesses") or {}).get(need) or {}
        if not info.get("installed"):
            return f"{need} not installed (`cloudwork machines setup {name} --harness {need}`)"
        if need == "opencode" and _legacy_opencode(info):
            return (
                f"queued tasks require OpenCode 2 (found {info['version']}). "
                f"Run `cloudwork machines setup {name} --harness opencode`"
            )
        return f"{need} not signed in ({sign_in_step(name, need, entry)})"
    if need == "git-push":
        return f"git push not configured ({push_fix(name, entry)})"
    if need == "git":
        reason = (entry.get("git") or {}).get("read_reason") or "git missing"
        return f"cannot read GitHub with git: {reason}"
    if need == "gpu":
        return "no GPU"
    return f"{need} not installed"


def missing_needs(needs, entry: dict | None) -> list[str]:
    have = satisfied(entry)
    if have is None:
        return []
    return [need for need in needs if need not in have]


def sign_in_step(name: str, harness: str, entry: dict | None = None) -> str:
    where = "on this PC" if name == "local" else f"on {name} (ssh {name})"
    return {
        "claude": f"run `claude` once {where} and sign in, or `claude auth login`",
        "codex": f"run `codex login` {where}",
        "grok": f"run `grok login` {where}",
        "opencode": f"configure your model provider in OpenCode {where}",
    }.get(harness, "")


def push_fix(name: str, entry: dict | None) -> str:
    git = (entry or {}).get("git") or {}
    where = "on this PC" if name == "local" else f"on {name}"
    if not git.get("gh"):
        return f"install the GitHub CLI {where}, then run `gh auth login` and `gh auth setup-git`"
    if not git.get("gh_signed_in"):
        return f"run `gh auth login` and `gh auth setup-git` {where}"
    return f"run `gh auth setup-git` {where} (gh is signed in but git does not use it)"


def problems(name: str, entry: dict | None, latest: dict) -> list[str]:
    """Plain problem lines with the fix, for one machine."""
    if not entry:
        return [f"{name}: never checked (`cloudwork machines --check {name}`)"]
    if not entry.get("ok"):
        return [f"{name}: unreachable: {entry.get('error', '')[:200]}"]
    out = []
    missing = []
    for harness in HARNESSES:
        info = (entry.get("harnesses") or {}).get(harness) or {}
        if not info.get("installed"):
            if harness in DEFAULT_HARNESSES:
                missing.append(harness)
            continue
        newest = latest_for(harness, info, latest)
        if harness == "opencode" and _legacy_opencode(info):
            out.append(f"{name}: {why_missing(name, harness, entry)}")
        elif behind(info.get("version", ""), newest):
            out.append(
                f"{name}: {harness} {info.get('version')} is behind {newest} "
                f"(`cloudwork machines setup {name} --harness {harness}`)"
            )
        if harness != "ai-sessions" and info.get("signed_in") is False:
            out.append(f"{name}: {harness} not signed in: {sign_in_step(name, harness)}")
        elif harness in ("claude", "codex") and info.get("signed_in") is None:
            # grok has no sign-in check; the table's login? already says so.
            out.append(f"{name}: {harness} sign-in unknown: {sign_in_step(name, harness)}")
    if missing:
        out.append(
            f"{name}: not installed: {', '.join(missing)} "
            f"(`cloudwork machines setup {name} --harness {','.join(missing)}`)"
        )
    git = entry.get("git") or {}
    if not git.get("installed"):
        out.append(f"{name}: git not installed")
    else:
        if not git.get("read"):
            out.append(f"{name}: git cannot read GitHub: {git.get('read_reason', '')}")
        if git.get("push") != "yes":
            out.append(
                f"{name}: git push not configured ({git.get('push_reason', 'unknown')}): "
                f"{push_fix(name, entry)}"
            )
    free = (entry.get("disk") or {}).get("free_gb")
    if free is not None and free < 10:
        out.append(f"{name}: only {free:g} GB free on the job volume")
    return out


# ---------------------------------------------------------------- display


def _ago(seconds: float) -> str:
    seconds = max(0.0, seconds)
    if seconds < 90:
        return f"{seconds:.0f}s ago"
    if seconds < 5400:
        return f"{seconds / 60:.0f}m ago"
    if seconds < 2 * 86400:
        return f"{seconds / 3600:.0f}h ago"
    return f"{seconds / 86400:.0f}d ago"


def harness_cell(name: str, info: dict | None, latest: dict) -> str:
    info = info or {}
    if not info.get("installed"):
        return "-"
    text = info.get("version") or "?"
    if behind(info.get("version", ""), latest_for(name, info, latest)):
        text += " old"
    if name != "ai-sessions":
        signed = info.get("signed_in")
        text += "" if signed else (" no-login" if signed is False else " login?")
    return text


def _gb(mb) -> str:
    return f"{float(mb) / 1024:.0f}G" if mb else "-"


def row(name: str, entry: dict | None, latest: dict, now: float) -> dict:
    if not entry or not entry.get("ok"):
        state = "never checked" if not entry else "unreachable"
        return {"machine": name, "os": state, "checked": _ago(now - entry["at"]) if entry else "-"}
    git = entry.get("git") or {}
    gpu = entry.get("gpus") or []
    harnesses = entry.get("harnesses") or {}
    versions = entry.get("versions") or {}
    return {
        "machine": name,
        "os": entry.get("os_name", entry.get("os", "")),
        "cpus": str(entry.get("cpus", "")),
        "ram": _gb(entry.get("mem_total_mb")),
        "disk": f"{(entry.get('disk') or {}).get('free_gb', '?')}G",
        "gpu": ", ".join(
            f"{g['name'].replace('NVIDIA GeForce ', '')} {_gb(g.get('vram_mb'))}" for g in gpu
        )
        or "-",
        **{h: harness_cell(h, harnesses.get(h), latest) for h in HARNESSES},
        "git": f"{'read' if git.get('read') else 'NO-READ'}/{'push' if git.get('push') == 'yes' else 'NO-PUSH'}",
        "python": versions.get("python") or entry.get("runner_python", ""),
        "uv": versions.get("uv") or "-",
        "checked": _ago(now - entry["at"]),
    }


COLUMNS = (
    ("machine", "MACHINE"),
    ("os", "OS"),
    ("cpus", "CPU"),
    ("ram", "RAM"),
    ("disk", "DISK FREE"),
    ("gpu", "GPU"),
    ("claude", "CLAUDE"),
    ("codex", "CODEX"),
    ("grok", "GROK"),
    ("opencode", "OPENCODE"),
    ("ai-sessions", "AI-SESSIONS"),
    ("git", "GIT"),
    ("python", "PYTHON"),
    ("uv", "UV"),
    ("checked", "CHECKED"),
)


def table(entries: dict[str, dict | None], latest: dict, now: float | None = None) -> str:
    now = time.time() if now is None else now
    rows = [dict(COLUMNS)] + [row(name, entry, latest, now) for name, entry in entries.items()]
    widths = {key: max(len(str(r.get(key, ""))) for r in rows) for key, _ in COLUMNS}
    lines = [
        "  ".join(str(r.get(key, "")).ljust(widths[key]) for key, _ in COLUMNS).rstrip()
        for r in rows
    ]
    newest = ", ".join(f"{h} {latest[h]}" for h in HARNESSES if latest.get(h))
    legend = (
        "old = behind the latest release; no-login = not signed in; login? = sign-in unknown; "
        "- = not installed"
    )
    return "\n".join(lines + ["", f"latest: {newest or 'unknown'}", legend])


# ---------------------------------------------------------------- setup


def _venv_python(venv: str, os_name: str) -> str:
    if os_name == "windows":
        return venv.rstrip("\\/") + "\\Scripts\\python.exe"
    return venv.rstrip("/") + "/bin/python"


def plan_setup(name: str, entry: dict, latest: dict, wanted: list[str]) -> list[dict]:
    """One step per harness: {harness, action: skip|install|update|manual, why, argv?}."""
    os_name = entry.get("os", "linux")
    harnesses = entry.get("harnesses") or {}
    npm_present = bool((entry.get("versions") or {}).get("npm"))
    uv_present = bool((entry.get("versions") or {}).get("uv"))
    steps = []
    for harness in wanted:
        info = harnesses.get(harness) or {}
        newest = latest_for(harness, info, latest)
        step = {"harness": harness}
        if info.get("installed"):
            version, method, exe = info.get("version", ""), info.get("method", ""), info.get("path")
            if newest and version and not behind(version, newest):
                step.update(action="skip", why=f"{version} is the latest")
                steps.append(step)
                continue
            why = f"{version or '?'} -> {newest or 'latest'} ({method})"
            step.update(action="update", why=why)
            if harness in NPM_PACKAGES and method == "npm":
                step["argv"] = ["npm", "install", "-g", f"{NPM_PACKAGES[harness]}@latest"]
            elif harness in ("claude", "codex", "grok", "opencode"):
                step["argv"] = [exe, "update"]
            elif method == "venv" and info.get("venv"):
                py = _venv_python(info["venv"], os_name)
                step["argv"] = [
                    py,
                    "-m",
                    "pip",
                    "install",
                    "-q",
                    "--no-warn-script-location",
                    "--upgrade",
                    AI_SESSIONS_SPEC,
                ]
            elif method == "pipx":
                step["argv"] = ["pipx", "install", "--force", AI_SESSIONS_SPEC]
            elif method == "uv-tool":
                step["argv"] = ["uv", "tool", "install", "--force", AI_SESSIONS_SPEC]
            else:
                step.update(
                    action="manual",
                    why=f"{version} installed with pip into a shared Python; update it from "
                    "its checkout (`python -m pip install .`)",
                )
            steps.append(step)
            continue
        step["action"] = "install"
        if harness == "claude":
            step.update(why="native installer", argv=CLAUDE_INSTALL[os_name])
        elif harness in ("codex", "opencode"):
            if npm_present:
                step.update(
                    why="npm -g", argv=["npm", "install", "-g", f"{NPM_PACKAGES[harness]}@latest"]
                )
            else:
                step.update(action="manual", why="needs Node.js/npm, which is not installed")
        elif harness == "grok":
            if os_name == "linux":
                step.update(why="xAI installer (x.ai/cli/install.sh)", argv=GROK_INSTALL_LINUX)
            else:
                step.update(action="manual", why="grok documents no headless Windows installer")
        elif harness == "ai-sessions":
            if uv_present:
                step.update(why="uv tool", argv=["uv", "tool", "install", AI_SESSIONS_SPEC])
            elif os_name == "linux":
                venv = "$HOME/.local/share/ai-sessions-venv"
                step.update(
                    why="venv in ~/.local/share/ai-sessions-venv, linked into ~/.local/bin",
                    argv=[
                        "bash",
                        "-c",
                        f'python3 -m venv "{venv}" && "{venv}/bin/pip" install -q '
                        f'"{AI_SESSIONS_SPEC}" && mkdir -p "$HOME/.local/bin" && '
                        f'ln -sf "{venv}/bin/sessions" "$HOME/.local/bin/sessions"',
                    ],
                )
            else:
                venv = r"%LOCALAPPDATA%\Programs\ai-sessions"
                step.update(
                    why=r"venv in %LOCALAPPDATA%\Programs\ai-sessions",
                    argv=[
                        "cmd",
                        "/d",
                        "/c",
                        f'python -m venv "{venv}" && "{venv}\\Scripts\\python.exe" -m pip '
                        f'install -q "{AI_SESSIONS_SPEC}"',
                    ],
                )
        steps.append(step)
    return steps


def manual_steps(
    name: str, entry: dict | None, wanted: list[str], steps: list[dict] | None = None
) -> list[str]:
    """What the user must do by hand on the machine: sign-ins (including harnesses the
    setup ``steps`` are about to install) and git push access."""
    if not entry or not entry.get("ok"):
        return []
    out = []
    harnesses = entry.get("harnesses") or {}
    installing = {s["harness"] for s in steps or [] if s.get("action") == "install"}
    for harness in wanted:
        info = harnesses.get(harness) or {}
        if harness in ("ai-sessions", "opencode"):
            continue
        if info.get("installed") and not info.get("signed_in"):
            out.append(f"{name}: {sign_in_step(name, harness)}")
        elif not info.get("installed") and harness in installing:
            out.append(f"{name}: after setup installs {harness}: {sign_in_step(name, harness)}")
    if (entry.get("git") or {}).get("push") != "yes":
        out.append(f"{name}: {push_fix(name, entry)}")
    return out


def describe_step(step: dict, os_name: str = "linux") -> str:
    import shlex

    text = f"{step['harness']:12} {step['action']:8} {step['why']}"
    if step.get("argv"):
        join = subprocess.list2cmdline if os_name == "windows" else shlex.join
        text += "\n" + " " * 22 + "$ " + join(step["argv"])
    return text
