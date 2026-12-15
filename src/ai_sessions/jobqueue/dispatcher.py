"""The queue dispatcher: a hidden, single-instance loop on this PC.

Every ~30 seconds (sooner when ``cloudwork start`` or ``cancel`` pokes it) it
reads each machine's running jobs over SSH, measures free CPU and memory on
machines that could take waiting work, asks the scheduler what may start, and
starts it. The same status read carries each running job's log size and last
lines, from which ``alerts`` sends the owner stall, heartbeat and overdue
messages. It exits after 15 idle minutes with nothing queued or running;
``cloudwork start`` and ``cloudwork queue`` start it again. Its log is
``dispatcher.log`` in the cloudwork folder.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import traceback
from pathlib import Path

from .. import __version__
from ..cloudwork import store as cloud_store
from . import alerts, progress, providers, remote, scheduler, store
from . import capabilities as capability_cache
from . import machines as machine_config

INTERVAL = 30.0
HINT_PROBE_SECONDS = 300.0  # how often a pinned job's other machines are measured, for hints
IDLE_EXIT = 15 * 60
CLIENT_LAUNCH_TIMEOUT = 120.0
SSH_PROBE_TIMEOUT = 30.0


def folder() -> Path:
    return cloud_store.store_dir()


def aging_minutes() -> float:
    try:
        return float(os.environ.get("AI_SESSIONS_QUEUE_AGING_MINUTES", ""))
    except ValueError:
        return scheduler.DEFAULT_AGING_MINUTES


def _sched_job(job: store.Job) -> scheduler.Job:
    return scheduler.Job(
        id=job.id,
        need=scheduler.Res(job.cpu, job.mem_mb, job.gpu, job.vram_mb),
        minutes=job.minutes,
        priority=job.priority,
        submitted=job.created,
        where=job.where,
        os=job.os,
        machine=job.machine,
        started=job.started,
        needs=tuple(job.needs or ()),
        gpu_type=job.gpu_type,
        allow_paid=job.allow_paid,
        max_usd=float(job.max_usd or 0.0),
        project=providers.cap_project(job.owner_handle, job.project),
        avoid=tuple(job.avoid or ()),
    )


def send_owner(owner: str | None, text: str) -> None:
    """Message a job's owner session (best effort, hidden, with a timeout).

    ``AI_SESSIONS_QUEUE_NOTIFY_FILE=PATH`` is a dry run: each message is appended to PATH
    as a JSON line instead of being sent. ``AI_SESSIONS_QUEUE_NOTIFY=0`` sends nothing.
    """
    if not owner:
        return
    dry_run = os.environ.get("AI_SESSIONS_QUEUE_NOTIFY_FILE")
    if dry_run:
        with open(dry_run, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"at": time.time(), "to": owner, "text": text}) + "\n")
        return
    if os.environ.get("AI_SESSIONS_QUEUE_NOTIFY", "1") == "0":
        return
    sessions = shutil.which("sessions") or "sessions"
    subprocess.run(
        [sessions, "send", owner, "--from", owner, "--message", text],
        capture_output=True,
        text=True,
        timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _alert(job: store.Job, text: str) -> None:
    send_owner(job.owner, text)


def _notify(job: store.Job) -> None:
    """Tell the submitting session once that its job ended (best effort)."""
    text = (
        f"cloudwork: queue job {job.id} on {job.machine} is {job.state.upper()}"
        + (f" ({job.reason})" if job.reason else "")
        + (f". {job.summary[:300]}" if job.summary else "")
        + f" | next: cloudwork log {job.id}"
        + (f" / cloudwork pull {job.id}" if job.kind == "task" else "")
    )
    send_owner(job.owner, text)


def launch_payload(record: store.Job, host) -> dict:
    """What the runner's launch operation needs for one job."""
    return dict(
        id=record.id,
        kind=record.kind,
        command=record.command,
        argv=list(record.argv or []),
        task=record.task,
        task_harness=record.task_harness,
        task_model=record.task_model,
        cwd=record.remote_cwd or (record.cwd if host.local and not record.repo else ""),
        repo=record.repo,
        ref=record.ref,
        cpu=record.cpu,
        mem_mb=record.mem_mb,
        minutes=record.minutes,
        author_name=record.author_name,
        author_email=record.author_email,
        gpu=record.gpu,
        gpu_type=record.gpu_type,
        vram_mb=record.vram_mb,
        inputs=list(record.inputs or []),
        project=providers.cap_project(record.owner_handle, record.project),
        owner=record.owner or "",
    )


