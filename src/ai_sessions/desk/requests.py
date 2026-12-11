"""Explicit coordinator-authored human requests and revision-safe mutations."""

from __future__ import annotations

import hashlib
import json
import re
import time

ALERT_LEASE_SECONDS = 180
# The inbox's "Use your best judgment" answer; valid for every request kind.
DELEGATE = "Use your best judgment and go ahead; no more input needed from me."


class RequestConflict(RuntimeError):
    """A request changed, or an operation identifier was reused."""


def _json(value):
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def _identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,120}", value):
        raise ValueError("invalid request or operation identifier")
    return value


def _text(value, name, *, required=True):
    if not isinstance(value, str) or len(value) > 8000 or (required and not value.strip()):
        raise ValueError(f"invalid {name}")
    return value


def _payload(value):
    if not isinstance(value, dict):
        raise ValueError("request must be an object")
    required = {
        "kind",
        "task",
        "question",
        "context",
        "rationale",
        "continues",
        "evidence",
    }
    optional = {
        "options",
        "recommendation",
        "deadline",
        "deferral_consequence",
        "scope",
        "limit",
        "recommendation_reason",
    }
    if not required <= value.keys() or value.keys() - required - optional:
        raise ValueError("request fields are invalid")
    value = {"recommendation": None, **value}
    if value["kind"] not in {"approval", "choice", "guidance"}:
        raise ValueError("invalid request kind")
    if value["kind"] == "approval":
        for field in ("scope", "limit"):
            _text(value.get(field), field)
    for field in required - {"kind", "evidence", "recommendation"}:
        _text(value[field], field)
    if value["recommendation"] is not None:
        _text(value["recommendation"], "recommendation", required=False)
    if value["recommendation"]:
        _text(value.get("recommendation_reason"), "recommendation reason")
    for field in ("deadline", "deferral_consequence", "scope", "limit", "recommendation_reason"):
        if field in value:
            _text(value[field], field, required=False)
    evidence = value["evidence"]
    if not isinstance(evidence, list) or not evidence or len(evidence) > 50:
        raise ValueError("request needs evidence")
    for item in evidence:
        _text(item, "evidence")
    options = value.get("options", [])
    if not isinstance(options, list) or len(options) > 20:
        raise ValueError("invalid options")
    for option in options:
        if not isinstance(option, dict) or set(option) != {"label", "consequence"}:
            raise ValueError("options require a label and consequence")
        _text(option["label"], "option label")
        _text(option["consequence"], "option consequence")
    if value["kind"] == "choice" and len(options) < 2:
        raise ValueError("a choice requires at least two options")
    if len({option["label"].strip().casefold() for option in options}) != len(options):
        raise ValueError("option labels must be unique")
    return json.loads(_json(value))


def _coordinator(snapshot, actor):
    from ..references import native_key

    source = next(
        (item for item in snapshot["sources"] if item.get("role") == "supervisor"),
        snapshot["sources"][0],
    )
    fields = ("tool", "session_id")
    if not isinstance(actor, dict) or any(
        actor.get(field) != source.get(field) for field in fields
    ):
        raise ValueError("actor is not the designated coordinator")
    if source.get("home") and not actor.get("home"):
        raise ValueError("actor is not the designated coordinator")
    if actor.get("home") and native_key(
        source["tool"], source["session_id"], source.get("home")
    ) != native_key(actor["tool"], actor["session_id"], actor["home"]):
        raise ValueError("actor is not the designated coordinator")
    if actor.get("home"):
        fields += ("home",)
    return {field: actor[field] for field in fields}


def coordinator_matches(snapshot, actor):
    try:
        _coordinator(snapshot, actor)
        return True
    except (ValueError, KeyError, IndexError, TypeError):
        return False


def request_current(snapshot, request):
    return not request.get("needs_review") and coordinator_matches(snapshot, request.get("actor"))


def _is_source_binding(sources, tool, binding):
    from ..references import native_key

    target = native_key(tool, binding["session_id"], binding["home"])
    return any(
        source.get("tool") == tool
        and source.get("session_id") == binding["session_id"]
        and native_key(tool, source["session_id"], source.get("home")) == target
        for source in sources
    )


