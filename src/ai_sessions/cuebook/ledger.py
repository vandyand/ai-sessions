"""ses structured events -> Cuebook ``ses/events/<kind>/<source id>`` Sources.

``emit`` never raises and never waits on the network: it appends one JSON line to
``<cuebook dir>/spool/<project>.jsonl`` and wakes a daemon thread that drains it.
``drain`` sends unsent lines in order (strict creates, so a resend of an id that
already landed is a 409 and counts as sent). The dispatcher tick drains too.
The spool holds only event data; keys come from the vault and stay in memory.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
from pathlib import Path

from . import binding, client, vault

log = logging.getLogger(__name__)

SPOOL_LIMIT = 50 * 1024 * 1024  # bytes per project
BATCH = 200  # operations per batch (the API allows 1000)
TIMEOUT = 15
RETRY_AFTER = 60.0  # seconds to wait after a network failure before trying again
BACKGROUND = True  # tests turn the emit-time drain thread off

_BAD = re.compile(r"[^A-Za-z0-9._-]+")
_keys: dict[str, tuple[str, str] | float] = {}  # project -> (key, space), or retry time
_backoff: dict[str, float] = {}
_warned: set[str] = set()
_thread_lock = threading.Lock()
_thread: threading.Thread | None = None
_again = threading.Event()


def spool_dir() -> Path:
    return binding.folder() / "spool"


def _segment(text: str) -> str:
    text = _BAD.sub("_", str(text)).strip("_") or "_"
    return "_" if text in {".", ".."} else text


PREFIXES = ("events", "inferred")  # ses/events: what happened; ses/inferred: LLM readings


def node_id(kind: str, source_id: str, prefix: str = "events") -> str:
    if prefix not in PREFIXES:
        raise ValueError(f"unknown ledger prefix {prefix!r}")
    parts = [_segment(p) for p in str(source_id).split("/") if p.strip()] or ["_"]
    value = "/".join(["ses", prefix, _segment(kind), *parts])
    if len(value) > 256:
        digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]
        value = value[:239].rstrip("/") + "-" + digest
    return value


# ---- project resolution --------------------------------------------------------


def _resolve(ref) -> dict | None:
    if not ref:
        return None
    if isinstance(ref, dict):
        return ref if ref.get("id") else None
    if isinstance(ref, (list, tuple)):
        for item in ref:
            found = _resolve(item)
            if found:
                return found
        return None
    text = str(ref).strip()
    if not text:
        return None
    if "/" in text or "\\" in text or ":" in text:
        return binding.project_for_folder(text)
    found = binding.project_named(text)
    if found:
        return found
    from ..handles import HandleStore

    handle = HandleStore().project_for_handle(text)
    return binding.project_named(handle) if handle else None


def _binding(ref) -> dict | None:
    project = _resolve(ref)
    record = binding.binding_for(project)
    if record and record.get("ses") and record.get("space_id"):
        return dict(record, project=project.get("handle") or record.get("project"))
    return None


# ---- spool ----------------------------------------------------------------------


def _paths(project: str) -> tuple[Path, Path, Path]:
    stem = spool_dir() / _segment(project)
    return stem.with_suffix(".jsonl"), stem.with_suffix(".sent"), stem.with_suffix(".lock")


class _Lock:
    """A short cross-process file lock (append and compaction), waiting up to ``wait``."""

    def __init__(self, path: Path, wait: float):
        self.path, self.wait, self.cm, self.held = path, wait, None, False

    def __enter__(self):
        from ..desk.runtime import claim

        deadline = time.monotonic() + self.wait
        while True:
            cm = claim(self.path)
            if cm.__enter__():
                self.cm, self.held = cm, True
                return True
            cm.__exit__(None, None, None)
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.02)

    def __exit__(self, *exc):
        if self.cm is not None:
            self.cm.__exit__(None, None, None)
        return False


def _clean(value):
    """Cuebook refuses null members: omit them (and empty lists) at every depth."""
    if isinstance(value, dict):
        return {k: _clean(v) for k, v in value.items() if v is not None and v != []}
    if isinstance(value, list):
        return [_clean(v) for v in value if v is not None]
    return value


def emit(
    project_ref, kind, source_id, data=None, at=None, note=None, prefix="events"
) -> str | None:
    """Spool one event for the caller's bound project; returns its node id or None."""
    try:
        if not binding.enabled():
            return None
        record = _binding(project_ref)
        if not record:
            return None
        project = record["project"]
        data = dict(data or {})
        note = str(note or data.pop("note", "") or f"{kind} {source_id}")[:1000]
        ext = _clean(json.loads(json.dumps(data, default=str)))
        ext.update(kind=kind, source=str(source_id), project=project)
        if prefix == "inferred":
            ext["inferred"] = True
        node = {
            "type": "Source",
            "id": node_id(kind, source_id, prefix),
            "schema": "cue.observation@1",
            "t": client.now_iso(at),
            "data": {"note": note, "ext": ext},
        }
        line = json.dumps({"project": project, "node": node}, ensure_ascii=False) + "\n"
        spool, _, lock = _paths(project)
        spool.parent.mkdir(parents=True, exist_ok=True)
        size = spool.stat().st_size if spool.exists() else 0
        if size + len(line.encode("utf-8")) > SPOOL_LIMIT:
            if project not in _warned:
                _warned.add(project)
                log.warning("Cuebook spool for %s is full (50 MB); dropping new events", project)
                try:
                    spool.with_suffix(".full").write_text(str(time.time()), encoding="utf-8")
                except OSError:
                    pass
            return None
        with _Lock(lock, 2.0):
            with open(spool, "a", encoding="utf-8") as stream:
                stream.write(line)
        if BACKGROUND:
            drain_async()
        return node["id"]
    except Exception:  # an event must never break the host code path
        log.debug("cuebook emit failed", exc_info=True)
        return None


