"""Transactional desk state; Markdown files are replaceable projections of SQLite."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import tempfile
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from ..harnesses.desk_support import TOOLS
from ..paths import APP_CONFIG_DIR, env_path
from .time_format import eastern_time, format_deadline

MAX_TERMINAL_COUNT = 20
OVERVIEW_FIELDS = ("background", "current", "direction", "goal")
MAX_OVERVIEW_FIELD_CHARS = 6000


def validate_overview(overview):
    if not isinstance(overview, dict) or set(overview) != set(OVERVIEW_FIELDS):
        raise ValueError("overview requires background, current, direction and goal")
    if any(
        not isinstance(value, str) or not value.strip() or len(value) > MAX_OVERVIEW_FIELD_CHARS
        for value in overview.values()
    ):
        raise ValueError("overview values must be nonempty bounded strings")


def _overview_projection(overview, updated=None):
    """Fixed Markdown headings and inert prose; never mutate the stored model response."""
    if not isinstance(overview, dict) or not overview:
        return ""
    sections = ["## Overview"]
    for field in OVERVIEW_FIELDS:
        value = overview.get(field)
        if not isinstance(value, str) or not value.strip():
            continue
        # Remove terminal CSI controls, flatten whitespace, and quote Markdown syntax
        # so model-supplied headings/fences cannot reshape the exported document.
        value = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", value)
        value = "".join(ch for ch in value if not ord(ch) < 32 or ch in "\n\r\t")
        value = " ".join(value.split())
        value = re.sub(r"([\\`*_\[\]<>#])", r"\\\1", value)
        stamp = (updated or {}).get(field)
        dated = f"As of {_when(stamp)}.\n" if isinstance(stamp, (int, float)) else ""
        sections.append(f"### {field.title()}\n{dated}{value}")
    return "\n\n".join(sections)


class ConflictError(RuntimeError):
    """Another observation won the revision compare-and-swap."""


def _when(value):
    return (
        eastern_time(datetime.fromtimestamp(value, timezone.utc), seconds=True)
        if isinstance(value, (int, float))
        else "not observed"
    )


def _source_labels(snapshot):
    """``tool:session_id`` -> its handle (or title) and role, for citation keys."""
    labels = {}
    sources = [*snapshot.get("sources", []), *snapshot.get("observation", {}).get("sources", [])]
    try:
        from ..handles import HandleStore

        handles = HandleStore().display_handles()
    except Exception:
        handles = {}
    for source in sources:
        key = f"{source.get('tool')}:{source.get('session_id')}"
        if key in labels:
            continue
        name = handles.get(key) or source.get("title") or key
        role = str(source.get("role") or "").replace("_", " ")
        labels[key] = f"{name} ({role})" if role else name
    return labels


def validate_decisions(decisions):
    if not isinstance(decisions, list) or len(decisions) > 100:
        raise ValueError("decisions must be a list of at most 100 items")
    keys = set()
    for item in decisions:
        if not isinstance(item, dict):
            raise ValueError("decision must be an object")
        if set(item) != {"key", "question", "context", "recommendation", "status", "evidence"}:
            raise ValueError("decision must contain exactly the documented fields")
        for field in ("key", "question", "context", "recommendation", "status"):
            if not isinstance(item.get(field), str) or len(item[field]) > 8000:
                raise ValueError(f"invalid decision {field}")
        if not item["key"].strip() or not item["question"].strip() or item["key"] in keys:
            raise ValueError("decision keys must be nonempty and unique; questions required")
        keys.add(item["key"])
        if item["status"] not in {"pending", "resolved", "superseded"}:
            raise ValueError("invalid decision status")
        evidence = item.get("evidence")
        if not isinstance(evidence, list) or not evidence or len(evidence) > 100:
            raise ValueError("decision evidence must be a nonempty list")
        if any(not isinstance(e, str) or not e.strip() or len(e) > 1000 for e in evidence):
            raise ValueError("evidence must contain short citation strings")


def bounded_decisions(decisions):
    """Keep all pending records and a bounded current view of the newest closed ones."""
    if not isinstance(decisions, list) or any(not isinstance(d, dict) for d in decisions):
        raise ValueError("decisions must be a list of objects")
    pending = [d for d in decisions if d.get("status") == "pending"]
    # Storage is the ledger, not the model context. Validate each record without
    # imposing the per-response list bound on the whole accumulated backlog.
    keys = [d.get("key") for d in decisions]
    if any(not isinstance(key, str) for key in keys) or len(set(keys)) != len(keys):
        raise ValueError("decision keys must be unique strings")
    for start in range(0, len(decisions), 100):
        validate_decisions(decisions[start : start + 100])
    terminal = [d for d in decisions if d.get("status") != "pending"]
    bounded = pending + terminal[-MAX_TERMINAL_COUNT:]
    return bounded


_VALID_DETAILS: dict = {}


def _remember(memo, valid):
    if len(_VALID_DETAILS) >= 4096:
        _VALID_DETAILS.clear()
    _VALID_DETAILS[memo] = valid


class Store:
    def __init__(self, root=None, *, readonly=False):
        self.root = (
            Path(root)
            if root is not None
            else env_path("AI_SESSIONS_DESK_DIR", APP_CONFIG_DIR / "desk")
        )
        self.path = self.root / "desk.sqlite3"
        self.readonly = readonly
        if readonly:
            return
        self.root.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")  # Serialize additive schema migration across viewers.
            db.execute(
                "CREATE TABLE IF NOT EXISTS desks "
                "(name TEXT PRIMARY KEY COLLATE NOCASE, data TEXT NOT NULL)"
            )
            from .notifications import create_tables

            create_tables(db)
            db.execute(
                "CREATE TABLE IF NOT EXISTS decision_details "
                "(desk TEXT COLLATE NOCASE, key TEXT, core_hash TEXT, context_hash TEXT, "
                "version INTEGER, data TEXT NOT NULL, PRIMARY KEY(desk,key))"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS decision_enrichment_attempts "
                "(desk TEXT COLLATE NOCASE, key TEXT, core_hash TEXT, context_hash TEXT, "
                "version INTEGER, status TEXT, checked_at REAL, source_hash TEXT, "
                "started_at REAL, attempt_token TEXT, retry_count INTEGER NOT NULL DEFAULT 0, "
                "PRIMARY KEY(desk,key,core_hash,context_hash,version))"
            )
            columns = {
                row[1] for row in db.execute("PRAGMA table_info(decision_enrichment_attempts)")
            }
            for column, kind in (
                ("started_at", "REAL"),
                ("attempt_token", "TEXT"),
                ("retry_count", "INTEGER NOT NULL DEFAULT 0"),
            ):
                if column not in columns:
                    db.execute(
                        f"ALTER TABLE decision_enrichment_attempts ADD COLUMN {column} {kind}"
                    )

            from .backlog import record, setup

            setup(db)
            from .discussion import setup as setup_discussion

            setup_discussion(db)
            for (name,) in db.execute(
                "SELECT name FROM desks WHERE name NOT IN (SELECT desk FROM decision_archive_migrations)"
            ).fetchall():
                # Idempotent import: unchanged requests keep their original age.
                record(db, self._get(db, name), imported=True)
                db.execute("INSERT INTO decision_archive_migrations VALUES (?)", (name,))

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(
            self.path.resolve().as_uri() + "?mode=ro" if self.readonly else self.path,
            timeout=15,
            uri=self.readonly,
        )
        try:
            db.execute("PRAGMA busy_timeout=15000")
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def _name(name):
        reserved = {"CON", "PRN", "AUX", "NUL"} | {
            f"{prefix}{n}" for prefix in ("COM", "LPT") for n in range(1, 10)
        }
        if (
            not isinstance(name, str)
            or not re.fullmatch(r"[\w-]{1,80}", name, re.ASCII)
            or name.upper() in reserved
        ):
            raise ValueError("desk name must contain 1–80 ASCII letters, digits, _ or -")
        return name

    def canonical_name(self, name):
        with self._connect() as db:
            row = db.execute("SELECT name FROM desks WHERE name=?", (name,)).fetchone()
        if row is None:
            raise KeyError(name)
        return row[0]

    @staticmethod
    def _get(db, name):
        row = db.execute("SELECT data FROM desks WHERE name=?", (name,)).fetchone()
        if row is None:
            raise KeyError(name)
        snapshot = json.loads(row[0])
        snapshot.setdefault("coordinator_epoch", 0)
        snapshot["decision_details"] = {}
        snapshot["decision_enrichment"] = {}
        snapshot["explicit_requests"] = []
        snapshot["response_delivery"] = {}
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='desk_requests'").fetchone():
            snapshot["explicit_requests"] = [
                json.loads(data)
                for (data,) in db.execute(
                    "SELECT data FROM desk_requests WHERE desk=? ORDER BY rowid", (name,)
                )
            ]
        if (
            snapshot["explicit_requests"]
            and db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='desk_request_handoffs'"
            ).fetchone()
        ):
            requests = {item["id"]: item for item in snapshot["explicit_requests"]}
            for (data,) in db.execute(
                "SELECT data FROM desk_request_handoffs WHERE desk=? ORDER BY rowid", (name,)
            ):
                handoff = json.loads(data)
                item = requests.get(handoff["request_id"])
                if item and (handoff["revision"], handoff["turn"]) == (
                    item["revision"],
                    item["turn"],
                ):
                    delivery = handoff["state"]
                    if handoff.get("invalidated") and delivery in {
                        "submitted",
                        "uncertain",
                        "acknowledged",
                    }:
                        delivery += "_invalidated"
                    snapshot["response_delivery"][item["id"]] = delivery
        cores = {d["key"]: d for d in snapshot["decisions"]}
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='decision_details'").fetchone():
            from .decisions import core_fingerprint, validate_details, validate_evidence

            pinned = json.dumps(
                [
                    [s.get("tool"), s.get("session_id"), s.get("storage"), s.get("home")]
                    for s in snapshot["sources"]
                ]
            )
            for key, fingerprint, value in db.execute(
                "SELECT key,core_hash,data FROM decision_details WHERE desk=?", (name,)
            ):
                if key not in cores or core_fingerprint(cores[key]) != fingerprint:
                    continue
                # Validation resolves every evidence path; a desk with a long history
                # spent most of each read on it. The verdict depends only on the stored
                # text and the pinned sources, so it is remembered.
                memo = (value, pinned)
                if _VALID_DETAILS.get(memo) is False:
                    continue
                try:
                    details = json.loads(value)
                    if memo not in _VALID_DETAILS:
                        validate_details(details)
                        validate_evidence(details["evidence"], snapshot["sources"])
                    snapshot["decision_details"][key] = details
                    _remember(memo, True)
                except (ValueError, TypeError, KeyError):
                    _remember(memo, False)
                    continue
        if db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='decision_enrichment_attempts'"
        ).fetchone():
            from .decisions import ENRICHMENT_LEASE_SECONDS, SCHEMA_VERSION, core_fingerprint

            columns = {
                row[1] for row in db.execute("PRAGMA table_info(decision_enrichment_attempts)")
            }
            started_column = "started_at" if "started_at" in columns else "NULL"
            for key, fingerprint, status, checked, started in db.execute(
                f"SELECT key,core_hash,status,checked_at,{started_column} FROM decision_enrichment_attempts "
                "WHERE desk=? AND version=? ORDER BY checked_at DESC,rowid DESC",
                (name, SCHEMA_VERSION),
            ):
                if (
                    key in snapshot["decision_enrichment"]
                    or key not in cores
                    or core_fingerprint(cores[key]) != fingerprint
                ):
                    continue
                if status == "claimed" and (
                    started is None or started + ENRICHMENT_LEASE_SECONDS <= time.time()
                ):
                    status = "expired"
                state = {
                    "claimed": "in_progress",
                    "expired": "failed",
                    "failed": "failed",
                    "success": "success",
                    "retry": "in_progress",
                }.get(status)
                if state is not None:
                    snapshot["decision_enrichment"][key] = {"status": state, "checked_at": checked}
        snapshot["decision_meta"] = {}
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='decision_lifecycle'").fetchone():
            snapshot["decision_meta"] = {
                key: dict(
                    first_seen=first,
                    last_changed=changed,
                    imported=bool(imported),
                    sequence=sequence,
                )
                for key, first, changed, imported, sequence in db.execute(
                    "SELECT key,first_seen,last_changed,imported,rowid FROM decision_lifecycle WHERE desk=?",
                    (name,),
                )
                if key in cores
            }
        from .discussion import hydrate

        hydrate(db, snapshot)
        from .backlog import audit

        snapshot["decision_review"] = {
            row["key"]: row["flags"] for row in audit(snapshot) if row["flags"]
        }
        return snapshot

    @staticmethod
    def _write(db, snapshot):
        db.execute(
            "UPDATE desks SET data=? WHERE name=?",
            (
                json.dumps(
                    {
                        k: v
                        for k, v in snapshot.items()
                        if k
                        not in (
                            "decision_details",
                            "decision_enrichment",
                            "explicit_requests",
                            "response_delivery",
                            "decision_meta",
                            "decision_review",
                            "decision_discussion",
                            "decision_drafts",
                        )
                    },
                    ensure_ascii=False,
                    allow_nan=False,
                ),
                snapshot["name"],
            ),
        )

    @staticmethod
    def _clean_sources(sources):
        if not isinstance(sources, list) or not sources or len(sources) > 32:
            raise ValueError("choose between 1 and 32 explicit native sources")
        chosen = []
        for source in sources:
            if not isinstance(source, dict) or any(
                not isinstance(source.get(k), str) or not source[k].strip()
                for k in ("tool", "session_id", "storage")
            ):
                raise ValueError("sources require tool, session_id and storage")
            ref = {k: source[k] for k in ("tool", "session_id", "storage")}
            for field in ("role", "title", "home"):
                if field in source:
                    if not isinstance(source[field], str) or len(source[field]) > 2000:
                        raise ValueError(f"source {field} must be short text")
                    ref[field] = source[field]
            if "home" in ref and not ref["home"].strip():
                raise ValueError("source home must be nonempty text")
            if not any(
                all(ref.get(k) == item.get(k) for k in ("tool", "session_id", "storage", "home"))
                for item in chosen
            ):
                chosen.append(ref)
        return chosen

    def create(self, name, sources, cwd):
        self._name(name)
        chosen = self._clean_sources(sources)
        snapshot = dict(
            name=name,
            cwd=str(cwd),
            revision=0,
            coordinator_epoch=0,
            sources=chosen,
            review="",
            overview={},
            decisions=[],
            decision_details={},
            decision_meta={},
            decision_review={},
            decision_discussion={},
            decision_drafts={},
            observed_at=None,
            updated_at=time.time(),
            error=None,
            observation={},
            seen_at=None,
            agents={},
            attempted_at=None,
            attempted_coverage=[],
        )
        with self._connect() as db:
            try:
                db.execute("INSERT INTO desks VALUES (?, ?)", (name, json.dumps(snapshot)))
            except sqlite3.IntegrityError as exc:
                raise ValueError(f"desk already exists: {name}") from exc
        snapshot["decision_enrichment"] = {}
        snapshot["explicit_requests"] = []
        snapshot["response_delivery"] = {}
        return snapshot

    def get(self, name):
        with self._connect() as db:
            return self._get(db, name)

    def list(self):
        if self.readonly and not self.path.exists():
            return []
        with self._connect() as db:
            return [
                self._get(db, row[0]) for row in db.execute("SELECT name FROM desks ORDER BY name")
            ]

    def set_team_sources(self, name, team):
        """Replace the watched team sessions; the supervisor (first source) stays."""
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            snapshot = self._get(db, name)
            primary = snapshot["sources"][0]
            chosen = self._clean_sources([primary, *[dict(source, role="team") for source in team]])
            if chosen[0] != primary:
                raise ValueError("the supervisor source cannot change here")
            snapshot["sources"] = chosen
            snapshot.update(revision=snapshot["revision"] + 1, updated_at=time.time())
            self._write(db, snapshot)
        return snapshot

    def update_primary_source(self, name, expected_revision, source):
        """Replace the operational target without disturbing dialogue or team sources."""
        if type(expected_revision) is not int or expected_revision < 0:
            raise ValueError("expected_revision must be a nonnegative integer")
        if not isinstance(source, dict) or any(
            not isinstance(source.get(key), str) or not source[key].strip()
            for key in ("tool", "session_id", "storage")
        ):
            raise ValueError("sources require tool, session_id and storage")
        source = {
            key: source[key]
            for key in ("tool", "session_id", "storage", "title", "home")
            if key in source
        }
        if "home" in source and (
            not isinstance(source["home"], str)
            or not source["home"].strip()
            or len(source["home"]) > 2000
        ):
            raise ValueError("source home must be nonempty short text")
        if "title" in source and (
            not isinstance(source["title"], str) or len(source["title"]) > 2000
        ):
            raise ValueError("source title must be short text")
        source["role"] = "supervisor"
        from .wake import dispatch_guard

        with dispatch_guard(self, name), self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            snapshot = self._get(db, name)
            if snapshot["revision"] != expected_revision:
                raise ConflictError(f"desk {name} changed during target selection")
            if snapshot["sources"][0] == source:
                return snapshot
            previous = snapshot["sources"][0]
            if any(previous.get(key) != source.get(key) for key in ("tool", "session_id", "home")):
                snapshot["coordinator_epoch"] += 1
                if db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='desk_wake_config'"
                ).fetchone():
                    wake_row = db.execute(
                        "SELECT data FROM desk_wake_config WHERE desk=?", (name,)
                    ).fetchone()
                    if wake_row:
                        wake_config = json.loads(wake_row[0])
                        wake_config.update(paused=True, coordinator_changed=True)
                        db.execute(
                            "UPDATE desk_wake_config SET data=? WHERE desk=?",
                            (json.dumps(wake_config, ensure_ascii=False), name),
                        )
                for item in snapshot["explicit_requests"]:
                    if item["state"] in {"open", "waiting_coordinator", "deferred"}:
                        item["needs_review"] = True
                        db.execute(
                            "UPDATE desk_requests SET data=? WHERE desk=? AND request_id=?",
                            (json.dumps(item, ensure_ascii=False), name, item["id"]),
                        )
                if snapshot["explicit_requests"]:
                    for operation, raw in db.execute(
                        "SELECT operation_id,data FROM desk_request_handoffs WHERE desk=?", (name,)
                    ).fetchall():
                        handoff = json.loads(raw)
                        if handoff["state"] in {"queued", "uncertain", "submitted", "acknowledged"}:
                            if handoff["state"] == "queued":
                                handoff["state"] = "canceled"
                            else:
                                handoff["invalidated"] = True
                            db.execute(
                                "UPDATE desk_request_handoffs SET data=? WHERE desk=? AND operation_id=?",
                                (json.dumps(handoff, ensure_ascii=False), name, operation),
                            )
                    db.execute(
                        "UPDATE desk_request_alerts SET state='canceled' WHERE desk=? AND state='queued'",
                        (name,),
                    )
            snapshot["sources"][0] = source
            snapshot.update(revision=expected_revision + 1, updated_at=time.time())
            self._write(db, snapshot)
        return snapshot

    def publish(self, name, expected_revision, observation, review, decisions, *, overview=None):
        if type(expected_revision) is not int or expected_revision < 0:
            raise ValueError("expected_revision must be a nonnegative integer")
        if not isinstance(review, str) or len(review) > 64000:
            raise ValueError("review must be text of at most 64000 characters")
        # Remember even terminal keys omitted from the bounded display projection.
        all_keys = (
            [item.get("key") for item in decisions if isinstance(item, dict)]
            if isinstance(decisions, list)
            else []
        )
        decisions = json.loads(json.dumps(decisions, allow_nan=False))
        bounded_decisions(decisions)
        if any(not isinstance(key, str) or not key.strip() or len(key) > 8000 for key in all_keys):
            raise ValueError("invalid decision key")
        if not isinstance(observation, dict):
            raise ValueError("observation must be an object")
        # Copy caller-owned objects and reject non-JSON metadata before acquiring a write lock.
        observation, decisions = json.loads(json.dumps([observation, decisions], allow_nan=False))
        if overview is not None:
            validate_overview(overview)
            overview = json.loads(json.dumps(overview, allow_nan=False))
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            snapshot = self._get(db, name)
            if snapshot["revision"] != expected_revision:
                raise ConflictError(f"desk {name} changed during observation")
            from .backlog import record

            # Archive complete before/after versions before trimming closed display rows.
            record(db, snapshot)
            dismissed = {
                key: json.loads(data)
                for key, data in db.execute(
                    "SELECT key,data FROM decision_history WHERE desk=? AND note IS NOT NULL AND event='superseded' ORDER BY recorded_at,rowid",
                    (name,),
                )
            }
            decisions = [
                dismissed[d["key"]] if d["status"] == "pending" and d["key"] in dismissed else d
                for d in decisions
            ]
            from .discussion import completed

            closed_by_user = completed(snapshot)
            decisions = [
                dict(d, status="resolved") if d["key"] in closed_by_user else d for d in decisions
            ]
            incoming = {d["key"] for d in decisions}
            decisions = [
                d
                for d in snapshot["decisions"]
                if d["status"] == "pending" and d["key"] not in incoming
            ] + decisions
            from .decisions import core_fingerprint

            old_cores = {d["key"]: d for d in snapshot["decisions"]}
            same_keys = {
                d["key"]
                for d in decisions
                if d["key"] in old_cores
                and core_fingerprint(d) == core_fingerprint(old_cores[d["key"]])
            }
            archived_details = {
                k: v for k, v in snapshot.get("decision_details", {}).items() if k in same_keys
            }
            record(db, dict(snapshot, decisions=decisions, decision_details=archived_details))
            decisions = bounded_decisions(decisions)
            from .notifications import record_publication

            record_publication(db, snapshot, decisions, all_keys)
            now = time.time()
            if overview is not None:
                previous = snapshot.get("overview") or {}
                stamps = dict(snapshot.get("overview_updated") or {})
                for field, value in overview.items():
                    # Only a change has a known time; a section carried over from
                    # before dating began stays undated rather than looking new.
                    if previous.get(field) != value:
                        stamps[field] = now
                snapshot["overview"] = overview
                snapshot["overview_updated"] = stamps
            snapshot.update(
                revision=expected_revision + 1,
                observation=observation,
                review=review,
                decisions=decisions,
                observed_at=observation.get("observed_at", now),
                updated_at=now,
                error=None,
                attempted_at=now,
                attempted_coverage=observation.get("sources", []),
            )
            self._write(db, snapshot)
            # An older publisher omits details. The sidecar remains authoritative;
            # material ask changes are filtered rather than copied into core JSON.
            snapshot = self._get(db, name)
            from .decisions import ENRICHMENT_LEASE_SECONDS, core_fingerprint

            hashes = {d["key"]: core_fingerprint(d) for d in decisions}
            for key, fingerprint in db.execute(
                "SELECT key,core_hash FROM decision_enrichment_attempts WHERE desk=?", (name,)
            ).fetchall():
                if hashes.get(key) != fingerprint:
                    db.execute(
                        "DELETE FROM decision_enrichment_attempts WHERE desk=? AND key=? AND core_hash=? "
                        "AND NOT(status='claimed' AND started_at>?)",
                        (name, key, fingerprint, time.time() - ENRICHMENT_LEASE_SECONDS),
                    )
        return snapshot

    def decision_history(self, name, *, limit=100, offset=0):
        if not 1 <= limit <= 200 or offset < 0:
            raise ValueError("history page must have 1–200 records and a nonnegative offset")
        with self._connect() as db:
            self._get(db, name)
            return [
                dict(
                    key=key,
                    decision=json.loads(data),
                    details=json.loads(details),
                    recorded_at=stamp,
                    event=event,
                    note=note,
                )
                for key, data, details, stamp, event, note in db.execute(
                    "SELECT key,data,details,recorded_at,event,note FROM decision_history WHERE desk=? ORDER BY recorded_at DESC,rowid DESC LIMIT ? OFFSET ?",
                    (name, limit, offset),
                )
            ]

    def dismiss_decision(self, name, key, expected_revision, reason):
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 2000:
            raise ValueError("give a short reason for dismissing this request")
        from .backlog import record

        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            snapshot = self._get(db, name)
            if snapshot["revision"] != expected_revision:
                raise ConflictError("Desk changed; list decisions again before dismissing")
            selected = next(
                (d for d in snapshot["decisions"] if d["key"] == key and d["status"] == "pending"),
                None,
            )
            if selected is None:
                raise ValueError("request is no longer pending; list decisions again")
            record(db, snapshot)
            selected["status"] = "superseded"
            record(db, dict(snapshot, decisions=[selected]), note=reason.strip())
            snapshot["decisions"] = bounded_decisions(snapshot["decisions"])
            snapshot.update(revision=expected_revision + 1, updated_at=time.time())
            self._write(db, snapshot)
            return self._get(db, name)

    def decision_enrichment_order(self, name):
        with self._connect() as db:
            return dict(
                db.execute(
                    "SELECT key,MAX(checked_at) FROM decision_enrichment_attempts WHERE desk=? GROUP BY key",
                    (name,),
                )
            )

    def claim_decision_enrichment(
        self, name, key, core_hash, context_hash, *, force=False, source_hash=None
    ):
        """Claim before calling the model; cached failures and interrupted claims stay cached."""
        from .decisions import (
            ENRICHMENT_LEASE_SECONDS,
            SCHEMA_VERSION,
            core_fingerprint,
            source_fingerprint,
        )

        if not isinstance(context_hash, str) or not context_hash or len(context_hash) > 200:
            raise ValueError("invalid context fingerprint")
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            snapshot = self._get(db, name)
            core = next((d for d in snapshot["decisions"] if d["key"] == key), None)
            if core is None or core["status"] != "pending" or core_fingerprint(core) != core_hash:
                return False
            current_sources = source_fingerprint(snapshot)
            if source_hash is not None and source_hash != current_sources:
                return False
            now = time.time()
            cutoff = now - ENRICHMENT_LEASE_SECONDS
            # The lease start is immutable. Polls/force never extend or steal a
            # live claim, including a claim for a different context/core of this key.
            db.execute(
                "UPDATE decision_enrichment_attempts SET status='expired' WHERE desk=? AND key=? "
                "AND status='claimed' AND (started_at IS NULL OR started_at<=?)",
                (name, key, cutoff),
            )
            if db.execute(
                "SELECT 1 FROM decision_enrichment_attempts WHERE desk=? AND key=? "
                "AND status='claimed' AND started_at>?",
                (name, key, cutoff),
            ).fetchone():
                db.execute(
                    "UPDATE decision_enrichment_attempts SET checked_at=? WHERE desk=? AND key=? "
                    "AND status='claimed' AND started_at>?",
                    (now, name, key, cutoff),
                )
                return False
            if (
                not force
                and db.execute(
                    "SELECT 1 FROM decision_enrichment_attempts WHERE desk=? AND key=? "
                    "AND core_hash=? AND status='expired'",
                    (name, key, core_hash),
                ).fetchone()
            ):
                db.execute(
                    "UPDATE decision_enrichment_attempts SET checked_at=? WHERE desk=? AND key=? "
                    "AND core_hash=? AND status='expired'",
                    (now, name, key, core_hash),
                )
                return False
            args = (name, key, core_hash, context_hash, SCHEMA_VERSION)
            existing = db.execute(
                "SELECT status,started_at,retry_count FROM decision_enrichment_attempts WHERE desk=? AND key=? "
                "AND core_hash=? AND context_hash=? AND version=?",
                args,
            ).fetchone()
            retry_count = (existing[2] or 0) if existing else 0
            retry_due = bool(
                existing
                and existing[0] == "failed"
                and retry_count < 2
                and now - (existing[1] or now) >= 60 * (5**retry_count)
            )
            if existing and not force and existing[0] != "retry" and not retry_due:
                db.execute(
                    "UPDATE decision_enrichment_attempts SET checked_at=? WHERE desk=? AND key=? "
                    "AND core_hash=? AND context_hash=? AND version=?",
                    (time.time(), *args),
                )
                return False
            db.execute(
                "INSERT OR REPLACE INTO decision_enrichment_attempts "
                "(desk,key,core_hash,context_hash,version,status,checked_at,source_hash,started_at,attempt_token,retry_count) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    *args,
                    "claimed",
                    now,
                    current_sources,
                    now,
                    token := uuid.uuid4().hex,
                    0 if force else retry_count + int(retry_due),
                ),
            )
            if force:
                db.execute(
                    "UPDATE decision_enrichment_attempts SET status='failed' WHERE desk=? AND key=? "
                    "AND core_hash=? AND status='expired'",
                    (name, key, core_hash),
                )
            # Bound changing context histories while preserving every pending core/detail.
            db.execute(
                "DELETE FROM decision_enrichment_attempts WHERE desk=? AND key=? AND status!='claimed' AND rowid NOT IN "
                "(SELECT rowid FROM decision_enrichment_attempts WHERE desk=? AND key=? "
                "ORDER BY checked_at DESC LIMIT 16)",
                (name, key, name, key),
            )
            return token

    def retry_decision_background(self, name, key, core_hash):
        from .decisions import ENRICHMENT_LEASE_SECONDS, core_fingerprint

        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            snapshot = self._get(db, name)
            core = next((d for d in snapshot["decisions"] if d["key"] == key), None)
            if core is None or core["status"] != "pending" or core_fingerprint(core) != core_hash:
                raise ConflictError("Question changed; review the current question")
            changed = db.execute(
                "UPDATE decision_enrichment_attempts SET status='retry',checked_at=0,retry_count=0 WHERE desk=? AND key=? AND core_hash=? AND (status IN ('failed','expired') OR (status='claimed' AND (started_at IS NULL OR started_at<=?)))",
                (snapshot["name"], key, core_hash, time.time() - ENRICHMENT_LEASE_SECONDS),
            ).rowcount
            if not changed:
                raise ConflictError("Background lookup is already in progress")

    def finish_decision_enrichment(self, name, key, core_hash, context_hash, *, attempt_token=None):
        from .decisions import SCHEMA_VERSION

        with self._connect() as db:
            db.execute(
                "UPDATE decision_enrichment_attempts SET status='failed' WHERE desk=? AND key=? "
                "AND core_hash=? AND context_hash=? AND version=? AND status='claimed' AND attempt_token=?",
                (name, key, core_hash, context_hash, SCHEMA_VERSION, attempt_token),
            )

    def publish_decision_details(
        self, name, expected_revision, key, core_hash, context_hash, details, *, attempt_token=None
    ):
        """Commit details and revision together, without touching core status or notifications."""
        from .decisions import (
            ENRICHMENT_LEASE_SECONDS,
            SCHEMA_VERSION,
            core_fingerprint,
            source_fingerprint,
            validate_details,
            validate_evidence,
        )

        validate_details(details)
        details = json.loads(json.dumps(details, allow_nan=False))
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            snapshot = self._get(db, name)
            core = next((d for d in snapshot["decisions"] if d["key"] == key), None)
            if (
                type(expected_revision) is not int
                or expected_revision < 0
                or expected_revision > snapshot["revision"]
                or core is None
                or core["status"] != "pending"
                or core_fingerprint(core) != core_hash
            ):
                raise ConflictError("decision changed during enrichment")
            validate_evidence(details["evidence"], snapshot["sources"])
            args = (name, key, core_hash, context_hash, SCHEMA_VERSION)
            claim = db.execute(
                "SELECT status,source_hash,started_at,attempt_token FROM decision_enrichment_attempts WHERE desk=? AND key=? "
                "AND core_hash=? AND context_hash=? AND version=?",
                args,
            ).fetchone()
            if (
                not claim
                or claim[0] != "claimed"
                or claim[1] != source_fingerprint(snapshot)
                or claim[2] is None
                or claim[2] + ENRICHMENT_LEASE_SECONDS <= time.time()
                or not attempt_token
                or claim[3] != attempt_token
            ):
                raise ConflictError("enrichment attempt is no longer claimed")
            from .discussion import capture

            capture(db, snapshot)
            db.execute(
                "INSERT OR REPLACE INTO decision_details VALUES (?,?,?,?,?,?)",
                (*args, json.dumps(details, ensure_ascii=False)),
            )
            db.execute(
                "UPDATE decision_enrichment_attempts SET status='success' WHERE desk=? AND key=? "
                "AND core_hash=? AND context_hash=? AND version=?",
                args,
            )
            snapshot.update(revision=snapshot["revision"] + 1, updated_at=time.time())
            self._write(db, snapshot)
            result = self._get(db, name)
            capture(db, result)
            return result

    def fail(self, name, error):
        return self._fail(name, error)

    def _fail(self, name, error, expected_revision=None, coverage=None):
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            snapshot = self._get(db, name)
            if expected_revision is not None and snapshot["revision"] != expected_revision:
                return snapshot
            snapshot.update(
                error=str(error)[:2000],
                updated_at=time.time(),
                revision=snapshot["revision"] + 1,
                attempted_at=time.time(),
            )
            if coverage is not None:
                snapshot["attempted_coverage"] = json.loads(json.dumps(coverage, allow_nan=False))
            self._write(db, snapshot)
        return snapshot

    def seen(self, name):
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            snapshot = self._get(db, name)
            snapshot["seen_at"] = time.time()
            self._write(db, snapshot)
        return snapshot

    def folder(self, name):
        """Safe per-desk directory for projections and launcher instructions."""
        self._name(name)
        snapshot = self.get(name)
        directory = self.root / snapshot["name"]
        directory.mkdir(exist_ok=True)
        if directory.is_symlink() or directory.resolve().parent != self.root.resolve():
            raise ValueError("desk directory must stay inside the desk root")
        return directory

    def bind_agent(self, name, tool, session_id, home):
        """Bind a native human conversation once; concurrent alternative IDs refuse."""
        if tool not in TOOLS or not isinstance(session_id, str) or not session_id:
            raise ValueError("agent requires claude/codex and a nonempty session ID")
        binding = {"session_id": session_id, "home": str(home)}
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            snapshot = self._get(db, name)
            agents = snapshot.setdefault("agents", {})
            if tool in agents:
                if agents[tool] != binding:
                    raise ConflictError(f"desk {name} already has a {tool} conversation")
                return snapshot
            agents[tool] = binding
            from .discussion import bind_waiting

            bind_waiting(db, snapshot)
            snapshot.update(revision=snapshot["revision"] + 1, updated_at=time.time())
            self._write(db, snapshot)
        return snapshot

    def export(self, name):
        """Serialize exporters with writers; each UTF-8 projection is atomically replaced.

        The pair is not a filesystem transaction: revision headers allow detection of a
        crash between replacements. SQLite remains authoritative.
        """
        directory = self.folder(name)
        paths = {
            "review": directory / "review.md",
            "decisions": directory / "explicit-decisions.md",
        }
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            snapshot = self._get(db, name)
            header = (
                f"Desk: {name} | revision: {snapshot['revision']}\n"
                f"Observed: {_when(snapshot['observed_at'])} | "
                f"Updated: {_when(snapshot['updated_at'])}\n"
                f"Model synthesis: {_when(snapshot['observation'].get('synthesized_at'))}\n"
                "Model synthesis; source statements are not independent verification.\n"
            )
            if snapshot["error"]:
                header += f"Stale / error: {snapshot['error']}\n"
                header += f"Last attempt: {_when(snapshot.get('attempted_at'))}\n"
                for source in snapshot.get("attempted_coverage", []):
                    header += (
                        f"Source {source['tool']}:{source['session_id']}: "
                        f"{source.get('status', 'unknown')}\n"
                    )
            if snapshot["observation"].get("partial"):
                header += "Partial coverage: history was omitted or a source is unavailable.\n"
            if snapshot["observation"].get("limitations"):
                header += f"Coverage: {snapshot['observation']['limitations']}\n"
            for source in snapshot["observation"].get("sources", []):
                detail = "partial" if source.get("partial") else "incremental"
                header += (
                    f"Source {source['tool']}:{source['session_id']}: "
                    f"{source.get('status', 'unknown')}, {detail}; "
                    f"observed {_when(source.get('observed_at'))}; "
                    f"modified {_when(source.get('source_modified_at'))}\n"
                )
            from .decisions import markdown_text
            from .requests import request_current

            pending = [
                d
                for d in snapshot["explicit_requests"]
                if d["state"] in {"open", "waiting_coordinator"}
            ]
            text = (
                "\n\n".join(
                    "## "
                    + markdown_text(d["request"]["question"])
                    + "\n"
                    + "Type: "
                    + markdown_text(d["request"]["kind"])
                    + "\n"
                    + "Task: "
                    + markdown_text(d["request"]["task"])
                    + "\n"
                    + "\n".join(
                        f"{title}: {markdown_text(format_deadline(d['request'][field]) if field == 'deadline' else d['request'][field])}"
                        for field, title in (
                            ("context", "Context"),
                            ("rationale", "Why this needs you"),
                            ("scope", "Scope"),
                            ("limit", "Limit"),
                            ("recommendation", "Recommendation"),
                            ("recommendation_reason", "Recommendation rationale"),
                            ("continues", "Work continuing"),
                            ("deadline", "Deadline"),
                            ("deferral_consequence", "If deferred"),
                        )
                        if d["request"].get(field)
                    )
                    + (
                        "\nOptions:\n"
                        + "\n".join(
                            f"{index}. {markdown_text(option['label'])}: {markdown_text(option['consequence'])}"
                            for index, option in enumerate(d["request"].get("options", []), start=1)
                        )
                        if d["request"].get("options")
                        else ""
                    )
                    + "\nStatus: "
                    + (
                        "Coordinator changed; request needs review"
                        if not request_current(snapshot, d)
                        else "Waiting for coordinator"
                        if d["state"] == "waiting_coordinator"
                        else "Waiting for you"
                    )
                    + f"\nRequest: {markdown_text(d['id'])} | revision {d['revision']} | turn {d['turn']}"
                    + "\nDiscussion: "
                    + (
                        "; ".join(
                            f"Revision {item['revision']} ({markdown_text(item['by'])}): {markdown_text(item['text'])}"
                            for item in d["discussion"]
                        )
                        or "None"
                    )
                    + "\nEvidence: "
                    + ", ".join(markdown_text(item) for item in d["request"]["evidence"])
                    for d in pending
                )
                or "No open coordinator requests."
            )
            from .discussion import completed

            recent = sorted(
                completed(snapshot).values(), key=lambda row: row["created_at"], reverse=True
            )[:5]
            if recent:
                text += "\n\n# Recently completed by you\n"
                for entry in recent:
                    card = entry["card"]
                    title = (card.get("details") or {}).get("summary") or card["decision"][
                        "question"
                    ]
                    text += "\n## " + markdown_text(title) + "\n"
                    if entry["text"]:
                        text += (
                            "User's completion comment: "
                            + markdown_text(entry["text"][:600])
                            + "\n"
                        )
                    text += (
                        "Full original comment/card: sessions desk show "
                        + json.dumps(name)
                        + " --json (decision_discussion).\n"
                    )
            review = snapshot["review"] or "Not observed yet."
            overview_text = _overview_projection(
                snapshot.get("overview"), snapshot.get("overview_updated")
            )
            if overview_text:
                review = overview_text + "\n\n## Review\n" + review
            try:
                from .activity import load as load_activity
                from .activity import markdown as activity_markdown

                team_text = activity_markdown(load_activity(self, name))
            except Exception:
                team_text = ""
            if team_text:
                review = team_text + "\n\n" + review
            from .citations import compact

            labels = _source_labels(snapshot)
            for kind, content in (
                ("review", compact(review, labels)),
                ("decisions", compact(text, labels)),
            ):
                fd, temp = tempfile.mkstemp(dir=directory, suffix=".tmp")
                try:
                    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                        record_header = header
                        if kind == "decisions":
                            record_header = header.replace(
                                "Model synthesis; source statements are not independent verification.",
                                "Coordinator requests; source statements are not independent verification.",
                            )
                        handle.write(record_header + "\n" + content + "\n")
                        handle.flush()
                        os.fsync(handle.fileno())
                    os.replace(temp, paths[kind])
                finally:
                    if os.path.exists(temp):
                        os.unlink(temp)
        return paths
