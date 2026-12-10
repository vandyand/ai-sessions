"""cloudwork watchdog: start, stop and inspect the watchdog on the queue machines.

The watchdog itself (``watchdog.py``) runs on each machine that enables it; this
module reaches it the way the queue reaches the runner: this PC directly,
others over SSH with the source sent on stdin.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

from . import machines as machine_config
from . import remote, store
from . import watchdog as wd


def enabled(host) -> bool:
    """machines.json "watchdog": unset means on for this PC only (message-only)."""
    raw = host.watchdog
    if raw is None:
        return host.local
    return wd.settings(raw)["enabled"]


def _raw(host):
    return {"enabled": True, "cap": False} if host.watchdog is None else host.watchdog


def _payload(host) -> dict:
    payload = {"watchdog": _raw(host), "python": host.python or ""}
    if host.local:
        payload["python"] = sys.executable
        payload["pythonpath"] = str(Path(__file__).resolve().parents[2])
    return payload


def start_on(host, call=remote.call) -> dict:
    payload = dict(_payload(host), source=remote.watchdog_source())
    return call(host, "start", payload, timeout=90, source=remote.watchdog_source())


def ensure_local() -> dict:
    """Start this PC's watchdog unless it already runs this version (cheap when it does:
    a lock check and one small file read, no subprocess)."""
    if os.environ.get("AI_SESSIONS_QUEUE_NO_DISPATCHER") == "1":
        return {}
    host = next((h for h in machine_config.load().values() if h.local), None)
    if host is None or not enabled(host):
        return {}
    payload = dict(_payload(host), base=remote.local_base(), source=remote.watchdog_source())
    return wd.op_start(payload)


def _hosts(args) -> list:
    hosts = machine_config.load()
    if getattr(args, "all", False):
        return [h for h in hosts.values() if enabled(h)]
    name = args.machine or next((n for n, h in hosts.items() if h.local), "local")
    if name not in hosts:
        raise SystemExit(f"unknown machine {name!r}; `cloudwork machines` lists them")
    return [hosts[name]]


def queue_usage(since: float, now: float | None = None) -> list[dict]:
    """CPU-minutes queue jobs used since ``since``, per owner and project."""
    now = time.time() if now is None else now
    totals: dict[tuple, dict] = {}
    for job in store.load().values():
        if not job.started or (job.ended and job.ended < since):
            continue
        if job.cpu_seconds is not None:
            seconds = float(job.cpu_seconds)
        elif job.state in ("starting", "running"):
            seconds = max(0.0, now - max(job.started, since)) * job.cpu  # estimate while running
        else:
            continue
        who = job.owner_handle or job.owner or "user (no session)"
        project = wd.project_of(job.cwd)  # Windows or POSIX paths, on either OS
        entry = totals.setdefault((who, project), dict(who=who, project=project, cpu_minutes=0.0))
        entry["cpu_minutes"] += seconds / 60
    return list(totals.values())


def compliance_rows(outside: list[dict], queued: list[dict]) -> list[dict]:
    rows: dict[tuple, dict] = {}
    for source, items in (("outside", outside), ("queue", queued)):
        for item in items:
            key = (item["who"], item.get("project", ""))
            row = rows.setdefault(
                key, dict(who=key[0], project=key[1], queue_minutes=0.0, outside_minutes=0.0)
            )
            row[f"{source}_minutes"] += float(item.get("cpu_minutes", 0))
    out = []
    for row in rows.values():
        queue = max(0.0, row["queue_minutes"])
        outside = max(0.0, row["outside_minutes"])
        total = queue + outside
        # The share comes from the unrounded minutes: rounding first gave 102% or 108%.
        share = round(100 * queue / total) if total > 0 else None
        row["in_queue_percent"] = None if share is None else max(0, min(100, share))
        row["queue_minutes"] = round(queue, 1)
        row["outside_minutes"] = round(outside, 1)
        out.append(row)
    out.sort(key=lambda r: (-r["outside_minutes"], -r["queue_minutes"], r["who"]))
    return out


def _own_cpu(loop: dict) -> str:
    span = float(loop.get("at") or 0) - float(loop.get("started") or 0)
    if span <= 0 or loop.get("cpu_seconds") is None:
        return ""
    return f", own CPU {100 * float(loop['cpu_seconds']) / span:.2f}% of one core"


def describe_tree(record: dict) -> str:
    who = record.get("handle") or record.get("address") or "unattributed"
    if record.get("capped"):
        state = f"capped at {record.get('cap_cpu'):g} CPU ({record.get('cap_method')})"
    else:
        state = record.get("state", "")
    if record.get("exempt"):
        state += f": {record['exempt']}"
    return (
        f"PID {record.get('pid')} `{record.get('display')}` [{who}] {state}; "
        f"{record.get('reason')}; now {record.get('cpu_now', 0):.1f} CPU, "
        f"{(record.get('rss_mb') or 0) / 1024:.1f}G; message: {record.get('notified') or '-'}"
    )


EXEMPT_MIN_CPU = 0.5  # consumers below this many CPUs are left out of the exempt list


def exempt_load(probe: dict, trees: list[dict]) -> str:
    """The CPU load the watchdog does not flag, from a probe's consumers: user and
    no-session work, the harnesses, WSL, System and background it cannot see, so "no
    flagged heavy work" cannot hide a busy machine. '' when the probe has none."""
    rows = probe.get("consumers") or []
    if not rows:
        return ""
    flagged = {pid for t in trees if t.get("state") == "flagged" for pid in t.get("pids") or []}
    keep = [
        row
        for row in rows
        if row.get("kind") not in ("queue", "other")
        and float(row.get("cpu") or 0) >= EXEMPT_MIN_CPU
        and not (row.get("pids") and set(row["pids"]) <= flagged)
    ]
    cpus = float(probe.get("cpus") or 0)
    used = max(0.0, cpus - float(probe.get("cpu_free") or 0))
    head = f"{used:.1f}/{cpus:g} CPUs in use" if cpus else ""
    body = wd.describe_consumers(keep, limit=8) or "nothing above 0.5 CPU"
    return f"{head}; {body}" if head else body


