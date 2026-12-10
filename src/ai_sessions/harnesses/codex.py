"""Codex CLI harness adapter."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import os
import queue
import re
import secrets
import shutil
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import uuid
from contextlib import ExitStack, closing
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

import zstandard

from .. import fastjson
from ..capabilities import HarnessAdapter, MessagingHooks, StorageUpgrade
from ..compression import (
    ZST_SUFFIX,
    compressed_path,
    is_compressed_path,
    open_for_scan,
    plain_path,
    resolve_storage,
)
from ..conversion import (
    CODEX_BUDGET_CONTEXT_TOKENS,
    CODEX_CONTEXT_WINDOW,
    DEFAULT_CHARS_PER_TOKEN,
    ONE_M_CONTEXT_USABLE_FRACTION,
    BridgeError,
    _block_text,
    _Conversation,
    _digest_arguments,
    _digest_codex_input,
    _iso,
    _jsonl_change_status,
    _records,
    append_jsonl,
    classify_appended,
    complete_jsonl_cursor,
    scrub,
)
from ..diagnostics import record_warning, trace_event, trace_stage
from ..discovery import (
    PROMPT_SCAN_CHARS,
    HarnessContext,
    clean_prompt,
    normalize_space,
    prefix_settled,
    prune_entries,
    same_inode,
    stat_key,
    timestamp,
    trim_labels,
    walk_files,
)
from ..jsonl_tracking import PREFIX, locate_checkpoint, protect_checkpoint
from ..liveness import LivenessContext, ProcessInfo
from ..model import (
    Availability,
    BudgetPolicy,
    Checkpoint,
    LivenessSession,
    NativeRef,
    NativeSession,
    NativeWrite,
    PreparedTarget,
    ReadSnapshot,
    Session,
    SourceKind,
    Transcript,
    Turn,
)
from ..paths import APP_CACHE_DIR, HOME, env_path
from ..registry import REGISTRY
from .rule_arguments import codex_arguments, codex_developer_override

CODEX_CLI_VERSION = "0.147.0"
CODEX_HOME = env_path("CODEX_HOME", HOME / ".codex")
CODEX_COMMAND = "codex"
RENAME_TIMEOUT_SECONDS = 20.0
_CLIENT_INFO = {"name": "ai-sessions", "version": "rename"}
_RESULT_FAILED = re.compile(r"^Script failed|timed out", re.I)
_RESULT_NOISE = re.compile(r"^Script completed\s*(Wall time[^\n]*)?\s*Output:\s*", re.I)
DISCOVERY_CACHE_VERSION = 8
DISCOVERY_CACHE_FILE = APP_CACHE_DIR / f"codex-discovery-v{DISCOVERY_CACHE_VERSION}.json"
_CACHE_SENTINEL_BYTES = 4096
_CACHE_SENTINEL_COUNT = 8


def _cached_prefix_identity(path: Path, end: int) -> str | None:
    """Digest bounded samples of a cached JSONL prefix before resuming it."""
    if end < 0:
        return None
    starts = {0, max(0, end - _CACHE_SENTINEL_BYTES)}
    if end > _CACHE_SENTINEL_BYTES:
        max_start = end - _CACHE_SENTINEL_BYTES
        for index in range(1, _CACHE_SENTINEL_COUNT - 1):
            starts.add(max_start * index // (_CACHE_SENTINEL_COUNT - 2))
    digest = hashlib.sha256(str(end).encode("ascii"))
    try:
        with path.open("rb") as handle:
            for start in sorted(starts):
                handle.seek(start)
                sample = handle.read(min(_CACHE_SENTINEL_BYTES, end - start))
                digest.update(start.to_bytes(8, "big"))
                digest.update(len(sample).to_bytes(4, "big"))
                digest.update(sample)
    except (OSError, OverflowError):
        return None
    return digest.hexdigest()


def _cached_prefix_matches(path: Path, cached: dict[str, Any]) -> bool:
    identity = cached.get("prefix_identity")
    try:
        end = int(cached.get("offset", -1))
    except (TypeError, ValueError):
        return False
    return isinstance(identity, str) and end >= 0 and identity == _cached_prefix_identity(path, end)


def _codex_activity_text(payload: dict[str, Any]) -> str:
    """Return text from a semantic message, excluding Codex scaffolding."""
    if payload.get("type") != "message" or payload.get("role") not in ("user", "assistant"):
        return ""
    text = scrub(_block_text(payload.get("content")))
    lowered = text.casefold()
    if lowered.startswith("<codex_internal_context") or lowered.startswith(
        "[ai-sessions-provenance v1]"
    ):
        return ""
    return text


def _codex_event_text(payload: dict[str, Any]) -> str:
    if payload.get("type") == "user_message":
        value = payload.get("message")
    elif payload.get("type") == "item_completed":
        item = payload.get("item")
        if not isinstance(item, dict) or item.get("type") not in ("UserMessage", "userMessage"):
            return ""
        value = _block_text(item.get("content"), ("text", "input_text", "Text"))
    else:
        return ""
    if not isinstance(value, str):
        return ""
    text = scrub(value)
    lowered = text.casefold()
    if lowered.startswith("<codex_internal_context") or lowered.startswith(
        "[ai-sessions-provenance v1]"
    ):
        return ""
    return text


def uuid7() -> str:
    """Create the time-ordered UUID shape Codex assigns to native sessions."""
    milliseconds = int(time.time() * 1000)
    raw = bytearray(secrets.token_bytes(16))
    raw[0:6] = milliseconds.to_bytes(6, "big")
    raw[6] = 0x70 | (raw[6] & 0x0F)
    raw[8] = 0x80 | (raw[8] & 0x3F)
    return str(uuid.UUID(bytes=bytes(raw)))


def _codex_window_turns(payload: dict[str, Any]) -> tuple[list[Turn], bool] | None:
    """Read the plaintext replacement context while disclosing its sealed summary."""
    history = payload.get("replacement_history")
    if not isinstance(history, list) or not history:
        return None
    carried: list[Turn] = []
    sealed = False
    for entry in history:
        if not isinstance(entry, dict) or entry.get("type") not in ("message", "compaction"):
            continue
        if entry.get("type") == "compaction":
            sealed = True
            continue
        role = entry.get("role")
        if role not in ("user", "assistant"):
            continue
        text = scrub(_block_text(entry.get("content")))
        if text:
            carried.append(Turn(role, text))
    if not carried:
        return None
    return [replace(carried[0], compaction=True), *carried[1:]], sealed


def read_codex(
    path: Path, *, latest_window: bool = True, start: int = 0, end: int | None = None
) -> Transcript:
    """Read Codex response items and honor replacement-history window semantics.

    With ``latest_window`` the newest carried context replaces superseded history;
    without it each window is appended as a marked boundary for whole-log replay.
    """
    conversation = _Conversation()
    for record in _records(path, start=start, end=end):
        if record.get("type") == "compacted":
            payload = record.get("payload")
            window = _codex_window_turns(payload) if isinstance(payload, dict) else None
            if window is None:
                conversation.opaque_compaction()
            elif latest_window:
                conversation.carry_window(*window)
            else:
                conversation.append_window(*window)
            continue
        if record.get("type") != "response_item":
            continue
        payload = record.get("payload")
        if not isinstance(payload, dict):
            continue
        kind = payload.get("type")
        if kind == "message":
            role = payload.get("role")
            if role in ("user", "assistant"):
                conversation.message(role, scrub(_block_text(payload.get("content"))))
        elif kind in ("function_call", "custom_tool_call"):
            request = (
                _digest_arguments(payload.get("arguments"))
                if kind == "function_call"
                else _digest_codex_input(payload.get("input"))
            )
            conversation.call(
                str(payload.get("call_id", "")), str(payload.get("name", "")), request
            )
        elif kind in ("function_call_output", "custom_tool_call_output"):
            output = payload.get("output")
            text = output if isinstance(output, str) else _block_text(output)
            raw = text.strip()
            conversation.result(
                str(payload.get("call_id", "")),
                _RESULT_NOISE.sub("", raw),
                failed=bool(_RESULT_FAILED.search(raw.split("\n", 1)[0])),
            )
    return Transcript(
        conversation.finish(),
        conversation.opaque_compactions,
        conversation.carried_windows,
        conversation.sealed_summary,
        conversation.resumes_at_last_summary,
    )


def _exchanges(turns: list[Turn]) -> list[list[Turn]]:
    groups: list[list[Turn]] = []
    index = 0
    while index < len(turns):
        group = [turns[index]]
        following = index + 1
        if (
            turns[index].role == "user"
            and following < len(turns)
            and turns[following].role == "assistant"
        ):
            group.append(turns[following])
            index = following
        index += 1
        groups.append(group)
    return groups


def write_codex_session(
    *, cwd: str, turns: list[Turn], title: str = "", created: float | None = None
) -> tuple[str, Path]:
    """Write context, TUI events, and task wrappers required for native resume.

    ``response_item`` alone loads model context but leaves Codex scrollback blank,
    so each exchange also receives user/agent events and a task wrapper.
    """
    session_id = uuid7()
    moment = time.time() if created is None else created
    local = time.localtime(moment)
    home = REGISTRY.get("codex").home
    directory = home / "sessions" / time.strftime("%Y/%m/%d", local)
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise BridgeError(f"could not create {directory}: {error}") from error
    stamp = time.strftime("%Y-%m-%dT%H-%M-%S", local)
    path = directory / f"rollout-{stamp}-{session_id}.jsonl"
    records: list[dict[str, Any]] = [
        {
            "timestamp": _iso(moment),
            "ordinal": 0,
            "type": "session_meta",
            "payload": {
                "session_id": session_id,
                "id": session_id,
                "timestamp": _iso(moment),
                "cwd": cwd,
                "originator": "codex-tui",
                "cli_version": CODEX_CLI_VERSION,
                "source": "cli",
                "thread_source": "user",
                "model_provider": "openai",
            },
        }
    ]

    def add(kind: str, payload: dict[str, Any], at: float) -> None:
        records.append(
            {"timestamp": _iso(at), "ordinal": len(records), "type": kind, "payload": payload}
        )

    for index, group in enumerate(_exchanges(turns)):
        turn_id = uuid7()
        started = moment + index
        add(
            "event_msg",
            {
                "type": "task_started",
                "turn_id": turn_id,
                "started_at": int(started),
                "model_context_window": CODEX_CONTEXT_WINDOW,
                "collaboration_mode_kind": "default",
            },
            started,
        )
        for offset, turn in enumerate(group, start=1):
            user = turn.role == "user"
            stamped = started + offset / 10
            add(
                "response_item",
                {
                    "type": "message",
                    "id": "msg_" + str(uuid.uuid4()),
                    "role": turn.role,
                    "content": [
                        {"type": "input_text" if user else "output_text", "text": turn.text}
                    ],
                },
                stamped,
            )
            event: dict[str, Any]
            if user:
                event = {"type": "user_message", "message": turn.text}
            else:
                event = {
                    "type": "agent_message",
                    "message": turn.text,
                    "phase": "commentary",
                    "memory_citation": None,
                }
            add("event_msg", event, stamped)
        replies = [turn.text for turn in group if turn.role == "assistant"]
        add(
            "event_msg",
            {
                "type": "task_complete",
                "turn_id": turn_id,
                "last_agent_message": replies[-1] if replies else "",
            },
            started + 1,
        )
    body = "\n".join(
        json.dumps(record, ensure_ascii=False, separators=(",", ":")) for record in records
    )
    try:
        path.write_text(body + "\n", encoding="utf-8")
    except OSError as error:
        raise BridgeError(f"could not write {path}: {error}") from error
    if title:
        append_jsonl(
            home / "session_index.jsonl",
            {"id": session_id, "thread_name": title, "updated_at": _iso(moment)},
        )
    return session_id, path


_ROLLOUT_INDEX_SECONDS = 10.0
_rollout_index: tuple[float, Path, dict[str, list[Path]]] | None = None


def _dated_rollouts(root: Path, session_id: str) -> list[Path]:
    """Look only in the day folders a UUIDv7 id was created in.

    Codex files each rollout under sessions/YYYY/MM/DD for its local creation
    date, which the id's leading 48 bits record.  The neighbouring days cover
    a timezone change between writing the file and reading it.
    """
    compact = session_id.replace("-", "")
    if len(compact) != 32 or compact[12] != "7":
        return []
    try:
        created = dt.datetime.fromtimestamp(int(compact[:12], 16) / 1000)
    except (ValueError, OverflowError, OSError):
        return []
    found: list[Path] = []
    for shift in (0, -1, 1):
        day = created + dt.timedelta(days=shift)
        folder = root / f"{day:%Y}" / f"{day:%m}" / f"{day:%d}"
        found += folder.glob(f"rollout-*-{session_id}.jsonl")
        found += folder.glob(f"rollout-*-{session_id}.jsonl{ZST_SUFFIX}")
    return found


def _is_rollout_name(name: str) -> bool:
    folded = name.casefold()
    return folded.startswith("rollout-") and (
        folded.endswith(".jsonl") or folded.endswith(f".jsonl{ZST_SUFFIX}")
    )


def _walk_rollouts(root: Path) -> list[Path]:
    """Every rollout under ``root``, plain or compressed, in one pass over the tree."""
    found: list[Path] = []
    for folder, _dirs, names in os.walk(root):
        found.extend(Path(folder, name) for name in names if _is_rollout_name(name))
    return found


class RolloutListing:
    """One walk of the rollout tree, shared by everything a discovery pass looks up.

    Answers whether a rollout exists without a stat per file; a path outside
    the tree is still checked on disk.
    """

    def __init__(self, root: Path) -> None:
        global _rollout_index
        self.root = root
        self.paths, self.stats = walk_files(root, _is_rollout_name)
        # A walk that could not read the tree must not make every file look deleted.
        self.complete = root.is_dir()
        self._present = {self._key(str(path)) for path in self.paths}
        self._prefix = self._key(str(root)).rstrip("\\/") + os.sep
        index: dict[str, list[Path]] = {}
        for path in self.paths:
            index.setdefault(plain_path(path).stem[-36:], []).append(path)
        # Lookups made soon after reuse this walk instead of making their own.
        _rollout_index = (time.monotonic(), root, index)

    @staticmethod
    def _key(path: str) -> str:
        return os.path.normcase(os.path.normpath(path))

    def resolve(self, path: Path) -> Path | None:
        """The file holding this rollout now, in either form; the plain file wins."""
        key = self._key(str(path))
        if not key.startswith(self._prefix):
            return resolve_storage(path)
        plain = key[: -len(ZST_SUFFIX)] if key.endswith(ZST_SUFFIX) else key
        if plain in self._present:
            return plain_path(path)
        if plain + ZST_SUFFIX in self._present:
            return compressed_path(path)
        return None


def _indexed_rollouts(root: Path, session_id: str) -> list[Path]:
    """Find a rollout anywhere, sharing one recent walk between lookups."""
    global _rollout_index
    now = time.monotonic()
    if (
        _rollout_index is None
        or _rollout_index[1] != root
        or now - _rollout_index[0] > _ROLLOUT_INDEX_SECONDS
    ):
        index: dict[str, list[Path]] = {}
        for path in _walk_rollouts(root):
            index.setdefault(plain_path(path).stem[-36:], []).append(path)
        _rollout_index = (now, root, index)
    return list(_rollout_index[2].get(session_id, ()))


def _codex_rollouts(session_id: str) -> list[Path]:
    root = REGISTRY.get("codex").home / "sessions"
    found = _dated_rollouts(root, session_id) or _indexed_rollouts(root, session_id)
    # Plain files first, so a restored rollout wins over its leftover compressed copy.
    return sorted(found, key=lambda path: (is_compressed_path(path), str(path)))


def _codex_exists(session_id: str) -> bool:
    try:
        return bool(_codex_rollouts(session_id))
    except OSError:
        return False


def _codex_resolve(session_id: str) -> NativeRef | None:
    try:
        paths = _codex_rollouts(session_id)
    except OSError:
        return None
    return NativeRef(session_id, str(paths[0])) if paths else None


def _codex_availability(ref: NativeRef) -> Availability:
    try:
        path = resolve_storage(Path(ref.storage))
        if path is None:
            return Availability.UNAVAILABLE
        metadata = path.stat()
    except FileNotFoundError:
        return Availability.UNAVAILABLE
    except OSError:
        return Availability.UNKNOWN
    if not stat.S_ISREG(metadata.st_mode):
        return Availability.UNAVAILABLE
    return Availability.COMPRESSED if is_compressed_path(path) else Availability.AVAILABLE


def _codex_checkpoint(ref: NativeRef) -> int:
    return complete_jsonl_cursor(Path(ref.storage))


def _read_codex_snapshot(ref: NativeRef, *, latest_window: bool = True) -> ReadSnapshot:
    checkpoint = _codex_checkpoint(ref)
    return ReadSnapshot(
        read_codex(Path(ref.storage), latest_window=latest_window, end=checkpoint), checkpoint
    )


def _read_codex_since(ref: NativeRef, checkpoint: int | str) -> ReadSnapshot | None:
    if isinstance(checkpoint, str):
        identity = _codex_checkpoint_identity(checkpoint)
        tolerate = None if identity is _codex_semantic_identity else _codex_context_rewrite
        located = locate_checkpoint(ref, checkpoint, identity, tolerate)
        if located is None:
            return None
        checkpoint = located
    if not isinstance(checkpoint, int) or isinstance(checkpoint, bool):
        return None
    cursor = _codex_checkpoint(ref)
    if checkpoint > cursor:
        return None
    return ReadSnapshot(
        read_codex(Path(ref.storage), latest_window=False, start=checkpoint, end=cursor), cursor
    )


def _write_codex(
    *,
    cwd: str,
    turns: list[Turn],
    prepared: PreparedTarget,
    title: str = "",
    created: float | None = None,
) -> NativeWrite:
    del prepared
    session_id, path = write_codex_session(cwd=cwd, turns=turns, title=title, created=created)
    ref = NativeRef(session_id, str(path))
    return NativeWrite(ref, _codex_checkpoint(ref))


def _is_codex_work(record: dict[str, Any]) -> bool:
    if record.get("type") != "response_item":
        return False
    payload = record.get("payload")
    if not isinstance(payload, dict):
        return False
    kind = payload.get("type")
    if kind == "message":
        return payload.get("role") in ("user", "assistant")
    return kind in (
        "function_call",
        "custom_tool_call",
        "function_call_output",
        "custom_tool_call_output",
    )


def _codex_record_identity(record: dict[str, Any]) -> Any:
    if record.get("type") == "compacted":
        return {"compacted": record.get("payload")}
    if not _is_codex_work(record):
        return None
    payload = record["payload"]
    # Transport IDs, metadata and pagination wrappers may change during migration.
    fields = ("type", "role", "content", "name", "arguments", "call_id", "output")
    return {key: payload[key] for key in fields if key in payload}


def _codex_semantic_identity(record: dict[str, Any]) -> Any:
    payload = record.get("payload")
    if not isinstance(payload, dict):
        return None
    if record.get("type") == "compacted":
        history = payload.get("replacement_history")
        normalized = None
        if isinstance(history, list):
            normalized = []
            for entry in history:
                if not isinstance(entry, dict):
                    normalized.append(entry)
                elif entry.get("type") == "message":
                    value = _codex_semantic_identity({"type": "response_item", "payload": entry})
                    if value is not None:
                        normalized.append(value)
                else:
                    normalized.append(entry)
        # Window IDs, usage totals and resume metadata are bookkeeping, not conversation content.
        return {"compacted": {"message": payload.get("message"), "replacement_history": normalized}}
    if payload.get("type") == "message" and payload.get("role") == "user":
        text = _block_text(payload.get("content")).lstrip()
        if (
            text.startswith("# AGENTS.md instructions") and "<INSTRUCTIONS>" in text[:100]
        ) or text.startswith("<environment_context>"):
            return None
    return _codex_record_identity(record)


def _codex_injected_prompt(text: str) -> bool:
    """The AGENTS.md and environment context Codex sends as user-role messages.

    The AGENTS.md header names the working directory, so a deep path pushes the
    ``<INSTRUCTIONS>`` tag well past the first hundred characters.
    """
    text = text.lstrip()
    if text.startswith("# AGENTS.md instructions"):
        head = text.split("\n", 3)
        return any(line.strip() == "<INSTRUCTIONS>" for line in head)
    return text.startswith("<environment_context>")


def _codex_checkpoint_identity(checkpoint: str) -> Callable[[dict[str, Any]], Any]:
    try:
        version = json.loads(checkpoint.removeprefix(PREFIX)).get("identity", 1)
    except (ValueError, AttributeError):
        version = 1
    return _codex_semantic_identity if version == 2 else _codex_record_identity


def _codex_context_rewrite(record: dict[str, Any]) -> bool:
    """Records Codex rewrites in place without any conversation work changing.

    Codex 0.165 merged each resume's AGENTS.md and environment context into
    one message with provenance metadata, and so changed every compaction
    that embeds a copy of it.  Bookmarks taken before the semantic identity
    fingerprinted those records byte for byte; every message and tool record
    around them still has to match exactly and in order.
    """
    if record.get("type") == "compacted":
        return True
    return _codex_record_identity(record) is not None and _codex_semantic_identity(record) is None


def _is_codex_semantic_work(record: dict[str, Any]) -> bool:
    return _codex_semantic_identity(record) is not None


def _protect_codex_checkpoint(ref: NativeRef, checkpoint: int | str) -> str | None:
    return protect_checkpoint(ref, checkpoint, _codex_semantic_identity, identity_version=2)


def _classify_codex_tail(ref: NativeRef, checkpoint: int | str, end: int) -> str:
    """Ignore UI metadata while treating messages and tool traffic as work."""
    classifier = _is_codex_work
    if isinstance(checkpoint, str):
        identity = _codex_checkpoint_identity(checkpoint)
        tolerate = None
        if identity is _codex_semantic_identity:
            classifier = _is_codex_semantic_work
        else:
            tolerate = _codex_context_rewrite
        with trace_stage("codex.bookmark_locate"):
            relocated = locate_checkpoint(ref, checkpoint, identity, tolerate)
        if relocated is None:
            return "unstable"
        checkpoint = relocated
    if not isinstance(checkpoint, int) or isinstance(checkpoint, bool):
        return "unstable"
    with trace_stage("codex.classify_tail"):
        return classify_appended(ref, checkpoint, end, classifier)


def _codex_change_status(ref: NativeRef, checkpoint: int | str) -> str:
    return _jsonl_change_status(ref, checkpoint, _classify_codex_tail, REGISTRY.generation)


def load_history() -> dict[str, dict[str, Any]]:
    """Load user-turn counts and latest prompts from Codex's global history."""
    sessions: dict[str, dict[str, Any]] = {}
    path = REGISTRY.get("codex").home / "history.jsonl"
    if not path.exists():
        return sessions
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                session_id = item.get("session_id") or item.get("sessionId")
                if isinstance(session_id, str) and session_id:
                    entry = sessions.setdefault(session_id, {"count": 0, "latest": ""})
                    entry["count"] = int(entry["count"]) + 1
                    latest = clean_prompt(item.get("text"))
                    if latest:
                        entry["latest"] = latest
    except OSError:
        pass
    return sessions


