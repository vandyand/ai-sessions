"""Claude Code harness adapter."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import secrets
import shutil
import stat
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import zstandard

from .. import fastjson
from ..capabilities import HarnessAdapter, MessagingHooks
from ..compression import (
    ZST_SUFFIX,
    is_compressed_path,
    open_for_scan,
    plain_path,
    resolve_storage,
)
from ..conversion import (
    CLAUDE_BUDGET_CONTEXT_TOKENS,
    DEFAULT_CHARS_PER_TOKEN,
    ONE_M_CONTEXT_USABLE_FRACTION,
    BridgeError,
    _block_text,
    _Conversation,
    _digest_arguments,
    _iso,
    _jsonl_change_status,
    _records,
    append_jsonl,
    classify_appended,
    complete_jsonl_cursor,
    scrub,
)
from ..diagnostics import record_warning
from ..discovery import (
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
from ..jsonl_tracking import locate_checkpoint, protect_checkpoint
from ..liveness import (
    WINDOWS_EPOCH_FILETIME,
    LivenessContext,
    ProcessInfo,
    _windows_start_token,
)
from ..model import (
    Availability,
    BudgetPolicy,
    LivenessSession,
    NativeRef,
    NativeSession,
    NativeWrite,
    PreparedTarget,
    ReadSnapshot,
    SourceKind,
    Transcript,
    Turn,
)
from ..paths import APP_CACHE_DIR, APP_CONFIG_DIR, HOME, env_path
from ..registry import REGISTRY
from .rule_arguments import claude_arguments

CLAUDE_VERSION = "2.1.227"
# The model a copied reply is credited to.  Claude Code resumes a session on the model
# of its last reply, so naming a real model pins every copy to it; "<synthetic>", the
# name Claude Code gives replies it wrote itself, leaves the user's own default in force.
COPIED_REPLY_MODEL = "<synthetic>"
CLAUDE_HOME = env_path("CLAUDE_CONFIG_DIR", HOME / ".claude")
DISCOVERY_CACHE_VERSION = 7
DISCOVERY_CACHE_FILE = APP_CACHE_DIR / f"claude-discovery-v{DISCOVERY_CACHE_VERSION}.json"
_CACHE_SENTINEL_BYTES = 4096
_CACHE_SENTINEL_COUNT = 8


def _cached_prefix_identity(path: Path, end: int) -> str | None:
    """Digest bounded samples of a cached JSONL prefix.

    The beginning, boundary, and evenly spaced interior samples make an in-place
    rewrite distinguishable from an append without rereading a large transcript.
    """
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


def _claude_semantic_text(item: dict[str, Any]) -> str:
    """Return conversational text, with provider scaffolding removed."""
    if item.get("type") not in ("user", "assistant") or item.get("isMeta"):
        return ""
    message = item.get("message")
    if not isinstance(message, dict):
        return ""
    return scrub(_block_text(message.get("content")))


def _claude_is_compaction(item: dict[str, Any]) -> bool:
    return bool(item.get("isCompactSummary")) or item.get("type") in {
        "compact_boundary",
        "compaction",
    }


def claude_project_dir(cwd: str) -> Path:
    """Resolve Claude's cwd-flattened project directory from the live adapter."""
    slug = re.sub(r"[^a-zA-Z0-9]", "-", cwd or str(Path.home()))
    return REGISTRY.get("claude").home / "projects" / slug


def read_claude(
    path: Path, *, latest_window: bool = True, start: int = 0, end: int | None = None
) -> Transcript:
    """Read mainline Claude messages, using sidechain only for an agent-only file."""
    main = _Conversation()
    sidechain = _Conversation()
    for record in _records(path, start=start, end=end):
        role = record.get("type")
        if role not in ("user", "assistant") or record.get("isMeta"):
            continue
        message = record.get("message")
        if not isinstance(message, dict):
            continue
        conversation = sidechain if record.get("isSidechain") else main
        content = message.get("content")
        conversation.message(
            role, scrub(_block_text(content)), compaction=bool(record.get("isCompactSummary"))
        )
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use":
                conversation.call(
                    str(block.get("id", "")),
                    str(block.get("name", "")),
                    _digest_arguments(block.get("input")),
                )
            elif block.get("type") == "tool_result":
                body = block.get("content")
                conversation.result(
                    str(block.get("tool_use_id", "")),
                    body if isinstance(body, str) else _block_text(body),
                    failed=bool(block.get("is_error")),
                )
    del latest_window
    return Transcript(main.finish() or sidechain.finish(), main.opaque_compactions)


def write_claude_session(
    *, cwd: str, turns: list[Turn], title: str = "", created: float | None = None
) -> tuple[str, Path]:
    """Write a native appendable Claude transcript with linked message UUIDs."""
    session_id = str(uuid.uuid4())
    moment = time.time() if created is None else created
    directory = claude_project_dir(cwd)
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise BridgeError(f"could not create {directory}: {error}") from error
    path = directory / f"{session_id}.jsonl"
    lines: list[str] = []
    parent: str | None = None
    for index, turn in enumerate(turns):
        line_id = str(uuid.uuid4())
        record: dict[str, Any] = {
            "parentUuid": parent,
            "isSidechain": False,
            "type": turn.role,
            "uuid": line_id,
            "timestamp": _iso(moment + index),
            "cwd": cwd,
            "sessionId": session_id,
            "version": CLAUDE_VERSION,
            "userType": "external",
        }
        if turn.role == "user":
            record["message"] = {"role": "user", "content": turn.text}
            record["origin"] = {"kind": "human"}
        else:
            content: list[dict[str, Any]] = [{"type": "text", "text": turn.text}]
            for call in turn.calls:
                call_id = "toolu_" + secrets.token_hex(8)
                try:
                    raw_input = json.loads(call.request) if call.request else {}
                except json.JSONDecodeError:
                    raw_input = {"input": call.request}
                content.append(
                    {"type": "tool_use", "id": call_id, "name": call.name, "input": raw_input}
                )
                content.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": call_id,
                        "content": call.result,
                        "is_error": call.failed,
                    }
                )
            record["message"] = {
                "id": "msg_" + secrets.token_hex(12),
                "type": "message",
                "role": "assistant",
                "model": COPIED_REPLY_MODEL,
                "content": content,
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": 1, "output_tokens": 1},
            }
        parent = line_id
        lines.append(json.dumps(record, ensure_ascii=False, separators=(",", ":")))
    try:
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except OSError as error:
        raise BridgeError(f"could not write {path}: {error}") from error
    if title:
        append_jsonl(path, {"type": "custom-title", "customTitle": title, "sessionId": session_id})
        # The name Claude shows in its prompt box and tab title, as `claude --name` writes it.
        append_jsonl(path, {"type": "agent-name", "agentName": title, "sessionId": session_id})
    return session_id, path


