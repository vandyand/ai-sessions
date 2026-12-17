"""Managed AISE client for the pinned inference relay worker launcher."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from .launch_backends import remember
from .model import Session
from .paths import HOME

RELAY_REVISION = "bf59ebc895cff4370f695550cdf916952f59c1ee"
WORKER_DIGEST = "5c6e845ef9af648dcd992ca6531f91820451bd30fcc9cffac4e6733ac0166da8"
AISE_REPO = HOME / "ai-sessions"
PROJECT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,40}")
BASE_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./-]{0,100}")
SANDBOX_ENV = re.compile(r"[A-Za-z0-9_-]{1,40}")
ADDRESS = re.compile(r"[A-Za-z0-9_.-]{1,40}:[A-Za-z0-9_.-]{1,80}")
IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,96}")
WAIT_NOTICE_SECONDS = 15
METADATA_LIMIT = 16_384
PROGRESS_PHASES = {
    "checking",
    "waiting",
    "waiting_for_generation",
    "starting",
    "waiting_for_gpu",
    "gateway_starting",
    "leasing",
    "ready",
}
GONE_RELEASE_ERRORS = ("generation_mismatch", "not_ready")


@dataclass(frozen=True)
class WorkerRuntime:
    script: Path
    state: Path
    worktrees: Path
    sessions: Path


def _git(repo, *args):
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    try:
        return subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
            env=env,
        )
    except subprocess.TimeoutExpired as error:
        raise ValueError(f"Git validation timed out for {repo}.") from error


def worker_runtime():
    if os.name != "nt":
        raise ValueError("Sandboxed Qwen4 workers require native Windows.")
    endpoint = Path(os.environ.get("AI_SESSIONS_QWEN4_WORKER_RELAY", ""))
    if not endpoint.is_absolute() or endpoint.name != "endpoint-v2":
        raise ValueError("Set AI_SESSIONS_QWEN4_WORKER_RELAY to the pinned endpoint-v2 directory.")
    endpoint = endpoint.resolve(strict=True)
    script = endpoint / "qwen4_worker.py"
    runtime_paths = ("endpoint-v2", "bench-v2", "measurement-v11")
    result = _git(
        endpoint.parent, "diff", "--quiet", "--no-ext-diff", RELAY_REVISION, "--", *runtime_paths
    )
    if result.returncode or (
        hashlib.sha256(script.read_bytes().replace(b"\r\n", b"\n")).hexdigest() != WORKER_DIGEST
    ):
        raise ValueError(
            f"Qwen4 worker requires an unchanged relay checkout at {RELAY_REVISION[:7]}."
        )
    sessions = shutil.which("sessions.exe")
    if not sessions or not Path(sessions).is_file():
        raise ValueError("Could not resolve the native Sessions executable.")
    state = Path(os.environ.get("ENDPOINT2_HOME") or endpoint / "state")
    if not state.is_absolute():
        raise ValueError("ENDPOINT2_HOME must be absolute for the Qwen4 worker.")
    return WorkerRuntime(
        script, state.resolve(), (HOME / "qwen4-worktrees").resolve(), Path(sessions).resolve()
    )


def registered_repo(project, base_ref):
    from .handles_cli import project_folders
    from .launch_backends import is_client_folder

    roots = set()
    for folder in project_folders(project):
        path = Path(folder)
        if not path.is_absolute() or str(path).startswith("\\") or not path.is_dir():
            continue
        repo = path.resolve(strict=True)
        if path != repo:
            continue
        result = _git(repo, "rev-parse", "--show-toplevel")
        if result.returncode == 0 and Path(result.stdout.strip()).resolve() == repo:
            roots.add(repo)
    if len(roots) != 1:
        raise ValueError("Register exactly one local Git checkout root for this Qwen4 project.")
    repo = roots.pop()
    if is_client_folder(repo):
        raise ValueError("Sandboxed Qwen4 workers cannot be launched in a client repository.")
    if _git(repo, "rev-parse", "--verify", f"{base_ref}^{{commit}}").returncode:
        raise ValueError(f"The registered Qwen4 checkout has no commit for {base_ref}.")
    return repo


def project_args(project, repo, base_ref, sandbox_env):
    name = "ai-sessions" if repo == AISE_REPO.resolve() else str(project["handle"])
    if not PROJECT_NAME.fullmatch(name) or (name == "ai-sessions" and repo != AISE_REPO.resolve()):
        raise ValueError("This project handle cannot be used as a Qwen4 relay project name.")
    command = ["--project", name, "--project-path", str(repo), "--base-ref", base_ref, "--no-fetch"]
    # The pinned relay selects aisessions for AISE and no venv for other projects.
    if sandbox_env is not None:
        command += ["--sandbox-env", sandbox_env]
    return command


def supervisor_address(project, selected):
    from .handles import HandleStore
    from .messaging.cli import reachable
    from .references import native_key

    store = HandleStore()
    pattern = re.compile(re.escape(project["handle"]) + r"-sup-[1-9][0-9]*", re.IGNORECASE)
    choices = {
        handle.lower() for handle in store.display_handles().values() if pattern.fullmatch(handle)
    }
    if selected:
        choices.intersection_update({selected.lower()})
    if len(choices) != 1:
        raise ValueError("Choose one registered project supervisor with --supervisor HANDLE.")
    key = store.current_key(choices.pop())
    if key is None:
        raise ValueError("The selected project supervisor has no canonical session.")
    address = f"{key.tool}:{key.session_id}"
    rows = [
        row
        for row in reachable(enrich=False)
        if (row.get("tool"), row.get("session_id")) == (key.tool, key.session_id)
    ]
    if (
        not ADDRESS.fullmatch(address)
        or len(rows) != 1
        or native_key(key.tool, key.session_id, rows[0].get("home")) != key
    ):
        raise ValueError(
            "The project supervisor needs one unambiguous, live native messaging address."
        )
    return address


def _child_env(runtime, state):
    keys = {
        "APPDATA",
        "LOCALAPPDATA",
        "USERPROFILE",
        "HOME",
        "PATH",
        "SYSTEMROOT",
        "SYSTEMDRIVE",
        "WINDIR",
        "COMSPEC",
        "PATHEXT",
        "TEMP",
        "TMP",
        "NUMBER_OF_PROCESSORS",
        "PROCESSOR_ARCHITECTURE",
    }
    env = {key: os.environ[key] for key in os.environ if key.upper() in keys}
    env.update(
        ENDPOINT2_HOME=str(state),
        QWEN4_WORKTREES=str(runtime.worktrees),
        PYTHONDONTWRITEBYTECODE="1",
    )
    return env


def _same_path(value, expected):
    return isinstance(value, str) and Path(value) == expected and expected.resolve() == expected


def _metadata(path, project_name, repo, address, slug, root, previous):
    try:
        with path.open("rb") as file:
            raw = file.read(METADATA_LIMIT + 1)
    except FileNotFoundError:
        return None
    if len(raw) > METADATA_LIMIT:
        raise ValueError("The Qwen4 launcher reported oversized metadata.")
    data = json.loads(raw)
    if (
        not isinstance(data, dict)
        or type(data.get("schema")) is not int
        or data["schema"] != 1
        or data.get("project") != project_name
        or data.get("slug") != slug
    ):
        raise ValueError("The Qwen4 launcher reported metadata for a different worker.")
    state = data.get("state")
    if state == "refused":
        error = data.get("error")
        if not isinstance(error, str) or not IDENTIFIER.fullmatch(error):
            raise ValueError("The Qwen4 launcher reported an invalid refusal.")
        return {"state": state, "error": error}
    if (
        data.get("address") != address
        or data.get("session_id") != address.split(":")[1]
        or not _same_path(data.get("cwd"), root)
    ):
        raise ValueError("The Qwen4 launcher reported metadata for a different worker.")
    if state == "waiting_for_endpoint":
        phase = data.get("phase")
        elapsed = data.get("elapsed")
        return {
            "state": state,
            "phase": phase if isinstance(phase, str) and phase in PROGRESS_PHASES else "waiting",
            "elapsed": elapsed
            if type(elapsed) in (int, float) and 0 <= elapsed <= 86_400 and math.isfinite(elapsed)
            else None,
        }
    if (
        state not in ("starting", "running", "exited", "failed")
        or not _same_path(data.get("project_path"), repo)
        or not all(
            isinstance(data.get(key), str) and IDENTIFIER.fullmatch(data[key])
            for key in ("lease_id", "generation")
        )
    ):
        raise ValueError("The Qwen4 launcher reported invalid lease metadata.")
    proof = data.get("resumed_on_new_generation")
    if previous is None:
        valid = data.get("resumed_from") is None and proof is None
    else:
        expected = None
        if data["generation"] != previous["generation"]:
            expected = {
                "from_generation": previous["generation"],
                "from_lease": previous["lease_id"],
                "to_generation": data["generation"],
            }
        valid = (
            data.get("resumed_from") == previous["lease_id"]
            and data["lease_id"] != previous["lease_id"]
            and proof == expected
        )
    if not valid:
        raise ValueError("The Qwen4 launcher did not prove the requested lease transition.")
    return {
        key: data.get(key)
        for key in (
            "child_pid",
            "generation",
            "lease_id",
            "released",
            "release_error",
            "state",
        )
    }


def _verify_resume_ledger(base, root, previous):
    # The relay needs the pool base so it can read old ledgers and route to any
    # ready member if the original generation has gone away.
    matches = 0
    if not root.is_dir() or root.resolve() != root or base.resolve() != base:
        raise ValueError("The Qwen4 resume ledger or worktree path is no longer canonical.")
    candidates = [base, *(path for path in base.glob("pool-*") if path.name[5:].isdigit())]
    for home in candidates:
        if home.resolve() != home:
            raise ValueError("A Qwen4 pool ledger member redirects outside its canonical path.")
        ledger = home / "leases.jsonl"
        if ledger.resolve() != ledger:
            raise ValueError("A Qwen4 pool ledger redirects outside its canonical path.")
        try:
            with ledger.open(encoding="utf8") as entries:
                for line in entries:
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(row, dict):
                        raise ValueError("A Qwen4 pool ledger contains an invalid record.")
                    if row.get("lease_id") != previous["lease_id"]:
                        continue
                    if row.get("generation") != previous["generation"] or not _same_path(
                        row.get("root"), root
                    ):
                        raise ValueError("The Qwen4 resume ledger does not match the prior lease.")
                    matches += 1
        except FileNotFoundError:
            continue
    if matches != 1:
        raise ValueError("The Qwen4 resume ledger must contain exactly one matching prior lease.")


def record_backend(tool, sid):
    remember(tool, sid, {"backend": "qwen4", "model": "qwen4"})


def run(
    tool, project, executable, *, supervisor=None, ensure=False, base_ref=None, sandbox_env=None
):
    from . import new_session

    base_ref = "origin/main" if base_ref is None else base_ref
    if not BASE_REF.fullmatch(base_ref) or ".." in base_ref or base_ref.endswith(("/", ".lock")):
        raise ValueError("--base-ref needs a valid local Git ref or branch.")
    if sandbox_env is not None and not SANDBOX_ENV.fullmatch(sandbox_env):
        raise ValueError("--sandbox-env needs a valid sandbox environment name.")
    repo = registered_repo(project, base_ref)
    repo_args = project_args(project, repo, base_ref, sandbox_env)
    project_name = repo_args[1]
    executable = Path(executable).resolve(strict=True)
    if not executable.is_file():
        raise ValueError("The native Qwen4 harness executable is unavailable.")
    peer = supervisor_address(project, supervisor)
    runtime = worker_runtime()
    sid = str(uuid.uuid4())
    address = f"{tool}:{sid}"
    slug = f"aise-wrk-{sid}"
    root = runtime.worktrees / slug
    launch_key = f"launch-{uuid.uuid4().hex}"
    item = Session(tool, sid, "Qwen4 worker", str(root), 0, 0, "", False, "")
    record_backend(tool, sid)
    print(f"sessions: Qwen4 worker {address}; waiting for the relay launcher.", file=sys.stderr)
    previous = None
    with tempfile.TemporaryDirectory(prefix="ais-qwen4-worker-") as folder:
        while True:
            path = Path(folder) / "worker.json"
            path.unlink(missing_ok=True)
            command = [
                sys.executable,
                "-B",
                "-E",
                str(runtime.script),
                "run",
                *repo_args,
                "--slug",
                slug,
                "--address",
                address,
                "--meta-file",
                str(path),
                "--allowed-to",
                peer,
                "--sessions-bin",
                str(runtime.sessions),
                "--claude-exe",
                str(executable),
            ]
            env = _child_env(runtime, runtime.state)
            if previous:
                _verify_resume_ledger(runtime.state, root, previous)
                command += ["--resume-lease", previous["lease_id"]]
            elif ensure:
                command.append("--ensure")
                env["ENDPOINT2_MINUTES"] = "180"
            command += ["--", "--resume" if previous else "--session-id", sid]
            process = subprocess.Popen(command, cwd=repo, env=env)
            pid = None
            running = None
            reported_phase = None
            notice = time.monotonic() + WAIT_NOTICE_SECONDS
            tracking_error = None
            while True:
                try:
                    if pid is None and tracking_error is None:
                        meta = _metadata(path, project_name, repo, address, slug, root, previous)
                        if meta and meta["state"] == "waiting_for_endpoint":
                            phase = meta["phase"]
                            if reported_phase is None or (
                                phase != reported_phase and time.monotonic() >= notice
                            ):
                                elapsed = meta["elapsed"]
                                suffix = f" ({elapsed:.1f}s elapsed)" if elapsed is not None else ""
                                print(f"sessions: Qwen4 endpoint {phase}{suffix}.", file=sys.stderr)
                                reported_phase = phase
                                notice = time.monotonic() + WAIT_NOTICE_SECONDS
                        if meta and meta["state"] == "running":
                            candidate = meta["child_pid"]
                            if type(candidate) is int and candidate > 0:
                                started = new_session._started(candidate)
                                if started:
                                    new_session._remember(
                                        item, tool, candidate, started, "", launch_key
                                    )
                                    pid = candidate
                                    running = meta
                    if pid is None and tracking_error is None and time.monotonic() >= notice:
                        print(
                            f"sessions: still waiting for Qwen4 worker {address} to start.",
                            file=sys.stderr,
                        )
                        notice = time.monotonic() + WAIT_NOTICE_SECONDS
                    code = process.wait(timeout=0.25)
                    break
                except subprocess.TimeoutExpired:
                    continue
                except KeyboardInterrupt:
                    continue  # Relay launcher receives the console event and releases its lease.
                except (OSError, ValueError) as error:
                    tracking_error = error
                    print(f"sessions: {error} Waiting for relay lease cleanup.", file=sys.stderr)
            requested = new_session._closed(pid) if pid is not None else None
            if tracking_error is not None:
                raise tracking_error
            final = _metadata(path, project_name, repo, address, slug, root, previous)
            if final and final["state"] == "refused":
                if running or code == 0:
                    raise ValueError("The Qwen4 launcher reported an inconsistent refusal.")
                print(f"sessions: Qwen4 endpoint refused ({final['error']}).", file=sys.stderr)
                return code
            if final and final["state"] == "waiting_for_endpoint":
                raise ValueError("The Qwen4 launcher exited while waiting for an endpoint.")
            if running and (
                not final
                or any(
                    final[key] != running[key] for key in ("generation", "lease_id", "child_pid")
                )
            ):
                raise ValueError("The Qwen4 launcher changed identity before exit.")
            if requested:
                raise ValueError("Restart the Qwen4 worker without a harness override.")
            gone_on_restart = (
                requested == ""
                and running is not None
                and final["state"] == "exited"
                and final["released"] is False
                and final["release_error"] in GONE_RELEASE_ERRORS
            )
            if final and final["released"] is not True and not gone_on_restart:
                raise ValueError("The Qwen4 worker lease was not confirmed released.")
            if requested is None:
                if code == 0 and (not final or final["state"] != "exited"):
                    raise ValueError("The Qwen4 launcher exited without final worker metadata.")
                return code
            if not final or final["state"] != "exited":
                raise ValueError("The previous Qwen4 worker did not report an orderly exit.")
            previous = final