class DiscoveryCache:
    """Incrementally index Codex rollouts and registry-sensitive ID evidence."""

    def __init__(self, context: HarnessContext) -> None:
        self.context = context
        self.trace_enabled = os.environ.get("AI_SESSIONS_TRACE") == "1"
        self.trace_counts = {
            "exact": 0,
            "read": 0,
            "continued": 0,
            "stat_failed": 0,
            "read_failed": 0,
            "no_entry": 0,
            "signature_changed": 0,
            "prefix_changed": 0,
            "other_mismatch": 0,
        }
        self.entries: dict[str, dict[str, Any]] = {}
        self.dirty = False
        # Stats taken together just before the scans; each is used once.
        self.stats: dict[str, os.stat_result] = {}
        if context.use_cache:
            try:
                payload = fastjson.read_discovery_cache(DISCOVERY_CACHE_FILE)
                if payload.get("version") == DISCOVERY_CACHE_VERSION and isinstance(
                    payload.get("entries"), dict
                ):
                    self.entries = payload["entries"]
                    self.dirty = trim_labels(
                        self.entries, ("latest_user_message", "last_activity_text")
                    )
            except (OSError, ValueError, AttributeError) as error:
                if self.trace_enabled:
                    errno = getattr(error, "errno", None)
                    winerror = getattr(error, "winerror", None)
                    trace_event(
                        f"codex.cache_load_error type={type(error).__name__} "
                        f"errno={errno} winerror={winerror}"
                    )

    def _carried_over(self, path: Path, stat: os.stat_result) -> dict[str, Any] | None:
        """The plain file's entry, when compression has kept its modification time."""
        plain = self.entries.get(str(plain_path(path)))
        if not plain or plain.get("mtime_ns") != stat.st_mtime_ns:
            return None
        return dict(
            plain,
            inode=stat.st_ino,
            size=stat.st_size,
            ctime_ns=getattr(stat, "st_ctime_ns", 0),
            prefix_identity="",
        )

    def scan(self, path: Path, source: SourceKind) -> tuple[int, int, int, str, Any]:
        key = str(path)
        try:
            stat = self.stats.pop(stat_key(path), None) or path.stat()
        except OSError:
            if self.trace_enabled:
                self.trace_counts["stat_failed"] += 1
            return 0, 0, 0, "", self.context.accumulator()
        cached = self.entries.get(key)
        compressed = is_compressed_path(path)
        if cached is None and compressed:
            cached = self._carried_over(path, stat)
        signature_matches = bool(
            cached and cached.get("pattern_signature") == self.context.pattern_signature
        )
        # A compressed file is read once, whole: its bytes are not the transcript's, so there is
        # nothing to sample and nothing to continue from.
        settled = bool(cached and prefix_settled(cached, stat))
        prefix_matches = compressed or bool(
            cached and signature_matches and (settled or _cached_prefix_matches(path, cached))
        )
        exact = bool(
            cached
            and signature_matches
            and cached.get("mode") == source.value
            and same_inode(cached, stat)
            and cached.get("size") == stat.st_size
            and cached.get("mtime_ns") == stat.st_mtime_ns
            and cached.get("ctime_ns", 0) == getattr(stat, "st_ctime_ns", 0)
            and prefix_matches
            and "user_messages" in cached
            and "turn_count" in cached
            and "compaction_count" in cached
            and "prompt_count" in cached
            and "latest_user_message" in cached
            and "candidate_ids" in cached
            and "evidence_truncated" in cached
        )
        if exact:
            if self.trace_enabled:
                self.trace_counts["exact"] += 1
            assert cached is not None
            if key not in self.entries:
                self.entries[key] = cached
                self.dirty = True
            if not settled and not compressed:
                # Sampled and unchanged, so it is known good as of now.
                cached["verified_ns"] = time.time_ns()
                self.dirty = True
            evidence = self.context.accumulator(
                tokens=list(cached.get("candidate_ids", [])),
                truncated=bool(cached.get("evidence_truncated")),
            )
            return (
                int(cached.get("turn_count", 0)),
                int(cached.get("compaction_count", 0)),
                int(cached.get("prompt_count", cached.get("user_messages", 0))),
                clean_prompt(cached.get("latest_user_message")),
                evidence,
            )
        if self.trace_enabled:
            reason = (
                "no_entry"
                if cached is None
                else "signature_changed"
                if not signature_matches
                else "prefix_changed"
                if not prefix_matches
                else "other_mismatch"
            )
            self.trace_counts[reason] += 1
        if not stat.st_ino:
            # A listing's stat answered "unchanged?"; reading needs the file's own.
            try:
                stat = path.stat()
            except OSError:
                if self.trace_enabled:
                    self.trace_counts["stat_failed"] += 1
                return 0, 0, 0, "", self.context.accumulator()
        can_continue = bool(
            cached
            and not compressed
            and signature_matches
            and cached.get("mode") == source.value
            and cached.get("inode") == stat.st_ino
            and prefix_matches
            and int(cached.get("mtime_ns", 0)) < stat.st_mtime_ns
            and 0 <= int(cached.get("offset", 0)) <= stat.st_size
            and int(cached.get("size", 0)) < stat.st_size
            and "user_messages" in cached
            and "latest_user_message" in cached
            and "candidate_ids" in cached
            and "evidence_truncated" in cached
        )
        if self.trace_enabled:
            self.trace_counts["read"] += 1
            self.trace_counts["continued"] += int(can_continue)
        turn_count = int(cached.get("turn_count", 0)) if can_continue and cached else 0
        compaction_count = int(cached.get("compaction_count", 0)) if can_continue and cached else 0
        prompt_count = (
            int(cached.get("prompt_count", cached.get("user_messages", 0)))
            if can_continue and cached
            else 0
        )
        latest = clean_prompt(cached.get("latest_user_message")) if can_continue and cached else ""
        latest_from_event = (
            bool(cached.get("latest_from_event")) if can_continue and cached else False
        )
        start = int(cached.get("offset", 0)) if can_continue and cached else 0
        evidence = self.context.accumulator(
            tokens=list(cached.get("candidate_ids", [])) if can_continue and cached else [],
            truncated=bool(cached.get("evidence_truncated")) if can_continue and cached else False,
        )
        offset = start
        last_kind = str(cached.get("last_activity_kind", "")) if can_continue and cached else ""
        last_text = (
            clean_prompt(cached.get("last_activity_text")) if can_continue and cached else ""
        )
        incomplete = False
        try:
            with open_for_scan(path) as handle:
                handle.seek(start)
                while True:
                    line = handle.readline()
                    if not line:
                        break
                    if not line.endswith(b"\n"):
                        incomplete = True
                        break
                    offset = handle.tell()
                    response_message = bool(
                        b"response_item" in line
                        and (b'"type":"message"' in line or b'"type": "message"' in line)
                    )
                    user_event = b"event_msg" in line and any(
                        marker in line
                        for marker in (b"user_message", b"UserMessage", b"userMessage")
                    )
                    compacted_event = (
                        b'"type":"compacted"' in line or b'"type": "compacted"' in line
                    )
                    if source is SourceKind.SUBAGENT:
                        if not response_message and not compacted_event:
                            continue
                    elif not response_message and not user_event and not compacted_event:
                        continue
                    try:
                        item = json.loads(line)
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        continue
                    if item.get("type") == "compacted":
                        compaction_count += 1
                        last_kind = "compacted"
                        last_text = ""
                        continue
                    payload = item.get("payload")
                    if not isinstance(payload, dict):
                        continue
                    if item.get("type") == "response_item":
                        semantic_text = _codex_activity_text(payload)
                        if not semantic_text:
                            last_kind = ""
                            last_text = ""
                            continue
                        evidence.scan(semantic_text.encode("utf-8", "replace"))
                        role = payload.get("role")
                        if role == "assistant":
                            turn_count += 1
                            last_kind = "assistant"
                            last_text = semantic_text
                        elif role == "user":
                            paired = last_kind == "event_user" and last_text == semantic_text
                            if not paired:
                                turn_count += 1
                            if not paired:
                                prompt_count += 1
                            if not paired:
                                latest = clean_prompt(semantic_text)
                                latest_from_event = False
                            last_kind = "response_user"
                            last_text = semantic_text
                    elif item.get("type") == "event_msg":
                        value = _codex_event_text(payload)
                        if not value or source is SourceKind.SUBAGENT:
                            last_kind = ""
                            last_text = ""
                            continue
                        evidence.scan(value.encode("utf-8", "replace"))
                        if not (last_kind == "response_user" and last_text == value):
                            prompt_count += 1
                        latest = clean_prompt(value)
                        latest_from_event = True
                        if not (last_kind == "response_user" and last_text == value):
                            turn_count += 1
                        last_kind = "event_user"
                        last_text = value
        except (OSError, zstandard.ZstdError):
            # Unreadable or corrupt: report what was read, but cache nothing, so a
            # repaired file is scanned again.
            if self.trace_enabled:
                self.trace_counts["read_failed"] += 1
            return turn_count, compaction_count, prompt_count, latest, evidence
        try:
            final_stat = path.stat()
        except OSError:
            final_stat = stat
        self.entries[key] = {
            "mode": source.value,
            "inode": final_stat.st_ino,
            # ``offset`` is the complete-record boundary.  A concurrent
            # writer's partial final record must be replayed next time.
            "size": final_stat.st_size if compressed else offset,
            "mtime_ns": final_stat.st_mtime_ns,
            "ctime_ns": getattr(final_stat, "st_ctime_ns", 0),
            "offset": offset,
            "prefix_identity": "" if compressed else _cached_prefix_identity(path, offset) or "",
            "verified_ns": time.time_ns(),
            "user_messages": prompt_count,
            "turn_count": turn_count,
            "compaction_count": compaction_count,
            "prompt_count": prompt_count,
            "latest_user_message": latest,
            "latest_from_event": latest_from_event,
            "last_activity_kind": last_kind if not incomplete else last_kind,
            "last_activity_text": last_text if not incomplete else last_text,
            "candidate_ids": evidence.tokens,
            "evidence_truncated": evidence.truncated,
            "pattern_signature": self.context.pattern_signature,
        }
        self.dirty = True
        return turn_count, compaction_count, prompt_count, latest, evidence

    def rollout_meta(self, path: Path, stat: Any) -> dict[str, Any]:
        """The parts of a rollout's first line discovery uses, read once per file.

        That line never changes once written, and it carries the whole system prompt,
        so it is kept with the rollout's cache entry for as long as the file is the
        same one: same path and creation time.
        """
        entry = self.entries.get(str(path))
        saved = entry.get("meta") if isinstance(entry, dict) else None
        if isinstance(saved, dict) and saved.get("ctime_ns") == getattr(stat, "st_ctime_ns", 0):
            value = saved.get("value")
            if isinstance(value, dict):
                return value
        meta = _rollout_meta(path)
        return {name: meta[name] for name in ("id", "source", "cwd", "timestamp") if name in meta}

    def remember_rollout_meta(self, path: Path, stat: Any, meta: dict[str, Any]) -> None:
        entry = self.entries.get(str(path))
        if not isinstance(entry, dict) or not meta:
            return
        saved = {"ctime_ns": getattr(stat, "st_ctime_ns", 0), "value": meta}
        if entry.get("meta") != saved:
            entry["meta"] = saved
            self.dirty = True

    def save(self) -> None:
        if not self.context.use_cache or not self.dirty:
            return
        try:
            fastjson.write_atomic(
                DISCOVERY_CACHE_FILE,
                {"version": DISCOVERY_CACHE_VERSION, "entries": self.entries},
            )
        except OSError:
            pass


