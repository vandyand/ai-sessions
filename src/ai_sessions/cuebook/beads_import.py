"""Import a Beads project (``bd export --all`` + ``bd history --events``) into Cuebook.

Every issue becomes a ``cue.task@1`` step at ``<project>/beads/<bd id>`` under the
project's plan. ``parent-child`` deps become ``partOf``, ``blocks`` deps ``after``;
``discovered-from``/``related`` stay in ``ext``. A closed issue gets ``<step>/done``
(``cue.completion@1``), an in-progress issue with a live lease ``<step>/take``.
Comments and history events become ``cue.observation@1`` Sources under
``<step>/history/<n>``; memories go under ``<project>/memory/<key>``. Each node's
``t`` is the original Beads time, so a rerun computes the same versions.

Reruns are delta passes: ids already in the space are skipped (strict creates would
409 the whole batch), and a ``/done`` for a step written by an earlier run pins the
step's head rev from the existence query. Beads is only read.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode

from . import client

BD = shutil.which("bd") or str(Path.home() / ".local" / "bin" / "bd.exe")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

MAX_OPS = 1000
MAX_BATCH_BYTES = 9 * 1024 * 1024  # the API allows 10 MiB; leave room for the wrapper
MAX_VERSION_BYTES = 1024 * 1024
TITLE_MAX, NOTE_MAX, HOLDER_MAX, AFTER_MAX = 200, 1000, 200, 64
SEGMENT = re.compile(r"[A-Za-z0-9._-]+")
STAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z")
ENVELOPE = {"type", "id", "schema", "data", "partOf", "after", "records", "t"}
DATA_KEYS = {
    "cue.task@1": {"title", "note", "ext"},
    "cue.take@1": {"note", "holder", "until", "branch", "ext"},
    "cue.completion@1": {"note", "commit", "run", "ext"},
    "cue.observation@1": {"note", "on", "ext"},
}
TEXT_FIELDS = ("description", "design", "acceptance_criteria", "notes")
EXT_FIELDS = (
    "status",
    "issue_type",
    "owner",
    "assignee",
    "created_by",
    "created_at",
    "updated_at",
    "started_at",
    "closed_at",
    "due_at",
    "defer_until",
    "close_reason",
    "lease_expires_at",
    "heartbeat_at",
    "labels",
)


class BeadsError(RuntimeError):
    pass


# ---------------------------------------------------------------- reading Beads


def _bd(folder: str, *args: str, timeout: int = 120) -> str:
    result = subprocess.run(
        [BD, "--readonly", *args],
        cwd=folder,
        capture_output=True,
        timeout=timeout,
        creationflags=NO_WINDOW,
    )
    if result.returncode:
        detail = result.stderr.decode("utf-8", "replace").strip()[:500]
        raise BeadsError(f"bd {' '.join(args[:2])} failed in {folder}: {detail}")
    return result.stdout.decode("utf-8", "replace")


def export(folder: str) -> tuple[list[dict], list[dict]]:
    """``bd export --all`` into a temp dir (never the project): (issues, memories)."""
    with tempfile.TemporaryDirectory(prefix="ses-beads-") as tmp:
        out = Path(tmp) / "export.jsonl"
        _bd(folder, "export", "--all", "-o", str(out))
        return parse_export(out.read_text(encoding="utf-8"))


def parse_export(text: str) -> tuple[list[dict], list[dict]]:
    issues, memories = [], []
    for line in text.split("\n"):  # not splitlines(): U+2028 may sit inside a JSON string
        if not line.strip():
            continue
        row = json.loads(line)
        kind = row.get("_type", "issue")
        if kind == "memory":
            memories.append(row)
        elif kind == "issue" and row.get("id"):
            issues.append(row)
    return issues, memories


def history(folder: str, ids: list[str], workers: int = 8) -> dict[str, list[dict]]:
    """``bd history <id> --events --json`` for each id, a few at a time."""

    def one(issue_id: str):
        text = _bd(folder, "history", issue_id, "--events", "--json")
        events = json.loads(text) if text.strip() else []
        return issue_id, events if isinstance(events, list) else []

    with ThreadPoolExecutor(max_workers=workers) as pool:
        return dict(pool.map(one, ids))


# ---------------------------------------------------------------- helpers


def _clean(value):
    """Drop None and empty strings/lists/dicts recursively (envelopes take no nulls)."""
    if isinstance(value, dict):
        out = {k: _clean(v) for k, v in value.items()}
        return {k: v for k, v in out.items() if v not in (None, "", [], {})}
    if isinstance(value, list):
        return [v for v in (_clean(v) for v in value) if v not in (None, "", [], {})]
    return value


def _clip(text: str, limit: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _parse_time(value) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def _iso(value, fallback: str) -> str:
    stamp = _parse_time(value)
    if stamp is None:
        return fallback
    stamp = stamp.astimezone(timezone.utc)
    return stamp.strftime("%Y-%m-%dT%H:%M:%S.") + f"{stamp.microsecond // 1000:03d}Z"


def _et_day(value) -> str | None:
    stamp = _parse_time(value)
    if stamp is None:
        return None
    try:
        from zoneinfo import ZoneInfo

        return stamp.astimezone(ZoneInfo("America/New_York")).strftime("%Y-%m-%d")
    except Exception:  # noqa: BLE001 - no tz database: the UTC day is close enough
        return stamp.strftime("%Y-%m-%d")


def _segment(text: str) -> str:
    seg = re.sub(r"[^A-Za-z0-9._-]+", "-", str(text)).strip("-")[:120]
    return seg if seg and seg not in (".", "..") else "x"


def _priority(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return value


# ---------------------------------------------------------------- building nodes


@dataclass
class Built:
    units: list[list[dict]] = field(default_factory=list)  # step+take+done stay together
    counts: dict = field(default_factory=dict)
    issues: list[dict] = field(default_factory=list)
    dropped: list[str] = field(default_factory=list)


def _deps(issue: dict) -> list[dict]:
    return [d for d in issue.get("dependencies") or [] if isinstance(d, dict)]


def select(issues: list[dict], open_only: bool = False, limit: int | None = None) -> list[dict]:
    """The issues to import: all, or the not-closed ones (``open_only``), the first
    ``limit`` of them, plus every issue they reach through partOf/after so each
    reference has a target."""
    by_id = {i["id"]: i for i in issues}
    seeds = [i for i in issues if not open_only or i.get("status") != "closed"]
    seeds.sort(key=lambda i: (i.get("status") == "closed", i.get("created_at") or "", i["id"]))
    if limit is not None:
        seeds = seeds[:limit]
    keep, stack = set(), [i["id"] for i in seeds]
    while stack:
        current = stack.pop()
        if current in keep or current not in by_id:
            continue
        keep.add(current)
        for dep in _deps(by_id[current]):
            if dep.get("type") in ("blocks", "parent-child"):
                stack.append(dep.get("depends_on_id"))
    return [i for i in issues if i["id"] in keep]


def _order(issues: list[dict], parent: dict, waits: dict) -> tuple[list[str], list[str]]:
    """Ids so every partOf/after target comes first; returns (order, cut edges)."""
    state, order, cut = {}, [], []

    def visit(node: str) -> None:
        stack = [(node, iter(([parent[node]] if node in parent else []) + list(waits[node])))]
        state[node] = 1
        while stack:
            current, targets = stack[-1]
            target = next(targets, None)
            if target is None:
                stack.pop()
                state[current] = 2
                order.append(current)
                continue
            if state.get(target) == 1:  # a cycle: cut this edge
                cut.append(f"{current}->{target}")
                if parent.get(current) == target:
                    parent.pop(current)
                else:
                    waits[current] = [w for w in waits[current] if w != target]
                continue
            if state.get(target) is None:
                state[target] = 1
                next_targets = ([parent[target]] if target in parent else []) + list(waits[target])
                stack.append((target, iter(next_targets)))

    for issue in sorted(issues, key=lambda i: (i.get("created_at") or "", i["id"])):
        if issue["id"] not in state:
            visit(issue["id"])
    return order, cut


def _history_note(entry: dict) -> tuple[str, dict]:
    if entry["kind"] == "comment":
        text = entry.get("text") or ""
        ext = {"kind": "comment", "author": entry.get("author"), "text": text}
        head = f"Comment by {entry.get('author') or 'unknown'}"
        return _clip(f"{head}: {text}" if text else head, NOTE_MAX), ext
    event_type = entry.get("event_type") or "event"
    new_value = entry.get("new_value") or ""
    changed = None
    try:
        parsed = json.loads(new_value) if new_value.strip().startswith("{") else None
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        changed = parsed
        summary = "; ".join(f"{k}={_clip(str(v), 160)}" for k, v in parsed.items())
    else:
        summary = new_value
    ext = {
        "kind": "event",
        "event_type": event_type,
        "actor": entry.get("actor"),
        "changed": changed,
        "new_value": None if changed is not None else new_value,
    }
    head = f"Beads {event_type} by {entry.get('actor') or 'unknown'}"
    return _clip(f"{head}: {summary}" if summary else head, NOTE_MAX), ext


def build(
    project: str,
    plan: str,
    issues: list[dict],
    memories: list[dict],
    events: dict[str, list[dict]] | None = None,
    now: float | None = None,
    open_only: bool = False,
    limit: int | None = None,
) -> Built:
    """Every node the import writes, in an order whose references all resolve."""
    now = time.time() if now is None else now
    import_t = client.now_iso(now)
    events = events or {}
    chosen = select(issues, open_only=open_only, limit=limit)
    by_id = {i["id"]: i for i in chosen}
    known = {i["id"] for i in issues}
    step = {i: f"{project}/beads/{i}" for i in by_id}

    parent: dict[str, str] = {}
    waits: dict[str, list[str]] = defaultdict(list)
    kept: dict[str, dict] = defaultdict(lambda: defaultdict(list))
    deps = Counter()
    for issue in chosen:
        for dep in _deps(issue):
            kind, target = dep.get("type") or "?", dep.get("depends_on_id")
            deps[kind] += 1
            if kind == "parent-child" and target in by_id and target != issue["id"]:
                parent.setdefault(issue["id"], target)
                if parent[issue["id"]] != target:
                    kept[issue["id"]]["other-parents"].append(target)
            elif kind == "blocks" and target in by_id and target != issue["id"]:
                if target not in waits[issue["id"]]:
                    waits[issue["id"]].append(target)
            else:
                label = kind if target in known or target is None else f"{kind}-external"
                kept[issue["id"]][label].append(target)
    order, cut = _order(chosen, parent, waits)

    siblings: dict[str, list[str]] = defaultdict(list)
    for issue in sorted(chosen, key=lambda i: (i.get("created_at") or "", i["id"])):
        siblings[parent.get(issue["id"], "")].append(issue["id"])
    position = {iid: n for kids in siblings.values() for n, iid in enumerate(kids, 1)}

    built = Built(issues=chosen, dropped=cut)
    statuses, kinds = Counter(), Counter()
    comments = history_events = 0
    for iid in order:
        issue = by_id[iid]
        statuses[issue.get("status") or "?"] += 1
        sid = step[iid]
        title = (issue.get("title") or iid).strip() or iid
        texts = [(name, (issue.get(name) or "").strip()) for name in TEXT_FIELDS]
        note = "\n\n".join(
            (text if name == "description" else f"{name.replace('_', ' ').title()}: {text}")
            for name, text in texts
            if text
        )
        beads = {name: issue.get(name) for name in EXT_FIELDS}
        beads.update(
            id=iid,
            priority=_priority(issue.get("priority")),
            title=title if len(title) > TITLE_MAX else None,
            deps={k: v for k, v in kept[iid].items()} or None,
            after_overflow=waits[iid][AFTER_MAX:] or None,
            cut_cycle=[c for c in cut if c.startswith(iid + "->")] or None,
        )
        if len(note) > NOTE_MAX:
            beads.update({name: text for name, text in texts if text})
        data = {"title": _clip(title, TITLE_MAX), "note": _clip(note, NOTE_MAX)}
        data["ext"] = {"beads": beads}
        node = {
            "type": "Action",
            "id": sid,
            "schema": "cue.task@1",
            "t": _iso(issue.get("created_at"), import_t),
            "partOf": {"action": step[parent[iid]] if iid in parent else plan},
            "data": data,
        }
        node["partOf"]["order"] = position[iid]
        if waits[iid]:
            node["after"] = [{"action": step[w]} for w in waits[iid][:AFTER_MAX]]
        unit = [_clean(node)]
        kinds["step"] += 1

        lease = _parse_time(issue.get("lease_expires_at"))
        status = issue.get("status")
        if status == "in_progress" and lease is not None and lease.timestamp() > now:
            holder = issue.get("assignee") or issue.get("created_by") or "beads"
            unit.append(
                _clean(
                    {
                        "type": "Source",
                        "id": f"{sid}/take",
                        "schema": "cue.take@1",
                        "t": _iso(issue.get("started_at") or issue.get("updated_at"), import_t),
                        "data": {
                            "holder": _clip(holder, HOLDER_MAX),
                            "until": _iso(issue.get("lease_expires_at"), import_t),
                            "note": f"Claimed in Beads by {holder}"
                            + (f" at {issue['started_at']}" if issue.get("started_at") else ""),
                            "ext": {
                                "beads": {
                                    "heartbeat_at": issue.get("heartbeat_at"),
                                    "started_at": issue.get("started_at"),
                                }
                            },
                        },
                    }
                )
            )
            kinds["take"] += 1
        if status == "closed":
            reason = (issue.get("close_reason") or "").strip()
            closed_at = issue.get("closed_at") or issue.get("updated_at")
            head = f"Closed in Beads {closed_at}" if closed_at else "Closed in Beads"
            unit.append(
                _clean(
                    {
                        "type": "Source",
                        "id": f"{sid}/done",
                        "schema": "cue.completion@1",
                        "t": _iso(closed_at, import_t),
                        "records": [{"action": sid, "outcome": "done"}],
                        "data": {
                            "note": _clip(f"{head}: {reason}" if reason else head, NOTE_MAX),
                            "ext": {"beads": {"close_reason": reason, "closed_at": closed_at}},
                        },
                    }
                )
            )
            kinds["done"] += 1
        built.units.append(unit)

    # comments and history events: Sources that reference nothing, written after steps
    for iid in order:
        issue = by_id[iid]
        entries = [
            dict(c, kind="comment", _key=c.get("id") or "")
            for c in issue.get("comments") or []
            if isinstance(c, dict)
        ]
        comments += len(entries)
        for event in events.get(iid) or []:
            if isinstance(event, dict) and event.get("event_type") != "created":
                entries.append(dict(event, kind="event", _key=event.get("id") or ""))
                history_events += 1
        entries.sort(key=lambda e: (_iso(e.get("created_at"), import_t), e["kind"], e["_key"]))
        for n, entry in enumerate(entries, 1):
            note, ext = _history_note(entry)
            ext.update(issue=iid, created_at=entry.get("created_at"), id=entry["_key"])
            built.units.append(
                [
                    _clean(
                        {
                            "type": "Source",
                            "id": f"{step[iid]}/history/{n}",
                            "schema": "cue.observation@1",
                            "t": _iso(entry.get("created_at"), import_t),
                            "data": {
                                "note": note,
                                "on": _et_day(entry.get("created_at")),
                                "ext": {"beads": ext},
                            },
                        }
                    )
                ]
            )
            kinds["history"] += 1

    seen = set()
    for memory in memories if not open_only and limit is None else []:
        key = _segment(memory.get("key") or "memory")
        while key in seen:
            key += "-x"
        seen.add(key)
        value = str(memory.get("value") or "").strip() or "(empty)"
        built.units.append(
            [
                _clean(
                    {
                        "type": "Source",
                        "id": f"{project}/memory/{key}",
                        "schema": "cue.observation@1",
                        "t": import_t,
                        "data": {
                            "note": _clip(value, NOTE_MAX),
                            "ext": {"beads": {"memory_key": memory.get("key"), "value": value}},
                        },
                    }
                )
            ]
        )
        kinds["memory"] += 1

    built.counts = {
        "issues": len(issues),
        "selected": len(chosen),
        "by_status": dict(statuses),
        "not_closed": sum(n for s, n in statuses.items() if s != "closed"),
        "deps": dict(deps),
        "after_edges": sum(len(v[:AFTER_MAX]) for v in waits.values()),
        "part_of_edges": len(parent),
        "comments": comments,
        "history_events": history_events,
        "memories": kinds["memory"],
        "nodes": dict(kinds),
        "cycle_edges_cut": cut,
    }
    return built


# ---------------------------------------------------------------- validation


def validate(units: list[list[dict]], plan: str, existing: set[str] = frozenset()) -> list[str]:
    """Local checks the server would make, so a dry run catches them offline."""
    errors, written = [], set(existing) | {plan}
    for unit in units:
        for node in unit:
            nid = node.get("id", "")
            where = nid or "?"
            if not nid or len(nid) > 256 or not all(SEGMENT.fullmatch(s) for s in nid.split("/")):
                errors.append(f"{where}: bad id")
            if set(node) - ENVELOPE:
                errors.append(f"{where}: unknown members {sorted(set(node) - ENVELOPE)}")
            if not STAMP.fullmatch(node.get("t", "")):
                errors.append(f"{where}: bad t")
            data = node.get("data") or {}
            allowed = DATA_KEYS.get(node.get("schema"), set())
            if set(data) - allowed:
                errors.append(f"{where}: unknown data {sorted(set(data) - allowed)}")
            if "null" in json.dumps(node) and _has_null(node):
                errors.append(f"{where}: null value")
            if node.get("schema") == "cue.task@1":
                if not 1 <= len(data.get("title", "")) <= TITLE_MAX:
                    errors.append(f"{where}: title length")
                if node.get("partOf", {}).get("action") not in written:
                    errors.append(f"{where}: partOf target not written first")
                after = node.get("after") or []
                if after and not 1 <= len(after) <= AFTER_MAX:
                    errors.append(f"{where}: after count")
                for entry in after:
                    if entry["action"] not in written:
                        errors.append(f"{where}: after {entry['action']} not written first")
            if node.get("schema") == "cue.completion@1":
                if not data.get("note"):
                    errors.append(f"{where}: completion needs a note")
                for record in node.get("records") or []:
                    if record["action"] not in written:
                        errors.append(f"{where}: records a step not written first")
            if "note" in data and not 1 <= len(data["note"]) <= NOTE_MAX:
                errors.append(f"{where}: note length")
            if len(json.dumps(node).encode("utf-8")) > MAX_VERSION_BYTES:
                errors.append(f"{where}: over 1 MiB")
            written.add(nid)
    return errors


def _has_null(value) -> bool:
    if value is None:
        return True
    if isinstance(value, dict):
        return any(_has_null(v) for v in value.values())
    if isinstance(value, list):
        return any(_has_null(v) for v in value)
    return False


# ---------------------------------------------------------------- writing


def chunks(units: list[list[dict]], max_ops: int = MAX_OPS, max_bytes: int = MAX_BATCH_BYTES):
    """Batches of whole units under the op and byte limits, in order."""
    batch, size = [], 0
    for unit in units:
        unit_size = sum(len(json.dumps(n).encode("utf-8")) + 64 for n in unit)
        if batch and (len(batch) + len(unit) > max_ops or size + unit_size > max_bytes):
            yield batch
            batch, size = [], 0
        batch.extend(unit)
        size += unit_size
    if batch:
        yield batch


def existing_ids(key: str, space: str, prefixes: list[str], **kw) -> dict[str, str]:
    """{id: head rev} of every node (deletions included) under the prefixes."""
    found: dict[str, str] = {}
    for prefix in prefixes:
        cursor = None
        while True:
            params = {"idPrefix": prefix, "includeDeleted": "true", "limit": "1000"}
            if cursor:
                params["cursor"] = cursor
            page = client.request(
                key, "GET", client.space_path(space, "/nodes?" + urlencode(params)), **kw
            )
            for node in page.get("nodes") or []:
                if node.get("id"):
                    found[node["id"]] = node.get("rev") or ""
            cursor = page.get("next")
            if not cursor:
                break
    return found


def pending(units: list[list[dict]], have: dict[str, str]) -> tuple[list[list[dict]], int]:
    """Units without the nodes already stored; a new /done of a stored step pins its rev."""
    out, skipped = [], 0
    for unit in units:
        keep = []
        for node in unit:
            if node["id"] in have:
                skipped += 1
                continue
            records = node.get("records")
            if records and records[0]["action"] in have:
                rev = have[records[0]["action"]]
                node = dict(node, records=[dict(records[0], rev=rev)])
            keep.append(node)
        if keep:
            out.append(keep)
    return out, skipped


def plan_steps(key: str, space: str, plan: str, state: str | None = None, **kw) -> list[dict]:
    steps, cursor = [], None
    while True:
        params = {"limit": "1000"}
        if state:
            params["state"] = state
        if cursor:
            params["cursor"] = cursor
        page = client.request(
            key, "GET", client.space_path(space, f"/steps/{plan}?" + urlencode(params)), **kw
        )
        steps.extend(page.get("steps") or [])
        cursor = page.get("next")
        if not cursor:
            return steps


def write(key: str, space: str, units: list[list[dict]], progress=None, **kw) -> dict:
    batches = written = 0
    for batch in chunks(units):
        client.write_batch(key, space, batch, strict=True, **kw)
        batches += 1
        written += len(batch)
        if progress:
            progress(batches, written)
    return {"batches": batches, "written": written}


def verify(key: str, space: str, plan: str, project: str, built: Built, **kw) -> dict:
    prefix = f"{project}/beads/"
    open_steps = [
        s for s in plan_steps(key, space, plan, **kw) if s["version"]["id"].startswith(prefix)
    ]
    closed = [
        s
        for s in plan_steps(key, space, plan, state="closed", **kw)
        if s["version"]["id"].startswith(prefix)
    ]
    after = sum(len(s["version"].get("after") or []) for s in open_steps + closed)
    nested = sum(
        1
        for s in open_steps + closed
        if (s["version"].get("partOf") or {}).get("action", "").startswith(prefix)
    )
    want_closed = built.counts["by_status"].get("closed", 0)
    result = {
        "open_steps": len(open_steps),
        "closed_steps": len(closed),
        "after_edges": after,
        "part_of_edges": nested,
        "taken": sum(1 for s in open_steps if s.get("take")),
        "expected_open": built.counts["not_closed"],
        "expected_closed": want_closed,
        "expected_after_edges": built.counts["after_edges"],
        "expected_part_of_edges": built.counts["part_of_edges"],
    }
    result["ok"] = (
        result["open_steps"] == result["expected_open"]
        and result["closed_steps"] == want_closed
        and after == built.counts["after_edges"]
        and nested == built.counts["part_of_edges"]
    )
    return result


def sample(units: list[list[dict]]) -> dict:
    """One node of each kind, for a dry run's printout."""
    out = {}
    for unit in units:
        for node in unit:
            kind = node["schema"].split(".")[1].split("@")[0]
            if "/memory/" in node["id"]:
                kind = "memory"
            out.setdefault(kind, node)
    return out


