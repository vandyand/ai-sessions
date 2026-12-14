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

from . import alerts, dispatcher, identity, modal_provider, progress, providers, remote, store
from . import capabilities as caps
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
    try:
        from . import watchcmd

        watchcmd.ensure_local()
    except Exception as exc:  # enforcement is best effort; never block a submission
        print(f"warning: could not start the watchdog: {exc}", file=sys.stderr)


def _submitter(priority: int) -> tuple[str, str]:
    """(owner address, handle) of whoever submits, after checking the priority they may use."""
    session = identity.in_session()
    detected = identity.current_address() if session else ""
    handle, role = identity.handle_and_role(detected)
    allowed = identity.max_priority(session, role)
    if not MIN_PRIORITY <= priority <= MAX_PRIORITY:
        raise SystemExit(f"--priority must be {MIN_PRIORITY}-{MAX_PRIORITY}")
    if priority > allowed:
        raise SystemExit(
            f"--priority {priority} is reserved for the user and supervisor, manager or "
            f"desk sessions; this session may use at most {allowed}. Use --priority {allowed} "
            "or lower."
        )
    return detected, handle


def _alert_settings(args) -> dict:
    stall = float(getattr(args, "stall_min", alerts.DEFAULT_STALL_MIN))
    heartbeat = float(getattr(args, "heartbeat_min", 0.0))
    if stall < 0 or heartbeat < 0:
        raise SystemExit("--stall-min and --heartbeat-min must be 0 (off) or more minutes")
    return {"stall_min": stall, "heartbeat_min": heartbeat}


def _needs(args, kind: str, where: str, hosts: dict) -> list[str]:
    """The job's needs (declared plus implied by its kind), after failing fast when a pinned
    machine is known to lack one."""
    try:
        declared = caps.parse_needs(getattr(args, "needs", None))
    except ValueError as exc:
        raise SystemExit(f"--needs: {exc}") from None
    needs = caps.job_needs(
        declared,
        kind,
        clone=bool(getattr(args, "clone", False)),
        task_harness=getattr(args, "harness", None) or "claude",
    )
    if where != "auto" and needs:
        entry = caps.load_cache().get(where)
        missing = caps.missing_needs(needs, entry)
        if missing:
            age = time.time() - float(entry.get("at") or 0)
            reasons = "; ".join(caps.why_missing(where, need, entry) for need in missing)
            raise SystemExit(
                f"{where} cannot run this job: {reasons}. (Checked {caps._ago(age)}; "
                f"`cloudwork machines --check {where}` re-checks. Or use --where auto.)"
            )
    return needs


MAX_INPUT_MB = 512  # --input is for small inputs; bigger data belongs in the image or a bucket


def _input_size(path: str) -> int:
    if os.path.isfile(path):
        return os.path.getsize(path)
    total = 0
    for root, _dirs, files in os.walk(path):
        total += sum(os.path.getsize(os.path.join(root, f)) for f in files)
    return total