def _codex_database(home: Path) -> Path | None:
    def database_version(path: Path) -> tuple[int, float]:
        match = re.search(r"state_(\d+)\.sqlite$", path.name)
        try:
            modified = path.stat().st_mtime
        except OSError:
            modified = 0.0
        return (int(match.group(1)) if match else 0, modified)

    databases = list(home.glob("state_*.sqlite"))
    return max(databases, key=database_version) if databases else None


def _indexed_names(home: Path) -> dict[str, str]:
    indexed_names: dict[str, str] = {}
    index_file = home / "session_index.jsonl"
    if index_file.exists():
        try:
            with index_file.open("r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    try:
                        item = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    session_id = item.get("id")
                    name = normalize_space(item.get("thread_name"))
                    if isinstance(session_id, str) and name:
                        indexed_names[session_id] = name
        except OSError:
            pass
    return indexed_names


def _session_from_thread(
    row: Mapping[str, Any],
    resolve: Callable[[Path], Path | None],
    cache: DiscoveryCache,
    history: dict[str, dict[str, Any]],
    indexed_names: dict[str, str],
    context: HarnessContext,
) -> NativeSession | None:
    """The session one ``threads`` row describes, as discovery lists it."""

    def field(name: str, default: Any = None) -> Any:
        return row.get(name, default)

    session_id = str(field("id", ""))
    if not session_id:
        return None
    launch_source = str(field("source", "") or "")
    thread_source = str(field("thread_source", "") or "")
    is_subagent = (
        bool(field("agent_path")) or thread_source == "subagent" or "subagent" in launch_source
    )
    if is_subagent:
        source = SourceKind.SUBAGENT
    elif launch_source == "exec":
        source = SourceKind.NON_INTERACTIVE
    else:
        source = SourceKind.INTERACTIVE
    parent_id = ""
    nickname = normalize_space(field("agent_nickname"))
    if launch_source.startswith("{"):
        try:
            spawn = json.loads(launch_source)["subagent"]["thread_spawn"]
            parent_id = str(spawn.get("parent_thread_id") or "")
            nickname = nickname or normalize_space(spawn.get("agent_nickname"))
        except (json.JSONDecodeError, KeyError, TypeError):
            pass
    # Show the name Codex shows: a paginated thread's lives only in the database.
    if field("history_mode") == PAGINATED_HISTORY_MODE:
        name = normalize_space(field("name"))
    else:
        name = indexed_names.get(session_id) or normalize_space(field("name"))
    fallback = field("title") or field("preview") or field("first_user_message")
    title = name or clean_prompt(fallback)
    indexed_preview = clean_prompt(field("preview") or field("first_user_message"))
    created = timestamp(field("created_at_ms") or field("created_at"))
    updated = timestamp(
        max(
            int(field("updated_at_ms", 0) or 0),
            int(field("recency_at_ms", 0) or 0),
        )
        or field("updated_at")
    )
    rollout_path = str(field("rollout_path", "") or "")
    if rollout_path:
        found = resolve(Path(rollout_path))
        if found is None:
            return None
        rollout_path = str(found)
    turn_count = 0
    compaction_count = 0
    prompt_count = 0
    latest = ""
    evidence = context.accumulator()
    if rollout_path:
        turn_count, compaction_count, prompt_count, latest, evidence = cache.scan(
            Path(rollout_path), source
        )
        context.publish("codex", session_id, evidence)
    if source is SourceKind.INTERACTIVE and session_id in history:
        if not rollout_path:
            prompt_count = int(history[session_id].get("count", 0))
            turn_count = prompt_count
        if not latest:
            latest = clean_prompt(history[session_id].get("latest"))
    cwd = str(field("cwd", "") or "")
    return NativeSession(
        tool="codex",
        session_id=session_id,
        title=title,
        cwd=cwd,
        updated=updated,
        created=created,
        preview=latest or indexed_preview,
        named=bool(name),
        storage=rollout_path,
        compressed=is_compressed_path(rollout_path),
        source=source,
        archived=bool(field("archived", False)),
        resume_id=parent_id if source is SourceKind.SUBAGENT and parent_id else session_id,
        parent_id=parent_id,
        message_count=prompt_count,
        turn_count=turn_count,
        compaction_count=compaction_count,
        prompt_count=prompt_count,
        agent_nickname=nickname,
    )


def discover(context: HarnessContext, *, use_cache: bool = True) -> list[NativeSession]:
    del use_cache
    home = REGISTRY.get("codex").home
    with trace_stage("codex.database_lookup"):
        database = _codex_database(home)
    if database is None:
        if home.is_dir():
            record_warning(f"no Codex state database found in {home}")
        return []
    with trace_stage("codex.rollout_walk"):
        listing = RolloutListing(home / "sessions")
    with trace_stage("codex.indexed_names"):
        indexed_names = _indexed_names(home)
    result: list[NativeSession] = []
    with trace_stage("codex.history"):
        history = load_history()
    with trace_stage("codex.discovery_cache"):
        cache = DiscoveryCache(context)
    cache.stats = listing.stats
    if cache.trace_enabled:
        trace_event(
            f"codex.inputs rollouts={len(listing.paths)} cached={len(cache.entries)} "
            f"cache_enabled={context.use_cache} pattern={context.pattern_signature[:12]}"
        )
    connection: sqlite3.Connection | None = None
    try:
        with trace_stage("codex.sqlite_connect"):
            connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True, timeout=2)
        with trace_stage("codex.sqlite_schema"):
            columns, query = _threads_query(connection)
        with trace_stage("codex.sqlite_rows"):
            cursor = iter(connection.execute(query))
            row_index = 0
            fetch_time = build_time = 0.0
            while True:
                started = time.monotonic() if cache.trace_enabled else 0.0
                try:
                    values = next(cursor)
                except StopIteration:
                    break
                if cache.trace_enabled:
                    fetch_time += time.monotonic() - started
                    started = time.monotonic()
                row_index += 1
                session = _session_from_thread(
                    dict(zip(columns, values)),
                    listing.resolve,
                    cache,
                    history,
                    indexed_names,
                    context,
                )
                if session is not None:
                    result.append(session)
                if cache.trace_enabled:
                    build_time += time.monotonic() - started
                    if row_index % 250 == 0:
                        trace_event(
                            f"progress codex.sqlite_rows count={row_index} "
                            f"fetch_s={fetch_time:.3f} build_s={build_time:.3f} "
                            + " ".join(
                                f"{key}={value}" for key, value in cache.trace_counts.items()
                            )
                        )
    except (sqlite3.Error, OSError) as error:
        record_warning(f"could not read Codex sessions from {database}: {error}")
        return []
    finally:
        if connection is not None:
            connection.close()
    known = {item.session_id for item in result}
    with trace_stage("codex.unregistered_rollouts"):
        result.extend(_unregistered_sessions(listing, known, cache, context))
    with trace_stage("codex.cache_prune"):
        if listing.complete and prune_entries(cache.entries, listing.root, listing.paths):
            cache.dirty = True
    with trace_stage("codex.cache_save"):
        cache.save()
    return result