# ---------------------------------------------------------------- the command


def run(
    project: dict | str,
    folder: str,
    dry_run: bool = False,
    open_only: bool = False,
    limit: int | None = None,
    say=print,
) -> dict:
    """Read Beads in ``folder`` and import it into the project's space (or dry-run)."""
    from . import binding, vault

    started = time.time()
    record = binding.binding_for(project) if isinstance(project, dict) else None
    handle = project["handle"] if isinstance(project, dict) else project
    if record is None and not dry_run:
        raise BeadsError(f"{handle} has no Cuebook space yet (ses cuebook provision {handle})")
    plan = (record or {}).get("plan") or f"{handle}/plan"

    issues, memories = export(folder)
    chosen = select(issues, open_only=open_only, limit=limit)
    t_export = time.time()
    have: dict[str, str] = {}
    if not dry_run:
        names = [record["space_id"], record["admin"]]
        keys = vault.get_many(names)
        missing = [n for n in names if n not in keys]
        if missing:
            raise BeadsError(f"vault entries missing: {', '.join(missing)}")
        space, key = keys[record["space_id"]], keys[record["admin"]]
        if client.get_node(key, space, plan) is None:
            raise BeadsError(f"the plan root {plan} is not in the space")
        have = existing_ids(key, space, [f"{handle}/beads/", f"{handle}/memory/"])
    t_check = time.time()
    # A closed issue already recorded done was imported whole; skip its slow history read.
    frozen = {
        i["id"]
        for i in chosen
        if i.get("status") == "closed" and f"{handle}/beads/{i['id']}/done" in have
    }
    events = history(folder, [i["id"] for i in chosen if i["id"] not in frozen])
    t_history = time.time()
    built = build(handle, plan, issues, memories, events, open_only=open_only, limit=limit)
    report = {"project": handle, "plan": plan, "folder": folder, "dry_run": dry_run}
    report.update(built.counts)
    report["timings_s"] = {
        "export": round(t_export - started, 1),
        "existence": round(t_check - t_export, 1),
        "history": round(t_history - t_check, 1),
    }
    report["history_skipped_closed"] = len(frozen)

    if dry_run:
        errors = validate(built.units, plan)
        report["errors"] = errors[:50]
        report["error_count"] = len(errors)
        report["batches"] = sum(1 for _ in chunks(built.units))
        report["samples"] = sample(built.units)
        return report

    todo, skipped = pending(built.units, have)
    errors = validate(todo, plan, set(have))
    if errors:
        report["errors"], report["error_count"] = errors[:50], len(errors)
        raise BeadsError(f"{len(errors)} nodes failed local checks; first: {errors[0]}")
    t_build = time.time()
    say(f"writing {sum(len(u) for u in todo)} nodes ({skipped} already there)")
    result = write(key, space, todo, progress=lambda b, n: say(f"  batch {b}: {n} nodes written"))
    t_write = time.time()
    report.update(result, skipped=skipped)
    report["verify"] = verify(key, space, plan, handle, built)
    report["timings_s"].update(
        build=round(t_build - t_history, 1),
        write=round(t_write - t_build, 1),
        verify=round(time.time() - t_write, 1),
        total=round(time.time() - started, 1),
    )
    return report