def paid_fields(args, kind: str, where: str, hosts: dict, cpu, mem, vram) -> tuple[dict, str]:
    """Job fields for paid providers (--gpu-type, --allow-paid, --max-usd, --input) after
    checking them, and a note for the queued line. A job pinned to a paid machine is
    priced now and refused when its worst case passes --max-usd or the machine's
    stop_at_usd."""
    choices = [t.strip() for t in (getattr(args, "gpu_type", None) or "").split(",") if t.strip()]
    gpu_type, fallback = (choices[0], choices[1:]) if choices else ("", [])
    gpu = 1 if gpu_type else int(getattr(args, "gpu", 0) or 0)
    allow = bool(getattr(args, "allow_paid", False))
    max_usd = float(getattr(args, "max_usd", None) or 0.0)
    inputs = [os.path.abspath(p) for p in getattr(args, "input", None) or []]
    named = next((h for h in hosts.values() if h.spec.alias and h.spec.alias == where), None)
    # --where colab: any pool; --where colab-a: the pool named colab alone
    pool = [named] if named else [h for h in hosts.values() if h.paid and h.kind == where]
    host = named or hosts.get(where) or (pool[0] if pool else None)
    if host is not None and host.paid and not pool:
        pool = [host]
    paid = [h for h in hosts.values() if h.paid]
    if max_usd < 0:
        raise SystemExit("--max-usd must be positive (US dollars)")
    offered = sorted({t for h in hosts.values() for t in h.spec.gpu_types})
    for each in choices:
        if each not in offered:
            raise SystemExit(
                f"--gpu-type {each}: no machine offers it; choose one of "
                f"{', '.join(offered) or '(none: add a paid provider to machines.json)'}"
            )
    if gpu and where not in ("auto", "local") and not (host and host.paid):
        raise SystemExit(
            "GPU jobs run only on local or a paid provider (--where colab or modal); use "
            "--where local, auto, colab or modal"
        )
    if inputs and not ((host and host.paid) or (where == "auto" and (allow or gpu))):
        raise SystemExit("--input is for paid providers: add --where modal (or --allow-paid)")
    for item in inputs:
        if not os.path.exists(item):
            raise SystemExit(f"--input {item}: not found")
    if inputs and sum(_input_size(i) for i in inputs) > MAX_INPUT_MB * 1024 * 1024:
        raise SystemExit(
            f"--input totals more than {MAX_INPUT_MB}M; put large data in the image "
            "(.cloudwork/modal_image.py) or fetch it inside the job"
        )
    if allow and not paid:
        raise SystemExit("--allow-paid: no paid provider in machines.json (see docs/JOB_QUEUE.md)")
    fields = dict(
        gpu=gpu,
        gpu_type=gpu_type,
        gpu_fallback=fallback,
        allow_paid=allow,
        max_usd=max_usd,
        inputs=inputs,
        project=os.path.basename(os.path.abspath(getattr(args, "cwd", None) or os.getcwd())),
    )
    if not (host and host.paid):
        return fields, ""
    if kind == "task":
        raise SystemExit(
            "agent tasks (--task) do not run on paid providers; use --command (with --clone)"
        )
    entry = host.entry
    limit = float(entry.get("max_minutes", 0) or 0)
    if limit and args.minutes > limit:
        raise SystemExit(f"--minutes {args.minutes:g} is over {where}'s max_minutes {limit:g}")
    provider = providers.module(host)
    quoted, refused = None, []
    for each in pool:  # a group (--where colab) is refused only when every pool refuses
        try:
            quoted = provider.quote(each.entry, cpu, mem, gpu, gpu_type, vram, args.minutes)
            break
        except ValueError as exc:
            refused.append(f"{each.name}: {exc}")
    if quoted is None:
        raise SystemExit("; ".join(refused)) from None
    cost, shown = quoted
    if max_usd and host.spec.currency == "usd" and cost["worst"] > max_usd:
        raise SystemExit(f"{where}: {shown}; that is over --max-usd {max_usd:g}")
    if inputs and host.kind == "colab":
        limit_mb = provider.MAX_INPUT_MB
        if sum(_input_size(i) for i in inputs) > limit_mb * 1024 * 1024:
            raise SystemExit(f"--input totals more than {limit_mb}M, too large for {where}")
    fields["cost_estimate"] = cost["worst"]
    fields["cost_unit"] = host.spec.currency
    return fields, shown