def _claude_session_files(session_id: str) -> list[Path]:
    """Every file holding this session, plain files before compressed ones."""
    projects = REGISTRY.get("claude").home / "projects"
    return sorted(projects.rglob(f"{session_id}.jsonl")) + sorted(
        projects.rglob(f"{session_id}.jsonl{ZST_SUFFIX}")
    )


def _claude_exists(session_id: str) -> bool:
    return bool(_claude_session_files(session_id))


def _claude_resolve(session_id: str) -> NativeRef | None:
    try:
        paths = _claude_session_files(session_id)
    except OSError:
        return None
    # Plain/compressed storage can represent one copy; distinct project paths
    # cannot establish which native copy the caller meant from an ID alone.
    unique = {plain_path(path).resolve() for path in paths}
    return NativeRef(session_id, str(paths[0])) if len(unique) == 1 else None


def _claude_availability(ref: NativeRef) -> Availability:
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


def _claude_checkpoint(ref: NativeRef) -> int:
    return complete_jsonl_cursor(Path(ref.storage))


def _read_claude_snapshot(ref: NativeRef, *, latest_window: bool = True) -> ReadSnapshot:
    checkpoint = _claude_checkpoint(ref)
    return ReadSnapshot(
        read_claude(Path(ref.storage), latest_window=latest_window, end=checkpoint), checkpoint
    )


def _read_claude_since(ref: NativeRef, checkpoint: int | str) -> ReadSnapshot | None:
    if isinstance(checkpoint, str):
        located = locate_checkpoint(ref, checkpoint, _claude_record_identity)
        if located is None:
            return None
        checkpoint = located
    if not isinstance(checkpoint, int) or isinstance(checkpoint, bool):
        return None
    cursor = _claude_checkpoint(ref)
    if checkpoint > cursor:
        return None
    return ReadSnapshot(
        read_claude(Path(ref.storage), latest_window=False, start=checkpoint, end=cursor), cursor
    )


def claude_pastes(session_id: str, home: Path) -> list[str]:
    """Return every paste recorded for a session in Claude Code's history.jsonl.

    Inline ``content`` is used as is; a ``contentHash`` is read from ``paste-cache``, and a
    missing cached file is skipped.
    """
    found: list[str] = []
    try:
        lines = (home / "history.jsonl").read_text(encoding="utf-8").splitlines()
    except OSError:
        return found
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict) or entry.get("sessionId") != session_id:
            continue
        contents = entry.get("pastedContents")
        if not isinstance(contents, dict):
            continue
        for item in contents.values():
            if not isinstance(item, dict):
                continue
            content = item.get("content")
            if not isinstance(content, str) and item.get("contentHash"):
                name = f"{item['contentHash']}.txt"
                try:
                    content = (home / "paste-cache" / name).read_text(encoding="utf-8")
                except OSError:
                    content = None
            if isinstance(content, str) and content:
                found.append(content)
    return found


def _claude_pasted_contents(ref: NativeRef) -> list[str]:
    return claude_pastes(ref.session_id, REGISTRY.get("claude").home)


def _write_claude(
    *,
    cwd: str,
    turns: list[Turn],
    prepared: PreparedTarget,
    title: str = "",
    created: float | None = None,
) -> NativeWrite:
    del prepared
    session_id, path = write_claude_session(cwd=cwd, turns=turns, title=title, created=created)
    ref = NativeRef(session_id, str(path))
    return NativeWrite(ref, _claude_checkpoint(ref))


def _is_claude_work(record: dict[str, Any]) -> bool:
    if record.get("type") not in ("user", "assistant") or record.get("isMeta"):
        return False
    message = record.get("message")
    return isinstance(message, dict) and message.get("content") not in (None, "", [])


def _claude_record_identity(record: dict[str, Any]) -> Any:
    if not _is_claude_work(record):
        return None
    message = record["message"]
    return {
        "type": record["type"],
        "content": message.get("content"),
        "compaction": _claude_is_compaction(record),
    }


def _protect_claude_checkpoint(ref: NativeRef, checkpoint: int | str) -> str | None:
    return protect_checkpoint(ref, checkpoint, _claude_record_identity)


def _classify_claude_tail(ref: NativeRef, checkpoint: int | str, end: int) -> str:
    """Ignore title/metadata appends and classify only semantic messages."""
    if isinstance(checkpoint, str):
        relocated = locate_checkpoint(ref, checkpoint, _claude_record_identity)
        if relocated is None:
            return "unstable"
        checkpoint = relocated
    if not isinstance(checkpoint, int) or isinstance(checkpoint, bool):
        return "unstable"
    return classify_appended(ref, checkpoint, end, _is_claude_work)


def _claude_change_status(ref: NativeRef, checkpoint: int | str) -> str:
    return _jsonl_change_status(ref, checkpoint, _classify_claude_tail, REGISTRY.generation)


def load_history() -> dict[str, dict[str, Any]]:
    history_file = REGISTRY.get("claude").home / "history.jsonl"
    grouped: dict[str, dict[str, Any]] = {}
    if not history_file.exists():
        return grouped
    try:
        with history_file.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                session_id = item.get("sessionId")
                if not isinstance(session_id, str) or not session_id:
                    continue
                value = clean_prompt(item.get("display"))
                event_time = timestamp(item.get("timestamp"))
                entry = grouped.setdefault(
                    session_id,
                    {
                        "first_prompt": "",
                        "last_prompt": "",
                        "cwd": "",
                        "created": 0.0,
                        "updated": 0.0,
                        "message_count": 0,
                    },
                )
                if value:
                    entry["message_count"] += 1
                    if not entry["first_prompt"]:
                        entry["first_prompt"] = value
                    entry["last_prompt"] = value
                project = item.get("project")
                if isinstance(project, str) and project:
                    entry["cwd"] = project
                if event_time:
                    if not entry["created"]:
                        entry["created"] = event_time
                    entry["updated"] = max(entry["updated"], event_time)
    except OSError:
        pass
    return grouped