def summary(report: dict) -> str:
    lines = [
        f"{report['project']}: {report['selected']} of {report['issues']} issues "
        f"from {report['folder']} -> plan {report['plan']}"
        + (" (dry run)" if report.get("dry_run") else ""),
        "  by status: " + ", ".join(f"{k} {v}" for k, v in sorted(report["by_status"].items())),
        "  deps: " + (", ".join(f"{k} {v}" for k, v in sorted(report["deps"].items())) or "none"),
        f"  edges: after {report['after_edges']}, partOf {report['part_of_edges']}"
        + (
            f", cycle edges cut {len(report['cycle_edges_cut'])}"
            if report["cycle_edges_cut"]
            else ""
        ),
        f"  comments {report['comments']}, history events {report['history_events']}, "
        f"memories {report['memories']}",
        "  nodes: " + ", ".join(f"{k} {v}" for k, v in report["nodes"].items()),
    ]
    if "batches" in report:
        lines.append(f"  batches: {report['batches']}")
    if "skipped" in report:
        lines.append(f"  written {report['written']}, skipped (already there) {report['skipped']}")
    if report.get("error_count"):
        lines.append(f"  local check errors: {report['error_count']}")
        lines.extend("    " + e for e in report["errors"][:10])
    elif report.get("dry_run"):
        lines.append("  local checks: ok")
    if "verify" in report:
        v = report["verify"]
        lines.append(
            f"  verify: open steps {v['open_steps']}/{v['expected_open']}, closed "
            f"{v['closed_steps']}/{v['expected_closed']}, after {v['after_edges']}/"
            f"{v['expected_after_edges']}, partOf {v['part_of_edges']}/"
            f"{v['expected_part_of_edges']}, taken {v['taken']} -> "
            + ("OK" if v["ok"] else "MISMATCH")
        )
    lines.append("  timings (s): " + ", ".join(f"{k} {v}" for k, v in report["timings_s"].items()))
    for kind, node in (report.get("samples") or {}).items():
        lines.append(f"  sample {kind}: {json.dumps(node, ensure_ascii=False)[:700]}")
    return "\n".join(lines)