def rediscover(context: HarnessContext, refs: Sequence[NativeRef]) -> list[NativeSession]:
    """Reread only the sessions in ``refs``, exactly as a full discovery would list them.

    Their rows come from Codex's database by id; a rollout missing from it is read
    from its recorded file.  The caches are read but not written, and nothing is
    declared complete: only a full discovery sees every session.
    """
    home = REGISTRY.get("codex").home
    wanted = {ref.session_id: ref for ref in refs if ref.session_id}
    database = _codex_database(home)
    if not wanted or database is None:
        return []
    indexed_names = _indexed_names(home)
    history = load_history()
    cache = DiscoveryCache(context)
    result: list[NativeSession] = []
    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True, timeout=2)
        columns, query = _threads_query(connection)
        ids = list(wanted)
        for start in range(0, len(ids), 500):
            chunk = ids[start : start + 500]
            placeholders = ", ".join("?" for _ in chunk)
            rows = connection.execute(f"{query} WHERE id IN ({placeholders})", chunk)
            for values in rows:
                row = dict(zip(columns, values))
                wanted.pop(str(row.get("id", "")), None)
                session = _session_from_thread(
                    row, resolve_storage, cache, history, indexed_names, context
                )
                if session is not None:
                    result.append(session)
    except (sqlite3.Error, OSError):
        return []
    finally:
        if connection is not None:
            connection.close()
    for session_id, ref in wanted.items():
        path = resolve_storage(Path(ref.storage)) if ref.storage else None
        if path is None or plain_path(path).stem[-36:] != session_id:
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        session = _unregistered_session(session_id, path, stat, cache, context)
        if session is not None:
            result.append(session)
    return result