def cuebook_token(record: store.Job) -> str:
    """The space token (``<writer key>.<space id>``) of the job's project, or "" when it
    has no Cuebook space or the vault is unavailable. Never logged or stored."""
    try:
        from ..cuebook import binding, vault

        project = binding.project_for_folder(record.cwd) if record.cwd else None
        if project is None and record.owner_handle:
            stem = record.owner_handle.split("-", 1)[0]
            project = binding.project_named(stem)
        found = binding.binding_for(project)
        if not found:
            return ""
        values = vault.get_many([found["writer"], found["space_id"]])
        return values[found["writer"]] + "." + values[found["space_id"]]
    except Exception:  # noqa: BLE001 - a job without Cuebook still runs
        return ""


def apply_status(job: store.Job, status: dict, now: float | None = None) -> None:
    now = time.time() if now is None else now
    if (
        job.state == "starting"
        and status.get("state") == "lost"
        and status.get("reason") == "no job folder on this machine"
    ):
        # Read while the dispatcher is still starting it: its folder may not exist yet.
        # The start itself reports a failure; this read is no evidence of one.
        return
    for key in (
        "reason",
        "exit_code",
        "summary",
        "branch",
        "pushed",
        "peak_mem_mb",
        "app_id",
        "cost_estimate",
        "cost_actual",
    ):
        if key in status and status[key] is not None:
            setattr(job, key, status[key])
    seconds = status.get("cpu_seconds")
    if seconds is not None:
        span = now - job.cpu_read_at if job.cpu_read_at else 0.0
        if job.cpu_seconds is not None and span >= 1:
            job.cpu_rate = round(max(0.0, float(seconds) - float(job.cpu_seconds)) / span, 2)
        job.cpu_read_at = now
    for key in ("cpu_seconds", "elapsed", "folder"):
        if status.get(key) is not None:
            setattr(job, key, status[key])
    progress.update(job, status, now)
    state = status.get("state") or job.state
    if state in store.FINAL:
        job.ended = job.ended or time.time()
    job.state = state


ALLOC_RETRIES = 6  # allocation failures one job may retry elsewhere
ALLOC_BACKOFF = 300.0  # seconds before retrying when every pool refused (x attempt number)


def retry_allocation(job: store.Job, hosts: dict, status: dict) -> bool:
    """Requeue a paid job its pool could not allocate (nothing ran): first on another pool
    of the same provider (unless --where pinned it to this pool), then with its next
    --gpu-type choice, then on the same pools after a wait. False when it is out of
    options; the job then fails with the reason, naming the pools it tried."""
    if status.get("retry") != "allocation" or job.state not in ("starting", "running"):
        return False
    host = hosts.get(job.machine)
    group = host.spec.group if host else ""
    tried = [*job.avoid, job.machine]
    if not group or job.alloc_retries >= ALLOC_RETRIES:
        job.avoid = tried
        return False
    # --where NAME (not the provider group, which is also a pool name) stays on that pool
    pinned = job.where != group and job.where in (job.machine, host and host.spec.alias)
    others = [
        h.name
        for h in hosts.values()
        if h.spec.group == group and h.name not in tried and not pinned
    ]
    note = f"{status.get('reason') or 'no runtime'} on {job.machine}; "
    if others:
        job.avoid = tried
        note += f"trying {' or '.join(others)}"
    elif job.gpu_fallback:
        job.gpu_type, job.gpu_fallback = job.gpu_fallback[0], list(job.gpu_fallback[1:])
        job.avoid = []
        note += f"trying {job.gpu_type}"
    elif job.alloc_retries < ALLOC_RETRIES:
        # Every pool refused (a usage or capacity limit, often temporary): wait, then
        # try them all again.
        wait = ALLOC_BACKOFF * (job.alloc_retries + 1)
        job.avoid = []
        job.retry_after = time.time() + wait
        refused = job.machine if pinned else "every pool"
        note += f"{refused} refused; trying again in {wait / 60:g} minutes"
    else:
        job.avoid = tried
        return False
    job.state, job.machine, job.started, job.ended = "queued", "", 0.0, 0.0
    job.reason, job.exit_code, job.app_id = "", None, ""
    job.cost_estimate = job.cost_actual = None
    job.waiting = note
    job.alloc_retries += 1
    return True