def safe(fn, *args, **kwargs) -> None:
    """Run a note-building hook; any error is swallowed."""
    try:
        fn(*args, **kwargs)
    except Exception:
        log.debug("cuebook hook failed", exc_info=True)


# ---- drain ----------------------------------------------------------------------


def _credentials(record: dict) -> tuple[str, str] | None:
    project = record["project"]
    cached = _keys.get(project)
    if isinstance(cached, tuple):
        return cached
    if isinstance(cached, float) and cached > time.time():
        return None
    try:
        values = vault.get_many([record["ses"], record["space_id"]])
    except Exception:
        values = {}
    key, space = values.get(record["ses"]), values.get(record["space_id"])
    if not key or not space:
        _keys[project] = time.time() + 600.0
        return None
    _keys[project] = (key, space)
    return key, space


def _record_for(project: str) -> dict | None:
    for record in binding.load().values():
        if isinstance(record, dict) and record.get("project") == project:
            if record.get("ses") and record.get("space_id"):
                return record
    return None


def _read(spool: Path) -> list[tuple[str, dict]]:
    rows = []
    try:
        text = spool.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return rows
    for raw in text.splitlines():
        try:
            node = json.loads(raw)["node"]
            rows.append((node["id"], node))
        except (ValueError, KeyError, TypeError):
            continue
    return rows


def _sent(path: Path) -> set[str]:
    try:
        return {line for line in path.read_text(encoding="utf-8").splitlines() if line}
    except (OSError, UnicodeError):
        return set()