# The thread columns discovery reads; Codex versions differ in which exist.
_THREAD_COLUMNS = (
    "id",
    "source",
    "thread_source",
    "agent_path",
    "agent_nickname",
    "history_mode",
    "name",
    "title",
    "preview",
    "first_user_message",
    "created_at_ms",
    "created_at",
    "updated_at_ms",
    "recency_at_ms",
    "updated_at",
    "rollout_path",
    "cwd",
    "archived",
)
# Labels hold whole pasted prompts; cleaning never looks past this much of one.
_LONG_TEXT_COLUMNS = frozenset(("title", "preview", "first_user_message"))


def _threads_query(connection: sqlite3.Connection) -> tuple[tuple[str, ...], str]:
    """Select only the columns discovery uses, with long text cut where cleaning stops."""
    present = {str(row[1]) for row in connection.execute("PRAGMA table_info(threads)")}
    columns = tuple(name for name in _THREAD_COLUMNS if name in present)
    if not columns:
        raise sqlite3.OperationalError("the threads table has none of the expected columns")
    selected = ", ".join(
        f'substr("{name}", 1, {PROMPT_SCAN_CHARS}) AS "{name}"'
        if name in _LONG_TEXT_COLUMNS
        else f'"{name}"'
        for name in columns
    )
    return columns, f"SELECT {selected} FROM threads"


def _rollout_meta(path: Path) -> dict[str, Any]:
    """The ``session_meta`` payload a rollout starts with, or an empty mapping."""
    try:
        with open_for_scan(path) as handle:
            record = json.loads(handle.readline())
    except (OSError, ValueError, zstandard.ZstdError):
        return {}
    if not isinstance(record, dict) or record.get("type") != "session_meta":
        return {}
    payload = record.get("payload")
    return payload if isinstance(payload, dict) else {}


def _meta_timestamp(value: object, fallback: float) -> float:
    try:
        return dt.datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return fallback


def _unregistered_sessions(
    listing: RolloutListing, known: set[str], cache: DiscoveryCache, context: HarnessContext
) -> list[NativeSession]:
    """Rollouts missing from the thread database, which Codex can still resume by file."""
    found: dict[str, Path] = {}
    # Compressed first, so the plain file wins.
    for path in sorted(listing.paths, key=lambda item: not is_compressed_path(item)):
        session_id = plain_path(path).stem[-36:]
        if session_id not in known:
            found[session_id] = path
    sessions: list[NativeSession] = []
    for session_id, path in found.items():
        try:
            stat = listing.stats.get(stat_key(path)) or path.stat()
        except OSError:
            continue
        session = _unregistered_session(session_id, path, stat, cache, context)
        if session is not None:
            sessions.append(session)
    return sessions


def _unregistered_session(
    session_id: str, path: Path, stat: Any, cache: DiscoveryCache, context: HarnessContext
) -> NativeSession | None:
    """The session a rollout missing from the database describes, from its first line."""
    modified = stat.st_mtime
    meta = cache.rollout_meta(path, stat)
    if str(meta.get("id", "")) != session_id:
        return None
    origin = meta.get("source")
    if isinstance(origin, dict) and "subagent" in origin:
        source = SourceKind.SUBAGENT
    elif origin == "exec":
        source = SourceKind.NON_INTERACTIVE
    else:
        source = SourceKind.INTERACTIVE
    turns, compactions, prompts, latest, evidence = cache.scan(path, source)
    cache.remember_rollout_meta(path, stat, meta)
    context.publish("codex", session_id, evidence)
    return NativeSession(
        tool="codex",
        session_id=session_id,
        title=latest,
        cwd=str(meta.get("cwd") or ""),
        updated=modified,
        created=_meta_timestamp(meta.get("timestamp"), modified),
        preview=latest,
        named=False,
        storage=str(path),
        compressed=is_compressed_path(path),
        source=source,
        resume_id=session_id,
        message_count=prompts,
        turn_count=turns,
        compaction_count=compactions,
        prompt_count=prompts,
    )


def _numbered_database_key(path: Path) -> tuple[int, float]:
    try:
        number = int(path.stem.rsplit("_", 1)[-1])
    except ValueError:
        number = 0
    try:
        modified = path.stat().st_mtime
    except OSError:
        modified = 0.0
    return number, modified


def _spawn_parents(home: Path) -> dict[str, str]:
    try:
        databases = list(home.glob("state_*.sqlite"))
    except OSError:
        return {}
    if not databases:
        return {}
    database = max(databases, key=_numbered_database_key)
    try:
        with closing(
            sqlite3.connect(f"file:{database}?mode=ro", uri=True, timeout=2)
        ) as connection:
            rows = connection.execute(
                "SELECT parent_thread_id, child_thread_id FROM thread_spawn_edges"
            )
            return {str(child): str(parent) for parent, child in rows}
    except (sqlite3.Error, OSError) as error:
        record_warning(f"could not read Codex spawn edges from {database}: {error}")
        return {}


TURN_TAIL_BYTES = 256 * 1024


def turn_state(*, pid: int, home: Path, storage: str, command: tuple[str, ...]) -> str:
    """Working between a turn's task_started and its completion event.

    ``exec`` runs belong to the script that started them and the app-server
    daemon serves every window, so neither is a terminal's session.
    """
    arguments = {argument.casefold() for argument in command[1:]}
    if arguments & {"exec", "app-server"}:
        return "headless"
    try:
        with Path(storage).open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(0, handle.tell() - TURN_TAIL_BYTES))
            lines = handle.read().decode("utf-8", errors="replace").splitlines()
    except (OSError, ValueError):
        return ""
    for line in reversed(lines):
        if '"event_msg"' not in line:
            continue
        try:
            payload = json.loads(line).get("payload")
        except (json.JSONDecodeError, AttributeError):
            continue
        kind = payload.get("type") if isinstance(payload, dict) else None
        if kind == "task_started":
            return "working"
        if kind in ("task_complete", "turn_aborted"):
            return "idle"
    return ""


def _is_app_server(process: ProcessInfo) -> bool:
    """A shared app-server daemon logs every thread its clients touch.

    Its most recent thread says nothing about which session a terminal has
    open, and it outlives the clients that used it, so attributing that thread
    to it reports sessions as open long after they were closed.
    """
    return any(argument.casefold() == "app-server" for argument in process.command[1:])