class RequestStore:
    def __init__(self, store):
        self.store = store
        with store._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "CREATE TABLE IF NOT EXISTS desk_requests ("
                "desk TEXT COLLATE NOCASE, request_id TEXT, data TEXT NOT NULL, "
                "PRIMARY KEY(desk, request_id))"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS desk_request_operations ("
                "desk TEXT COLLATE NOCASE, operation_id TEXT, input_hash TEXT NOT NULL, "
                "result TEXT NOT NULL, PRIMARY KEY(desk, operation_id))"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS desk_request_history ("
                "desk TEXT COLLATE NOCASE, request_id TEXT, operation_id TEXT, "
                "data TEXT NOT NULL, created REAL NOT NULL, "
                "PRIMARY KEY(desk, operation_id))"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS desk_request_subscriptions ("
                "desk TEXT COLLATE NOCASE, recipient TEXT, PRIMARY KEY(desk, recipient))"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS desk_request_handoffs ("
                "desk TEXT COLLATE NOCASE, operation_id TEXT, data TEXT NOT NULL, "
                "PRIMARY KEY(desk, operation_id))"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS desk_request_alerts ("
                "desk TEXT COLLATE NOCASE, request_id TEXT, revision INTEGER, "
                "recipient TEXT, event_id TEXT NOT NULL, state TEXT NOT NULL, started_at REAL, "
                "PRIMARY KEY(desk, request_id, revision, recipient))"
            )
            columns = {row[1] for row in db.execute("PRAGMA table_info(desk_request_alerts)")}
            if "started_at" not in columns:
                db.execute("ALTER TABLE desk_request_alerts ADD COLUMN started_at REAL")

    def _mutate(self, name, request_id, operation_id, action, args):
        self.store._name(name)
        _identifier(request_id)
        _identifier(operation_id)
        if action != "open" and (
            type(args.get("revision")) is not int
            or args["revision"] < 1
            or type(args.get("expected_turn")) is not int
            or args["expected_turn"] < 0
        ):
            raise ValueError("request revision and turn must be nonnegative integers")
        fingerprint = hashlib.sha256(_json([request_id, action, args]).encode("utf-8")).hexdigest()
        with self.store._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            snapshot = self.store._get(db, name)
            prior = db.execute(
                "SELECT input_hash,result FROM desk_request_operations WHERE desk=? AND operation_id=?",
                (name, operation_id),
            ).fetchone()
            if prior:
                if prior[0] != fingerprint:
                    raise RequestConflict("operation identifier was already used")
                return json.loads(prior[1])
            row = db.execute(
                "SELECT data FROM desk_requests WHERE desk=? AND request_id=?", (name, request_id)
            ).fetchone()
            current = json.loads(row[0]) if row else None
            if action == "open":
                if current is not None:
                    raise RequestConflict("request already exists")
                actor = _coordinator(snapshot, args["actor"])
                current = {
                    "id": request_id,
                    "project": name,
                    "actor": actor,
                    "revision": 1,
                    "turn": 0,
                    "state": "open",
                    "request": _payload(args["request"]),
                    "discussion": [],
                }
            else:
                if (
                    current is None
                    or current["revision"] != args["revision"]
                    or current["turn"] != args["expected_turn"]
                ):
                    raise RequestConflict("request is missing or has changed")
                if action in {"clarify", "answer", "respond"}:
                    if current.get("needs_review"):
                        raise ValueError("request needs coordinator review before responding")
                if action in {"clarify", "answer"}:
                    _coordinator(snapshot, current["actor"])
                if action == "revise":
                    actor = _coordinator(snapshot, args["actor"])
                    if current["state"] not in {
                        "open",
                        "waiting_coordinator",
                        "answered",
                        "deferred",
                    }:
                        raise RequestConflict("request cannot be revised")
                    updated = _payload(args["request"])
                    if updated == current["request"] and not current.get("needs_review"):
                        raise RequestConflict("request did not materially change")
                    current.update(
                        actor=actor, revision=current["revision"] + 1, state="open", request=updated
                    )
                    current.pop("answer", None)
                    current.pop("needs_review", None)
                elif action == "clarify":
                    if current["state"] != "open":
                        raise RequestConflict("request is not awaiting a human response")
                    current["discussion"].append(
                        {
                            "by": "human",
                            "revision": current["revision"],
                            "text": _text(args["text"], "clarification"),
                        }
                    )
                    current["state"] = "waiting_coordinator"
                elif action == "respond":
                    _coordinator(snapshot, args["actor"])
                    if current["state"] != "waiting_coordinator":
                        raise RequestConflict("no clarification awaits the coordinator")
                    current["discussion"].append(
                        {
                            "by": "coordinator",
                            "revision": current["revision"],
                            "text": _text(args["text"], "reply"),
                        }
                    )
                    current["state"] = "open"
                elif action == "answer":
                    if current["state"] != "open":
                        raise RequestConflict("request is not awaiting a human response")
                    answer = _text(args["text"], "answer")
                    if answer == DELEGATE:
                        pass
                    elif current["request"]["kind"] == "approval" and answer not in {
                        "approve",
                        "decline",
                        "defer",
                    }:
                        raise ValueError("approval answer must be approve, decline or defer")
                    elif current["request"]["kind"] == "choice" and answer not in {
                        option["label"] for option in current["request"].get("options", [])
                    }:
                        raise ValueError("answer must match an offered option")
                    current["answer"] = answer
                    current["state"] = (
                        "deferred"
                        if answer == "defer" and current["request"]["kind"] == "approval"
                        else "answered"
                    )
                elif action == "close":
                    _coordinator(snapshot, args["actor"])
                    if current["state"] not in {"open", "waiting_coordinator", "deferred"}:
                        raise RequestConflict("request is already closed")
                    if args["state"] not in {"superseded", "expired"}:
                        raise ValueError("invalid close state")
                    current["state"] = args["state"]
                else:
                    raise ValueError("unknown request action")
                current["turn"] += 1
            if action in {"clarify", "answer"} and args.get("conversation"):
                current.setdefault("conversations", []).append(
                    {"revision": current["revision"], "text": args["conversation"]}
                )
            current["updated_at"] = time.time()
            encoded = _json(current)
            db.execute(
                "INSERT INTO desk_requests VALUES (?,?,?) ON CONFLICT(desk,request_id) "
                "DO UPDATE SET data=excluded.data",
                (name, request_id, encoded),
            )
            db.execute(
                "INSERT INTO desk_request_operations VALUES (?,?,?,?)",
                (name, operation_id, fingerprint, encoded),
            )
            db.execute(
                "INSERT INTO desk_request_history VALUES (?,?,?,?,?)",
                (name, request_id, operation_id, encoded, current["updated_at"]),
            )
            if action in {"clarify", "answer"}:
                handoff = {
                    "request_id": request_id,
                    "revision": current["revision"],
                    "turn": current["turn"],
                    "kind": action,
                    "text": args["text"],
                    **({"conversation": args["conversation"]} if args.get("conversation") else {}),
                    "actor": current["actor"],
                    "state": "queued",
                    "operation_id": operation_id,
                }
                db.execute(
                    "INSERT INTO desk_request_handoffs VALUES (?,?,?)",
                    (name, operation_id, _json(handoff)),
                )
            if action in {"revise", "clarify", "answer", "close"}:
                db.execute(
                    "UPDATE desk_request_alerts SET state='canceled' "
                    "WHERE desk=? AND request_id=? AND state='queued'",
                    (name, request_id),
                )
            if action in {"open", "revise"}:
                recipients = {
                    row[0]
                    for row in db.execute(
                        "SELECT recipient FROM desk_request_subscriptions WHERE desk=?", (name,)
                    ).fetchall()
                }
                for tool, binding in snapshot.get("agents", {}).items():
                    if (
                        not isinstance(binding, dict)
                        or not binding.get("home")
                        or not binding.get("session_id")
                    ):
                        continue
                    if _is_source_binding(snapshot["sources"], tool, binding):
                        continue
                    recipients.add(
                        _json(
                            {
                                "tool": tool,
                                "session_id": binding["session_id"],
                                "home": binding["home"],
                            }
                        )
                    )
                for recipient in recipients:
                    event_id = hashlib.sha256(
                        _json([name.casefold(), request_id, current["revision"], recipient]).encode(
                            "utf-8"
                        )
                    ).hexdigest()
                    db.execute(
                        "INSERT OR IGNORE INTO desk_request_alerts "
                        "(desk,request_id,revision,recipient,event_id,state) VALUES (?,?,?,?,?,?)",
                        (name, request_id, current["revision"], recipient, event_id, "queued"),
                    )
            snapshot.update(revision=snapshot["revision"] + 1, updated_at=current["updated_at"])
            self.store._write(db, snapshot)
            try:
                from ..cuebook import events as _cue

                _cue.desk_request(name, snapshot.get("cwd", ""), action, current)
            except Exception:
                pass
            return current

    def open(self, name, request_id, actor, request, operation_id):
        return self._mutate(
            name, request_id, operation_id, "open", {"actor": actor, "request": request}
        )

    def revise(self, name, request_id, revision, actor, request, operation_id, *, expected_turn):
        return self._mutate(
            name,
            request_id,
            operation_id,
            "revise",
            {
                "revision": revision,
                "actor": actor,
                "request": request,
                "expected_turn": expected_turn,
            },
        )

    def clarify(
        self, name, request_id, revision, text, operation_id, *, expected_turn, conversation=None
    ):
        args = {"revision": revision, "text": text, "expected_turn": expected_turn}
        if conversation:
            if len(conversation) > 8000:
                conversation = "(earlier turns cut)\n" + conversation[-7900:]
            args["conversation"] = _text(conversation, "conversation")
        return self._mutate(name, request_id, operation_id, "clarify", args)

    def respond(self, name, request_id, revision, actor, text, operation_id, *, expected_turn):
        return self._mutate(
            name,
            request_id,
            operation_id,
            "respond",
            {"revision": revision, "actor": actor, "text": text, "expected_turn": expected_turn},
        )

    def answer(
        self, name, request_id, revision, text, operation_id, *, expected_turn, conversation=None
    ):
        args = {"revision": revision, "text": text, "expected_turn": expected_turn}
        if conversation:
            if len(conversation) > 8000:
                conversation = "(earlier turns cut)\n" + conversation[-7900:]
            args["conversation"] = _text(conversation, "conversation")
        return self._mutate(name, request_id, operation_id, "answer", args)

    def close(self, name, request_id, revision, actor, state, operation_id, *, expected_turn):
        return self._mutate(
            name,
            request_id,
            operation_id,
            "close",
            {"revision": revision, "actor": actor, "state": state, "expected_turn": expected_turn},
        )

    def actionable(self, name):
        with self.store._connect() as db:
            snapshot = self.store._get(db, name)
            rows = db.execute("SELECT data FROM desk_requests WHERE desk=? ORDER BY rowid", (name,))
            return [
                item
                for (raw,) in rows
                if (item := json.loads(raw))["state"] == "open" and request_current(snapshot, item)
            ]

    def handoffs(self, name):
        with self.store._connect() as db:
            self.store._get(db, name)
            return [
                json.loads(raw)
                for (raw,) in db.execute(
                    "SELECT data FROM desk_request_handoffs WHERE desk=? ORDER BY rowid", (name,)
                )
            ]

    def drain_handoffs(self, name, sender, *, available=lambda event: True):
        for event in self.handoffs(name):
            if event["state"] != "queued":
                continue
            with self.store._connect() as db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute(
                    "SELECT data FROM desk_request_handoffs WHERE desk=? AND operation_id=?",
                    (name, event["operation_id"]),
                ).fetchone()
                current = json.loads(row[0]) if row else None
                if current is None or current["state"] != "queued":
                    continue
                request_row = db.execute(
                    "SELECT data FROM desk_requests WHERE desk=? AND request_id=?",
                    (name, event["request_id"]),
                ).fetchone()
                request = json.loads(request_row[0]) if request_row else None
                snapshot = self.store._get(db, name)
                try:
                    _coordinator(snapshot, event["actor"])
                    coordinator_current = True
                except ValueError:
                    coordinator_current = False
                eligible = (
                    request is not None
                    and request["revision"] == event["revision"]
                    and request["turn"] == event["turn"]
                    and request["actor"] == event["actor"]
                    and coordinator_current
                    and request_current(snapshot, request)
                )
                if not eligible:
                    current["state"] = "canceled"
                    db.execute(
                        "UPDATE desk_request_handoffs SET data=? WHERE desk=? AND operation_id=?",
                        (_json(current), name, event["operation_id"]),
                    )
                    continue
                if not available(event):
                    continue
                current["state"] = "uncertain"
                db.execute(
                    "UPDATE desk_request_handoffs SET data=? WHERE desk=? AND operation_id=?",
                    (_json(current), name, event["operation_id"]),
                )
            try:
                status = sender(event)
            except Exception:
                status = "uncertain"
            if status == "not_submitted":
                status = "queued"
            elif status not in {"submitted", "acknowledged", "uncertain", "canceled"}:
                status = "uncertain"
            if status != "uncertain":
                with self.store._connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    row = db.execute(
                        "SELECT data FROM desk_request_handoffs WHERE desk=? AND operation_id=?",
                        (name, event["operation_id"]),
                    ).fetchone()
                    current = json.loads(row[0]) if row else None
                    if current is None or current["state"] != "uncertain":
                        continue
                    current["state"] = (
                        "canceled" if status == "queued" and current.get("invalidated") else status
                    )
                    db.execute(
                        "UPDATE desk_request_handoffs SET data=? WHERE desk=? AND operation_id=?",
                        (_json(current), name, event["operation_id"]),
                    )

    def subscribe(self, name, recipient):
        _text(recipient, "recipient")
        with self.store._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.store._get(db, name)
            db.execute(
                "INSERT OR IGNORE INTO desk_request_subscriptions VALUES (?,?)", (name, recipient)
            )

    def sync_bound_alerts(self, name):
        with self.store._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            snapshot = self.store._get(db, name)
            for tool, binding in snapshot.get("agents", {}).items():
                if (
                    not isinstance(binding, dict)
                    or not binding.get("home")
                    or not binding.get("session_id")
                ):
                    continue
                if _is_source_binding(snapshot["sources"], tool, binding):
                    continue
                recipient = _json(
                    {"tool": tool, "session_id": binding["session_id"], "home": binding["home"]}
                )
                for item in snapshot["explicit_requests"]:
                    if item["state"] != "open" or not request_current(snapshot, item):
                        continue
                    event_id = hashlib.sha256(
                        _json([name.casefold(), item["id"], item["revision"], recipient]).encode(
                            "utf-8"
                        )
                    ).hexdigest()
                    db.execute(
                        "INSERT OR IGNORE INTO desk_request_alerts "
                        "(desk,request_id,revision,recipient,event_id,state) VALUES (?,?,?,?,?,?)",
                        (name, item["id"], item["revision"], recipient, event_id, "queued"),
                    )

    def alerts(self, name):
        with self.store._connect() as db:
            self.store._get(db, name)
            db.execute(
                "UPDATE desk_request_alerts SET state='uncertain' WHERE desk=? AND state='submitting' "
                "AND (started_at IS NULL OR started_at<=?)",
                (name, time.time() - ALERT_LEASE_SECONDS),
            )
            return [
                dict(zip(("id", "revision", "recipient", "event_id", "state"), row, strict=True))
                for row in db.execute(
                    "SELECT request_id,revision,recipient,event_id,state "
                    "FROM desk_request_alerts WHERE desk=? ORDER BY rowid",
                    (name,),
                )
            ]

    def drain_alerts(self, name, sender):
        for event in self.alerts(name):
            if event["state"] != "queued":
                continue
            with self.store._connect() as db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute(
                    "SELECT data FROM desk_requests WHERE desk=? AND request_id=?",
                    (name, event["id"]),
                ).fetchone()
                request = json.loads(row[0]) if row else None
                snapshot = self.store._get(db, name)
                eligible = (
                    request is not None
                    and request["state"] == "open"
                    and request["revision"] == event["revision"]
                    and request_current(snapshot, request)
                )
                claimed = db.execute(
                    "UPDATE desk_request_alerts SET state=?, started_at=? "
                    "WHERE desk=? AND event_id=? AND state='queued'",
                    (
                        "submitting" if eligible else "canceled",
                        time.time(),
                        name,
                        event["event_id"],
                    ),
                ).rowcount
            if not claimed or not eligible:
                continue
            event.update(project=name, question=request["request"]["question"])
            try:
                status = sender(event)
                if status == "unavailable":
                    status = "queued"
                elif status not in {"submitted", "delivered", "uncertain", "canceled"}:
                    status = "uncertain"
            except Exception:
                status = "uncertain"
            with self.store._connect() as db:
                db.execute(
                    "UPDATE desk_request_alerts SET state=? WHERE desk=? AND event_id=? AND state='submitting'",
                    (status, name, event["event_id"]),
                )
