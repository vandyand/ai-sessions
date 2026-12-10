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
        total = row["queue_minutes"] + row["outside_minutes"]
        row["queue_minutes"] = round(row["queue_minutes"], 1)
        row["outside_minutes"] = round(row["outside_minutes"], 1)
        row["in_queue_percent"] = round(100 * row["queue_minutes"] / total) if total else None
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
            print("    no heavy work outside the queue right now")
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