def submit(args, task: str, github_remote, taken: set[str]) -> int:
    hosts = machine_config.load()
    where = args.where
    if where != "auto" and where not in hosts and where not in paid_groups(hosts) | aliases(hosts):
        raise SystemExit(
            f"unknown machine {where!r}; use auto, cloud or one of: {', '.join(hosts)} "
            "(cloudwork machines lists them)"
        )
    if bool(args.command) == bool(task):
        raise SystemExit('give exactly one of --command "..." or --task "..." (or --task-file)')
    harness = getattr(args, "harness", None)
    model = getattr(args, "model", None)
    if harness and (not task or harness not in ("claude", "opencode")):
        raise SystemExit("--harness claude or opencode selects the agent for a queued --task")
    if model and harness != "opencode":
        raise SystemExit("--model selects a model for --harness opencode")
    detected, handle = _submitter(args.priority)
    try:
        mem = parse_size(args.mem)
        vram = parse_size(args.vram)
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    if args.cpu <= 0 or mem <= 0 or args.minutes <= 0:
        raise SystemExit("--cpu, --mem and --minutes must be positive")
    paid, cost_note = paid_fields(
        args, "task" if task else "command", where, hosts, args.cpu, mem, vram
    )
    watch = _alert_settings(args)
    needs = _needs(args, "task" if task else "command", where, hosts)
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
        task_harness=harness or "claude",
        task_model=model or "",
        cwd=cwd,
        remote_cwd=args.remote_cwd or "",
        repo=repo,
        ref=args.ref or "",
        cpu=float(args.cpu),
        mem_mb=mem,
        minutes=float(args.minutes),
        vram_mb=vram,
        priority=int(args.priority),
        where=where,
        os=args.os or "",
        owner=args.owner or detected or None,
        owner_handle=handle,
        author_name=_git_config(cwd, "user.name"),
        author_email=_git_config(cwd, "user.email"),
        needs=needs,
        **paid,
        **watch,
    )
    with store.transaction() as jobs:
        jobs[job.id] = job
    _start_dispatcher()
    if args.json:
        print(json.dumps(asdict(job)))
    else:
        print(
            f"queued {job.id}: {job.kind} on {where}, {job.cpu:g} CPU, {format_mb(job.mem_mb)}, "
            f"{job.minutes:g} min, priority {job.priority}"
            + (f", needs {','.join(job.needs)}" if job.needs else "")
            + (f"; {cost_note}" if cost_note else "")
            + ". `cloudwork queue` shows it."
        )
        if job.kind == "command" and job.minutes >= PROGRESS_TIP_MIN:
            print(PROGRESS_TIP, file=sys.stderr)
    return 0


PROGRESS_TIP_MIN = 10
PROGRESS_TIP = (
    "tip: have the job print lines like `PROGRESS 3/40 fitting models` (or `PROGRESS 35% ...`) "
    "as it goes; `cloudwork queue` then shows its step, ETA and whether it is moving."
)


# ---------------------------------------------------------------- display


def _clock(ts: float) -> str:
    return time.strftime("%I:%M %p", time.localtime(ts)).lstrip("0")


def _minutes(seconds: float) -> str:
    seconds = max(0.0, seconds)
    if seconds < 90:
        return f"{seconds:.0f}s"
    return f"{seconds / 60:.0f}m" if seconds < 5400 else f"{seconds / 3600:.1f}h"


def running_note(job: store.Job, now: float) -> str:
    """Progress, CPU use and output age for a running job, e.g.
    "12/40 fitting (3m ago, ~20m left) | 1.9 CPUs | output 10s ago"."""
    parts = [progress.note(job, now, _minutes)]
    if job.cpu_rate is not None:
        parts.append(f"{job.cpu_rate:.1f} CPUs")
    silent = alerts.silent_note(job, now)
    if silent:
        parts.append(silent)
    elif job.log_changed:
        parts.append(f"output {_minutes(now - job.log_changed)} ago")
    return " | ".join(part for part in parts if part)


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
    elif job.state == "running":
        eta = running_note(job, now)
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


def paid_summary(hosts: dict | None = None, fresh: bool = False) -> list[str]:
    """Lines on paid use this month, per provider (Modal: billing, ledger, running, stop;
    Colab: balance, units used, floor) and per project. ``fresh`` reads the provider (its
    own cache applies); otherwise only what is cached is shown."""
    hosts = machine_config.load() if hosts is None else hosts
    jobs = list(store.load().values())
    lines = []
    for name, host in hosts.items():
        if host.paid:
            lines += providers.module(host).summary(name, host.entry, jobs, fresh)
    return lines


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
    paid_lines = paid_summary() if any(j.machine in paid_names() for j in jobs) else []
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
    for line in paid_lines:
        print(line)
    return 0


def paid_groups(hosts: dict) -> set[str]:
    """Paid provider kinds (colab, modal): --where KIND means any machine of that kind."""
    return {h.kind for h in hosts.values() if h.paid}


def aliases(hosts: dict) -> set[str]:
    """Other names that pin one machine, such as colab-a for the pool named colab."""
    return {h.spec.alias for h in hosts.values() if h.spec.alias}


def paid_names() -> set[str]:
    try:
        return {n for n, h in machine_config.load().items() if h.paid}
    except (OSError, ValueError):
        return set()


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