class DiscoveryCache:
    """Incrementally extract Claude metadata and registry-sensitive ID evidence."""

    INTERESTING = (
        b'"type":"user"',
        b'"type": "user"',
        b'"type":"assistant"',
        b'"type": "assistant"',
        b'"type":"custom-title"',
        b'"type": "custom-title"',
        b'"type":"ai-title"',
        b'"type": "ai-title"',
        b'"type":"last-prompt"',
        b'"type": "last-prompt"',
        b'"isCompactSummary":true',
        b'"isCompactSummary": true',
        b'"type":"compact_boundary"',
        b'"type": "compact_boundary"',
        b'"type":"compaction"',
        b'"type": "compaction"',
    )

    def __init__(self, context: HarnessContext) -> None:
        self.context = context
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
                    self.dirty = trim_labels(self.entries, ("first_prompt", "last_prompt"))
            except (OSError, ValueError, AttributeError):
                pass

    @staticmethod
    def blank() -> dict[str, Any]:
        return {
            "offset": 0,
            "inode": 0,
            "size": 0,
            "mtime_ns": 0,
            "custom_title": "",
            "ai_title": "",
            "cwd": "",
            "first_prompt": "",
            "last_prompt": "",
            "agent_id": "",
            "parent_session_id": "",
            "slug": "",
            "entrypoint": "",
            "prompt_source": "",
            "candidate_ids": [],
            "evidence_truncated": False,
            "pattern_signature": "",
            "user_messages": 0,
            "turn_count": 0,
            "compaction_count": 0,
            "prompt_count": 0,
            "created": 0.0,
            "updated": 0.0,
        }

    def _carried_over(self, path: Path, stat: os.stat_result) -> dict[str, Any] | None:
        """The plain file's entry, when compression has kept its modification time."""
        plain = self.entries.get(str(plain_path(path)))
        if (
            not plain
            or plain.get("mtime_ns") != stat.st_mtime_ns
            or plain.get("pattern_signature") != self.context.pattern_signature
            or "candidate_ids" not in plain
            or "evidence_truncated" not in plain
        ):
            return None
        return dict(
            plain,
            inode=stat.st_ino,
            size=stat.st_size,
            ctime_ns=getattr(stat, "st_ctime_ns", 0),
            prefix_identity="",
        )

    def scan(
        self,
        path: Path,
        *,
        allow_sidechain: bool = False,
        count_user_messages: bool = False,
    ) -> tuple[dict[str, Any], Any]:
        key = str(path)
        stat = self.stats.pop(stat_key(path), None) or path.stat()
        cached = self.entries.get(key)
        if cached is None and is_compressed_path(path):
            cached = self._carried_over(path, stat)
        signature_matches = bool(
            cached and cached.get("pattern_signature") == self.context.pattern_signature
        )
        required_metrics = ("turn_count", "compaction_count", "prompt_count")
        needs_count = bool(
            cached
            and (
                count_user_messages
                and "user_messages" not in cached
                or any(name not in cached for name in required_metrics)
            )
        )
        # A compressed file is read once, whole: its bytes are not the transcript's, so there is
        # nothing to sample and nothing to continue from.
        compressed = is_compressed_path(path)
        settled = bool(cached and prefix_settled(cached, stat))
        prefix_matches = compressed or bool(
            cached and signature_matches and (settled or _cached_prefix_matches(path, cached))
        )
        exact = bool(
            cached
            and signature_matches
            and not needs_count
            and same_inode(cached, stat)
            and cached.get("size") == stat.st_size
            and cached.get("mtime_ns") == stat.st_mtime_ns
            and cached.get("ctime_ns", 0) == getattr(stat, "st_ctime_ns", 0)
            and prefix_matches
            and "candidate_ids" in cached
            and "evidence_truncated" in cached
        )
        if exact:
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
            return cached, evidence
        if not stat.st_ino:
            # A listing's stat answered "unchanged?"; reading needs the file's own.
            stat = path.stat()
        can_continue = bool(
            cached
            and not compressed
            and signature_matches
            and not needs_count
            and cached.get("inode") == stat.st_ino
            and prefix_matches
            # A larger file with an unchanged/coarse timestamp may be an
            # in-place rewrite plus growth. Rebuild instead of trusting sparse
            # prefix sentinels in that ambiguous case.
            and int(cached.get("mtime_ns", 0)) < stat.st_mtime_ns
            and 0 <= int(cached.get("offset", 0)) <= stat.st_size
            and int(cached.get("size", 0)) < stat.st_size
            and "candidate_ids" in cached
            and "evidence_truncated" in cached
        )
        meta = dict(cached) if can_continue and cached else self.blank()
        start = int(meta.get("offset", 0)) if can_continue else 0
        evidence = self.context.accumulator(
            tokens=list(meta.get("candidate_ids", [])) if can_continue else [],
            truncated=bool(meta.get("evidence_truncated")) if can_continue else False,
        )
        read_stat = stat
        incomplete = False
        try:
            with open_for_scan(path) as handle:
                opened_stat = stat if compressed else os.fstat(handle.fileno())
                if can_continue and (
                    opened_stat.st_ino != stat.st_ino or opened_stat.st_size < start
                ):
                    meta = self.blank()
                    start = 0
                    evidence = self.context.accumulator()
                handle.seek(start)
                while True:
                    line = handle.readline()
                    if not line:
                        break
                    if not line.endswith(b"\n"):
                        incomplete = True
                        break
                    meta["offset"] = handle.tell()
                    if not any(marker in line for marker in self.INTERESTING):
                        continue
                    try:
                        item = json.loads(line)
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        continue
                    kind = item.get("type")
                    active = allow_sidechain or not item.get("isSidechain")
                    semantic_text = _claude_semantic_text(item) if active else ""
                    if semantic_text:
                        if kind in ("user", "assistant"):
                            meta["turn_count"] = int(meta.get("turn_count", 0)) + 1
                            if kind == "user" and not _claude_is_compaction(item):
                                meta["prompt_count"] = int(meta.get("prompt_count", 0)) + 1
                                if count_user_messages:
                                    meta["user_messages"] = int(meta.get("user_messages", 0)) + 1
                        if semantic_text:
                            evidence.scan(semantic_text.encode("utf-8", "replace"))
                    if active and not item.get("isMeta") and _claude_is_compaction(item):
                        meta["compaction_count"] = int(meta.get("compaction_count", 0)) + 1
                    if allow_sidechain:
                        agent_id = item.get("agentId")
                        parent_id = item.get("sessionId")
                        slug = item.get("slug")
                        if isinstance(agent_id, str) and agent_id:
                            meta["agent_id"] = agent_id
                        if isinstance(parent_id, str) and parent_id:
                            meta["parent_session_id"] = parent_id
                        if isinstance(slug, str) and slug:
                            meta["slug"] = normalize_space(slug)
                    if kind == "custom-title":
                        value = normalize_space(item.get("customTitle"))
                        if value:
                            meta["custom_title"] = value
                    elif kind == "ai-title":
                        value = normalize_space(item.get("aiTitle"))
                        if value:
                            meta["ai_title"] = value
                    elif kind == "last-prompt":
                        value = clean_prompt(item.get("lastPrompt"))
                        if value:
                            meta["last_prompt"] = value
                    elif (
                        kind == "user"
                        and not item.get("isMeta")
                        and (allow_sidechain or not item.get("isSidechain"))
                    ):
                        entrypoint = normalize_space(item.get("entrypoint"))
                        prompt_source = normalize_space(item.get("promptSource"))
                        if entrypoint and not meta.get("entrypoint"):
                            meta["entrypoint"] = entrypoint
                        if prompt_source and not meta.get("prompt_source"):
                            meta["prompt_source"] = prompt_source
                        value = (
                            clean_prompt(semantic_text) if not _claude_is_compaction(item) else ""
                        )
                        if value:
                            if not meta.get("first_prompt"):
                                meta["first_prompt"] = value
                            meta["last_prompt"] = value
                        cwd = item.get("cwd")
                        if isinstance(cwd, str) and cwd:
                            meta["cwd"] = cwd
                        event_time = timestamp(item.get("timestamp"))
                        if event_time:
                            if not meta.get("created"):
                                meta["created"] = event_time
                            meta["updated"] = max(float(meta.get("updated", 0)), event_time)
                read_stat = stat if compressed else os.fstat(handle.fileno())
        except (OSError, zstandard.ZstdError):
            # Unreadable or corrupt: report what was read, but cache nothing, so a
            # repaired file is scanned again.
            incomplete_evidence = self.context.accumulator(tokens=evidence.tokens, truncated=True)
            return meta, incomplete_evidence
        offset = int(meta.get("offset", start))
        # The cache is checked against ``path.stat()``, so record ctime the
        # same way: on Windows fstat's st_ctime is the last metadata change
        # while stat's is creation time, and mixing them meant no transcript
        # ever matched, so every refresh reread all of them.
        try:
            ctime_ns = getattr(path.stat(), "st_ctime_ns", 0)
        except OSError:
            ctime_ns = getattr(read_stat, "st_ctime_ns", 0)
        meta.update(
            inode=read_stat.st_ino,
            size=read_stat.st_size if compressed else offset,
            mtime_ns=read_stat.st_mtime_ns,
            ctime_ns=ctime_ns,
            offset=offset,
            prefix_identity="" if compressed else _cached_prefix_identity(path, offset) or "",
            verified_ns=time.time_ns(),
            candidate_ids=evidence.tokens,
            evidence_truncated=evidence.truncated,
            pattern_signature=self.context.pattern_signature,
        )
        self.entries[key] = meta
        self.dirty = True
        if incomplete:
            evidence = self.context.accumulator(tokens=evidence.tokens, truncated=True)
        return meta, evidence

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