def queue_use(jobs) -> scheduler.Res:
    """What running queue jobs on one machine measurably use now, within their
    reservations: CPU from the rate of their CPU seconds between status reads, memory from
    their peak. Unknown counts as 0, so their use stays in the outside load (careful)."""
    cpu = mem = 0.0
    for job in jobs:
        cpu += min(float(job.cpu_rate or 0.0), float(job.cpu))
        mem += min(float(job.peak_mem_mb or 0.0), float(job.mem_mb))
    return scheduler.Res(round(cpu, 2), round(mem, 1))


def load_of(spec: scheduler.Machine, probe: dict, used: scheduler.Res | None = None) -> dict:
    """The machine's measured use against its ceiling. ``used`` is what running queue jobs
    measurably use (queue_use); it comes off the measured load so those jobs count once,
    at their reservation, in the scheduler. CPU load includes what flagged heavy trees
    hold beyond their current use (watchdog_hold)."""
    used = used or scheduler.Res()
    cpus = float(probe.get("cpus") or spec.cpus)
    load = max(0.0, cpus - float(probe.get("cpu_free", 0))) + watchdog_hold(probe)
    total = float(probe.get("mem_total_mb") or spec.mem)
    mem_used = max(0.0, total - float(probe.get("mem_free_mb", 0)))
    return dict(
        cpus=cpus,
        load=round(load, 2),
        outside_cpu=round(max(0.0, load - min(used.cpu, load)), 2),
        ceiling_cpu=round(cpus * spec.ceiling, 2),
        mem_total=total,
        mem_used=round(mem_used, 1),
        outside_mem=round(max(0.0, mem_used - min(used.mem, mem_used)), 1),
        ceiling_mem=round(total * spec.ceiling, 1),
    )


def headroom(
    spec: scheduler.Machine, probe: dict, used: scheduler.Res | None = None
) -> scheduler.Res:
    """Room under the machine's ceiling for queue work: ceiling x capacity minus the load
    outside the queue (by anyone else). The scheduler takes running queue jobs'
    reservations off it and keeps their sum within the budget."""
    info = load_of(spec, probe, used)
    return scheduler.Res(
        round(max(0.0, info["ceiling_cpu"] - info["outside_cpu"]), 2),
        round(max(0.0, info["ceiling_mem"] - info["outside_mem"]), 1),
    )


def watchdog_hold(probe: dict) -> float:
    """CPUs that heavy work outside the queue holds beyond what the load shows right now.

    The measured load already includes such a tree's current use; a tree the
    watchdog tracks also holds its sustained use (or its cap) through a quiet
    moment, so the scheduler does not fill the machine in a lull."""
    hold = 0.0
    for tree in (probe.get("watchdog") or {}).get("trees", []):
        if tree.get("state") != "flagged":
            continue
        sustained = float(tree.get("cap_cpu") if tree.get("capped") else tree.get("avg_cpu") or 0)
        hold += max(0.0, sustained - float(tree.get("cpu_now") or 0))
    return round(hold, 2)


def top_text(probe: dict, limit: int = 5) -> str:
    """'top: WSL 3.5, System 3.3, ...' from the probe's consumers, or ''."""
    from .watchdog import describe_consumers

    rows = probe.get("consumers") or []
    return f"top: {describe_consumers(rows, limit)}" if rows else ""


def _queue_text(jobs) -> str:
    jobs = list(jobs)
    if not jobs:
        return "queue jobs 0"
    return f"queue jobs {len(jobs)} ({sum(j.cpu for j in jobs):g} CPUs reserved)"


def busy_text(spec: scheduler.Machine, probe: dict, jobs=()) -> str:
    """One machine's measured use against its ceiling and budget (``cloudwork machines``)."""
    jobs = list(jobs)
    info = load_of(spec, probe, queue_use(jobs))
    reserved = sum(j.cpu for j in jobs)
    room = max(
        0.0,
        min(
            info["ceiling_cpu"] - info["outside_cpu"] - reserved,
            spec.cpus * spec.budget - reserved,
        ),
    )
    top = top_text(probe)
    return (
        f"{info['load']:.1f}/{info['cpus']:g} CPUs in use, "
        f"{info['mem_used'] / 1024:.1f}/{info['mem_total'] / 1024:.1f}G memory "
        f"(ceiling {spec.ceiling:g} = {info['ceiling_cpu']:g} CPUs); "
        f"{room:.1f} CPU free for queue jobs now" + (f"; {top}" if top else "")
    )


