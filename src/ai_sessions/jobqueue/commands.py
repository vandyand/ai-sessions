"""cloudwork subcommands for the job queue: submit (start --where), queue, cancel, machines,
and the queue side of status, log and pull."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import uuid
from dataclasses import asdict

from . import dispatcher, identity, remote, store
from . import machines as machine_config
from .machines import format_mb, parse_size
from .scheduler import MAX_PRIORITY, MIN_PRIORITY


def _git_config(cwd: str, key: str) -> str:
    try:
        return subprocess.run(
            ["git", "config", key],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=20,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _start_dispatcher() -> None:
    if os.environ.get("AI_SESSIONS_QUEUE_NO_DISPATCHER") == "1":
        return
    try:
        dispatcher.ensure()
        dispatcher.wake()
    except Exception as exc:  # the job stays queued; the next start or queue retries
        print(f"warning: could not start the queue dispatcher: {exc}", file=sys.stderr)


def submit(args, task: str, github_remote, taken: set[str]) -> int:
    hosts = machine_config.load()
    where = args.where
    if where != "auto" and where not in hosts:
        raise SystemExit(
            f"unknown machine {where!r}; use auto, cloud or one of: {', '.join(hosts)} "
            "(cloudwork machines lists them)"
        )
    if bool(args.command) == bool(task):
        raise SystemExit('give exactly one of --command "..." or --task "..." (or --task-file)')
    session = identity.in_session()
    detected = identity.current_address() if session else ""
    handle, role = identity.handle_and_role(detected)
    allowed = identity.max_priority(session, role)
    if not MIN_PRIORITY <= args.priority <= MAX_PRIORITY:
        raise SystemExit(f"--priority must be {MIN_PRIORITY}-{MAX_PRIORITY}")
    if args.priority > allowed:
        raise SystemExit(
            f"--priority {args.priority} is reserved for the user and supervisor, manager or "
            f"desk sessions; this session may use at most {allowed}. Use --priority {allowed} "
            "or lower."
        )
    try:
        mem = parse_size(args.mem)
        vram = parse_size(args.vram)
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    if args.cpu <= 0 or mem <= 0 or args.minutes <= 0:
        raise SystemExit("--cpu, --mem and --minutes must be positive")
    if args.gpu and where not in ("auto", "local"):
        raise SystemExit("GPU jobs run only on local (the only GPU); use --where local or auto")
    job_id = args.name or f"j-{uuid.uuid4().hex[:6]}"
    existing = store.load().get(job_id)
    if job_id in taken or (existing and not (args.replace and existing.state in store.FINAL)):
        raise SystemExit(f"{job_id!r} already exists; pick another --name")
    cwd = os.path.abspath(args.cwd)
    repo = ""
    if task or args.clone:
        repo = github_remote(cwd)
        if not repo:
            raise SystemExit(
                "this needs the checkout's GitHub origin (agent tasks and --clone clone it on the "
                "target); run from the repo folder or pass --cwd"
            )
    job = store.Job(
        id=job_id,
        kind="task" if task else "command",
        created=time.time(),
        command=args.command or "",
        task=task or "",
        cwd=cwd,
        remote_cwd=args.remote_cwd or "",
        repo=repo,
        ref=args.ref or "",
        cpu=float(args.cpu),
        mem_mb=mem,
        minutes=float(args.minutes),
        gpu=int(args.gpu),
        vram_mb=vram,
        priority=int(args.priority),
        where=where,
        os=args.os or "",
        owner=args.owner or detected or None,
        owner_handle=handle,
        author_name=_git_config(cwd, "user.name"),
        author_email=_git_config(cwd, "user.email"),
    )
    with store.transaction() as jobs:
        jobs[job.id] = job
    _start_dispatcher()
    if args.json:
        print(json.dumps(asdict(job)))
    else:
        print(
            f"queued {job.id}: {job.kind} on {where}, {job.cpu:g} CPU, {format_mb(job.mem_mb)}, "
            f"{job.minutes:g} min, priority {job.priority}. `cloudwork queue` shows it."
        )
    return 0


# ---------------------------------------------------------------- display


def _clock(ts: float) -> str:
    return time.strftime("%I:%M %p", time.localtime(ts)).lstrip("0")


def _minutes(seconds: float) -> str:
    seconds = max(0.0, seconds)
    if seconds < 90:
        return f"{seconds:.0f}s"
    return f"{seconds / 60:.0f}m" if seconds < 5400 else f"{seconds / 3600:.1f}h"


def describe(job: store.Job, now: float) -> dict:
    if job.state in ("starting", "running") and job.started:
        elapsed = now - job.started
    else:
        elapsed = job.elapsed if job.elapsed is not None else 0
    eta = ""
    if job.state == "queued":
        if job.eta and job.eta - now > 60:
            eta = f"{job.eta_machine} in {_minutes(job.eta - now)} ({_clock(job.eta)})"
        elif job.eta:
            eta = f"{job.eta_machine} next"
        eta = (eta + " " if eta else "") + (f"- {job.waiting}" if job.waiting else "")
    elif job.state in store.FINAL:
        eta = job.reason or ("" if job.state == "done" else job.state)
    over = job.state == "running" and elapsed > job.minutes * 60
    return dict(
        id=job.id,
        owner=job.owner_handle or (job.owner or "user")[:18],
        machine=job.machine or job.where,
        state=job.state + (" (over estimate)" if over else ""),
        priority=(
            f"{job.priority}"
            + (
                f"->{job.effective_priority}"
                if job.state == "queued" and job.effective_priority > job.priority
                else ""
            )
        ),
        time=f"{_minutes(elapsed) if elapsed else '-'}/{job.minutes:g}m",
        note=eta.strip(),
    )


def cmd_queue(args) -> int:
    jobs = list(store.load().values())
    now = time.time()
    if any(job.state in store.ACTIVE for job in jobs):
        _start_dispatcher()
    if not args.all:
        jobs = [j for j in jobs if j.state in store.ACTIVE or now - (j.ended or j.created) < 86400]
    if args.owner:
        jobs = [j for j in jobs if args.owner in (j.owner, j.owner_handle)]
    jobs.sort(key=lambda j: (j.state not in store.ACTIVE, -j.priority, j.created))
    if args.json:
        print(json.dumps([asdict(j) for j in jobs], indent=2))
        return 0
    if not jobs:
        print("the queue is empty (cloudwork start --where auto --command ... adds a job)")
        return 0
    rows = [describe(j, now) for j in jobs]
    header = dict(
        id="ID",
        owner="OWNER",
        machine="MACHINE",
        state="STATE",
        priority="PRI",
        time="RAN/EST",
        note="ETA / RESULT",
    )
    print(
        "\n".join(
            f"{r['id']:16} {r['owner']:18} {r['machine']:10} {r['state']:18} {r['priority']:6} "
            f"{r['time']:10} {r['note']}"
            for r in [header, *rows]
        )
    )
    return 0


def _job(job_id: str) -> store.Job:
    job = store.load().get(job_id)
    if job is None:
        raise SystemExit(f"no queue job or cloud worker {job_id!r}")
    return job


def cmd_cancel(args, call=remote.call) -> int:
    job = _job(args.id)
    if job.state in store.FINAL:
        print(f"{job.id} already {job.state}")
        return 0
    if job.state == "queued":
        store.update(
            job.id, state="cancelled", reason="cancelled before it started", ended=time.time()
        )
        print(f"cancelled {job.id} (it had not started)")
        return 0
    store.update(job.id, cancel_requested=True)
    host = machine_config.load().get(job.machine)
    try:
        status = call(host, "cancel", {"id": job.id}) if host else {}
    except Exception as exc:
        print(f"asked the dispatcher to cancel {job.id} ({exc})")
        dispatcher.wake()
        return 0
    with store.transaction() as jobs:
        dispatcher.apply_status(jobs[job.id], status)
        state = jobs[job.id].state
    print(f"{job.id}: {state}")
    return 0


def cmd_machines(args, call=remote.call) -> int:
    hosts = machine_config.load()
    jobs = store.load().values()
    rows = []
    for name, host in hosts.items():
        spec = host.spec
        running = [j for j in jobs if j.machine == name and j.state in ("starting", "running")]
        reserved_cpu = sum(j.cpu for j in running)
        reserved_mem = sum(j.mem_mb for j in running)
        row = dict(
            name=name,
            os=spec.os,
            cpus=spec.cpus,
            mem_mb=spec.mem,
            gpus=spec.gpus,
            vram_mb=spec.vram,
            budget=spec.budget,
            usable_cpu=round(spec.cpus * spec.budget, 2),
            usable_mem_mb=round(spec.mem * spec.budget),
            reserved_cpu=reserved_cpu,
            reserved_mem_mb=reserved_mem,
            running=len(running),
            reach=" -> ".join(host.hops) or ("this PC" if host.local else " ".join(host.ssh)),
            note=host.note,
        )
        if not args.no_probe:
            try:
                probe = call(host, "probe", {}, timeout=60)
                room = dispatcher.headroom(spec, probe)
                row.update(
                    probe=probe,
                    headroom_cpu=room.cpu,
                    headroom_mem_mb=room.mem,
                    status=dispatcher.busy_text(spec, probe),
                )
                if spec.os == "linux" and not probe.get("root") and probe.get("linger") != "yes":
                    row["status"] += "; user linger is off (jobs stop at logout)"
            except Exception as exc:
                row.update(probe=None, status=f"unreachable: {exc}")
        rows.append(row)
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    for row in rows:
        gpu = f", {row['gpus']} GPU {format_mb(row['vram_mb'])}" if row["gpus"] else ""
        print(
            f"{row['name']} ({row['os']}, via {row['reach']}): {row['cpus']:g} CPU, "
            f"{format_mb(row['mem_mb'])}{gpu}; budget {row['budget']:g} = "
            f"{row['usable_cpu']:g} CPU / {format_mb(row['usable_mem_mb'])}; queue jobs hold "
            f"{row['reserved_cpu']:g} CPU / {format_mb(row['reserved_mem_mb'])} "
            f"({row['running']} running)"
        )
        if "status" in row:
            print(f"    {row['status']}")
    return 0


def refresh_job(job: store.Job, call=remote.call) -> store.Job:
    if job.state not in ("starting", "running") or not job.machine:
        return job
    host = machine_config.load().get(job.machine)
    if host is None:
        return job
    status = call(host, "status", {"ids": [job.id]}).get(job.id, {})
    with store.transaction() as jobs:
        dispatcher.apply_status(jobs[job.id], status)
        return jobs[job.id]


def show_status(job_id: str, as_json: bool) -> int:
    job = _job(job_id)
    try:
        job = refresh_job(job)
    except Exception as exc:
        print(f"{job.id}: status failed: {exc}", file=sys.stderr)
    if as_json:
        print(json.dumps([asdict(job)], indent=2))
        return 0
    row = describe(job, time.time())
    usage = ""
    if job.peak_mem_mb is not None or job.cpu_seconds is not None:
        usage = f" | peak {format_mb(job.peak_mem_mb)}, {job.cpu_seconds or 0:g} CPU-s"
    print(
        f"{job.id:16} {row['machine']:10} {row['state']:18} {row['time']:10} {row['note']}{usage}"
    )
    if job.summary:
        print(f"    {job.summary[:300]}")
    return 0


def show_log(job_id: str, call=remote.call) -> int:
    job = _job(job_id)
    if not job.machine:
        print(f"{job.id} has not started ({job.state}{': ' + job.waiting if job.waiting else ''})")
        return 0
    host = machine_config.load().get(job.machine)
    reply = call(host, "log", {"id": job.id, "tail": 200000})
    sys.stdout.write(reply.get("log", ""))
    if not reply.get("log", "").endswith("\n"):
        print()
    print(f"[{job.id} on {job.machine}: {job.state}; folder {reply.get('folder')}]")
    return 0


def pull(job_id: str) -> int:
    job = _job(job_id)
    if job.kind != "task":
        raise SystemExit(f"{job.id} is a --command job; it has no branch (cloudwork log {job.id})")
    branch = job.branch or f"job/{job.id}"
    result = subprocess.run(
        ["git", "fetch", "origin", f"{branch}:{branch}"],
        cwd=job.cwd,
        capture_output=True,
        text=True,
    )
    print((result.stdout + result.stderr).strip() or f"fetched {branch}")
    return result.returncode


def desk_rows(owners: set[str], now: float, days: float) -> list[dict]:
    """Queue jobs for the Desk's team activity, like cloud workers."""
    rows = []
    for job in store.load().values():
        if job.owner not in owners or now - job.created > days * 86400:
            continue
        where = job.machine or job.where
        state = job.state + (f" ({job.reason})" if job.reason and job.state != "done" else "")
        if job.state == "queued" and job.waiting:
            state += f" ({job.waiting})"
        rows.append(
            dict(
                name=job.id,
                harness="queue",
                label=f"queue job on {where}",
                state=state,
                summary=" ".join((job.summary or job.command or job.task).split())[:200],
                created=job.created,
                url="",
            )
        )
    return rows