def _is_transcript_name(name: str) -> bool:
    return name.casefold().endswith((".jsonl", f".jsonl{ZST_SUFFIX}"))


def discover(context: HarnessContext, *, use_cache: bool = True) -> list[NativeSession]:
    del use_cache
    projects = REGISTRY.get("claude").home / "projects"
    if not projects.exists():
        return []
    history = load_history()
    cache = DiscoveryCache(context)
    result: list[NativeSession] = []
    try:
        walked, stats = walk_files(projects, _is_transcript_name)
        found = sorted(walked)
        present = set(walked)
        # One file per session: the plain one when both exist.
        all_files = [
            path
            for path in found
            if not is_compressed_path(path) or plain_path(path) not in present
        ]
    except OSError:
        all_files = []
        stats = {}
        index_complete = False
    else:
        index_complete = True
    for path in all_files:
        context.index_native("claude", plain_path(path).stem, str(path))
    cache.stats = dict(stats)
    if index_complete:
        context.complete_native_index("claude")
    # Top-level transcripts sit one folder down, in their project folder.
    files = [path for path in all_files if path.parent.parent == projects]
    for path in files:
        session = _top_level_session(path, cache, history, stats, context)
        if session is not None:
            result.append(session)

    agent_files = [
        path for path in all_files if path.name.startswith("agent-") and "subagents" in path.parts
    ]
    for path in agent_files:
        session = _subagent_session(path, projects, cache, history, stats, context)
        if session is not None:
            result.append(session)
    if index_complete and projects.is_dir() and prune_entries(cache.entries, projects, found):
        cache.dirty = True
    cache.save()
    return result


