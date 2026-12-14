"""Read OpenCode 2's ordered message projection from its local database."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections import defaultdict
from dataclasses import asdict
from itertools import groupby

from ..conversion import RESULT_CHARS, BridgeError, _clip, _digest_arguments, scrub
from ..discovery import HarnessContext, clean_prompt, timestamp
from ..model import NativeSession, ReadSnapshot, SourceKind, ToolCall, Transcript, Turn

CHECKPOINT_PREFIX = "sqlite-semantic-v2:"
ARCHIVE_TABLE = "ai_sessions_opencode_archive"
EVIDENCE_BYTES = 16 * 1024 * 1024


def tables(db: sqlite3.Connection) -> set[str]:
    return {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}


def contains(db: sqlite3.Connection, session_id: str) -> bool:
    return (
        "session_v2" in tables(db)
        and db.execute("SELECT 1 FROM session_v2 WHERE id=?", (session_id,)).fetchone() is not None
    )


def recent_human_prompts(db, session_id, *, since_ms, limit, max_chars):
    # Managed peer deliveries and loop ticks use a 26-character SHA-256 prefix
    # as their native ID. They otherwise have the same shape as a typed prompt.
    return db.execute(
        """
        WITH source AS (
            SELECT json_extract(revert, '$.messageID') AS reverted_id
            FROM session_v2 WHERE id=?
        )
        SELECT message.time_created, substr(json_extract(message.data, '$.text'), 1, ?)
        FROM session_message AS message CROSS JOIN source
        WHERE message.session_id=? AND message.type='user' AND message.time_created>=?
          AND (source.reverted_id IS NULL OR message.seq < (
              SELECT seq FROM session_message WHERE session_id=message.session_id
                AND id=source.reverted_id
          ))
          AND NOT (length(message.id)=30 AND substr(message.id,1,4)='msg_'
                   AND substr(message.id,5) NOT GLOB '*[^0-9a-f]*')
          AND CASE WHEN json_valid(message.data) THEN json_type(message.data, '$.text') END='text'
        ORDER BY message.time_created DESC, message.id DESC
        LIMIT ?
        """,
        (session_id, max_chars, session_id, since_ms, limit),
    ).fetchall()


def export_payload(legacy: dict) -> dict:
    """Convert the common text-only bridge representation to a v2 transcript."""
    info = legacy["info"]
    messages = []
    for row in legacy["messages"]:
        message = row["info"]
        text = row["parts"][0]["text"]
        formatted = {"id": message["id"], "type": message["role"], "time": message["time"]}
        if message["role"] == "user":
            formatted.update(text=text, files=[])
        else:
            formatted.update(
                agent=info["agent"],
                model=info["model"],
                finish="stop",
                content=[{"type": "text", "text": text}],
            )
        messages.append(formatted)
    return {
        "info": {
            "id": info["id"],
            "projectID": "global",
            "title": info["title"],
            "time": info["time"],
            "model": info["model"],
            "location": {"directory": info["directory"]},
            "cost": 0,
            "tokens": {"input": 0, "output": 0, "reasoning": 0, "cache": {"read": 0, "write": 0}},
        },
        "messages": messages,
    }


def discover(
    db: sqlite3.Connection,
    context: HarnessContext,
    storage: str,
    *,
    session_id: str | None = None,
) -> list[NativeSession]:
    parameters = () if session_id is None else (session_id,)
    session_filter = "" if session_id is None else " WHERE id=?"
    message_filter = "" if session_id is None else " WHERE session_id=?"
    part_filter = "" if session_id is None else " AND session_id=?"
    sessions = list(
        db.execute(
            "SELECT id,parent_id,directory,title,agent,time_created,time_updated,time_archived "
            f"FROM session_v2{session_filter} ORDER BY time_updated DESC,id DESC",
            parameters,
        )
    )
    evidence = {row[0]: context.accumulator(max_bytes=EVIDENCE_BYTES) for row in sessions}
    previews: dict[str, tuple[str, str]] = {}
    counts: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))

    for session_id, kind, raw in db.execute(
        "SELECT session_id,type,CAST(substr(data,1,262144) AS BLOB) FROM session_message"
        f"{message_filter} ORDER BY session_id,seq",
        parameters,
    ):
        if session_id not in evidence:
            continue
        if kind in {"user", "assistant", "compaction"}:
            if raw:
                evidence[session_id].scan(raw)
            if kind != "compaction":
                counts[session_id][kind] += 1
            else:
                try:
                    if json.loads(raw).get("status") == "completed":
                        counts[session_id][kind] += 1
                except (AttributeError, TypeError, ValueError, RecursionError):
                    pass
        if kind != "user":
            continue
        try:
            text = clean_prompt(json.loads(raw).get("text", ""))
        except (AttributeError, ValueError, RecursionError):
            continue
        if text:
            first = previews.get(session_id, (text, text))[0]
            previews[session_id] = first, text

    for session_id, raw in db.execute(
        "SELECT session_id,CAST(substr(data,1,262144) AS BLOB) FROM session_part "
        f"WHERE type <> 'reasoning'{part_filter}",
        parameters,
    ):
        if session_id in evidence and raw:
            evidence[session_id].scan(raw)

    result = []
    for session_id, parent, directory, title, agent, created, updated, archived in sessions:
        first, last = previews.get(session_id, ("", ""))
        count = counts[session_id]
        result.append(
            NativeSession(
                tool="opencode",
                session_id=session_id,
                title=title or first or "OpenCode session",
                cwd=directory,
                updated=timestamp(updated),
                created=timestamp(created),
                preview=last,
                named=bool(title),
                storage=storage,
                source=SourceKind.SUBAGENT if parent else SourceKind.INTERACTIVE,
                archived=archived is not None,
                parent_id=parent or "",
                agent_nickname=agent or "",
                turn_count=count["user"] + count["assistant"],
                prompt_count=count["user"],
                compaction_count=count["compaction"],
            )
        )
        context.publish("opencode", session_id, evidence[session_id])
        context.index_native("opencode", session_id, storage)
    return result


def _tool_call(part: dict) -> ToolCall:
    state = part["state"]
    result = "\n".join(
        item["text"] for item in state.get("content", []) if item.get("type") == "text"
    )
    failed = state.get("status") == "error"
    if failed and not result:
        result = state.get("error", {}).get("message", "OpenCode tool failed")
    return ToolCall(
        part["name"],
        _digest_arguments(state.get("input")),
        _clip(scrub(result), RESULT_CHARS),
        failed,
    )


def read(
    db: sqlite3.Connection,
    session_id: str,
    *,
    latest_window: bool,
    after: str | None = None,
) -> ReadSnapshot | None:
    raw_revert = db.execute("SELECT revert FROM session_v2 WHERE id=?", (session_id,)).fetchone()[0]
    reverted = json.loads(raw_revert).get("messageID") if raw_revert else None
    revert_seq = None
    if reverted is not None:
        row = db.execute(
            "SELECT seq FROM session_message WHERE session_id=? AND id=?", (session_id, reverted)
        ).fetchone()
        if row is None:
            raise BridgeError("OpenCode 2 staged revert refers to a missing message")
        revert_seq = row[0]
    rows = db.execute(
        "SELECT m.id,m.type,m.data,p.data FROM session_message m LEFT JOIN session_part p "
        "ON p.session_id=m.session_id AND p.message_id=m.id WHERE m.session_id=? "
        "AND m.type IN ('user','assistant','compaction') AND (? IS NULL OR m.seq < ?) "
        "ORDER BY m.seq,p.ordinal",
        (session_id, revert_seq, revert_seq),
    )
    turns = []
    positions = {}
    boundary = 0
    opaque_compactions = 0
    digest = hashlib.sha256()
    start = 0 if after in (None, CHECKPOINT_PREFIX + digest.hexdigest()) else None
    for (message_id, kind, raw), group in groupby(rows, key=lambda row: row[:3]):
        payload = json.loads(raw)
        parts = [json.loads(part) for *_, part in group if part is not None]
        calls = ()
        if kind == "assistant":
            content = parts + payload.get("content", [])
            text = "\n".join(part["text"] for part in content if part.get("type") == "text")
            calls = tuple(_tool_call(part) for part in content if part.get("type") == "tool")
        elif kind == "compaction":
            if payload.get("status") != "completed":
                continue
            text = payload.get("summary", "")
            metadata = payload.get("metadata") or {}
            kept = positions.get(metadata.get("keepID"))
            if kept is not None:
                recent = "\n\n".join(
                    f"{turn.role}: {turn.text}" for turn in turns[kept:] if turn.text
                )
            else:
                recent = metadata.get("recent", "")
            if recent:
                text += "\n\n## Recent messages retained by OpenCode\n" + recent
            if (payload.get("native") or {}).get("messages") is not None or payload.get(
                "providerContext"
            ) is not None:
                opaque_compactions += 1
                if not text.strip():
                    continue  # A provider-private context window cannot be replayed across models.
        else:
            text = payload.get("text", "")
            for file in payload.get("files", []):
                text += "\n[Attached file: " + str(file.get("name") or "file") + "]"
        if not isinstance(text, str):
            raise BridgeError(f"OpenCode 2 {kind} message text is invalid")
        if not text.strip() and not calls:
            continue
        if kind == "compaction":
            boundary = len(turns)
        role = "assistant" if kind == "compaction" else kind
        turn = Turn(role, scrub(text), calls, compaction=kind == "compaction")
        digest.update(json.dumps([message_id, asdict(turn)], ensure_ascii=False).encode())
        positions[message_id] = len(turns)
        turns.append(turn)
        if after == CHECKPOINT_PREFIX + digest.hexdigest():
            start = len(turns)
    if start is None:
        return None
    return ReadSnapshot(
        Transcript(
            turns[max(boundary, start) if latest_window else start :],
            opaque_compactions=opaque_compactions,
            resumes_at_last_summary=True,
        ),
        CHECKPOINT_PREFIX + digest.hexdigest(),
    )