def cmd_hold(args) -> int:
    if args.prefix:
        if len(args.prefix) < 3:
            raise SystemExit("cloudwork hold: give at least 3 characters of the job id prefix")
        store.set_hold(args.prefix, not args.release)
        if not args.release:
            dispatcher.wake()
    current = store.holds()
    if args.prefix:
        print(f"{'released' if args.release else 'holding'} {args.prefix}")
    if not current:
        print("no holds")
        return 0
    queued = [j for j in store.load().values() if j.state == "queued"]
    for prefix, at in sorted(current.items()):
        n = sum(1 for j in queued if j.id.startswith(prefix))
        since = time.strftime("%I:%M %p", time.localtime(at)).lstrip("0")
        print(f"held: {prefix}*  since {since}, {n} queued job(s) waiting")
    return 0


def _pick_hosts(names: list[str]) -> dict:
    hosts = machine_config.load()
    unknown = [n for n in names if n not in hosts]
    if unknown:
        raise SystemExit(
            f"unknown machine {', '.join(unknown)}; machines: {', '.join(hosts)} "
            "(defined in machines.json in the cloudwork folder)"
        )
    return {n: hosts[n] for n in names} if names else hosts


def cmd_check(args, hosts: dict, call=remote.call) -> int:
    """Check capabilities on the machines in parallel, cache them, print a table and problems."""
    entries = caps.check_machines(hosts, call)
    latest = caps.latest_versions()
    problems = {name: caps.problems(name, entry, latest) for name, entry in entries.items()}
    if args.json:
        print(json.dumps({"machines": entries, "latest": latest, "problems": problems}, indent=2))
        return 0
    print(caps.table(entries, latest))
    lines = [line for found in problems.values() for line in found]
    print("\nProblems:" if lines else "\nNo problems found.")
    for line in lines:
        print(f"  {line}")
    return 0


def _parse_harnesses(text: str | None) -> list[str]:
    wanted = []
    for item in (text or ",".join(caps.DEFAULT_HARNESSES)).split(","):
        item = item.strip().lower()
        item = "ai-sessions" if item == "sessions" else item
        if not item:
            continue
        if item not in caps.HARNESSES:
            raise SystemExit(f"--harness: unknown {item!r}; use {','.join(caps.HARNESSES)}")
        if item not in wanted:
            wanted.append(item)
    return wanted


def cmd_setup(args, names: list[str], call=remote.call) -> int:
    """Install or update harnesses on one machine, headless; never signs in."""
    if len(names) != 1:
        raise SystemExit("give one machine: cloudwork machines setup NAME [--harness ...]")
    name = names[0]
    host = _pick_hosts([name])[name]
    wanted = _parse_harnesses(args.harness)
    entry = caps.check_machines({name: host}, call)[name]
    if not entry.get("ok"):
        raise SystemExit(f"{name} is unreachable: {entry.get('error', '')[:300]}")
    latest = caps.latest_versions()
    steps = caps.plan_setup(name, entry, latest, wanted)
    runnable = [s for s in steps if s.get("argv") and s["action"] in ("install", "update")]
    report = {"machine": name, "dry_run": bool(args.dry_run), "plan": steps}
    if not args.json:
        print(f"{name}: setup plan{' (dry run: nothing will be changed)' if args.dry_run else ''}")
        for step in steps:
            print("  " + caps.describe_step(step, entry.get("os", "linux")))
    ok = True
    if runnable and not args.dry_run:
        payload = {
            "steps": [
                {"label": s["harness"], "argv": s["argv"], "timeout": SETUP_STEP_TIMEOUT}
                for s in runnable
            ],
            "keep_going": True,
        }
        reply = call(
            host,
            "exec",
            payload,
            timeout=SETUP_STEP_TIMEOUT * len(runnable) + 60,
            source=caps.source(),
        )
        report["results"] = reply.get("steps", [])
        for result in report["results"]:
            ok = ok and bool(result.get("ok"))
            if not args.json:
                state = "ok" if result.get("ok") else f"FAILED (exit {result.get('exit_code')})"
                print(f"  {result.get('label')}: {state}")
                if not result.get("ok") and result.get("tail"):
                    print("    " + result["tail"][-600:].replace("\n", "\n    "))
        entry = caps.check_machines({name: host}, call)[name]
        report["after"] = {h: (entry.get("harnesses") or {}).get(h) for h in wanted}
    elif not runnable and not args.json:
        print("  nothing to install or update")
    manual = caps.manual_steps(name, entry, wanted, steps)
    manual += [f"{name}: {s['harness']}: {s['why']}" for s in steps if s["action"] == "manual"]
    report["by_hand"] = manual
    if args.json:
        print(json.dumps(report, indent=2))
        return 0 if ok else 1
    if runnable and not args.dry_run:
        latest_row = caps.row(name, entry, latest, time.time())
        print("  now: " + ", ".join(f"{h} {latest_row.get(h, '-')}" for h in wanted))
    print("\nBy hand (setup never signs in):" if manual else "\nNothing to do by hand.")
    for line in manual:
        print(f"  {line}")
    return 0 if ok else 1