def busy_reason(name: str, spec: scheduler.Machine, probe: dict, need, jobs=()) -> str:
    """Why a job waits on a machine's measured load, naming the load: 'local busy:
    25.6/32 CPUs in use (ceiling 27.2); top: WSL 3.5, System 3.3, ...; queue jobs 0'."""
    jobs = list(jobs)
    info = load_of(spec, probe, queue_use(jobs))
    reserved_cpu = sum(j.cpu for j in jobs)
    reserved_mem = sum(j.mem_mb for j in jobs)
    cpu_room = info["ceiling_cpu"] - info["outside_cpu"] - reserved_cpu
    mem_room = info["ceiling_mem"] - info["outside_mem"] - reserved_mem
    queue = _queue_text(jobs)
    # A controller (scheduler.LIGHT_CPU) is never held by CPU, so name its memory.
    light = 0 < need.cpu <= scheduler.LIGHT_CPU + 1e-9 and not need.gpu
    if (need.cpu > cpu_room + 1e-9 and not light) or need.mem <= mem_room + 1e-9:
        shown = info["outside_cpu"] + reserved_cpu
        top = top_text(probe)
        return (
            f"{name} busy: {shown:.1f}/{info['cpus']:g} CPUs in use "
            f"(ceiling {info['ceiling_cpu']:g}, job needs {need.cpu:g})"
            + (f"; {top}" if top else "")
            + f"; {queue}"
        )
    shown = (info["outside_mem"] + reserved_mem) / 1024
    return (
        f"{name} busy: {shown:.1f}/{info['mem_total'] / 1024:.1f}G memory in use "
        f"(ceiling {info['ceiling_mem'] / 1024:.1f}G, job needs {need.mem / 1024:.1f}G); {queue}"
    )


def measure(hosts, call=remote.call, running=None) -> tuple[dict, dict]:
    """(room under the ceiling as a Res or None, raw probe or error) per machine.
    ``running`` maps a machine to its running queue jobs (store.Job)."""
    measured, probes = {}, {}
    running = running or {}
    for name, host in hosts.items():
        try:
            timeout = 60 if host.local or host.paid else SSH_PROBE_TIMEOUT
            probe = call(host, "probe", {}, timeout=timeout)
            measured[name] = headroom(host.spec, probe, queue_use(running.get(name, [])))
            probes[name] = probe
        except Exception as exc:
            measured[name] = None
            probes[name] = {"error": str(exc)}
    return measured, probes


def _loads_path() -> Path:
    return folder() / "loads.json"


def read_loads() -> dict:
    """The last load sample per machine: when, room under the ceiling, top consumers."""
    try:
        return json.loads(_loads_path().read_text(encoding="utf-8")) or {}
    except (OSError, ValueError):
        return {}


def save_loads(measured: dict, probes: dict, now: float) -> dict:
    loads = read_loads()
    for name, room in measured.items():
        probe = probes.get(name) or {}
        if room is None or "error" in probe:
            continue
        loads[name] = dict(
            at=now,
            room=[room.cpu, room.mem],
            cpus=probe.get("cpus"),
            cpu_free=probe.get("cpu_free"),
            consumers=probe.get("consumers") or [],
        )
    try:
        _loads_path().write_text(json.dumps(loads), encoding="utf-8")
    except OSError:
        pass
    return loads


def paid_gates(hosts, waiting, running, now: float, log=print) -> tuple[dict, dict]:
    """(gates, costs) for the scheduler: each paid machine's spend room and each waiting
    job's worst-case cost there. Billing is read only when a waiting job might go there."""
    gates, costs = {}, {}
    for name, host in hosts.items():
        if not host.paid:
            continue
        maybe = [
            j
            for j in waiting
            if j.where in (name, host.kind, host.spec.alias or name)
            or (j.where in ("", "auto") and (j.allow_paid or j.gpu))
        ]
        if not maybe:
            continue
        provider = providers.module(host)
        costs[name] = {}
        for job in maybe:
            try:
                costs[name][job.id] = provider.job_estimate(host.entry, job)[1]["worst"]
            except ValueError:
                continue
        worst = 0.0
        for job in running:
            if job.machine != name:
                continue
            if job.cost_estimate is None:
                try:
                    job.cost_estimate = provider.job_estimate(host.entry, job)[1]["worst"]
                except ValueError:
                    job.cost_estimate = 0.0
            worst += float(job.cost_estimate)
        gates[name] = provider.gate(host.entry, round(worst, 4), now, log)
    return gates, costs


