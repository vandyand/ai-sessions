"""What each watched session is doing right now, read straight from its transcript.

The briefing is a model summary that can trail the team by many minutes. This
module needs no model: it reads the tail of each watched transcript for the last
write time, the last thing the agent said, and any tool call still waiting for a
result. A question dialog shown in a session's own window (such as
AskUserQuestion) blocks that session, and often its whole team, until the person
answers there, so it is raised at once: at the top of review.md, first in
`ses desk decisions`, and as a message to the Desk conversation.
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

TAIL_BYTES = 512 * 1024
ASK_TOOLS = {"AskUserQuestion", "request_user_input", "ask_user", "askuserquestion"}
STALL_SECONDS = 10 * 60
REPEAT_SECONDS = 60 * 60
INTERVAL = 60
FILE = "activity.json"
CLOUD_REFRESH = 5 * 60
CLOUD_DAYS = 3
CLOUD_NEEDS = {"question", "blocked", "permission"}
BACKGROUND_MARKERS = ("Async agent launched", "running in background")
NOTIFIED = re.compile(r"<task-notification>.*?<tool-use-id>([^<]+)</tool-use-id>", re.S)


def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(part.get("text") or "") for part in content if isinstance(part, dict))
    return ""


def _stamp(value) -> float | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def _question(name: str, arguments) -> dict:
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except ValueError:
            arguments = {"question": arguments}
    if not isinstance(arguments, dict):
        arguments = {}
    questions = arguments.get("questions")
    if not isinstance(questions, list) or not questions:
        questions = [arguments]
    asked = []
    for item in questions[:4]:
        if not isinstance(item, dict):
            continue
        options = [
            str(option.get("label", option) if isinstance(option, dict) else option)[:120]
            for option in (item.get("options") or [])[:6]
        ]
        text = str(item.get("question") or item.get("prompt") or "").strip()
        if text or options:
            asked.append(dict(question=text[:600], options=options))
    return dict(tool=name, questions=asked)


# Parsed tails keyed by path, reused while the file's size and mtime are unchanged:
# an idle team's transcripts are not re-read and re-parsed every minute.
_PARSED: dict = {}
# A transcript whose last row is a prompt or a tool result counts as mid-turn
# (the model is working) for this long without a new write.
MID_TURN_SECONDS = 30 * 60


def _parse(raw: bytes) -> dict:
    """Time-independent facts from a transcript tail."""
    last_line, last_at, agent_at, last_kind = "", None, None, ""
    calls: dict[str, dict] = {}
    background: set[str] = set()
    for line in raw.splitlines():
        try:
            row = json.loads(line)
        except (ValueError, UnicodeDecodeError):
            continue
        if not isinstance(row, dict):
            continue
        at = _stamp(row.get("timestamp"))
        message = row.get("message") if isinstance(row.get("message"), dict) else None
        payload = row.get("payload") if isinstance(row.get("payload"), dict) else None
        params = row.get("params") if isinstance(row.get("params"), dict) else None
        if message is not None and isinstance(message.get("content"), list):
            for block in message["content"]:
                if not isinstance(block, dict):
                    continue
                kind = block.get("type")
                if kind == "text" and message.get("role") == "assistant":
                    text = str(block.get("text") or "").strip()
                    if text:
                        last_line, last_at = text, at
                    agent_at, last_kind = at or agent_at, "agent"
                elif kind == "tool_use" and block.get("id"):
                    calls[block["id"]] = dict(
                        name=block.get("name", ""), args=block.get("input"), at=at
                    )
                    agent_at, last_kind = at or agent_at, "agent"
                elif kind == "tool_result":
                    calls.pop(block.get("tool_use_id"), None)
                    last_kind = "user"
                    if any(mark in _text(block.get("content")) for mark in BACKGROUND_MARKERS):
                        background.add(block.get("tool_use_id"))
                elif kind == "text":
                    last_kind = "user"
                    background.difference_update(NOTIFIED.findall(str(block.get("text") or "")))
        if message is not None and isinstance(message.get("content"), str):
            if message.get("role") == "user":
                last_kind = "user"
            elif message.get("role") == "assistant":
                agent_at, last_kind = at or agent_at, "agent"
            background.difference_update(NOTIFIED.findall(message["content"]))
        elif payload is not None:
            kind = payload.get("type")
            if kind == "message" and payload.get("role") == "assistant":
                text = "\n".join(
                    str(part.get("text") or "")
                    for part in payload.get("content") or []
                    if isinstance(part, dict)
                ).strip()
                if text:
                    last_line, last_at = text, at
                agent_at, last_kind = at or agent_at, "agent"
            elif kind == "message" and payload.get("role") == "user":
                last_kind = "user"
            elif kind in ("function_call", "custom_tool_call") and payload.get("call_id"):
                calls[payload["call_id"]] = dict(
                    name=payload.get("name", ""), args=payload.get("arguments"), at=at
                )
                agent_at, last_kind = at or agent_at, "agent"
            elif kind in ("function_call_output", "custom_tool_call_output"):
                calls.pop(payload.get("call_id"), None)
                last_kind = "user"
        elif params is not None and isinstance(params.get("update"), dict):
            # Grok's update stream: a prompt opens a turn, turn_completed closes it.
            update = params["update"]
            kind = update.get("sessionUpdate")
            try:
                at = float(row.get("timestamp"))
            except (TypeError, ValueError):
                at = None
            if kind == "user_message_chunk":
                last_kind = "user"
            elif kind in ("agent_message_chunk", "tool_call", "tool_call_update"):
                agent_at, last_kind = at or agent_at, last_kind or "user"
            elif kind == "turn_completed":
                agent_at, last_kind = at or agent_at, "agent"
            elif kind == "task_backgrounded" and update.get("task_id"):
                background.add(update["task_id"])
            elif kind == "task_completed":
                snapshot = update.get("task_snapshot")
                task = snapshot.get("task_id") if isinstance(snapshot, dict) else None
                background.discard(task)
        elif row.get("type") == "turn":
            last_kind = "agent"
    return dict(
        last_line=last_line[:400],
        last_at=last_at,
        agent_at=agent_at,
        last_kind=last_kind,
        calls=calls,
        background=len(background),
    )


def scan(storage, *, now=None) -> dict:
    """Last write, last agent line, and unanswered tool calls from a JSONL tail."""
    now = time.time() if now is None else now
    path = Path(storage)
    try:
        stat = path.stat()
        key = str(path)
        cached = _PARSED.get(key)
        stamp = (stat.st_size, stat.st_mtime_ns)
        if cached is not None and cached[0] == stamp:
            parsed = cached[1]
        else:
            with path.open("rb") as handle:
                handle.seek(max(0, stat.st_size - TAIL_BYTES))
                raw = handle.read()
            parsed = _parse(raw)
            _PARSED[key] = (stamp, parsed)
    except OSError:
        return dict(readable=False)
    calls = parsed["calls"]
    background = parsed["background"]
    # Mid-turn: a tool call is still running, or the last row hands the turn to
    # the model (a prompt or a tool result) and it has not gone quiet for long.
    mid_turn = bool(calls) or (
        parsed["last_kind"] == "user" and now - stat.st_mtime < MID_TURN_SECONDS
    )
    result = dict(
        readable=True,
        modified=stat.st_mtime,
        last_line=parsed["last_line"],
        last_at=parsed["last_at"],
        agent_at=parsed["agent_at"],
        mid_turn=mid_turn,
        background=background,
    )
    asking = [(cid, c) for cid, c in calls.items() if c["name"] in ASK_TOOLS]
    if asking:
        call_id, call = asking[-1]
        result["asking"] = dict(
            id=call_id, since=call["at"] or stat.st_mtime, **_question(call["name"], call["args"])
        )
    elif calls and not background and now - stat.st_mtime >= STALL_SECONDS:
        call_id, call = list(calls.items())[-1]
        result["stalled"] = dict(id=call_id, tool=call["name"], since=call["at"] or stat.st_mtime)
    return result


def _labels() -> dict:
    try:
        from ..handles import HandleStore

        return HandleStore().display_handles()
    except Exception:
        return {}


def team(snapshot, *, previous=None, now=None) -> list[dict]:
    """One row per watched operational session (the Desk conversation is left out)."""
    now = time.time() if now is None else now
    labels = _labels()
    before = {row.get("address"): row for row in (previous or {}).get("team", [])}
    rows = []
    for source in snapshot.get("sources", []):
        if source.get("role") == "desk_conversation" or not source.get("storage"):
            continue
        address = f"{source['tool']}:{source['session_id']}"
        found = scan(source["storage"], now=now)
        if not found.get("readable"):
            continue
        old = before.get(address, {})
        same_since = (
            old.get("same_since", now)
            if found["last_line"] and old.get("last_line") == found["last_line"]
            else now
        )
        rows.append(
            dict(
                address=address,
                handle=labels.get(address) or source.get("title") or address,
                role=source.get("role", "team"),
                same_since=same_since,
                idle_minutes=max(0, int((now - found["modified"]) // 60)),
                **found,
            )
        )
    return rows


def _cloud_refresh(worker):
    from ..cloudwork.cli import refresh as fetch

    return fetch(worker)


def cloud(snapshot, *, previous=None, now=None, refresh_fn=None, notify=None):
    """Cloud workers started by a watched session in the last few days.

    Remote state is fetched at most every five minutes. When a worker starts
    waiting on a question, a permission or a blocker, the session that started
    it is told once, since it can answer with `cloudwork steer`.
    """
    from ..cloudwork import store as cloud_store

    now = time.time() if now is None else now
    previous = previous or {}
    owners = {
        f"{source['tool']}:{source['session_id']}"
        for source in snapshot.get("sources", [])
        if source.get("tool") and source.get("session_id")
    }
    try:
        workers = [
            worker
            for worker in cloud_store.load().values()
            if worker.owner in owners and now - worker.created <= CLOUD_DAYS * 86400
        ]
    except Exception:
        return [], previous.get("cloud_checked", 0)
    due = now - previous.get("cloud_checked", 0) >= CLOUD_REFRESH
    rows = []
    for worker in sorted(workers, key=lambda item: item.created):
        if due and worker.state not in ("done", "error"):
            try:
                worker = (refresh_fn or _cloud_refresh)(worker)
            except Exception:
                pass
            if worker.state in CLOUD_NEEDS and worker.notified_state != worker.state:
                try:
                    (notify or _tell_owner)(worker)
                    worker = cloud_store.update(worker.name, notified_state=worker.state)
                except Exception:
                    pass
        rows.append(
            dict(
                name=worker.name,
                harness=worker.harness,
                state=worker.state,
                summary=" ".join(str(worker.summary or "").split())[:200],
                created=worker.created,
                url=worker.url,
            )
        )
    try:  # queue jobs: the dispatcher keeps their state current, so no fetch here
        from ..jobqueue.commands import desk_rows

        rows.extend(desk_rows(owners, now, CLOUD_DAYS))
    except Exception:
        pass
    return rows, (now if due else previous.get("cloud_checked", 0))


def _tell_owner(worker) -> None:
    """Message the session that started a cloud worker, if it is reachable."""
    from ..messaging import cli as messaging

    tool, _, session_id = str(worker.owner).partition(":")
    matches = [
        row
        for row in messaging.reachable(enrich=False)
        if row.get("home")
        and row.get("generation")
        and row.get("tool") == tool
        and row.get("session_id") == session_id
    ]
    if len(matches) != 1:
        return
    sender = {"tool": "system", "session_id": "desk", "name": "Desk"}
    key = f"desk:cloud:{worker.name}:{worker.state}:{worker.created}"
    message_id = str(uuid.uuid5(uuid.NAMESPACE_URL, key))
    metadata = dict(message_id=message_id, sender=sender, recipient=messaging._address(matches[0]))
    text = (
        f"Cloud worker {worker.name} ({worker.harness}) is waiting: {worker.state}. "
        f"{worker.summary} Answer it with cloudwork steer {worker.name} MESSAGE; your standing "
        "approval covers routine answers. Raise it on the Desk only if it needs the user."
    )
    body = "\n".join(
        [
            "[ai-sessions message from a teammate session]",
            json.dumps(metadata, ensure_ascii=False),
            "[message text]",
            text,
            "[end peer message]",
        ]
    )
    messaging.deliver(matches[0], body, message_id, sender)


def _path(store, name) -> Path:
    return store.folder(name) / FILE


def load(store, name) -> dict:
    try:
        return json.loads(_path(store, name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save(store, name, value) -> None:
    path = _path(store, name)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    os.replace(temp, path)


def _when(stamp, *, dated: bool = False) -> str:
    from .time_format import EASTERN

    local = datetime.fromtimestamp(stamp, timezone.utc).astimezone(EASTERN)
    text = local.strftime("%I:%M %p").lstrip("0") + " ET"
    if dated and local.date() != datetime.now(EASTERN).date():
        text = local.strftime("%b ") + str(local.day) + ", " + text
    return text


def asking_text(row, *, now=None) -> str:
    now = time.time() if now is None else now
    ask = row["asking"]
    minutes = max(0, int((now - ask["since"]) // 60))
    parts = [
        f"{row['handle']} is waiting for an answer in its own window ({minutes} min, since {_when(ask['since'])})."
    ]
    for item in ask["questions"]:
        line = item["question"] or "(no question text)"
        if item["options"]:
            line += " Options: " + "; ".join(item["options"])
        parts.append(line)
    return " ".join(parts)


def markdown(activity, *, now=None) -> str:
    """The 'Waiting on you' and 'Team activity' blocks for review.md."""
    now = time.time() if now is None else now
    rows = activity.get("team", [])
    clouds = activity.get("cloud", [])
    if not rows and not clouds:
        return ""
    lines = []
    asking = [row for row in rows if row.get("asking")]
    if asking:
        lines.append("## Waiting on you")
        lines.extend("- " + asking_text(row, now=now) for row in asking)
        lines.append("")
    lines.append(f"## Team activity (checked {_when(activity.get('checked_at', now))})")
    for row in rows:
        state = (
            "blocked on your answer"
            if row.get("asking")
            else (
                f"no result from its {row['stalled']['tool']} call for "
                f"{int((now - row['stalled']['since']) // 60)} min (a permission prompt in its "
                "window, a long command, or the session stopped)"
                if row.get("stalled")
                else f"waiting on {row['background']} background task"
                + ("s" if row["background"] != 1 else "")
                if row.get("background")
                else ("active" if row["idle_minutes"] < 5 else f"idle {row['idle_minutes']} min")
            )
        )
        repeated = now - row.get("same_since", now) >= REPEAT_SECONDS
        note = " · same status for over an hour" if repeated else ""
        nudged = (activity.get("nudges") or {}).get(row.get("address"))
        if nudged:
            note += f" · nudged {_when(nudged['nudged_at'])}" + (
                ", supervisor told" if nudged.get("escalated_at") else ""
            )
        last = " ".join(str(row.get("last_line") or "").split())[:160]
        lines.append(
            f"- {row['handle']} ({row['role']}): {state}, last write {_when(row['modified'])}{note}"
            + (f". Last: {last}" if last else "")
        )
    for row in clouds:
        state = row["state"]
        if state in CLOUD_NEEDS:
            state += f" (needs an answer: cloudwork steer {row['name']})"
        summary = f". {row['summary']}" if row.get("summary") else ""
        lines.append(
            f"- {row['name']} ({row.get('label') or row['harness'] + ' cloud worker'}): {state}, "
            "started "
            f"{_when(row['created'], dated=True)}{summary}"
        )
    from .idle import markdown as worker_time

    extra = worker_time(activity)
    if extra:
        lines.extend(["", extra])
    return "\n".join(lines)


def refresh(store, name, *, notify=None, now=None, send=None) -> dict:
    """Rescan the team, save it, re-export when a question appears or clears, and notify once."""
    now = time.time() if now is None else now
    previous = load(store, name)
    snapshot = store.get(name)
    rows = team(snapshot, previous=previous, now=now)
    asking = {f"{row['address']}:{row['asking']['id']}": row for row in rows if row.get("asking")}
    notified = [key for key in previous.get("notified", []) if key in asking]
    for key, row in asking.items():
        if key not in notified:
            try:
                (notify or _notify)(store, name, asking_text(row, now=now), key)
                notified.append(key)
            except Exception:
                pass
    clouds, cloud_checked = cloud(snapshot, previous=previous, now=now)
    value = dict(
        checked_at=now, team=rows, notified=notified, cloud=clouds, cloud_checked=cloud_checked
    )
    try:
        from . import idle

        value.update(idle.process(store, name, snapshot, rows, previous, now=now, send=send))
    except Exception:
        value.update(idle_time=previous.get("idle_time", {}), nudges=previous.get("nudges", {}))
    _save(store, name, value)
    if sorted(asking) != sorted(
        f"{row['address']}:{row['asking']['id']}"
        for row in previous.get("team", [])
        if row.get("asking")
    ):
        try:
            store.export(name)
        except Exception:
            pass
    return value


def _notify(store, name, text, key) -> None:
    """Tell each bound Desk conversation that is reachable over sessions messaging."""
    from ..messaging import cli as messaging
    from ..references import native_key

    snapshot = store.get(name)
    rows = messaging.reachable(enrich=False)
    sender = {"tool": "system", "session_id": "desk", "name": "Desk"}
    for tool, binding in snapshot.get("agents", {}).items():
        expected = native_key(tool, binding["session_id"], binding.get("home"))
        matches = [
            row
            for row in rows
            if row.get("home")
            and row.get("generation")
            and native_key(row["tool"], row["session_id"], row["home"]) == expected
        ]
        if len(matches) != 1:
            continue
        message_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"desk:{name}:asking:{key}"))
        metadata = dict(
            message_id=message_id, sender=sender, recipient=messaging._address(matches[0])
        )
        body = (
            "[ai-sessions message from a teammate session]\n"
            + json.dumps(metadata, ensure_ascii=False)
            + "\n[message text]\n"
            + f"Desk {name}: {text} Tell the user now; the session stays blocked until they "
            + "answer in that window. This notice is not an answer or an approval.\n"
            + "[end peer message]"
        )
        messaging.deliver(matches[0], body, message_id, sender)