SETUP_STEP_TIMEOUT = 900  # seconds per install or update step


def cmd_machines(args, call=remote.call) -> int:
    names = list(getattr(args, "names", None) or [])
    if names and names[0] == "setup":
        return cmd_setup(args, names[1:], call)
    if getattr(args, "harness", None) or getattr(args, "dry_run", False):
        raise SystemExit("--harness and --dry-run belong to `cloudwork machines setup NAME`")
    hosts = _pick_hosts(names)
    if getattr(args, "check", False):
        return cmd_check(args, hosts, call)
    jobs = store.load().values()
    cache = caps.load_cache()
    rows = []
    for name, host in hosts.items():
        if host.paid:
            rows.append(_paid_row(name, host, jobs))
            continue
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
            ceiling=spec.ceiling,
            usable_cpu=round(spec.cpus * spec.budget, 2),
            usable_mem_mb=round(spec.mem * spec.budget),
            reserved_cpu=reserved_cpu,
            reserved_mem_mb=reserved_mem,
            running=len(running),
            reach=" -> ".join(host.hops) or ("this PC" if host.local else " ".join(host.ssh)),
            note=host.note,
            capabilities=sorted(caps.satisfied(cache.get(name)) or []),
            checked=(cache.get(name) or {}).get("at"),
        )
        if not args.no_probe:
            try:
                probe = call(host, "probe", {}, timeout=60)
                room = dispatcher.headroom(spec, probe, dispatcher.queue_use(running))
                row.update(
                    probe=probe,
                    headroom_cpu=round(max(0.0, room.cpu - reserved_cpu), 2),
                    headroom_mem_mb=round(max(0.0, room.mem - reserved_mem), 1),
                    status=dispatcher.busy_text(spec, probe, running),
                )
                if spec.os == "linux" and not probe.get("root") and probe.get("linger") != "yes":
                    row["status"] += "; user linger is off (jobs stop at logout)"
            except Exception as exc:
                row.update(probe=None, status=f"unreachable: {exc}")
        rows.append(row)
    if not names:
        for name, entry in machine_config.manual_entries().items():
            rows.append(
                dict(
                    name=name,
                    kind=entry.get("kind", "manual"),
                    manual=True,
                    plan=entry.get("plan", ""),
                    units=entry.get("units"),
                    note=entry.get("note", ""),
                )
            )
    if args.json:
        print(json.dumps(rows, indent=2, default=str))
        return 0
    for row in rows:
        if row.get("manual"):
            units = f", {row['units']:g} compute units" if row.get("units") is not None else ""
            print(
                f"{row['name']} ({row['kind']}, manual: {row['plan'] or 'by hand'}{units}): "
                "listed only, never scheduled; run notebooks there yourself"
            )
            continue
        if row.get("paid"):
            print(
                f"{row['name']} (paid provider, {row['kind']}): up to {row['max_concurrent']} jobs "
                f"at once, --minutes at most {row['max_minutes']:g} (hard stop at 1.5x); "
                f"{row['running']} running; used only with --where {row['name']} (or "
                f"--where {row['kind']}: any {row['kind']} pool), --allow-paid, or a GPU no "
                "free machine has"
            )
            print(f"    {row['rates']} (checked {row['rates_checked']})")
            host = hosts[row["name"]]
            for line in providers.module(host).summary(
                row["name"], host.entry, list(jobs), fresh=not args.no_probe
            ):
                print(f"    {line.strip()}")
            continue
        gpu = f", {row['gpus']} GPU {format_mb(row['vram_mb'])}" if row["gpus"] else ""
        print(
            f"{row['name']} ({row['os']}, via {row['reach']}): {row['cpus']:g} CPU, "
            f"{format_mb(row['mem_mb'])}{gpu}; budget {row['budget']:g} = "
            f"{row['usable_cpu']:g} CPU / {format_mb(row['usable_mem_mb'])}, ceiling "
            f"{row['ceiling']:g}; queue jobs hold "
            f"{row['reserved_cpu']:g} CPU / {format_mb(row['reserved_mem_mb'])} "
            f"({row['running']} running)"
        )
        if "status" in row:
            print(f"    {row['status']}")
        if row["checked"]:
            age = caps._ago(time.time() - float(row["checked"]))
            print(
                f"    capabilities (checked {age}): {', '.join(row['capabilities']) or 'none'}"
                f" (`cloudwork machines --check {row['name']}` for versions and problems)"
            )
        watch = (row.get("probe") or {}).get("watchdog") or {}
        if watch:
            mode = "caps, EXPERIMENTAL" if watch.get("cap") else "message-only"
            state = "on" if watch.get("running") else "not reporting"
            trees = watch.get("trees", [])
            print(
                f"    watchdog {state} ({mode}): {len(trees)} heavy tree(s) outside the queue"
                + (f", holding {dispatcher.watchdog_hold(row['probe']):g} CPU" if trees else "")
            )
            for tree in trees:
                from .watchcmd import describe_tree

                print("      " + describe_tree(tree))
    return 0