def _top_level_session(
    path: Path,
    cache: DiscoveryCache,
    history: dict[str, dict[str, Any]],
    stats: Mapping[str, Any],
    context: HarnessContext,
) -> NativeSession | None:
    """The session one top-level transcript describes, as discovery lists it."""
    session_id = plain_path(path).stem
    if not re.fullmatch(r"[0-9a-fA-F-]{32,36}", session_id):
        return None
    hist = history.get(session_id, {})
    try:
        meta, evidence = cache.scan(
            path,
            count_user_messages=True,
        )
        stat = stats.get(stat_key(path)) or path.stat()
    except OSError:
        return None
    context.publish("claude", session_id, evidence)
    custom = normalize_space(meta.get("custom_title"))
    automatic = normalize_space(meta.get("ai_title"))
    first = clean_prompt(meta.get("first_prompt") or hist.get("first_prompt"))
    last = clean_prompt(hist.get("last_prompt") or meta.get("last_prompt"))
    title = custom or automatic or first
    cwd = str(meta.get("cwd") or hist.get("cwd") or "")
    created = float(meta.get("created") or hist.get("created") or stat.st_ctime)
    updated = max(
        float(meta.get("updated") or 0),
        float(hist.get("updated") or 0),
        stat.st_mtime,
    )
    prompt_count = int(meta.get("prompt_count") or 0)
    message_count = prompt_count
    programmatic = meta.get("entrypoint") == "sdk-cli" or meta.get("prompt_source") == "sdk"
    return NativeSession(
        tool="claude",
        session_id=session_id,
        title=title,
        cwd=cwd,
        updated=updated,
        created=created,
        preview=last or first,
        named=bool(custom),
        storage=str(path),
        compressed=is_compressed_path(path),
        source=SourceKind.SDK if programmatic else SourceKind.INTERACTIVE,
        resume_id=session_id,
        message_count=message_count,
        turn_count=int(meta.get("turn_count") or 0),
        compaction_count=int(meta.get("compaction_count") or 0),
        prompt_count=prompt_count,
    )


def _subagent_session(
    path: Path,
    projects: Path,
    cache: DiscoveryCache,
    history: dict[str, dict[str, Any]],
    stats: Mapping[str, Any],
    context: HarnessContext,
) -> NativeSession | None:
    """The subagent one ``subagents/agent-*.jsonl`` transcript describes."""
    fallback_agent_id = plain_path(path).stem.removeprefix("agent-")
    try:
        fallback_parent_id = path.relative_to(projects).parts[1]
    except (ValueError, IndexError):
        fallback_parent_id = ""
    try:
        meta, evidence = cache.scan(path, allow_sidechain=True, count_user_messages=True)
        stat = stats.get(stat_key(path)) or path.stat()
    except OSError:
        return None
    agent_id = str(meta.get("agent_id") or fallback_agent_id)
    parent_id = str(meta.get("parent_session_id") or fallback_parent_id)
    if not agent_id or not parent_id:
        return None
    context.index_native("claude", agent_id, str(path))
    context.publish("claude", agent_id, evidence)
    first = clean_prompt(meta.get("first_prompt"))
    last = clean_prompt(meta.get("last_prompt"))
    slug = normalize_space(meta.get("slug"))
    title = slug or first or f"Claude subagent {agent_id[:8]}"
    parent_history = history.get(parent_id, {})
    return NativeSession(
        tool="claude",
        session_id=agent_id,
        title=title,
        cwd=str(meta.get("cwd") or parent_history.get("cwd") or ""),
        updated=max(float(meta.get("updated") or 0), stat.st_mtime),
        created=float(meta.get("created") or stat.st_ctime),
        preview=last or first,
        named=False,
        storage=str(path),
        compressed=is_compressed_path(path),
        source=SourceKind.SUBAGENT,
        resume_id=parent_id,
        parent_id=parent_id,
        message_count=int(meta.get("user_messages") or 0),
        turn_count=int(meta.get("turn_count") or 0),
        compaction_count=int(meta.get("compaction_count") or 0),
        prompt_count=int(meta.get("prompt_count") or 0),
    )


def rediscover(context: HarnessContext, refs: Sequence[NativeRef]) -> list[NativeSession]:
    """Reread only the sessions in ``refs``, exactly as a full discovery would list them.

    Each is found from its recorded transcript; one that has gone is left out.  The
    caches are read but not written, and the session index is not declared complete:
    only a full discovery sees every session.
    """
    projects = REGISTRY.get("claude").home / "projects"
    if not refs or not projects.exists():
        return []
    history = load_history()
    cache = DiscoveryCache(context)
    result: list[NativeSession] = []
    seen: set[str] = set()
    for ref in refs:
        if not ref.storage:
            continue
        path = resolve_storage(Path(ref.storage))
        if path is None or str(path) in seen:
            continue
        seen.add(str(path))
        if path.parent.parent == projects:
            session = _top_level_session(path, cache, history, {}, context)
        elif path.name.startswith("agent-") and "subagents" in path.parts:
            session = _subagent_session(path, projects, cache, history, {}, context)
        else:
            session = None
        if session is not None:
            context.index_native("claude", session.session_id, str(path))
            result.append(session)
    return result


def _process_start_matches(context: LivenessContext, process: ProcessInfo, expected: str) -> bool:
    if context.platform == "win32":
        if not expected:
            executables = {"claude", "claude.exe", "claude.cmd", "claude.ps1"}
            command_name = Path(process.command[0]).name.casefold() if process.command else ""
            return process.name.casefold() in executables or command_name in executables
        try:
            return abs(int(process.start_token) - int(expected)) < 10_000_000
        except (TypeError, ValueError):
            return False
    return bool(expected and process.start_token == expected)


def _claim_refreshed_at(record: dict[str, Any], path: Path) -> float:
    """When a registry entry last showed evidence of being maintained, in ms.

    A live Claude rewrites its entry as it works, so the refresh time is the
    only thing separating a current claim from one a process left behind
    after it moved to another session.
    """
    for key in ("updatedAt", "statusUpdatedAt", "startedAt"):
        value = record.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            return float(value)
    try:
        return path.stat().st_mtime * 1000
    except OSError:
        return 0.0


def native_executable() -> str:
    """Honor the installed native CLI, never executing a Windows command shim."""
    candidate = shutil.which("claude.exe")
    if candidate and Path(candidate).suffix.casefold() == ".exe" and Path(candidate).is_file():
        return candidate
    shim = shutil.which("claude")
    if shim:
        candidate_path = Path(shim).parent / "node_modules/@anthropic-ai/claude-code/bin/claude.exe"
        if candidate_path.is_file():
            return str(candidate_path)
    raise OSError("Native Claude executable unavailable")