def _send(key: str, space: str, nodes: list[dict]) -> list[str]:
    """Ids that landed (or already existed). Raises on a network or server failure."""
    try:
        client.write_batch(key, space, nodes, strict=True, timeout=TIMEOUT)
        return [n["id"] for n in nodes]
    except client.CuebookError as error:
        if error.status >= 500 or error.status in (401, 403, 408, 429):
            raise
    # The batch is atomic, so one existing id fails it: send one by one.
    done = []
    for node in nodes:
        try:
            client.write_node(key, space, node, strict=True, timeout=TIMEOUT)
        except client.CuebookError as error:
            if error.status >= 500 or error.status in (401, 403, 408, 429):
                raise
            if error.status != 409:
                problems = [
                    e.get("path") for e in error.body.get("errors") or () if isinstance(e, dict)
                ]
                log.warning("Cuebook refused event %s: %s %s", node["id"], error.detail, problems)
        done.append(node["id"])
    return done


def _drain_project(project: str, limit: int) -> int:
    spool, sent_path, lock = _paths(project)
    if not spool.exists() or spool.stat().st_size == 0:
        return 0
    if _backoff.get(project, 0) > time.time():
        return 0
    record = _record_for(project)
    if not record:
        return 0
    from ..desk.runtime import claim

    with claim(spool.with_suffix(".drain")) as mine:
        if not mine:
            return 0
        sent = _sent(sent_path)
        pending, seen = [], set(sent)
        for nid, node in _read(spool):
            if nid not in seen:
                seen.add(nid)
                pending.append(node)
        pending = pending[:limit]
        count = 0
        if pending:
            creds = _credentials(record)
            if not creds:
                return 0
            try:
                for start in range(0, len(pending), BATCH):
                    done = _send(*creds, pending[start : start + BATCH])
                    with open(sent_path, "a", encoding="utf-8") as stream:
                        stream.write("".join(i + "\n" for i in done))
                    sent.update(done)
                    count += len(done)
            except (client.CuebookError, OSError, ValueError):
                _backoff[project] = time.time() + RETRY_AFTER
                log.info(
                    "Cuebook unreachable for %s; %d events wait", project, len(pending) - count
                )
        _compact(spool, sent_path, lock, sent)
        return count


def _compact(spool: Path, sent_path: Path, lock: Path, sent: set[str]) -> None:
    """Drop sent lines from the spool; the sent index then starts empty again."""
    with _Lock(lock, 2.0) as held:
        if not held or not sent:
            return
        try:
            lines = [raw for raw in spool.read_text(encoding="utf-8").splitlines() if raw.strip()]
            drop = sent | {None}
            kept = [raw for raw in lines if _line_id(raw) not in drop]
            if len(kept) == len(lines):
                return
            temp = spool.with_suffix(".tmp")
            temp.write_text("".join(raw + "\n" for raw in kept), encoding="utf-8")
            os.replace(temp, spool)
            sent_path.write_text("", encoding="utf-8")
        except (OSError, UnicodeError):
            pass


def _line_id(raw: str) -> str | None:
    try:
        return json.loads(raw)["node"]["id"]
    except (ValueError, KeyError, TypeError):
        return None


def drain(project: str | None = None, limit: int = 2000) -> int:
    """Send unsent spooled events (all projects, or one); returns how many landed."""
    try:
        folder = spool_dir()
        if project is not None:
            names = [_segment(project)]
        else:
            try:
                names = [
                    p.stem for p in folder.iterdir() if p.suffix == ".jsonl" and p.stat().st_size
                ]
            except OSError:
                return 0
        total = 0
        for name in names:
            try:
                total += _drain_project(name, limit)
            except Exception:
                log.debug("cuebook drain failed for %s", name, exc_info=True)
        return total
    except Exception:
        return 0


def pending() -> bool:
    try:
        return any(p.suffix == ".jsonl" and p.stat().st_size for p in spool_dir().iterdir())
    except OSError:
        return False


def drain_async() -> None:
    """Drain in one daemon thread; a call while it runs makes it go round once more."""
    global _thread
    with _thread_lock:
        _again.set()
        if _thread is not None:
            return

        def run():
            global _thread
            while True:
                with _thread_lock:
                    if not _again.is_set():
                        _thread = None
                        return
                    _again.clear()
                drain()

        _thread = threading.Thread(target=run, name="cuebook-drain", daemon=True)
        _thread.start()