def _paid_row(name: str, host, jobs) -> dict:
    entry = host.entry
    provider = providers.module(host)
    running = [j for j in jobs if j.machine == name and j.state in ("starting", "running")]
    reserved = round(sum(float(j.cost_estimate or 0) for j in running), 4)
    row = dict(
        name=name,
        kind=host.kind,
        paid=True,
        currency=host.spec.currency,
        gpu_types=entry.get("gpu_types") or {},
        rates=provider.describe_rates(entry),
        rates_checked=entry.get("rates_checked", "unknown"),
        max_concurrent=int(entry.get("max_concurrent", 2)),
        max_minutes=float(entry.get("max_minutes", 0) or 0),
        running=len(running),
        by_project=provider.rollup(),
        note=host.note,
    )
    if host.kind == "colab":
        profile = provider.profile_of(entry)
        row.update(
            profile=profile,
            by_project=provider.rollup(pool=name),
            floor_units=float(entry.get("floor_units", 50)),
            reserved_units=reserved,
            ledger_units=provider.ledger_total(modal_provider._month(), name),
            balance=provider._read(provider._usage_path(profile)).get("balance"),
        )
    else:
        row.update(
            stop_at_usd=float(entry.get("stop_at_usd", 25)),
            reserved_usd=reserved,
            ledger_usd=provider.ledger_total(modal_provider._month()),
        )
    return row


def refresh_job(job: store.Job, call=remote.call) -> store.Job:
    if job.state not in ("starting", "running") or not job.machine:
        return job
    host = machine_config.load().get(job.machine)
    if host is None:
        return job
    status = call(host, "status", {"ids": [job.id]}).get(job.id, {})
    if status.get("retry") == "allocation":
        # The dispatcher or foreground run owns allocation retries. Recording the
        # provider's attempt as a final job state here would prevent the retry.
        return store.load().get(job.id, job)
    with store.transaction() as jobs:
        dispatcher.apply_status(jobs[job.id], status)
        if jobs[job.id].state == "running":
            alerts.observe(jobs[job.id], status, time.time())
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
        if job.state == "running" and job.progress:
            state += f" ({progress.note(job, now, _minutes)})"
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


# ---------------------------------------------------------------- cloudwork run

RUN_CPU, RUN_MEM, RUN_MINUTES = 2.0, "4G", 30.0
POLL = 1.0  # seconds between looks at the queue while waiting to start


def _shell_join(argv: list[str], os_name: str) -> str:
    import shlex

    return subprocess.list2cmdline(argv) if os_name == "windows" else shlex.join(argv)