def current_session(pid: int, started: float) -> NativeRef | None:
    """Resolve the freshest verified native claim for one owned Windows PID."""
    import psutil

    if sys.platform != "win32" or pid <= 0 or not math.isfinite(started) or started <= 0:
        return None
    try:
        process = psutil.Process(pid)
        if process.create_time() != started:
            return None
        name = process.name()
        command = tuple(process.cmdline())
        if name.casefold() not in ("claude", "claude.exe"):
            return None
        token = _windows_start_token(started)
        info = ProcessInfo(pid, name, command, token, started)
        context = LivenessContext("win32", (info,), {})
        adapter = REGISTRY.get("claude")
        latest: tuple[float, str] | None = None
        ambiguous = False
        for path in (adapter.home / "sessions").glob("*.json"):
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(record, dict) or record.get("pid") != pid:
                    continue
                expected = str(record.get("procStart", ""))
                if not expected:
                    continue
                # Match psutil's Windows conversion: cast the epoch tick delta
                # to double before dividing. Python int/int can round differently.
                claim_started = (int(expected) - WINDOWS_EPOCH_FILETIME) / 10_000_000.0
                if claim_started != started:
                    continue
                if not _process_start_matches(context, info, expected):
                    continue
                if record.get("kind", "") not in ("", "interactive"):
                    continue
                sid = record.get("sessionId")
                claim = (_claim_refreshed_at(record, path), sid if isinstance(sid, str) else "")
                if latest is None or claim[0] > latest[0]:
                    latest = claim
                    ambiguous = False
                elif claim[0] == latest[0] and claim[1] != latest[1]:
                    ambiguous = True
            except (OSError, UnicodeError, ValueError, TypeError):
                continue
        ref = adapter.resolve(latest[1]) if latest and latest[1] and not ambiguous else None
        return ref if psutil.Process(pid).create_time() == started else None
    except (psutil.Error, OSError):
        return None


def inspect_liveness(
    context: LivenessContext, home: Path, sessions: Iterable[LivenessSession]
) -> dict[str, int]:
    """Resolve Claude's process/session registry against the shared process snapshot."""
    eligible = {item.session_id for item in sessions if item.source is SourceKind.INTERACTIVE}
    if not eligible:
        return {}
    processes = {item.pid: item for item in context.process_snapshot}
    claims: dict[str, list[tuple[float, int]]] = {}
    try:
        registry_files = sorted((home / "sessions").glob("*.json"))
    except OSError:
        registry_files = []
    for path in registry_files:
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            pid = int(record.get("pid", 0))
            session_id = str(record.get("sessionId", ""))
            expected_start = str(record.get("procStart", ""))
            kind = str(record.get("kind", ""))
        except (OSError, ValueError, json.JSONDecodeError, AttributeError):
            continue
        process = processes.get(pid)
        if session_id not in eligible or process is None or (kind and kind != "interactive"):
            continue
        if expected_start and not process.start_token:
            record_warning(f"could not verify Claude process start for PID {pid}")
            continue
        if not _process_start_matches(context, process, expected_start):
            continue
        claims.setdefault(session_id, []).append((_claim_refreshed_at(record, path), pid))

    result: dict[str, int] = {}
    for session_id, entries in claims.items():
        # One process per session is the normal case.  More than one means a
        # process kept advertising a session it no longer runs, and whichever
        # entry happened to sort last used to win -- which is how focusing a
        # session could land in an unrelated terminal.  Prefer the entry still
        # being refreshed, and say so, because the loser is evidence of a
        # registry that has stopped describing reality.
        entries.sort(key=lambda entry: (-entry[0], entry[1]))
        chosen = entries[0][1]
        if len(entries) > 1:
            others = ", ".join(str(pid) for _, pid in entries[1:])
            record_warning(
                f"{len(entries)} live Claude processes claim session {session_id}; "
                f"using the most recently refreshed (PID {chosen}, not {others}). "
                "A process that changed sessions without updating its registry entry "
                "will keep claiming the old one until it exits."
            )
        result[session_id] = chosen
    return result


def turn_state(*, pid: int, home: Path, storage: str, command: tuple[str, ...]) -> str:
    """Claude Code keeps its own idle/busy flag in its per-process registry entry."""
    try:
        record = json.loads((home / "sessions" / f"{pid}.json").read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return ""
    status = record.get("status") if isinstance(record, dict) else None
    return {"busy": "working", "idle": "idle"}.get(str(status), "")


def publish_name(session: Any, name: str) -> str:
    transcript = Path(session.storage)
    if is_compressed_path(transcript):
        return f"transcript for {session.session_id} is compressed; name kept local only"
    try:
        # The same pair of records `claude --name` writes: the title, and the
        # name shown in the prompt box and the terminal tab.
        append_jsonl(
            transcript,
            {"type": "custom-title", "customTitle": name, "sessionId": session.session_id},
            create=False,
        )
        append_jsonl(
            transcript,
            {"type": "agent-name", "agentName": name, "sessionId": session.session_id},
            create=False,
        )
    except FileNotFoundError:
        return f"transcript for {session.session_id} is missing; name kept local only"
    return ""


def resume_args(
    *,
    session_id: str,
    source: SourceKind,
    resume_id: str,
    parent_id: str,
    native: bool,
) -> list[str]:
    del source, resume_id, parent_id, native
    return ["--resume", session_id]


def auth_main(argv: list[str]) -> int:
    """Start Claude Code's interactive subscription sign-in."""
    import argparse
    import subprocess

    from ..config import LaunchConfig

    parser = argparse.ArgumentParser(
        prog="ses claude-auth",
        description="Open Claude Code's subscription sign-in for a Gmail name or email address.",
    )
    parser.add_argument(
        "account", metavar="GMAIL_NAME_OR_EMAIL", help="Gmail name (adds @gmail.com) or full email"
    )
    account = parser.parse_args(argv).account
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]*(?:@[A-Za-z0-9.-]+\.[A-Za-z]{2,})?", account):
        parser.error("enter a Gmail name or an email address")
    email = account if "@" in account else f"{account}@gmail.com"
    command = LaunchConfig.load().provider_command("claude")
    executable = shutil.which(command[0])
    if executable is None:
        print(f"sessions: {command[0]!r} is not on PATH", file=sys.stderr)
        return 127
    try:
        return subprocess.call(
            [executable, *command[1:], "auth", "login", "--claudeai", "--email", email]
        )
    except KeyboardInterrupt:
        return 130
    except OSError as error:
        print(f"sessions: could not start Claude sign-in: {error}", file=sys.stderr)
        return 127