def paid_rates(hosts, waiting, running) -> dict[str, dict[str, float]]:
    """Paid machine -> job id -> spend per hour there, for machines with a per-hour limit
    (Colab ``max_units_hour``). A job the provider cannot price is left out."""
    out: dict[str, dict[str, float]] = {}
    for name, host in hosts.items():
        if not host.paid or (host.kind != "colab" and not getattr(host.spec, "max_rate", 0)):
            continue
        provider = providers.module(host)
        out[name] = {}
        for job in [*waiting, *running]:
            if job in running and job.machine != name:
                continue
            try:
                out[name][job.id] = float(provider.job_estimate(host.entry, job)[1]["hourly"])
            except (ValueError, KeyError, AttributeError):
                continue
    return out


def sweep_paid(hosts, jobs: dict, now: float, log=print) -> list[dict]:
    """Each paid machine's teardown sweep; returns the alerts it raised ({"job", "text"}:
    a Colab session still listed after repeated stops, or unnamed server assignments)."""
    raised: list[dict] = []
    for host in hosts.values():
        if host.paid:
            try:
                provider = providers.module(host)
                if host.kind == "colab":
                    provider.sweep(host.entry, jobs, now, log, alerts=raised, pool=host.name)
                else:
                    provider.sweep(host.entry, jobs, now, log)
                provider.settle(host.entry, now)
            except Exception as exc:  # never break the pass
                log(f"{host.name}: sweep failed: {exc}")
    return raised


def raise_paid_alerts(raised: list[dict], jobs: dict, now: float, alert, log=print) -> None:
    """Record and send paid-provider alerts: to the job's owner when there is a job, else
    to the log and history.jsonl only (no owner to tell)."""
    for item in raised:
        job = jobs.get(item.get("job") or "")
        text = item["text"]
        log(text)
        if job is None:
            try:
                with open(folder() / "history.jsonl", "a", encoding="utf-8") as handle:
                    line = dict(event="alert", id="", kind="paid", text=text, at=now)
                    handle.write(json.dumps(line) + "\n")
            except OSError:
                pass
            continue
        try:
            store.record_alert(job, "paid", text, now)
        except OSError:
            pass
        try:
            alert(job, text)
        except Exception as exc:
            log(f"{job.id}: paid alert failed: {exc}")


_WATCHDOG_TRIED: dict[str, float] = {}


def ensure_watchdogs(hosts, probes, call=remote.call, log=print) -> None:
    """Start the watchdog on remote machines that enable it in machines.json and whose
    probe shows it is not running; at most once per 10 minutes per machine."""
    from . import watchcmd

    for name, probe in probes.items():
        host = hosts.get(name)
        if host is None or host.local or "error" in probe or not watchcmd.enabled(host):
            continue
        if (probe.get("watchdog") or {}).get("running"):
            continue
        if time.time() - _WATCHDOG_TRIED.get(name, 0) < 600:
            continue
        _WATCHDOG_TRIED[name] = time.time()
        try:
            result = watchcmd.start_on(host, call)
            log(f"{name}: watchdog {'started' if result.get('running') else 'did not start'}")
        except Exception as exc:
            log(f"{name}: watchdog start failed: {exc}")