def run_spec(argv: list[str]) -> tuple[list[str], str]:
    """(argv to run without a shell, display/shell command). One argument that holds spaces
    and is not a file is a shell command line ("python a.py | tee out.txt")."""
    if argv and argv[0] == "--":
        argv = argv[1:]
    if not argv:
        raise SystemExit(
            "give the command after --, like: cloudwork run --cpu 2 --mem 4G -- python train.py"
        )
    if len(argv) == 1 and " " in argv[0].strip() and not os.path.exists(argv[0]):
        return [], argv[0]
    local_os = "windows" if os.name == "nt" else "linux"
    return list(argv), _shell_join(argv, local_os)


def _run_payload(job: store.Job, host) -> dict:
    payload = dispatcher.launch_payload(job, host)
    if not host.local:  # the remote's own shell and environment; the job folder unless told
        payload["argv"] = []
        if job.argv:
            payload["command"] = _shell_join(job.argv, host.spec.os)
        payload["cwd"] = job.remote_cwd or ""
    return payload


def _eta_text(job: store.Job) -> str:
    if job.eta and job.eta - time.time() > 60:
        return (
            f"; ETA {_clock(job.eta)} on {job.eta_machine} (in {_minutes(job.eta - time.time())})"
        )
    if job.eta:
        return f"; next on {job.eta_machine}"
    return ""


def _say_retry(job: store.Job) -> None:
    print(f"cloudwork run: {job.id}: {job.waiting}", file=sys.stderr, flush=True)
    dispatcher.wake()


def _finish_run(job_id: str, status: dict) -> store.Job:
    """Record the end of a `cloudwork run` job; a Colab allocation failure instead puts it
    back in the queue (state "queued") when another pool or GPU type is left to try."""
    with store.transaction() as jobs:
        job = jobs[job_id]
        if status.get("retry") and job.state == "queued":
            return job  # the dispatcher saw the failure first and requeued it
        if dispatcher.retry_allocation(job, machine_config.load(), status):
            return job
        dispatcher.apply_status(job, status)
        job.notified_state = job.state  # the caller saw the end; no message needed
    if job.state in store.FINAL:
        try:
            store.record_history(job)
        except OSError:
            pass
    return job


def _fail_run(job_id: str, reason: str) -> store.Job:
    """Mark a `cloudwork run` job failed (never leave it "starting", which holds its name)."""
    with store.transaction() as jobs:
        job = jobs[job_id]
        if job.state not in store.FINAL:
            job.state, job.reason, job.ended = "failed", reason[:500], time.time()
            job.notified_state = job.state
    try:
        store.record_history(job)
    except OSError:
        pass
    return job


def _cancel_run(job_id: str, launched_on, call) -> None:
    with store.transaction() as jobs:
        job = jobs.get(job_id)
        if job is None or job.state in store.FINAL:
            return
        if launched_on is None:
            job.state, job.reason, job.ended = "cancelled", "cancelled (Ctrl+C)", time.time()
            job.notified_state = job.state
            return
        job.cancel_requested = True
    try:
        status = call(launched_on, "cancel", {"id": job_id}, timeout=60)
    except Exception as exc:
        print(f"cloudwork run: could not cancel {job_id} yet ({exc}); the dispatcher will")
        dispatcher.wake()
        return
    _finish_run(job_id, status)


def exit_code(job: store.Job) -> int:
    if job.state == "done":
        return 0
    if job.state == "cancelled":
        return 130
    if isinstance(job.exit_code, int) and job.exit_code != 0:
        return job.exit_code
    return 1