AUTH_OVERRIDE_VARS = ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY")
_OWNER_SAMPLE_BYTES = 1024 * 1024


def _session_owner(ref: NativeRef) -> tuple[str, str] | None:
    if not ref.storage:
        return None
    path = Path(ref.storage)
    if is_compressed_path(path):
        return None  # Launch callers restore the transcript before checking it.
    try:
        with path.open("rb") as stream:
            head = stream.read(_OWNER_SAMPLE_BYTES)
            tail = b""
            if stream.seek(0, os.SEEK_END) > len(head):
                stream.seek(max(len(head), stream.tell() - _OWNER_SAMPLE_BYTES))
                tail = stream.read().partition(b"\n")[2]
    except FileNotFoundError:
        return None  # A fresh launch or a session with no local record yet.
    for line in reversed(head.splitlines() + tail.splitlines()):
        if b'"session-owner"' not in line:
            continue
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if (
            isinstance(row, dict)
            and row.get("type") == "session-owner"
            and row.get("sessionId") == ref.session_id
        ):
            return str(row.get("accountUuid") or ""), str(row.get("organizationUuid") or "")
    return None


_FORK_MARK = '"forkedFrom":{"sessionId":"'
_FORK_SCAN = 256 * 1024


def forked_from(storage: str) -> str:
    """The session a transcript was forked from (account copy, /branch), from its first records."""
    try:
        with open(storage, "rb") as handle:
            head = handle.read(_FORK_SCAN).decode("utf-8", "replace")
    except OSError:
        return ""
    start = head.find(_FORK_MARK)
    if start < 0:
        return ""
    start += len(_FORK_MARK)
    end = head.find('"', start)
    return head[start:end] if end > start else ""


# Cheap worker backends: Claude Code with every model tier on another provider.
# DeepSeek 1017 scored 10/10 at $0.0035 per task in the December 14, 2026
# agentic-coding benchmark; change the pin here after a new benchmark.
DEEPSEEK_MODEL = "deepseek/deepseek-v4.1-flash-1017"
GLM_MODEL = "glm-5.3-flash"


def qwen4_launch_settings(session_id):
    """A dedicated profile plus native restrictions for the file-only pilot."""
    if os.name != "nt":
        raise ValueError("Qwen4 attach phase 1 requires native Windows Claude Code.")
    import winreg

    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        for view in (winreg.KEY_WOW64_32KEY, winreg.KEY_WOW64_64KEY):
            try:
                with winreg.OpenKey(
                    hive, r"SOFTWARE\Policies\ClaudeCode", 0, winreg.KEY_READ | view
                ):
                    raise ValueError("Qwen4 attach cannot isolate a managed Claude Code profile.")
            except FileNotFoundError:
                pass
    for variable in ("ProgramFiles", "ProgramW6432"):
        directory = Path(os.environ.get(variable) or "C:/Program Files") / "ClaudeCode"
        for name in ("managed-settings.json", "managed-settings.d", "managed-mcp.json"):
            if os.path.lexists(directory / name):
                raise ValueError("Qwen4 attach cannot isolate a managed Claude Code profile.")
    profile = APP_CONFIG_DIR / "qwen4-native" / session_id
    profile.mkdir(parents=True, exist_ok=True)
    # Keep only runtime/console variables. Native auth overrides, injected settings,
    # proxies, other provider credentials and shell hooks must not be inherited.
    keys = {
        "PATH",
        "PATHEXT",
        "SYSTEMROOT",
        "SYSTEMDRIVE",
        "WINDIR",
        "COMSPEC",
        "HOME",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "TEMP",
        "TMP",
        "TERM",
        "COLORTERM",
        "WT_SESSION",
        "WT_PROFILE_ID",
    }
    env = {key: value for key, value in os.environ.items() if key.upper() in keys}
    env.update(CLAUDE_CONFIG_DIR=str(profile), DISABLE_AUTOUPDATER="1")
    return {
        "--bare": None,
        "--safe-mode": None,
        "--restricted": None,
        "--setting-sources": "",
        "--strict-mcp-config": None,
        "--mcp-config": '{"mcpServers":{}}',
        "--settings": '{"disableAllHooks":true}',
        "--tools": "Read,Write,Edit,Glob,Grep",
        "--permission-mode": "default",
        "--model": "qwen4",
    }, env


LAUNCH_BACKENDS = {
    "qwen4": {
        "title": "Qwen4 via the local inference relay (file-only pilot)",
        "model": "qwen4",
        "attach": qwen4_launch_settings,
    },
    "deepseek": {
        "title": "DeepSeek V4.1 Flash via OpenRouter",
        "base_url": "https://openrouter.ai/api",
        "secret": "OPENROUTER_API_KEY",
        "model": DEEPSEEK_MODEL,
        "models_url": "https://openrouter.ai/api/v1/models",
        "credits_url": "https://openrouter.ai/api/v1/credits",
    },
    "glm": {
        "title": "GLM via the Z.ai GLM Coding Plan",
        "base_url": "https://api.z.ai/api/anthropic",
        "secret": "ZAI_GLM_API_KEY",
        "model": GLM_MODEL,
    },
}