def tick(
    now=None,
    call=remote.call,
    hosts=None,
    notify=_notify,
    log=print,
    alert=_alert,
    refresh=None,
    capabilities=None,
) -> dict:
    """One pass: refresh running jobs (and send their progress alerts), then start whatever
    the scheduler allows.

    ``capabilities`` (machine -> capability names or None) defaults to the cached machine
    checks; ``refresh(hosts, log)`` is called when jobs wait, to renew entries older than
    24 hours off the hot path (the loop passes capabilities.refresh_stale_async)."""
    now = time.time() if now is None else now
    hosts = machine_config.load() if hosts is None else hosts
    ssh_call = call

    def call(host, op, payload, **kwargs):  # paid providers are answered on this PC
        if host.paid:
            return providers.module(host).call(host, op, payload, **kwargs)
        return ssh_call(host, op, payload, **kwargs)

    jobs = store.load()
    # 1. Cancel and refresh started jobs, per machine.
    by_machine: dict[str, list[store.Job]] = {}
    updates: dict[str, dict] = {}
    for job in jobs.values():
        if job.client_launch and job.state == "starting":
            # `cloudwork run` launches this one itself; it only times out if that never happens.
            if time.time() - (job.started or job.created) > CLIENT_LAUNCH_TIMEOUT:
                updates[job.id] = {
                    "state": "lost",
                    "reason": "the waiting cloudwork run did not launch it",
                }
            continue
        if job.state in ("starting", "running") and job.machine:
            by_machine.setdefault(job.machine, []).append(job)
    for name, started in by_machine.items():
        host = hosts.get(name)
        if host is None:
            for job in started:
                updates[job.id] = {"state": "lost", "reason": f"machine {name} was removed"}
            continue
        try:
            for job in started:
                if job.cancel_requested:
                    updates[job.id] = call(host, "cancel", {"id": job.id})
            ids = [job.id for job in started if job.id not in updates]
            if ids:
                updates.update(call(host, "status", {"ids": ids}))
        except Exception as exc:
            log(f"{name}: status failed: {exc}")
    finished, alerting, leaks = [], [], []
    unit = alerts.minute()
    with store.transaction() as current:
        for job_id, status in updates.items():
            job = current.get(job_id)
            if job is None or job.state in store.FINAL:
                continue
            if retry_allocation(job, hosts, status):
                log(f"{job.id}: {job.waiting}")
                continue
            apply_status(job, status)
            if job.state in store.FINAL and len(job.avoid) > 1:
                job.reason += f" (tried {', '.join(job.avoid)})"
            if job.state in store.FINAL:
                finished.append(job)
                if status.get("leak"):
                    leaks.append({"job": job.id, "text": status["leak"]})
                continue
            if alerts.observe(job, status, now):
                alerting.append((job, "resumed", ""))
            alerting += [(job, kind, text) for kind, text in alerts.due(job, status, now, unit)]
        for job in current.values():
            if job.state == "queued" and job.cancel_requested:
                job.state, job.reason, job.ended = (
                    "cancelled",
                    "cancelled before it started",
                    time.time(),
                )
                finished.append(job)
        jobs = dict(current)
    for job in finished:
        try:
            store.record_history(job)
        except OSError:
            pass
        if job.notified_state != job.state:
            try:
                notify(job)
            except Exception as exc:
                log(f"{job.id}: notify failed: {exc}")
            store.update(job.id, notified_state=job.state)
    for job, kind, text in alerting:
        try:
            store.record_alert(job, kind, text or alerts.RESUMED, now)
        except OSError:
            pass
        if not text:  # output resumed: recorded and re-armed, no message
            continue
        try:
            alert(job, text)
        except Exception as exc:
            log(f"{job.id}: {kind} alert failed: {exc}")
    leaks += sweep_paid(hosts, jobs, now, log)
    raise_paid_alerts(leaks, jobs, now, alert, log)
    # 2. Schedule.
    held = store.holds()
    held_notes: dict[str, str] = {}
    waiting = []
    for j in jobs.values():
        if j.state != "queued" or j.cancel_requested or j.retry_after > now:
            continue
        prefix = store.held_by(j.id, held) if held else ""
        if prefix:
            held_notes[j.id] = f"held (cloudwork hold --release {prefix})"
            continue
        waiting.append(j)
    if any(jobs[i].waiting != note for i, note in held_notes.items()):
        with store.transaction() as current:
            for job_id, note in held_notes.items():
                if job_id in current and current[job_id].state == "queued":
                    current[job_id].waiting = note
                    current[job_id].eta, current[job_id].eta_machine = 0.0, ""
    running = [j for j in jobs.values() if j.state in ("starting", "running")]
    result = {
        "started": [],
        "probes": {},
        "alerts": [(j.id, kind) for j, kind, text in alerting if text],
    }
    if not waiting:
        return result
    # Measure only machines some waiting job may use: a `--where local` job need not wait
    # for SSH round trips to every other machine.
    wanted = {
        name
        for name in hosts
        if any(
            job.where in ("", "auto", name, hosts[name].kind, hosts[name].spec.alias or name)
            for job in waiting
        )
    }
    loads = read_loads()
    if any(job.where not in ("", "auto") for job in waiting):
        # A pinned job may be told another machine could start it now: measure the rest,
        # at most every HINT_PROBE_SECONDS, from the same probe call.
        wanted |= {
            name
            for name in hosts
            if now - float((loads.get(name) or {}).get("at") or 0) > HINT_PROBE_SECONDS
        }
    if capabilities is None:
        capabilities = capability_cache.capability_map(hosts)
    if refresh is not None and any(job.needs for job in waiting):
        try:
            refresh(hosts, log)
        except Exception as exc:
            log(f"capabilities refresh failed: {exc}")
    on_machine: dict[str, list[store.Job]] = {}
    for job in running:
        on_machine.setdefault(job.machine, []).append(job)
    measured, probes = measure({n: h for n, h in hosts.items() if n in wanted}, call, on_machine)
    for name in hosts:
        measured.setdefault(name, None)
    result["probes"] = probes
    loads = save_loads(measured, probes, now)
    recent = {
        name: scheduler.Res(*entry["room"])
        for name, entry in loads.items()
        if now - float(entry.get("at") or 0) <= 2 * HINT_PROBE_SECONDS and entry.get("room")
    }
    ensure_watchdogs(hosts, probes, ssh_call, log)
    gates, costs = paid_gates(hosts, waiting, running, now, log)
    caps = {}
    if gates:
        try:
            caps = providers.cap_gates(
                hosts,
                waiting + running,
                machine_config.project_caps(),
                providers.module("modal")._month(now),
            )
        except Exception as exc:
            log(f"project caps unreadable: {exc}")
            # The inference exception raises the ordinary account rate limit;
            # do not also bypass an existing project cap when it cannot be read.
            caps["colab:inference"] = scheduler.Gate(
                0.0, "inference project cap unreadable", "units"
            )
    free_now = {}
    for name, probe in probes.items():
        if name in hosts and "error" not in probe:
            info = load_of(hosts[name].spec, probe)
            free_now[name] = max(0.0, info["ceiling_mem"] - info["mem_used"])
    plan = scheduler.plan(
        [_sched_job(j) for j in waiting],
        [_sched_job(j) for j in running],
        [h.spec for h in hosts.values()],
        measured,
        now,
        aging_minutes(),
        capabilities,
        recent,
        gates,
        costs,
        caps,
        paid_rates(hosts, waiting, running),
        free_now=free_now,
    )
    pinned: list[tuple[store.Job, str]] = []
    with store.transaction() as current:
        for job in waiting:
            record = current.get(job.id)
            if record is None or record.state != "queued":
                continue
            machine, eta = plan.reservations.get(job.id, ("", 0.0))
            record.eta, record.eta_machine = eta, machine
            record.waiting = plan.waiting.get(job.id, "")
            busy = plan.busy.get(job.id)
            if busy and busy in hosts and "error" not in probes.get(busy, {"error": ""}):
                record.waiting = busy_reason(
                    busy,
                    hosts[busy].spec,
                    probes[busy],
                    scheduler.Res(job.cpu, job.mem_mb),
                    on_machine.get(busy, []),
                )
            if plan.hints.get(job.id):
                record.waiting += f"; {plan.hints[job.id]}"
                text = alerts.pinned_wait(record, plan.hints[job.id], now, unit)
                if text:
                    pinned.append((record, text))
            if plan.skipped.get(job.id) and "fits no machine" not in record.waiting:
                record.waiting += f" (skipped: {plan.skipped[job.id]})"
            record.effective_priority = plan.priority.get(job.id, job.priority)
        starting = []
        for job_id, machine in plan.starts:
            record = current.get(job_id)
            if record is None or record.state != "queued" or record.cancel_requested:
                continue
            record.state, record.machine, record.started = "starting", machine, now
            record.waiting, record.eta, record.eta_machine = "", 0.0, ""
            if machine in costs:
                record.cost_estimate = costs[machine].get(job_id)
                record.cost_unit = hosts[machine].spec.currency
            starting.append(record)
    for record, text in pinned:
        try:
            store.record_alert(record, "pinned", text, now)
            alert(record, text)
            result["alerts"].append((record.id, "pinned"))
        except Exception as exc:
            log(f"{record.id}: pinned alert failed: {exc}")
    for record in starting:
        host = hosts[record.machine]
        if record.client_launch:
            log(f"{record.id} may start on {record.machine}; its cloudwork run launches it")
            result["started"].append((record.id, record.machine, "starting"))
            continue
        payload = launch_payload(record, host)
        if record.kind == "task" and not host.paid:
            token = cuebook_token(record)
            if token:  # travels on the SSH stdin only; the runner keeps it out of spec.json
                payload["cuebook_token"] = token
        try:
            status = call(host, "launch", payload, timeout=180)
        except Exception as exc:
            status = {"state": "failed", "reason": f"launch failed: {exc}"}
        with store.transaction() as current:
            job = current.get(record.id)
            if job is not None:
                apply_status(job, status)
                job.started = time.time()
        result["started"].append((record.id, record.machine, status.get("state")))
        log(f"started {record.id} on {record.machine}: {status.get('state')}")
    return result