def _windows_liveness(
    context: LivenessContext, home: Path, eligible: set[str] | None
) -> dict[str, int]:
    candidates = [
        process
        for process in context.process_snapshot
        if (
            process.name.casefold() in ("codex.exe", "codex")
            or "codex.exe" in " ".join(process.command).casefold()
        )
        and not _is_app_server(process)
    ]
    # A shell whose command line merely mentions codex.exe has no start time taken;
    # the Codex it runs is its own process in the snapshot.  Only a Codex process
    # itself without one is worth a warning.
    if any(
        process.started_at <= 0 and process.name.casefold() in ("codex.exe", "codex")
        for process in candidates
    ):
        record_warning("could not verify the start time of a live Codex process")
    live_processes = [process for process in candidates if process.started_at > 0]
    if not live_processes:
        return {}
    # The shared app server owns current thread logs, so the UI process may no
    # longer write any thread IDs. Managed launches record the exact UI PID,
    # process generation, native home and session ID in the terminal journal.
    from .. import detached

    process_by_pid = {
        process.pid: process
        for process in live_processes
        if process.name.casefold() in ("codex.exe", "codex")
        and not any(arg.casefold() == "exec" for arg in process.command[1:])
    }
    claims: dict[int, set[str]] = {}
    for entry in detached._read(detached.TERMINALS_FILE).values():
        try:
            pid = int(entry.get("pid", 0))
            started = float(entry.get("started", 0))
            session_id = entry.get("session_id")
            record_home = entry.get("home")
            process = process_by_pid.get(pid)
            if (
                entry.get("tool") != "codex"
                or entry.get("closed")
                or not isinstance(session_id, str)
                or not session_id
                or not isinstance(record_home, str)
                or not record_home
                or os.path.normcase(os.path.abspath(record_home))
                != os.path.normcase(os.path.abspath(home))
                or process is None
                or not math.isfinite(started)
                or abs(process.started_at - started) > 0.01
            ):
                continue
            claims.setdefault(pid, set()).add(session_id)
        except (AttributeError, TypeError, ValueError, OSError, OverflowError):
            continue
    verified = {pid: next(iter(ids)) for pid, ids in claims.items() if len(ids) == 1}

    # A resumed native UI can also name its thread explicitly. Accept that
    # identity only on a server already tied to this home by a verified launch.
    def remote_endpoint(process: ProcessInfo) -> str:
        try:
            index = process.command.index("--remote")
            return process.command[index + 1]
        except (ValueError, IndexError):
            return ""

    endpoints = {remote_endpoint(process_by_pid[pid]) for pid in verified}
    endpoints.discard("")
    for pid, process in process_by_pid.items():
        if pid in claims or remote_endpoint(process) not in endpoints:
            continue
        try:
            index = process.command.index("resume")
            session_id = process.command[index + 1]
            if str(uuid.UUID(session_id)) != session_id.casefold():
                continue
        except (ValueError, IndexError, AttributeError):
            continue
        verified[pid] = session_id
    result: dict[str, int] = {}
    for pid, session_id in verified.items():
        if eligible is None or session_id in eligible:
            result.setdefault(session_id, pid)
    try:
        databases = list(home.glob("logs_*.sqlite"))
    except OSError:
        return result
    if not databases:
        return result
    database = max(databases, key=_numbered_database_key)
    parents = _spawn_parents(home)
    try:
        with closing(
            sqlite3.connect(f"file:{database}?mode=ro", uri=True, timeout=2)
        ) as connection:
            for process in sorted(live_processes, key=lambda item: (item.started_at, item.pid)):
                if process.pid in claims or process.pid in verified:
                    continue
                # Codex logs store Unix epoch seconds plus a fractional nanosecond
                # column. Compare both so a recycled PID in the same second cannot
                # inherit the previous process instance's final thread.
                started_second = int(process.started_at)
                started_nanos = int((process.started_at - started_second) * 1_000_000_000)
                row = connection.execute(
                    """
                    SELECT thread_id FROM logs
                    WHERE process_uuid LIKE ? AND thread_id IS NOT NULL AND thread_id != ''
                        AND (ts > ? OR (ts = ? AND ts_nanos >= ?))
                    ORDER BY ts DESC, ts_nanos DESC LIMIT 1
                    """,
                    (
                        f"pid:{process.pid}:%",
                        started_second,
                        started_second,
                        started_nanos,
                    ),
                ).fetchone()
                if not row:
                    continue
                session_id = str(row[0])
                seen: set[str] = set()
                while session_id in parents and session_id not in seen:
                    seen.add(session_id)
                    session_id = parents[session_id]
                if eligible is None or session_id in eligible:
                    result[session_id] = process.pid
    except (sqlite3.Error, OSError) as error:
        record_warning(f"could not read Codex activity log {database}: {error}")
    return result


def native_environment(home: Path) -> dict[str, str]:
    """Child-only home selection for owned native lifecycle operations."""
    return {**os.environ, "CODEX_HOME": str(home)}


def native_executable() -> str:
    """Resolve the installed native CLI without importing the RPC transport eagerly."""
    from .messaging_rpc import native_executable as resolve_executable

    return resolve_executable()


def current_session(pid: int, started: float) -> NativeRef | None:
    """Identify only this owned Windows UI process generation from native logs."""
    import psutil

    if sys.platform != "win32" or pid <= 0 or not math.isfinite(started) or started <= 0:
        return None
    try:
        process = psutil.Process(pid)
        if process.create_time() != started:
            return None
        name = process.name()
        command = tuple(process.cmdline())
        if name.casefold() not in ("codex", "codex.exe"):
            return None
        info = ProcessInfo(pid, name, command, "", started)
        if _is_app_server(info) or any(arg.casefold() == "exec" for arg in command[1:]):
            return None
        context = LivenessContext("win32", (info,), {})
        adapter = REGISTRY.get("codex")
        identities = _windows_liveness(context, adapter.home, None)
        session_id = next(iter(identities), "")
        ref = adapter.resolve(session_id) if session_id else None
        return ref if psutil.Process(pid).create_time() == started else None
    except (psutil.Error, OSError):
        return None


def inspect_liveness(
    context: LivenessContext, home: Path, sessions: Iterable[LivenessSession]
) -> dict[str, int]:
    """Resolve Codex activity using one shared process/lock snapshot."""
    eligible = {item.session_id for item in sessions if item.source is SourceKind.INTERACTIVE}
    if not eligible:
        return {}
    if context.platform == "win32":
        return _windows_liveness(context, home, eligible)
    if context.platform != "linux":
        return {}
    live_pids = {process.pid for process in context.process_snapshot}
    result: dict[str, int] = {}
    try:
        lock_files = sorted((home / "thread-writer-locks").glob("*.lock"))
    except OSError:
        lock_files = []
    for path in lock_files:
        try:
            stat = path.stat()
        except OSError:
            continue
        identity = (os.major(stat.st_dev), os.minor(stat.st_dev), stat.st_ino)
        pid = context.lock_map.get(identity, 0)
        if path.stem in eligible and pid in live_pids:
            result[path.stem] = pid
    return result


PAGINATED_HISTORY_MODE = "paginated"
MIGRATE_TIMEOUT_SECONDS = 300.0
MIGRATE_BUSY_WAIT_SECONDS = 70.0
MIGRATE_BUSY_RETRY_SECONDS = 2.0
MAX_META_LINE_BYTES = 1 << 20
MAX_ANCHOR_RECORD_BYTES = 64 << 20