def backend_environment(spec: Mapping[str, str], token: str, model: str) -> dict[str, str]:
    """Point Claude Code and every model tier it uses at ``spec``'s provider."""
    return {
        "ANTHROPIC_BASE_URL": spec["base_url"],
        "ANTHROPIC_AUTH_TOKEN": token,
        "ANTHROPIC_API_KEY": "",  # must be empty, or the login is used instead
        "ANTHROPIC_MODEL": model,
        "ANTHROPIC_DEFAULT_HAIKU_MODEL": model,
        "ANTHROPIC_DEFAULT_SONNET_MODEL": model,
        "ANTHROPIC_DEFAULT_OPUS_MODEL": model,
        "CLAUDE_CODE_SUBAGENT_MODEL": model,
        "DISABLE_TELEMETRY": "1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    }


def guard_resume_account(ref: NativeRef, environment: Mapping[str, str] | None = None):
    """Fork on a verified account change; leave the original transcript intact."""
    owner = _session_owner(ref)
    if owner is None:
        return  # Older and locally imported sessions can lack ownership metadata.
    env = os.environ if environment is None else environment
    config_dir = env.get("CLAUDE_CONFIG_DIR")
    config = (Path(config_dir).expanduser() if config_dir else HOME) / ".claude.json"
    unknown = "Cannot verify the active Claude account for this session. Sign in and retry."
    if any(env.get(name) for name in AUTH_OVERRIDE_VARS):
        raise ValueError(unknown)
    try:
        data = json.loads(config.read_bytes())
        active = data["oauthAccount"]
        account = active["accountUuid"]
        organization = active.get("organizationUuid")
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        raise ValueError(unknown) from None
    if not isinstance(account, str) or not account or not owner[0]:
        raise ValueError(unknown)
    if account != owner[0] or owner[1] and organization != owner[1]:
        return ("--fork-session",)
    return ()


def resume_name_args(name: str) -> list[str]:
    # A plain --resume leaves the prompt box and tab title blank; --name fills both.
    return ["--name", name]


def transcript_files(ref: NativeRef) -> tuple[Path, ...]:
    """The main transcript and the subagent logs Claude Code keeps in a folder of its name."""
    main = plain_path(Path(ref.storage))
    folder = main.with_suffix("") / "subagents"
    children = {
        plain_path(path)
        for pattern in ("*.jsonl", f"*.jsonl{ZST_SUFFIX}")
        for path in folder.rglob(pattern)
    }
    return (*sorted(children), main)


def new_session_args(*, session_id: str | None, name: str = "") -> list[str]:
    # --name is what Claude Code shows in its prompt box, /resume picker and tab title.
    return (["--session-id", session_id] if session_id else []) + (["--name", name] if name else [])


def trust_folders(paths: list[str]) -> None:
    """Pre-answer the folder trust prompt in ~/.claude.json for folders with no answer."""
    import json

    from ..folder_trust import write_atomic

    config = HOME / ".claude.json"
    try:
        data = json.loads(config.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    projects = data.setdefault("projects", {})
    changed = False
    for path in paths:
        key = path.replace("\\", "/")
        entry = projects.get(key)
        if isinstance(entry, dict) and "hasTrustDialogAccepted" in entry:
            continue
        entry = entry if isinstance(entry, dict) else {}
        entry["hasTrustDialogAccepted"] = True
        projects[key] = entry
        changed = True
    if changed:
        write_atomic(config, json.dumps(data, indent=2, ensure_ascii=False))


def extra_dir_args(directory: str) -> list[str]:
    # The joined form keeps a variadic option from swallowing the arguments after it.
    return [f"--add-dir={directory}"]


def _message_send(receiver: dict, text: str, message_id: str, sender: dict) -> dict:
    from .messaging_claude import send

    return send(receiver, text, message_id, sender)


def _message_register(payload: dict, env: Mapping[str, str]) -> dict | None:
    from .messaging_claude import register

    return register(payload, env)


def _message_forget(receiver: dict) -> dict:
    from .messaging_claude import forget

    return forget(receiver)


def plan_delete(ref: NativeRef):
    from .deletion_claude import plan_delete as build

    return build(ref)


ADAPTER = HarnessAdapter(
    rule_arguments=claude_arguments,
    plan_delete=plan_delete,
    name="claude",
    native_executable=native_executable,
    current_session=current_session,
    guard_resume=guard_resume_account,
    forked_from=forked_from,
    launch_backends=LAUNCH_BACKENDS,
    backend_environment=backend_environment,
    restart_discard_options=(
        "--resume",
        "-r",
        "--continue",
        "-c",
        "--session-id",
        "--fork-session",
        "--resume-session-at",
        "--from-pr",
        "--file",
        "--worktree",
        "-w",
        "--print",
        "-p",
        "--input-format",
        "--replay-user-messages",
    ),
    messaging=MessagingHooks(
        send=_message_send,
        register=_message_register,
        forget=_message_forget,
        hook_file="settings.json",
        idle_events=("Notification", "Stop"),
    ),
    label="Claude Code",
    short_label="Claude",
    # A for Anthropic: C already names Codex.
    letter="A",
    order=20,
    home=CLAUDE_HOME,
    default_command=("claude",),
    dangerous_args=("--dangerously-skip-permissions",),
    source_kinds=frozenset((SourceKind.INTERACTIVE, SourceKind.SDK, SourceKind.SUBAGENT)),
    id_patterns=(
        re.compile(
            rb"[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}",
            re.I,
        ),
    ),
    scratch_patterns=(re.compile(r"(?:/tmp/claude-|\\Temp\\claude-)", re.I),),
    read=_read_claude_snapshot,
    write=_write_claude,
    resolve=_claude_resolve,
    availability=_claude_availability,
    checkpoint=_claude_checkpoint,
    change_status=_claude_change_status,
    read_since=_read_claude_since,
    pasted_contents=_claude_pasted_contents,
    protect_checkpoint=_protect_claude_checkpoint,
    discover=discover,
    rediscover=rediscover,
    resume_args=resume_args,
    resume_name_args=resume_name_args,
    no_question_args=("--disallowedTools", "AskUserQuestion"),
    trust_folders=trust_folders,
    new_session_args=new_session_args,
    extra_dir_args=extra_dir_args,
    transcript_files=transcript_files,
    publish_name=publish_name,
    inspect_liveness=inspect_liveness,
    liveness_executables=frozenset(("claude", "claude.exe", "claude.cmd", "claude.ps1")),
    turn_state=turn_state,
    contain_launch=True,
    budget=BudgetPolicy(
        context_tokens=CLAUDE_BUDGET_CONTEXT_TOKENS,
        usable_fraction=ONE_M_CONTEXT_USABLE_FRACTION,
        chars_per_token=DEFAULT_CHARS_PER_TOKEN,
        source=("Claude 1M operational context policy, 2026-08-27"),
    ),
)