# ---------------------------------------------------------------- process lifetime


def _status_path() -> Path:
    return folder() / "dispatcher.json"


def wake() -> None:
    """Make a sleeping dispatcher run its next pass now."""
    path = folder() / "dispatcher.wake"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(str(time.time()), encoding="utf-8")


def status() -> dict:
    """The running dispatcher's record, or {"state": "stopped"}."""
    from ..desk.runtime import claim

    try:
        row = json.loads(_status_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"state": "stopped"}
    with claim(folder() / "dispatcher.lock") as free:
        if free:
            return {"state": "stopped"}
    return row


def loop(interval: float = INTERVAL, generation: str = "") -> int:
    from ..desk.runtime import claim

    base = folder()
    base.mkdir(parents=True, exist_ok=True)
    logfile = open(base / "dispatcher.log", "a", encoding="utf-8")

    def log(message: str) -> None:
        logfile.write(time.strftime("%Y-%m-%d %H:%M:%S ") + message + "\n")
        logfile.flush()

    with claim(base / "dispatcher.lock") as acquired:
        if not acquired:
            return 0  # another dispatcher already runs
        row = dict(
            state="running",
            pid=os.getpid(),
            version=__version__,
            generation=generation,
            started=time.time(),
        )
        _status_path().write_text(json.dumps(row), encoding="utf-8")
        log(f"dispatcher {__version__} started (pid {os.getpid()})")
        idle_since = time.time()
        wake_path = base / "dispatcher.wake"
        stop_path = base / "dispatcher.stop"
        while True:
            seen = wake_path.stat().st_mtime if wake_path.exists() else 0
            try:
                tick(log=log, refresh=capability_cache.refresh_stale_async)
            except Exception:
                log("pass failed:\n" + traceback.format_exc())
            try:  # send spooled Cuebook events in the background (cheap when none wait)
                from ..cuebook import ledger

                if ledger.pending():
                    ledger.drain_async()
            except Exception:
                pass
            active = any(job.state in store.ACTIVE for job in store.load().values())
            idle_since = time.time() if active else idle_since
            if time.time() - idle_since > IDLE_EXIT:
                log("idle; exiting")
                return 0
            deadline = time.time() + interval
            while time.time() < deadline:
                if stop_path.exists():
                    try:
                        wanted = stop_path.read_text(encoding="utf-8").strip()
                    except OSError:
                        wanted = ""
                    if not wanted or wanted == generation:
                        stop_path.unlink(missing_ok=True)
                        log("asked to stop; exiting")
                        return 0
                if wake_path.exists() and wake_path.stat().st_mtime != seen:
                    break
                time.sleep(1)