def cmd_watchdog(args, call=remote.call) -> int:
    action = args.action
    needs_target = action in ("exempt", "unexempt", "release")
    if needs_target and not args.target:
        raise SystemExit(f"`cloudwork watchdog {action}` needs a PID or pattern")
    if not needs_target and args.target:
        raise SystemExit(f"`cloudwork watchdog {action}` takes no PID or pattern")
    source = remote.watchdog_source()
    results = []
    for host in _hosts(args):
        try:
            if action == "start":
                if not enabled(host):
                    raise SystemExit(
                        f'the watchdog is off for {host.name}: set "watchdog": true in its '
                        f"machines.json entry ({machine_config.path()})"
                    )
                result = start_on(host, call)
            elif action == "release":
                if not args.target.isdigit():
                    raise SystemExit("release takes a PID")
                result = call(host, "release", {"pid": int(args.target)}, source=source)
            elif action in ("exempt", "unexempt"):
                result = call(host, action, {"pattern": args.target}, source=source)
            elif action == "status":
                result = call(host, "status", {"hours": args.hours}, source=source)
                try:  # who is using the CPU now, flagged or not: one probe
                    result["probe"] = call(host, "probe", {}, timeout=60)
                except Exception as exc:
                    result["probe"] = {"error": str(exc)}
            else:
                result = call(host, "stop", {}, source=source)
        except SystemExit:
            raise
        except Exception as exc:
            result = {"error": str(exc)}
        results.append((host, result))
    if action == "status":
        return _show_status(results, args)
    if args.json:
        print(json.dumps({h.name: r for h, r in results}, indent=2, default=str))
        return 0
    for host, result in results:
        print(f"{host.name}: {json.dumps(result, default=str)}")
    return 0


def _show_status(results, args) -> int:
    now = time.time()
    since = now - args.hours * 3600
    outside = [row for _, r in results for row in r.get("outside", [])]
    rows = compliance_rows(outside, queue_usage(since, now))
    if args.json:
        print(
            json.dumps(
                {"machines": {h.name: r for h, r in results}, "compliance": rows},
                indent=2,
                default=str,
            )
        )
        return 0
    for host, result in results:
        if "error" in result:
            print(f"{host.name}: unreachable: {result['error']}")
            continue
        loop = result.get("loop", {})
        mode = "caps (EXPERIMENTAL)" if loop.get("cap") else "message-only"
        if loop.get("running"):
            print(f"{host.name}: watchdog running (pid {loop.get('pid')}, {mode}{_own_cpu(loop)})")
        else:
            print(f"{host.name}: watchdog not running (`cloudwork watchdog start`)")
        trees = [t for t in result.get("trees", {}).values() if not t.get("ended")]
        for record in trees:
            print("    " + describe_tree(record))
        if not trees:
            print("    no flagged heavy work outside the queue right now")
        line = exempt_load(result.get("probe") or {}, trees)
        if line:
            print(f"    not flagged (exempt) right now: {line}")
        if result.get("exempt"):
            print(f"    exempt patterns: {', '.join(result['exempt'])}")
    print(f"\nHeavy CPU-minutes in the last {args.hours:g} h, through the queue vs outside it:")
    if not rows:
        print("    none")
    for row in rows:
        share = "" if row["in_queue_percent"] is None else f"  ({row['in_queue_percent']}% queue)"
        print(
            f"    {row['who'][:28]:28} {row['project'][:22]:22} queue {row['queue_minutes']:8.1f}"
            f"   outside {row['outside_minutes']:8.1f}{share}"
        )
    return 0