def _history_mode(storage: str) -> str | None:
    """Read the recorded history mode without loading a multi-gigabyte rollout.

    Returns None when the rollout cannot be inspected at all, which is
    different from a rollout that simply predates the field.
    """
    if not storage:
        return None
    try:
        with Path(storage).open("r", encoding="utf-8", errors="replace") as handle:
            first = handle.readline(MAX_META_LINE_BYTES)
    except OSError:
        return None
    try:
        payload = json.loads(first).get("payload")
    except (json.JSONDecodeError, AttributeError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    mode = payload.get("history_mode")
    return mode if isinstance(mode, str) else ""


def _record_identity(raw: bytes) -> tuple[Any, ...] | None:
    """Identify a record by fields a history migration does not rewrite.

    Migration re-serializes records and may add fields such as ``ordinal``,
    so identity uses only the timestamp and structural kind of the record.
    """
    try:
        record = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(record, dict) or not isinstance(record.get("timestamp"), str):
        return None
    payload = record.get("payload")
    payload = payload if isinstance(payload, dict) else {}
    return (
        record["timestamp"],
        record.get("type"),
        payload.get("type"),
        payload.get("role"),
        payload.get("call_id"),
    )


def _anchor_before(path: Path, checkpoint: int) -> tuple[Any, ...] | None:
    """Return the identity of the complete record that ends exactly at a checkpoint."""
    if checkpoint <= 0:
        return None
    start = max(0, checkpoint - MAX_ANCHOR_RECORD_BYTES)
    try:
        with path.open("rb") as handle:
            handle.seek(start)
            chunk = handle.read(checkpoint - start)
    except OSError:
        return None
    if len(chunk) != checkpoint - start or not chunk.endswith(b"\n"):
        return None
    body = chunk[:-1]
    cut = body.rfind(b"\n")
    if cut < 0 and start > 0:
        return None
    return _record_identity(body[cut + 1 :].rstrip(b"\r"))


def _offset_after(path: Path, anchor: tuple[Any, ...]) -> int | None:
    """Locate the one record with this identity and return the offset after it."""
    needle = str(anchor[0]).encode("utf-8")
    found: int | None = None
    offset = 0
    try:
        with path.open("rb") as handle:
            for line in handle:
                offset += len(line)
                if needle not in line or _record_identity(line.rstrip(b"\r\n")) != anchor:
                    continue
                if found is not None:
                    return None
                found = offset
    except OSError:
        return None
    return found


def _first_record_end(path: Path) -> int | None:
    try:
        with path.open("rb") as handle:
            first = handle.readline(MAX_META_LINE_BYTES)
    except OSError:
        return None
    return len(first) if first.endswith(b"\n") else None


def _translate_checkpoint(
    ref: NativeRef, anchor: tuple[Any, ...] | None, before: str
) -> int | None:
    """Find a post-migration checkpoint that keeps the pre-migration classification.

    The same record is the exact translation.  When migration dropped it, the
    classification is still what the conversation relies on: the end of the
    file keeps a settled member settled, and the end of the session header
    keeps a member that has moved on reported as moved on.
    """
    path = Path(ref.storage)
    candidates: list[int | None] = []
    if anchor is not None:
        candidates.append(_offset_after(path, anchor))
    if before == "unchanged":
        candidates.append(_codex_checkpoint(ref))
    elif before == "changed":
        candidates.append(_first_record_end(path))
    for candidate in candidates:
        if candidate is not None and _codex_change_status(ref, candidate) == before:
            return candidate
    return None


def _left_legacy(session_id: str, reason: str) -> tuple[str, ...]:
    return (
        f"Left {session_id} on the legacy Codex format because {reason}; rewind stays unavailable.",
    )


def upgrade_storage(
    *,
    session_id: str,
    storage: str,
    command: tuple[str, ...],
    report: Callable[[str], None],
    checkpoints: Mapping[str, Checkpoint],
) -> StorageUpgrade:
    """Migrate a legacy rollout to paginated history before it is resumed.

    Codex rejects `thread/revert` on a legacy rollout, so a conversation
    recorded before paginated thread history cannot be rewound or have a
    prompt edited until it is migrated.  Migration rewrites the file in place,
    which moves every byte checkpoint recorded against it, so each one is
    anchored to a record first and relocated afterwards.  A session whose
    tracking is not settled is left on the legacy format rather than risk
    losing track of its conversation.
    """
    if not session_id or not command:
        return StorageUpgrade()
    mode = _history_mode(storage)
    if mode is None or mode == PAGINATED_HISTORY_MODE:
        return StorageUpgrade()
    ref = NativeRef(session_id, storage)
    plan: dict[str, tuple[tuple[Any, ...] | None, str]] = {}
    for label, checkpoint in checkpoints.items():
        if isinstance(checkpoint, str):
            checkpoint = locate_checkpoint(ref, checkpoint, _codex_checkpoint_identity(checkpoint))
        if not isinstance(checkpoint, int) or isinstance(checkpoint, bool):
            return StorageUpgrade(
                _left_legacy(session_id, "its tracked position is not a byte offset")
            )
        before = _codex_change_status(ref, checkpoint)
        if before not in ("unchanged", "changed"):
            return StorageUpgrade(
                _left_legacy(session_id, "a conversation tracking it is not in a settled state")
            )
        plan[label] = (_anchor_before(Path(storage), checkpoint), before)
    executable = shutil.which(command[0])
    if executable is None:
        return StorageUpgrade()
    report(f"updating Codex storage for {session_id} so it can be rewound")
    argv = [executable, *command[1:], "migrate-rollouts", "--apply", "--thread", session_id]
    deadline = time.monotonic() + MIGRATE_BUSY_WAIT_SECONDS
    waiting = False
    while True:
        try:
            completed = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                timeout=MIGRATE_TIMEOUT_SECONDS,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as error:
            return StorageUpgrade((f"could not update Codex storage for {session_id}: {error}",))
        if _history_mode(storage) == PAGINATED_HISTORY_MODE:
            break
        output = " ".join(part for part in (completed.stdout, completed.stderr) if part)
        if "active writer" in output:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return StorageUpgrade(
                    (
                        f"{session_id} is open in another Codex process or still held by the "
                        "shared server, so it cannot be rewound until released and reopened.",
                    )
                )
            if not waiting:
                report(
                    "waiting for the Codex server to release this session before enabling rewind"
                )
                waiting = True
            time.sleep(min(MIGRATE_BUSY_RETRY_SECONDS, remaining))
            if plan:
                for label, (_, before) in plan.items():
                    checkpoint = checkpoints[label]
                    if isinstance(checkpoint, str):
                        checkpoint = locate_checkpoint(
                            ref, checkpoint, _codex_checkpoint_identity(checkpoint)
                        )
                    if (
                        not isinstance(checkpoint, int)
                        or _codex_change_status(ref, checkpoint) != before
                    ):
                        return StorageUpgrade(
                            _left_legacy(session_id, "its tracked position changed while waiting")
                        )
            continue
        return StorageUpgrade(
            (
                f"Codex did not migrate {session_id} to paginated history, so rewinding it "
                "stays unavailable.",
            )
        )
    translated: dict[str, Checkpoint] = {}
    for label, (anchor, before) in plan.items():
        moved = _translate_checkpoint(ref, anchor, before)
        if moved is not None:
            translated[label] = moved
    notices = [f"Updated {session_id} to Codex paginated history; it can be rewound now."]
    lost = len(set(plan) - set(translated))
    if lost:
        notices.append(
            f"Could not relocate where {lost} tracked conversation(s) stand in {session_id} "
            "after migrating it."
        )
    return StorageUpgrade(tuple(notices), translated)


def _thread_set_name(home: Path, session_id: str, name: str) -> str:
    """Rename a thread through Codex's own app-server; return the error or "".

    Codex reads a paginated thread's name only from its state database and a
    legacy thread's only from ``session_index.jsonl``.  ``thread/name/set``
    writes whichever the thread uses, so the name reaches Codex either way.
    """
    executable = shutil.which(CODEX_COMMAND)
    if executable is None:
        return f"{CODEX_COMMAND!r} is not on PATH"
    requests = [
        {"id": 1, "method": "initialize", "params": {"clientInfo": _CLIENT_INFO}},
        {"method": "initialized"},
        {"id": 2, "method": "thread/name/set", "params": {"threadId": session_id, "name": name}},
    ]
    try:
        process = subprocess.Popen(  # noqa: S603
            [executable, "app-server", "--listen", "stdio://"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            env={**os.environ, "CODEX_HOME": str(home)},
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError as error:
        return str(error)
    replies: queue.Queue[dict[str, Any] | None] = queue.Queue()

    def read() -> None:
        assert process.stdout is not None
        for line in process.stdout:
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(message, dict) and message.get("id") == 2:
                replies.put(message)
                return
        replies.put(None)

    threading.Thread(target=read, daemon=True).start()
    try:
        assert process.stdin is not None
        process.stdin.write("".join(json.dumps(request) + "\n" for request in requests))
        process.stdin.flush()
        reply = replies.get(timeout=RENAME_TIMEOUT_SECONDS)
    except (OSError, queue.Empty):
        reply = None
    finally:
        try:
            if process.stdin is not None:
                process.stdin.close()
            process.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            process.kill()
    if reply is None:
        return "Codex did not answer the rename"
    if "error" in reply:
        return str(reply["error"].get("message") or reply["error"])
    return ""


def publish_name(session: Any, name: str) -> str:
    home = REGISTRY.get("codex").home
    problem = _thread_set_name(home, session.session_id, name)
    if not problem:
        return ""
    stamp = dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")
    append_jsonl(
        home / "session_index.jsonl",
        {"id": session.session_id, "thread_name": name, "updated_at": stamp},
    )
    return (
        f"Codex could not record the name ({problem}); it was added to session_index.jsonl, "
        "which Codex reads only for sessions on the legacy format"
    )


def create_session(*, cwd: str, name: str) -> NativeRef:
    """An empty rollout already named ``name``, for ``codex resume`` to open.

    Codex generates a title only for a thread that has no name, and a fresh
    ``codex`` cannot be given one, so a supervisor is stored first and resumed.
    """
    session_id, path = write_codex_session(cwd=cwd, turns=[], title=name)
    return NativeRef(session_id, str(path))


def resume_args(
    *,
    session_id: str,
    source: SourceKind,
    resume_id: str,
    parent_id: str,
    native: bool,
) -> list[str]:
    del parent_id
    target = resume_id if native and source is SourceKind.SUBAGENT else session_id
    result = ["resume"]
    if native and (
        source is SourceKind.NON_INTERACTIVE
        or (source is SourceKind.SUBAGENT and resume_id == session_id)
    ):
        result.append("--include-non-interactive")
    result.append(target)
    return result


def transcript_files(ref: NativeRef) -> tuple[Path, ...]:
    return (plain_path(Path(ref.storage)),)


def new_session_args(*, session_id: str | None, name: str = "") -> list[str]:
    del session_id, name
    return []


def extra_dir_args(directory: str) -> list[str]:
    # The joined form keeps a variadic option from swallowing the arguments after it.
    return [f"--add-dir={directory}"]


def _remote_endpoint(command: list[str]) -> str | None:
    end = command.index("--") if "--" in command else len(command)
    endpoint = None
    for index, arg in enumerate(command[:end]):
        if arg == "--remote":
            endpoint = command[index + 1] if index + 1 < end else ""
        elif arg.startswith("--remote="):
            endpoint = arg.partition("=")[2]
    return endpoint


def _launch_permissions(command: list[str]) -> tuple[dict | None, str | None]:
    """The sandbox policy and approval policy a launch's flags ask for, if any."""
    end = command.index("--") if "--" in command else len(command)
    native = command[:end]
    mode = approval = None
    for index, arg in enumerate(native):
        value = native[index + 1] if index + 1 < len(native) else ""
        if arg in ("--dangerously-bypass-approvals-and-sandbox", "--yolo"):
            mode, approval = "danger-full-access", "never"
        elif arg in ("--sandbox", "-s"):
            mode = value
        elif arg.startswith("--sandbox="):
            mode = arg.partition("=")[2]
        elif arg in ("--ask-for-approval", "-a"):
            approval = value
        elif arg.startswith("--ask-for-approval="):
            approval = arg.partition("=")[2]
    policy = {"danger-full-access": {"type": "dangerFullAccess"}}.get(mode or "")
    return policy, approval


def _apply_launch_permissions(client, command: list[str], current: dict, target: str) -> None:
    """Make a resumed daemon thread use the permissions its launch flags ask for.

    The shared daemon keeps a loaded thread's stored sandbox and approval policy
    and ignores the TUI's permission flags on resume, so a session first created
    with defaults (for example one converted from another harness) kept asking
    for approval even when relaunched with --dangerously-bypass-approvals-and-sandbox.
    """
    policy, approval = _launch_permissions(command)
    changes: dict = {"threadId": target}
    if policy is not None and current.get("sandbox") != policy:
        changes["sandboxPolicy"] = policy
    if approval is not None and current.get("approvalPolicy") != approval:
        changes["approvalPolicy"] = approval
    if len(changes) == 1:
        return
    if ((current.get("thread") or {}).get("status") or {}).get("type") not in (None, "idle"):
        print(
            "sessions: the Codex thread is busy, so its launch permissions were not applied.",
            file=sys.stderr,
        )
        return
    client.call("thread/settings/update", changes)


def attach_rules(command: list[str], session: Session, resources: ExitStack) -> bool:
    if _remote_endpoint(command) != "unix://":
        return False
    _, instructions = codex_developer_override(command)
    if not instructions and _launch_permissions(command) == (None, None):
        return False
    target = (
        session.resume_target
        if session.tool == "codex" and session.source == SourceKind.SUBAGENT
        else session.launch_target("codex")
    )
    end = command.index("--") if "--" in command else len(command)
    native = command[:end]
    if not re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", target):
        return False
    if not any(
        native[index + 1 : index + 2] == [target]
        or native[index + 1 : index + 3] == ["--include-non-interactive", target]
        for index, arg in enumerate(native)
        if arg == "resume"
    ):
        return False

    from .messaging_codex import ensure_runtime
    from .messaging_rpc import CodexRPC, RPCError

    home = REGISTRY.get("codex").home
    try:
        with ExitStack() as attachment:
            if ensure_runtime(home).get("status") not in ("running", "started"):
                raise OSError("daemon unavailable")
            client = attachment.enter_context(CodexRPC(home))
            params = {"threadId": target, "excludeTurns": True}
            if instructions:
                params["developerInstructions"] = instructions
            current = client.call("thread/resume", params)
            _apply_launch_permissions(client, command, current or {}, target)
            client.drain_notifications()
            resources.enter_context(attachment.pop_all())
    except (OSError, RPCError, ValueError):
        print("sessions: could not apply rules to the local Codex attachment.", file=sys.stderr)
        return False
    return True


def supervisor_launch(
    command: list[str],
    *,
    session_id: str,
    cwd: str,
    directory: str,
    dry_run: bool = False,
    resources: ExitStack,
) -> list[str]:
    """Keep shared-daemon attachment while granting only this supervisor's folder.

    Native 0.166 rejects --add-dir with --remote. Loaded-thread resume ignores
    config overrides, so use thread/settings/update and verify its effective policy.
    Explicit launch-mode flags apply only to this idle thread. Without them its
    sandbox and approval settings are retained; daemon defaults and cwd never change.
    """
    endpoint = _remote_endpoint(command)
    if endpoint is None:
        return [*command, *extra_dir_args(directory)]
    if endpoint != "unix://":
        raise BridgeError(
            "supervisor folder access requires the native local daemon (--remote unix://)"
        )
    # Remote rejoin preserves live thread permissions instead of applying CLI
    # permission flags. Apply explicit selections through the same thread API.
    selected_mode = None
    selected_approval = None
    for index, arg in enumerate(command):
        value = command[index + 1] if index + 1 < len(command) else ""
        if arg in ("--sandbox", "-s"):
            selected_mode = value
        elif arg.startswith("--sandbox="):
            selected_mode = arg.partition("=")[2]
        elif arg.startswith("-s") and not arg.startswith("--"):
            selected_mode = arg[2:].lstrip("=")
        elif arg in ("--dangerously-bypass-approvals-and-sandbox", "--yolo"):
            selected_mode = "danger-full-access"
            selected_approval = "never"
        elif arg in ("--ask-for-approval", "-a"):
            selected_approval = value
        elif arg.startswith("--ask-for-approval="):
            selected_approval = arg.partition("=")[2]
        elif arg.startswith("-a") and not arg.startswith("--"):
            selected_approval = arg[2:].lstrip("=")
        elif arg in ("--approve-for-me", "--profile", "-p") or arg.startswith(("--profile=", "-p")):
            raise BridgeError(
                "remote supervisor permission profiles must be configured on the stored thread"
            )
        if arg in ("-c", "--config") or arg.startswith(("--config=", "-c")):
            override = (
                value
                if arg in ("-c", "--config")
                else arg.removeprefix("--config=").removeprefix("-c").lstrip("=")
            )
            key = override.partition("=")[0].strip().split(".")[0]
            if key in (
                "sandbox_mode",
                "sandbox_workspace_write",
                "permissions",
                "default_permissions",
                "approval_policy",
                "approvals_reviewer",
            ):
                raise BridgeError(
                    "remote supervisor permission overrides must be configured on the stored thread"
                )
    if selected_mode == "read-only":
        raise BridgeError(
            "a read-only supervisor cannot write its ledger; use workspace-write permissions"
        )
    if dry_run:
        return list(command)
    if not session_id:
        raise BridgeError("the supervisor must have a stored native session before attachment")

    from .messaging_codex import ensure_runtime
    from .messaging_rpc import CodexRPC

    home = REGISTRY.get("codex").home
    if ensure_runtime(home).get("status") not in ("running", "started"):
        raise BridgeError("the local daemon is unavailable; run sessions messaging install")

    def same_path(left: str, right: str) -> bool:
        return os.path.normcase(str(Path(left).resolve())) == os.path.normcase(
            str(Path(right).resolve())
        )

    folder = str(Path(directory).resolve())
    try:
        client = resources.enter_context(CodexRPC(home))
        params = {"threadId": session_id, "excludeTurns": True}
        initial = dict(params)
        # This call can load the thread before the TUI attaches, so it must carry
        # the rules. The server retains existing instructions on an already-loaded thread.
        _, developer_instructions = codex_developer_override(command)
        if developer_instructions:
            initial["developerInstructions"] = developer_instructions
        current = client.call("thread/resume", initial)
        if not same_path(current["cwd"], cwd):
            raise BridgeError("the stored supervisor project differs from its launch directory")
        policy = current["sandbox"]
        updated = dict(policy)
        if selected_mode == "danger-full-access":
            updated = {"type": "dangerFullAccess"}
        elif selected_mode == "workspace-write" and policy["type"] != "workspaceWrite":
            updated = dict(
                type="workspaceWrite",
                writableRoots=[],
                networkAccess=False,
                excludeTmpdirEnvVar=False,
                excludeSlashTmp=False,
            )
        elif selected_mode not in (None, "workspace-write"):
            raise BridgeError("unsupported supervisor permission mode")
        if updated["type"] == "workspaceWrite":
            roots = list(updated["writableRoots"])
            if not any(same_path(folder, value) for value in [cwd, *roots]):
                updated["writableRoots"] = [*roots, folder]
        elif updated["type"] != "dangerFullAccess":
            raise BridgeError(
                "supervisor ledger access requires a workspace-write permission profile"
            )
        changes = {"threadId": session_id}
        if updated != policy:
            changes["sandboxPolicy"] = updated
        if selected_approval is not None and selected_approval != current["approvalPolicy"]:
            changes["approvalPolicy"] = selected_approval
        if len(changes) == 1:
            client.drain_notifications()
            return list(command)
        if current["thread"]["status"]["type"] != "idle":
            raise BridgeError("the supervisor is busy; wait for it to become idle before reopening")
        client.call("thread/settings/update", changes)
        verified = client.call("thread/resume", params)
        expected_approval = selected_approval or current["approvalPolicy"]
        if (
            verified["sandbox"] != updated
            or not same_path(verified["cwd"], cwd)
            or verified["approvalPolicy"] != expected_approval
        ):
            raise BridgeError("the local daemon did not confirm supervisor folder access")
        client.drain_notifications()
    except BridgeError:
        raise
    except Exception:
        # Protocol diagnostics can contain private config or history. Never display them.
        raise BridgeError(
            "could not establish supervisor folder access on the local daemon"
        ) from None
    return list(command)


def messaging_home(home: Path | None = None) -> Path:
    return Path(home or os.environ.get("CODEX_HOME") or ADAPTER.home).expanduser()


def messaging_environment(home: Path | None = None) -> dict[str, str]:
    return {**os.environ, "CODEX_HOME": str(messaging_home(home))}


def _message_send(receiver: dict, text: str, message_id: str, sender: dict) -> dict:
    from .messaging_codex import send

    return send(receiver, text, message_id, sender)


def _message_receivers(home: Path) -> list[dict]:
    from .messaging_codex import receivers

    return receivers(home)


def _message_prepare(home: Path | None = None) -> dict:
    from .messaging_codex import ensure_runtime

    return ensure_runtime(home)


def plan_delete(ref: NativeRef):
    from .deletion_codex import plan_delete as build

    return build(ref)


def execute_delete(plan):
    from .deletion_codex_native import execute_delete as execute

    execute(plan)


def interactive_command(argv: list[str]) -> list[str]:
    from .codex_tui import command

    return command(argv)


def trust_folders(paths: list[str]) -> None:
    """Pre-answer Codex's project trust prompt in config.toml."""
    from ..folder_trust import append_toml_tables

    append_toml_tables(
        REGISTRY.get("codex").home / "config.toml",
        "projects",
        paths,
        'trust_level = "trusted"',
        fold=True,
    )


ADAPTER = HarnessAdapter(
    trust_folders=trust_folders,
    rule_arguments=codex_arguments,
    attach_rules=attach_rules,
    interactive_command=interactive_command,
    plan_delete=plan_delete,
    execute_delete=execute_delete,
    name="codex",
    native_executable=native_executable,
    current_session=current_session,
    restart_discard_options=(
        "--last",
        "--all",
        "--include-non-interactive",
        "--image",
        "-i",
        "--worktree",
        "--cd",
        "-C",
    ),
    messaging=MessagingHooks(
        send=_message_send,
        receivers=_message_receivers,
        prepare=_message_prepare,
        hook_file="hooks.json",
        remote_arg="unix://",
        sender_environment="CODEX_THREAD_ID",
    ),
    label="Codex",
    short_label="Codex",
    letter="C",
    order=10,
    home=CODEX_HOME,
    default_command=("codex",),
    dangerous_args=("--dangerously-bypass-approvals-and-sandbox",),
    source_kinds=frozenset(
        (SourceKind.INTERACTIVE, SourceKind.NON_INTERACTIVE, SourceKind.SUBAGENT)
    ),
    id_patterns=(
        re.compile(
            rb"019[0-9a-f]{5}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
            re.I,
        ),
    ),
    scratch_patterns=(),
    read=_read_codex_snapshot,
    write=_write_codex,
    resolve=_codex_resolve,
    availability=_codex_availability,
    checkpoint=_codex_checkpoint,
    change_status=_codex_change_status,
    read_since=_read_codex_since,
    protect_checkpoint=_protect_codex_checkpoint,
    discover=discover,
    rediscover=rediscover,
    resume_args=resume_args,
    new_session_args=new_session_args,
    create_session=create_session,
    extra_dir_args=extra_dir_args,
    supervisor_launch=supervisor_launch,
    transcript_files=transcript_files,
    publish_name=publish_name,
    upgrade_storage=upgrade_storage,
    inspect_liveness=inspect_liveness,
    liveness_executables=frozenset(("codex", "codex.exe")),
    turn_state=turn_state,
    budget=BudgetPolicy(
        context_tokens=CODEX_BUDGET_CONTEXT_TOKENS,
        usable_fraction=ONE_M_CONTEXT_USABLE_FRACTION,
        chars_per_token=DEFAULT_CHARS_PER_TOKEN,
        source=("Codex 1M operational context policy, 2026-08-27"),
    ),
    injected_prompt=_codex_injected_prompt,
)