def _release(version) -> tuple[int, ...]:
    import re

    return tuple(int(part) for part in re.findall(r"\d+", str(version or ""))[:3])


def ensure() -> dict:
    """Start the hidden dispatcher unless one of this version, or a newer one, runs.

    An older install (a leftover candidate environment, a session started before an
    upgrade) never replaces a newer dispatcher: it would downgrade the whole queue.
    """
    import uuid

    from ..desk.runtime import clean_environment

    current = status()
    if current.get("state") == "running":
        if current.get("version") == __version__:
            return current
        if _release(current.get("version")) > _release(__version__):
            return current
        (folder() / "dispatcher.stop").write_text(current.get("generation", ""), encoding="utf-8")
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            current = status()
            if current.get("state") != "running":
                break
            if current.get("version") == __version__:
                return current
            time.sleep(0.25)
        else:
            return current
    generation = uuid.uuid4().hex
    command = [sys.executable, "-m", __name__, "--loop", "--generation", generation]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    breakaway = 0x01000000 if os.name == "nt" else 0  # outlive the launching session's job
    for extra in (breakaway, 0) if breakaway else (0,):
        try:
            subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                cwd=str(folder()),
                env=clean_environment(),
                creationflags=flags | extra,
                start_new_session=os.name != "nt",
            )
            break
        except OSError:
            if not extra:
                raise
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        current = status()
        if current.get("state") == "running" and current.get("version") == __version__:
            return current
        time.sleep(0.1)
    return status()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--loop", action="store_true", help="run the dispatcher loop")
    parser.add_argument("--once", action="store_true", help="run one pass and print the result")
    parser.add_argument("--generation", default="", help="identity used for cooperative stop")
    parser.add_argument("--interval", type=float, default=INTERVAL, help="seconds between passes")
    args = parser.parse_args(argv)
    folder().mkdir(parents=True, exist_ok=True)
    if args.once:
        print(json.dumps(tick(), indent=2, default=str))
        return 0
    return loop(args.interval, args.generation)


if __name__ == "__main__":
    raise SystemExit(main())