def cmd_run(args, call=remote.call, stream=remote.stream, sleep=time.sleep, out=None) -> int:
    """Queue a command, wait for its turn, run it and stream its output; exit with its code."""
    out = out or sys.stdout.buffer
    argv, command = run_spec(list(args.argv))
    hosts = machine_config.load()
    where = args.where
    if where != "auto" and where not in hosts and where not in paid_groups(hosts) | aliases(hosts):
        raise SystemExit(f"unknown machine {where!r}; use auto or one of: {', '.join(hosts)}")
    detected, handle = _submitter(args.priority)
    try:
        mem, vram = parse_size(args.mem), parse_size(args.vram)
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    if args.cpu <= 0 or mem <= 0 or args.minutes <= 0:
        raise SystemExit("--cpu, --mem and --minutes must be positive")
    paid, cost_note = paid_fields(args, "command", where, hosts, args.cpu, mem, vram)
    if cost_note:
        print(f"cloudwork run: {cost_note}", file=sys.stderr, flush=True)
    watch = _alert_settings(args)
    needs = _needs(args, "command", where, hosts)
    job_id = args.name or f"r-{uuid.uuid4().hex[:6]}"
    cwd = os.getcwd()
    job = store.Job(
        id=job_id,
        kind="command",
        created=time.time(),
        command=command,
        argv=argv,
        cwd=cwd,
        remote_cwd=args.remote_cwd or "",
        cpu=float(args.cpu),
        mem_mb=mem,
        minutes=float(args.minutes),
        vram_mb=vram,
        priority=int(args.priority),
        where=where,
        owner=detected or None,
        owner_handle=handle,
        client_launch=True,
        needs=needs,
        **paid,
        **watch,
    )
    with store.transaction() as jobs:
        existing = jobs.get(job_id)
        if existing and existing.state not in store.FINAL:
            raise SystemExit(f"{job_id!r} is still {existing.state}; pick another --name")
        jobs[job_id] = job
    _start_dispatcher()
    launched_on = None
    try:
        while True:  # an allocation failure on Colab puts the job back in the queue
            said = ""
            while True:
                job = store.load()[job_id]
                if job.state in store.FINAL:
                    print(f"cloudwork run: {job_id} {job.state}: {job.reason}", file=sys.stderr)
                    return exit_code(job)
                if job.state == "queued":
                    if job.waiting and not said:
                        said = job.waiting
                        print(
                            f"cloudwork run: {job_id} waits in the queue: {job.waiting}"
                            f"{_eta_text(job)}. Ctrl+C cancels.",
                            file=sys.stderr,
                            flush=True,
                        )
                    sleep(POLL)
                    continue
                break  # starting: our turn
            try:
                # Reload: machines.json may have gained a machine (a new Colab pool) while we
                # waited, and the dispatcher may have picked it. Paid machines are answered
                # through their provider by remote.call / remote.stream.
                host = machine_config.load().get(job.machine) or hosts.get(job.machine)
                if host is None:
                    raise RuntimeError(f"machine {job.machine!r} is not in machines.json")
                status = call(host, "launch", _run_payload(job, host), timeout=180)
            except KeyboardInterrupt:
                raise
            except Exception as exc:
                job = _fail_run(job_id, f"launch on {job.machine} failed: {exc}")
                print(f"cloudwork run: {job_id} {job.state}: {job.reason}", file=sys.stderr)
                return exit_code(job)
            launched_on = host
            with store.transaction() as jobs:
                dispatcher.apply_status(jobs[job_id], status)
                jobs[job_id].started = time.time()
            if status.get("state") in store.FINAL:
                job = _finish_run(job_id, status)
                if job.state == "queued":
                    launched_on = None
                    _say_retry(job)
                    continue
                print(f"cloudwork run: {job_id} {job.state}: {job.reason}", file=sys.stderr)
                return exit_code(job)
            final = {}
            try:
                for kind, data in stream(host, "follow", {"id": job_id}):
                    if kind == "out":
                        out.write(data)
                        out.flush()
                    else:
                        final = data
            except KeyboardInterrupt:
                raise
            except Exception as exc:
                # The job was launched and the dispatcher keeps tracking it; say how to follow.
                print(
                    f"cloudwork run: lost the output stream of {job_id} on {host.name} ({exc}); "
                    f"it keeps running: cloudwork log {job_id}, cloudwork cancel {job_id}",
                    file=sys.stderr,
                )
                dispatcher.wake()
                return 1
            job = _finish_run(job_id, final)
            if job.state == "queued":
                launched_on = None
                _say_retry(job)
                continue
            if job.state != "done":
                detail = f" ({job.reason})" if job.reason else ""
                print(f"cloudwork run: {job_id} {job.state}{detail}", file=sys.stderr)
            return exit_code(job)
    except KeyboardInterrupt:
        _cancel_run(job_id, launched_on, call)
        print(f"\ncloudwork run: cancelled {job_id}", file=sys.stderr)
        return 130
