#!/usr/bin/env python3
"""Browse and resume local Claude Code and Codex CLI sessions.

Core browsing uses only Python's standard library. Desktop focusing optionally
uses local tmux/wmctrl/xdotool commands. Browsing never modifies provider records;
SQLite may create derived WAL sidecars—an empty write-ahead log and initialized
shared index—while opening an existing OpenCode store read-only. Renaming is the
one content exception: it publishes a title when that harness supports it.
"""

from __future__ import annotations

import argparse
import curses
import datetime as dt
import functools
import io
import json
import locale
import os
import re
import shlex
import shutil
import subprocess
import sys
import textwrap
import threading
import time
import uuid
from collections.abc import Mapping
from contextlib import ExitStack, redirect_stderr
from dataclasses import asdict, dataclass, fields, replace
from pathlib import Path
from typing import Any, Iterable, Sequence

from . import __version__ as VERSION
from . import fastjson
from .capabilities import HarnessAdapter, Unsupported
from .compression import CompressionError
from .config import LAUNCH_MODES, LaunchConfig, RuleFile
from .conversion import (
    BridgeError,
    base_title,
    bridge,
    bridge_sources,
    bridge_tools,
    conversation_change_status,
    native_checkpoint,
    native_session_availability,
    native_session_exists,
    prepare_target,
    resolve_budget,
)
from .conversion import append_jsonl as append_jsonl
from .diagnostics import clear_warnings, record_warning, trace_event, trace_stage
from .diagnostics import warnings as load_warnings
from .discovery import MAX_EXISTENCE_PROBES_PER_PASS, PROMPT_LABEL_CHARS, HarnessContext
from .discovery import clean_prompt as clean_prompt
from .discovery import normalize_space as normalize_space
from .discovery import prompt_text as prompt_text
from .discovery import timestamp as timestamp
from .liveness import immutable_context as immutable_liveness_context
from .liveness import populate_context as populate_liveness_context
from .liveness import process_start_token
from .model import Checkpoint, LivenessSession, NativeRef, NativeSession, Session, SourceKind
from .paths import (
    APP_CACHE_DIR,
    CONFIG_FILE,
    HOME,
    IS_WINDOWS,
    STATE_FILE,
)
from .projects_view import PROJECT_HELP, ProjectsView
from .registry import REGISTRY
from .retention import acquire_lock, note_opened, release_lock, run_sweep, start_background_sweep

trace_event("end package.import ok")

ORIGIN_ORDER = ("human", "cross", "agent", "supervisor", "all")
ORIGIN_LABELS = {
    "human": "Human",
    "cross": "Cross",
    "agent": "Agent",
    "supervisor": "Super",
    "all": "All origins",
}
SUPERVISED_GLYPH = "◉"
SUPERVISOR_GLYPH = "◎"
VISIBILITY_ORDER = ("visible", "hidden", "all")
VISIBILITY_LABELS = {"visible": "Visible", "hidden": "Hidden", "all": "Visible + hidden"}
COMPRESSION_ORDER = ("both", "uncompressed", "compressed")
COMPRESSION_LABELS = {
    "uncompressed": "Uncompressed",
    "compressed": "Compressed",
    "both": "Uncompressed + compressed",
}
SORT_LABELS = {
    "recent": "Recent",
    "title": "Title",
    "directory": "Directory",
    "messages": "Messages ↓",
    "open": "Open first",
}
CODEX_ID_PATTERN = re.compile(
    rb"019[0-9a-f]{5}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
    re.I,
)
_UNSET_CHECKPOINT = object()
# Version 2 keeps copy status and stores a title only once; version 1 still loads.
CATALOG_CACHE_VERSION = 2
CATALOG_CACHE_FILE = APP_CACHE_DIR / f"session-catalog-v{CATALOG_CACHE_VERSION}.json"
# Read only until the first refresh writes the current version.
LEGACY_CATALOG_FILE = APP_CACHE_DIR / "session-catalog-v1.json"
LAUNCH_LOG_FILE = APP_CACHE_DIR / "launch-log.jsonl"
LAUNCH_LOG_ENTRIES = 200


def tool_label(name: str, *, short: bool = True) -> str:
    """Return a current registry label, preserving unknown forward-compatible names."""
    try:
        return REGISTRY.label(name, short=short)
    except KeyError:
        return name


def tool_order() -> tuple[str, ...]:
    return ("all", *REGISTRY.names())


def tool_filter_label(tools: Iterable[str]) -> str:
    selected = set(tools)
    ordered = [adapter for adapter in REGISTRY.adapters() if adapter.name in selected]
    if len(ordered) == len(REGISTRY.adapters()):
        return "All tools"
    if not ordered:
        return "No tools"
    return " + ".join(adapter.short_label for adapter in ordered)


def tool_column_width(minimum: int) -> int:
    return max((minimum, *(len(adapter.short_label) for adapter in REGISTRY.adapters())))


def available_launch_tools(item: Session) -> tuple[str, ...]:
    """Current native and bridgeable launch choices, with the native tool first."""
    ordered = [item.tool, *(tool for tool in item.launch_targets if tool != item.tool)]
    if can_bridge(item):
        ordered += [tool for tool in bridge_tools() if tool not in ordered]
    return tuple(ordered)


def can_bridge(item: Session) -> bool:
    if not item.storage or item.compressed:
        return False
    try:
        reader = REGISTRY.get(item.tool).read
    except KeyError:
        return False
    return not isinstance(reader, Unsupported)


def active_launch_tool(item: Session) -> str:
    options = available_launch_tools(item)
    return item.launch_tool if item.launch_tool in options else item.tool


def session_needs_bridge(item: Session, tool: str | None = None) -> bool:
    resolved = tool or active_launch_tool(item)
    return resolved != item.tool and resolved not in item.launch_targets


def cycle_session_launch_tool(item: Session, backwards: bool = False) -> None:
    options = available_launch_tools(item)
    if len(options) < 2:
        return
    selected = active_launch_tool(item)
    index = options.index(selected) if selected in options else 0
    item.launch_tool = options[(index + (-1 if backwards else 1)) % len(options)]


def supports_launch_tool(item: Session, value: str) -> bool:
    return value in available_launch_tools(item)


# id(session) -> (the fields the text is made from, the text).  Built once per change
# instead of once per session on every keystroke.
_SEARCHABLE: dict[int, tuple[tuple[Any, ...], tuple[str, str, str]]] = {}


def session_searchable(item: Session) -> str:
    return search_fields(item)[0]


def search_fields(item: Session) -> tuple[str, str, str]:
    """The search text, title and folder of ``item``, casefolded."""
    signature = (
        REGISTRY.generation,
        item.tool,
        item.session_id,
        item.slug,
        item.handle,
        item.project_handle,
        item.launch_tool,
        tuple(item.launch_targets),
        item.storage,
        item.compressed,
        item.title,
        item.cwd,
        item.preview,
        item.source,
        item.origin,
        item.parent_id,
        item.hidden,
        item.is_open,
        item.original_title,
        item.message_count,
        item.open_pid,
    )
    cached = _SEARCHABLE.get(id(item))
    if cached is not None and cached[0] == signature:
        return cached[1]
    if len(_SEARCHABLE) > 100_000:
        _SEARCHABLE.clear()
    fields = (_session_searchable(item), item.title.casefold(), item.cwd.casefold())
    _SEARCHABLE[id(item)] = (signature, fields)
    return fields


def _session_searchable(item: Session) -> str:
    return " ".join(
        (
            item.tool,
            tool_label(item.tool),
            item.session_id,
            item.slug,
            item.handle,
            item.project_handle,
            active_launch_tool(item),
            *available_launch_tools(item),
            item.title,
            item.cwd,
            item.preview,
            item.source,
            item.origin,
            item.parent_id,
            "hidden" if item.hidden else "visible",
            "open running active" if item.is_open else "closed inactive",
            item.original_title,
            str(item.message_count),
            str(item.open_pid) if item.open_pid else "",
        )
    ).casefold()


def _file_stamp(path: Path) -> tuple[int, int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return stat.st_mtime_ns, stat.st_size


class UserState:
    """Utility-local names and visibility.

    Visibility never leaves this file.  Names are mirrored here so a rename
    survives even when the provider store cannot be written, but the rename
    itself is published to the provider by ``publish_name``.
    """

    def __init__(self, path: Path = STATE_FILE) -> None:
        self.path = path
        from .references import SlugStore

        self.slugs = SlugStore(path.with_suffix(".slugs.sqlite3"))
        from .handles import HandleStore

        self.handles = HandleStore(self.slugs.path)
        self.names: dict[str, str] = {}
        # Names the harness could not record; they hold until it can.  Any other name
        # yields to whatever the harness shows, so a rename made there wins.
        self.local_names: set[str] = set()
        self.original_names: dict[str, dict[str, Any]] = {}
        self.hidden: set[str] = set()
        self.launch_tools: dict[str, str] = {}
        self.bridges: dict[str, dict[str, dict[str, Any]]] = {}
        self.conversations: dict[str, dict[str, Any]] = {}
        self.session_conversations: dict[str, str] = {}
        self.supervisors: dict[str, dict[str, Any]] = {}
        self._sessions_by_key: dict[str, Session] = {}
        # Set by the browser: title each human-facing session with its handle.
        self.sync_handle_titles = False
        # A background refresh applies itself to this state while the browser can
        # still change and save it; each of those holds this lock.
        self.lock = threading.RLock()
        # The file as this state read it, so housekeeping never saves over a newer one.
        self._loaded_stamp = _file_stamp(path)
        try:
            payload = fastjson.read(path)
            if payload.get("version") in (1, 2, 3, 4, 5, 6, 7):
                names = payload.get("names", {})
                original_names = payload.get("original_names", {})
                hidden = payload.get("hidden", [])
                launch_tools = payload.get("launch_tools", {})
                bridges = payload.get("bridges", {})
                conversations = payload.get("conversations", {})
                session_conversations = payload.get("session_conversations", {})
                supervisors = payload.get("supervisors", {})
                if isinstance(supervisors, dict):
                    self.supervisors = {
                        str(key): dict(value)
                        for key, value in supervisors.items()
                        if isinstance(value, dict)
                    }
                if isinstance(bridges, dict):
                    for key, value in bridges.items():
                        if not isinstance(value, dict):
                            continue
                        entries = {
                            tool: entry
                            for tool, entry in value.items()
                            if isinstance(tool, str)
                            and tool
                            and isinstance(entry, dict)
                            and isinstance(entry.get("session_id"), str)
                        }
                        if entries:
                            self.bridges[self.stable_key(str(key))] = entries
                if isinstance(conversations, dict):
                    for conversation_id, value in conversations.items():
                        if not isinstance(value, dict) or not isinstance(
                            value.get("members"), dict
                        ):
                            continue
                        members = {
                            self.stable_key(str(key)): member
                            for key, member in value["members"].items()
                            if isinstance(member, dict)
                            and isinstance(member.get("tool"), str)
                            and member.get("tool")
                            and isinstance(member.get("session_id"), str)
                        }
                        if members:
                            self.conversations[str(conversation_id)] = {"members": members}
                            if isinstance(value.get("recovery"), dict):
                                self.conversations[str(conversation_id)]["recovery"] = value[
                                    "recovery"
                                ]
                            history = value.get("history")
                            if isinstance(history, list):
                                self.conversations[str(conversation_id)]["history"] = [
                                    step
                                    for step in history
                                    if isinstance(step, dict) and isinstance(step.get("tool"), str)
                                ]
                if isinstance(session_conversations, dict):
                    self.session_conversations = {
                        self.stable_key(str(key)): str(value)
                        for key, value in session_conversations.items()
                        if str(value) in self.conversations
                    }
                for conversation_id, conversation in self.conversations.items():
                    for key in conversation["members"]:
                        self.session_conversations.setdefault(key, conversation_id)
                if isinstance(names, dict):
                    self.names = {
                        self.stable_key(str(key)): normalize_space(value)
                        for key, value in names.items()
                        if normalize_space(value)
                    }
                local_names = payload.get("local_names", [])
                if isinstance(local_names, list):
                    self.local_names = {self.stable_key(str(key)) for key in local_names}
                if isinstance(original_names, dict):
                    for key, value in original_names.items():
                        if not isinstance(value, dict) or not isinstance(value.get("named"), bool):
                            continue
                        self.original_names[self.stable_key(str(key))] = {
                            "title": normalize_space(value.get("title")),
                            "named": value["named"],
                        }
                if isinstance(hidden, list):
                    self.hidden = {self.stable_key(str(key)) for key in hidden}
                if isinstance(launch_tools, dict):
                    for key, value in launch_tools.items():
                        if not isinstance(value, str):
                            continue
                        value = value.strip().lower()
                        if value:
                            self.launch_tools[self.stable_key(str(key))] = value
        except (OSError, json.JSONDecodeError, AttributeError):
            pass

    @staticmethod
    def stable_key(value: str) -> str:
        """Migrate v1 tool:origin:id keys to origin-independent v2 keys."""
        parts = value.split(":", 2)
        if len(parts) == 3 and parts[1] in ("human", "agent"):
            return f"{parts[0]}:{parts[2]}"
        return value

    @staticmethod
    def _checkpoint(item: Session) -> Checkpoint | None:
        if not item.session_id or not item.storage:
            return None
        return native_checkpoint(item.tool, NativeRef(item.session_id, item.storage))

    @staticmethod
    def _member_key(tool: str, session_id: str) -> str:
        return f"{tool}:{session_id}"

    def _member_from_session(
        self,
        item: Session,
        *,
        generation: int,
        frontier: str,
        checkpoint: Checkpoint | None | object = _UNSET_CHECKPOINT,
    ) -> dict[str, Any]:
        result: dict[str, Any] = {
            "tool": item.tool,
            "session_id": item.session_id,
            "storage": item.storage,
            "cwd": item.cwd,
            "title": item.title,
            "updated": item.updated,
            "generation": generation,
            "frontier": frontier,
        }
        resolved = self._checkpoint(item) if checkpoint is _UNSET_CHECKPOINT else checkpoint
        if resolved is not None:
            protector = REGISTRY.get(item.tool).protect_checkpoint
            if not isinstance(protector, Unsupported):
                protected = protector(NativeRef(item.session_id, item.storage), resolved)
                if protected is not None:
                    result["protected_checkpoint"] = protected
            result["checkpoint"] = resolved
            if isinstance(resolved, int) and not isinstance(resolved, bool):
                result["cursor"] = resolved
        return result

    def _ensure_conversation(self, item: Session) -> tuple[str, dict[str, Any]]:
        key = self.stable_key(item.key)
        conversation_id = self.session_conversations.get(key, "")
        if conversation_id and conversation_id in self.conversations:
            conversation = self.conversations[conversation_id]
            member = conversation["members"].get(key)
            if member is not None:
                member.update(
                    storage=item.storage,
                    cwd=item.cwd,
                    title=item.title,
                    updated=item.updated,
                )
                return conversation_id, member
        conversation_id = str(uuid.uuid4())
        frontier = str(uuid.uuid4())
        member = self._member_from_session(item, generation=0, frontier=frontier)
        self.conversations[conversation_id] = {"members": {key: member}}
        self.session_conversations[key] = conversation_id
        return conversation_id, member

    def conversation_id_for(self, item: Session, *, create: bool = False) -> str:
        conversation_id = self.session_conversations.get(self.stable_key(item.key), "")
        if conversation_id or not create:
            return conversation_id
        return self._ensure_conversation(item)[0]

    def conversation_copies(self, item: Session) -> list[Session]:
        """The other loaded copies of the conversation ``item`` belongs to."""
        conversation = self.conversations.get(self.conversation_id_for(item), {})
        copies = (self._sessions_by_key.get(key) for key in conversation.get("members", {}))
        return [
            copy
            for copy in copies
            if copy is not None and self.stable_key(copy.key) != self.stable_key(item.key)
        ]

    def history(self, conversation_id: str) -> list[dict[str, Any]]:
        """The harnesses this conversation has run in, oldest first.

        Each step is ``{"tool", "session_id", "at"}``; ``at`` is None where an
        earlier version left no date.
        """
        conversation = self.conversations.get(conversation_id)
        if conversation is None:
            return []
        if "history" not in conversation:
            conversation["history"] = self._reconstructed_history(conversation)
        return conversation["history"]

    def note_handoff(
        self, conversation_id: str, tool: str, session_id: str, *, save: bool = True
    ) -> bool:
        """Record that the conversation now continues in ``tool``; True if that is news."""
        if conversation_id not in self.conversations:
            return False
        history = self.history(conversation_id)
        if history and history[-1].get("tool") == tool:
            return False
        history.append({"tool": tool, "session_id": session_id, "at": time.time()})
        if save:
            self.save()
        return True

    def _loaded(self, key: str) -> Session | None:
        return self._sessions_by_key.get(key) or next(
            (item for item in self._sessions_by_key.values() if self.stable_key(item.key) == key),
            None,
        )

    def _reconstructed_history(self, conversation: dict[str, Any]) -> list[dict[str, Any]]:
        """Rebuild what versions before 3.8.2 did not record.

        They named each copy after its source, ``x (from Codex) (from Claude)``,
        so the longest such chain among the copies is the fullest account of
        the hand-offs.  The copies' own creation order is the fallback.  Only
        steps that match a known copy get a date.
        """
        ordered = sorted(
            conversation.get("members", {}).items(),
            key=lambda pair: int(pair[1].get("generation", 0) or 0),
        )

        def step(key: str, member: dict[str, Any]) -> dict[str, Any]:
            loaded = self._loaded(key)
            created = loaded.created if loaded is not None and loaded.created else None
            return {"tool": member["tool"], "session_id": member["session_id"], "at": created}

        by_copies: list[dict[str, Any]] = []
        for key, member in ordered:
            if not by_copies or by_copies[-1]["tool"] != member["tool"]:
                by_copies.append(step(key, member))
        by_titles: list[dict[str, Any]] = []
        for key, member in ordered:
            loaded = self._loaded(key)
            titles = [str(member.get("title", ""))]
            if loaded is not None:
                titles.append(loaded.provider_title or loaded.title)
            for title in titles:
                sources = bridge_sources(title)
                if sources and len(sources) + 1 > len(by_titles):
                    by_titles = [
                        {"tool": source, "session_id": "", "at": None} for source in sources
                    ] + [step(key, member)]
        history = by_titles if len(by_titles) > len(by_copies) else by_copies
        if history and ordered and history[0]["tool"] == ordered[0][1]["tool"]:
            history[0] = step(*ordered[0])
        return history

    def recover_session(self, item: Session) -> Session:
        """Persist the user's explicit choice of an exact native history, without merging."""
        ref = NativeRef(item.session_id, item.storage)
        if native_session_availability(item.tool, ref) != "available":
            raise BridgeError("The selected transcript is unavailable; recovery made no changes.")
        checkpoint = self._checkpoint(item)
        if (
            checkpoint is None
            or conversation_change_status(item.tool, ref, checkpoint) != "unchanged"
        ):
            raise BridgeError(
                "The selected transcript is still being written or is incomplete; retry when idle."
            )
        cid = str(uuid.uuid4())
        member = self._member_from_session(
            item, generation=0, frontier=str(uuid.uuid4()), checkpoint=checkpoint
        )
        protector = REGISTRY.get(item.tool).protect_checkpoint
        if isinstance(protector, Unsupported) or not member.get("protected_checkpoint"):
            raise BridgeError(
                "The selected transcript could not be fully validated; recovery made no changes."
            )
        old_id = self.conversation_id_for(item)
        old = self.conversations.get(old_id)
        previous = dict(old["members"].get(item.key, {})) if old else {}
        # Back up utility state before changing any relationship. Native history is never edited.
        if self.path.exists():
            backup = self.path.with_name("state.before-recovery-" + uuid.uuid4().hex + ".json")
            with backup.open("xb") as handle:
                handle.write(self.path.read_bytes())
        if old:
            old["members"].pop(item.key, None)
            if not old["members"]:
                del self.conversations[old_id]
        self.conversations[cid] = {
            "members": {item.key: member},
            "recovery": {
                "previous_conversation": old_id,
                "previous_member": previous,
                "chosen_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            },
        }
        self.session_conversations[item.key] = cid
        self.save()
        return replace(
            item,
            conversation_id=cid,
            conversation_blocker="",
            superseded=False,
            diverged=False,
            launch_targets={item.tool: item.session_id},
        )

    def _member_changed(self, member: dict[str, Any]) -> bool:
        return self._member_change_status(member) != "unchanged"

    def _member_change_status(self, member: dict[str, Any], availability: str | None = None) -> str:
        tool = str(member.get("tool", ""))
        session_id = str(member.get("session_id", ""))
        storage = str(member.get("storage", ""))
        if not tool or not session_id or not storage:
            return "unknown"
        checkpoint = member.get(
            "protected_checkpoint", member.get("checkpoint", member.get("cursor"))
        )
        if isinstance(checkpoint, bool) or not isinstance(checkpoint, (int, str)):
            return "unstable"
        return conversation_change_status(
            tool,
            NativeRef(session_id, storage),
            checkpoint,
            availability=availability,
        )

    @staticmethod
    def _member_availability(member: dict[str, Any]) -> str:
        tool = str(member.get("tool", ""))
        session_id = str(member.get("session_id", ""))
        storage = str(member.get("storage", ""))
        if not tool or not session_id or not storage:
            return "unknown"
        return native_session_availability(tool, NativeRef(session_id, storage))

    def _conversation_status(self, conversation_id: str) -> dict[str, Any]:
        conversation = self.conversations[conversation_id]
        all_members = list(conversation["members"].items())
        availability = {}
        for key, member in all_members:
            tool = member.get("tool")
            label = tool if tool in REGISTRY.names() else "other"
            with trace_stage(f"state.member_availability.{label}"):
                availability[key] = self._member_availability(member)
        members = [pair for pair in all_members if availability[pair[0]] == "available"]
        maximum = max((int(member.get("generation", 0)) for _, member in all_members), default=0)
        changes = {}
        for key, member in members:
            tool = member.get("tool")
            label = tool if tool in REGISTRY.names() else "other"
            with trace_stage(f"state.member_change.{label}"):
                changes[key] = self._member_change_status(member, availability[key])
        known_members = [
            pair for pair in members if changes[pair[0]] not in ("unknown", "unsupported")
        ]
        current = [
            (key, member)
            for key, member in known_members
            if int(member.get("generation", 0)) == maximum
        ]
        current_frontiers = {str(member.get("frontier", "")) for _, member in current}
        unavailable = [
            (key, member)
            for key, member in all_members
            if int(member.get("generation", 0)) == maximum
            and availability[key] == "unavailable"
            and str(member.get("frontier", "")) not in current_frontiers
        ]
        if unavailable:
            return {
                "conflict": False,
                "heads": current,
                "advanced": [],
                "unavailable": unavailable,
                "unstable": [],
                "unknown": [],
            }
        compressed = [
            (key, member)
            for key, member in all_members
            if int(member.get("generation", 0)) == maximum
            and availability[key] == "compressed"
            and str(member.get("frontier", "")) not in current_frontiers
        ]
        if compressed:
            return {
                "conflict": False,
                "heads": current,
                "advanced": [],
                "unavailable": [],
                "unstable": [],
                "unknown": [],
                "compressed": compressed,
            }
        unknown = [
            pair
            for pair in all_members
            if availability[pair[0]] == "unknown"
            and int(pair[1].get("generation", 0)) == maximum
            and str(pair[1].get("frontier", "")) not in current_frontiers
        ]
        unknown.extend(
            pair
            for pair in members
            if changes[pair[0]] in ("unknown", "unsupported")
            and int(pair[1].get("generation", 0)) == maximum
            and str(pair[1].get("frontier", "")) not in current_frontiers
            and pair not in unknown
        )
        if unknown:
            return {
                "conflict": False,
                "heads": current,
                "advanced": [],
                "unavailable": [],
                "unstable": [],
                "unknown": unknown,
            }
        unstable = [pair for pair in known_members if changes[pair[0]] == "unstable"]
        if unstable:
            return {
                "conflict": False,
                "heads": current,
                "advanced": [],
                "unavailable": [],
                "unstable": unstable,
                "unknown": [],
            }
        advanced = [(key, member) for key, member in known_members if changes[key] == "changed"]
        if not advanced:
            return {
                "conflict": False,
                "heads": current,
                "advanced": [],
                "unavailable": [],
                "unstable": [],
                "unknown": [],
            }
        if len(advanced) == 1 and int(advanced[0][1].get("generation", 0)) == maximum:
            return {
                "conflict": False,
                "heads": advanced,
                "advanced": advanced,
                "unavailable": [],
                "unstable": [],
                "unknown": [],
            }
        # Two members changed independently, or an older materialization moved
        # after a newer frontier existed. Either is a fork, never a timestamp race.
        heads = list(advanced)
        advanced_keys = {key for key, _ in advanced}
        heads.extend((key, member) for key, member in current if key not in advanced_keys)
        return {
            "conflict": True,
            "heads": heads,
            "advanced": advanced,
            "unavailable": [],
            "unstable": [],
            "unknown": [],
        }

    def supervisor_for_conversation(self, conversation_id: str) -> str | None:
        """Return the record id of the live supervisor bound to a conversation."""
        for record_id, record in self.supervisors.items():
            if record.get("target_conversation") == conversation_id and not record.get("archived"):
                return record_id
        return None

    def conversation_head(
        self, conversation_id: str
    ) -> tuple[str, list[tuple[str, dict[str, Any]]]]:
        """Report a conversation's head state without mutating anything.

        Returns ``("ok" | "diverged" | "compressed" | "unavailable" | "unknown", heads)``.
        """
        if conversation_id not in self.conversations:
            return "unknown", []
        status = self._conversation_status(conversation_id)
        heads: list[tuple[str, dict[str, Any]]] = list(status["heads"])
        if status.get("compressed"):
            return "compressed", heads
        if status["unknown"]:
            return "unknown", heads
        if status["unavailable"] or status["unstable"]:
            return "unavailable", heads
        if status["conflict"]:
            return "diverged", heads
        return "ok", heads

    def _session_for_member(self, member: dict[str, Any], template: Session) -> Session:
        key = self._member_key(str(member["tool"]), str(member["session_id"]))
        actual = self._sessions_by_key.get(key)
        if actual is not None:
            return actual
        result = replace(
            template,
            slug="",
            tool=str(member["tool"]),
            session_id=str(member["session_id"]),
            storage=str(member.get("storage", "")),
            cwd=str(member.get("cwd", template.cwd)),
            title=str(member.get("title", template.title)),
            updated=float(member.get("updated", template.updated)),
            source="interactive",
            auxiliary=False,
            origin="cross",
            resume_id=str(member["session_id"]),
            parent_id="",
            launch_targets={str(member["tool"]): str(member["session_id"])},
            launch_tool="",
        )
        from .references import assign_sessions

        assign_sessions([result], self.slugs)
        return result

    def resolve_launch(
        self, item: Session, target_tool: str
    ) -> tuple[Session, Session | None, str]:
        """Resolve a row to its conversation head and an equivalent target copy."""
        conversation_id = self.conversation_id_for(item)
        if not conversation_id:
            return item, item if item.tool == target_tool else None, ""
        status = self._conversation_status(conversation_id)
        if status.get("compressed"):
            labels = ", ".join(key for key, _ in status["compressed"])
            raise BridgeError(
                f"conversation {conversation_id[:8]} is compressed ({labels}); decompress it first"
            )
        if status["unknown"]:
            labels = ", ".join(key for key, _ in status["unknown"])
            raise BridgeError(
                f"conversation {conversation_id[:8]} has newest materialization(s) owned by "
                f"an unavailable harness ({labels}); refusing to resume an older generation"
            )
        if status["unstable"]:
            labels = ", ".join(key for key, _ in status["unstable"])
            raise BridgeError(
                f"conversation {conversation_id[:8]} has incomplete or unstable transcript "
                f"data ({labels}); wait for the current write to finish and retry"
            )
        if status["unavailable"]:
            labels = ", ".join(key for key, _ in status["unavailable"])
            raise BridgeError(
                f"conversation {conversation_id[:8]} has unavailable newest materialization(s) "
                f"({labels}); refusing to resume an older generation"
            )
        heads: list[tuple[str, dict[str, Any]]] = status["heads"]
        if not heads:
            return item, item if item.tool == target_tool else None, conversation_id
        # Equivalent materializations share a frontier. Prefer one already in
        # the requested harness, then the selected row, then a stable key order.
        requested = next((pair for pair in heads if pair[1].get("tool") == target_tool), None)
        selected = next((pair for pair in heads if pair[0] == item.key), None)
        if status["conflict"]:
            # Separate histories stay separate. Recency selects which one to
            # continue; it does not merge or discard the other branches.
            def recency(pair):
                key, member = pair
                current = self._sessions_by_key.get(key)
                updated = (
                    current.updated if current is not None else float(member.get("updated", 0) or 0)
                )
                return updated, key == item.key, key

            _, source_member = max(heads, key=recency)
        else:
            _, source_member = requested or selected or sorted(heads, key=lambda pair: pair[0])[0]
        source = self._session_for_member(source_member, item)
        frontier = source_member.get("frontier")
        generation = int(source_member.get("generation", 0))
        target_member: dict[str, Any] | None = None
        if not status["advanced"]:
            for _, member in self.conversations[conversation_id]["members"].items():
                if (
                    member.get("tool") == target_tool
                    and member.get("frontier") == frontier
                    and int(member.get("generation", 0)) == generation
                    and not self._member_changed(member)
                ):
                    target_member = member
                    break
        if source_member.get("tool") == target_tool:
            target_member = source_member
        target = (
            self._session_for_member(target_member, item) if target_member is not None else None
        )
        return source, target, conversation_id

    def _apply_conversation_status(self, sessions: list[Session]) -> None:
        for item in sessions:
            item.conversation_id = ""
            item.superseded = False
            item.diverged = False
            item.conversation_blocker = ""
        by_key = {item.key: item for item in sessions}
        for conversation_id in self.conversations:
            self._set_conversation_status(conversation_id, by_key)

    def check_conversations(self, conversation_ids: Iterable[str], sessions: list[Session]) -> None:
        """Re-read which copy of each named conversation is current, from the disk."""
        with self.lock:
            by_key = {item.key: item for item in sessions}
            for conversation_id in conversation_ids:
                if conversation_id in self.conversations:
                    self._set_conversation_status(conversation_id, by_key)

    def conversation_statuses(self, conversation_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
        """Which copy of each conversation is current, read from the disk; changes nothing."""
        result: dict[str, dict[str, Any]] = {}
        for conversation_id in conversation_ids:
            with self.lock:
                if conversation_id in self.conversations:
                    result[conversation_id] = self._conversation_status(conversation_id)
        return result

    def apply_conversation_statuses(
        self, statuses: Mapping[str, dict[str, Any]], sessions: list[Session]
    ) -> None:
        with self.lock:
            by_key = {item.key: item for item in sessions}
            for conversation_id, status in statuses.items():
                if conversation_id in self.conversations:
                    self._set_conversation_status(conversation_id, by_key, status)

    def _set_conversation_status(
        self,
        conversation_id: str,
        by_key: dict[str, Session],
        status: dict[str, Any] | None = None,
    ) -> None:
        conversation = self.conversations[conversation_id]
        if status is None:
            status = self._conversation_status(conversation_id)
        blocker = next(
            (name for name in ("unknown", "unstable", "unavailable") if status[name]), ""
        )
        compressed_heads = status.get("compressed", ())
        if compressed_heads:
            blocker = "compressed"
        head_keys = {key for key, _ in (*status["heads"], *compressed_heads)}
        for key in conversation["members"]:
            item = by_key.get(key)
            if item is None:
                continue
            item.conversation_id = conversation_id
            item.conversation_blocker = blocker
            item.diverged = bool(status["conflict"] and key in head_keys)
            item.superseded = key not in head_keys

    def _apply_saved_conversation_status(self, sessions: list[Session]) -> None:
        """Group copies by the conversations recorded now, keeping each copy's saved status.

        A copy that joined a conversation after the status was saved has no status
        yet and shows as current until the next check.
        """
        recorded = {
            key: conversation_id
            for conversation_id, conversation in self.conversations.items()
            for key in conversation.get("members", {})
        }
        for item in sessions:
            conversation_id = recorded.get(item.key, "")
            if item.conversation_id != conversation_id:
                item.conversation_id = conversation_id
                item.superseded = False
                item.diverged = False
                item.conversation_blocker = ""

    def _migrate_legacy_bridges(self, sessions: list[Session]) -> None:
        by_key = {item.key: item for item in sessions}
        for source_key, targets in self.bridges.items():
            if source_key in self.session_conversations:
                continue
            source = by_key.get(source_key)
            if source is None or source.compressed:
                # A compressed source has no plain position yet; it migrates once restored.
                continue
            conversation_id, source_member = self._ensure_conversation(source)
            source_updated = max(
                (
                    float(entry.get("source_updated", 0))
                    for entry in targets.values()
                    if isinstance(entry.get("source_updated"), (int, float))
                ),
                default=0.0,
            )
            if source_updated and source.updated > source_updated + 1:
                # The old schema did not store a byte frontier. Zero is a safe
                # migration: it reports the source as advanced rather than stale.
                source_member["cursor"] = 0
                source_member.pop("checkpoint", None)
                source_member.pop("protected_checkpoint", None)
            for tool, entry in targets.items():
                session_id = str(entry.get("session_id", ""))
                if not session_id:
                    continue
                key = self._member_key(tool, session_id)
                member = {
                    "tool": tool,
                    "session_id": session_id,
                    "storage": str(entry.get("storage", "")),
                    "cwd": source.cwd,
                    "title": source.title,
                    "updated": 0.0,
                    "generation": 0,
                    "frontier": source_member["frontier"],
                    # v5 cannot distinguish imported content from later work.
                    # Treat the copy as advanced so migration never resumes an
                    # older ancestor and silently loses possible work.
                    "cursor": 0,
                }
                self.conversations[conversation_id]["members"][key] = member
                self.session_conversations[key] = conversation_id

    def apply(self, sessions: Iterable[Session], *, check_copies: bool = True) -> None:
        with self.lock:
            self._apply(sessions, check_copies=check_copies)

    def _apply(self, sessions: Iterable[Session], *, check_copies: bool) -> None:
        """Apply saved choices and conversation state to freshly loaded sessions.

        Working out which copy of a conversation is current reads each copy's
        transcript.  ``check_copies=False`` keeps the answer the sessions already
        carry, from the refresh that saved them, so the table can be drawn without
        touching the disk; the refresh behind it checks again.
        """
        items = list(sessions)
        self._sessions_by_key = {item.key: item for item in items}
        with trace_stage("state.migrate_bridges"):
            self._migrate_legacy_bridges(items)
        with trace_stage("state.apply_choices"):
            self.apply_choices(items)
        with trace_stage("state.conversation_status"):
            if check_copies:
                self._apply_conversation_status(items)
            else:
                self._apply_saved_conversation_status(items)
        with trace_stage("state.supervisors"):
            self._apply_supervisors(items)
        from .references import assign_sessions

        with trace_stage("state.assign_slugs"):
            assign_sessions(items, self.slugs)
        with trace_stage("state.assign_handles"):
            self.handles.ensure(items)
        from .handle_titles import keep_published, load_descriptions, sync_quietly

        with trace_stage("state.handle_titles"):
            keep_published(self, items)
            load_descriptions(self.handles)
            if self.sync_handle_titles:
                sync_quietly(self, items)
        with trace_stage("state.supervisor_projects"):
            self._inherit_supervisor_projects(items)
        # Capture each conversation's history while older copy names still record it.
        missing = [cid for cid, value in self.conversations.items() if "history" not in value]
        with trace_stage("state.history"):
            for conversation_id in missing:
                self.history(conversation_id)
            if missing:
                self.save()

    def _inherit_supervisor_projects(self, items: list[Session]) -> None:
        """Supervisor ledgers are working folders, never project identities."""
        by_conversation: dict[str, list[Session]] = {}
        for item in items:
            if item.conversation_id:
                by_conversation.setdefault(item.conversation_id, []).append(item)
        pairs = []
        for item in items:
            if not item.supervises:
                continue
            record = self.supervisors.get(item.supervises, {})
            candidates = by_conversation.get(str(record.get("target_conversation", "")), [])
            target = (
                max(
                    candidates,
                    key=lambda member: (not member.superseded, member.updated, member.key),
                )
                if candidates
                else str(record.get("cwd", ""))
            )
            if not target:
                continue
            copies = by_conversation.get(item.conversation_id, [item])
            pairs.extend((member, target) for member in copies)
        if pairs:
            self.handles.inherit_projects(pairs)

    def _apply_supervisors(self, items: list[Session]) -> None:
        """Mark supervised targets and the supervisor sessions that watch them."""
        from .supervisor.create import supervisor_title
        from .supervisor.store import load_hook_state

        for item in items:
            item.supervises = ""
            item.supervised_by = ""
        if not self.supervisors:
            return
        by_conversation: dict[str, list[Session]] = {}
        for item in items:
            if item.conversation_id:
                by_conversation.setdefault(item.conversation_id, []).append(item)
        by_native = {(item.tool, item.session_id): item for item in items}
        for record_id, record in self.supervisors.items():
            archived = bool(record.get("archived"))
            if not archived:
                for member in by_conversation.get(str(record.get("target_conversation", "")), ()):
                    member.supervised_by = record_id
            hook_state = load_hook_state(record_id)
            native = hook_state.native_session_id if hook_state else ""
            supervisor = by_native.get((str(record.get("tool", "")), native)) if native else None
            if supervisor is None:
                continue
            supervisor.origin = "supervisor"
            # Copies it left behind in another harness are the supervisor's too.
            for member in by_conversation.get(supervisor.conversation_id, ()):
                if member is not supervisor:
                    member.origin = "supervisor"
                    member.hidden = member.hidden or archived
            supervisor.supervises = record_id
            # Until the harness has the supervisor's name, show it here; after that the
            # harness's own name is shown, so a rename made there is not overridden.
            if record.get("title") and not record.get("published_title"):
                title = supervisor_title(record)
                supervisor.original_title = title
                supervisor.original_named = True
                if not supervisor.renamed:
                    supervisor.title = title
                    supervisor.named = True
            if archived:
                supervisor.hidden = True

    def apply_choices(self, sessions: Iterable[Session]) -> None:
        """Apply the user's names, hidden flags and launch harnesses to ``sessions``."""
        for item in sessions:
            remembered = self.original_names.get(item.key)
            if remembered is not None:
                item.original_title = str(remembered["title"])
                item.original_named = bool(remembered["named"])
            elif not item.original_title:
                item.original_title = item.title
                item.original_named = item.named
            # What the harness shows now; the remembered original only serves a reset.
            item.title = item.provider_title or item.original_title
            item.named = item.original_named or item.title != item.original_title
            item.renamed = False
            item.launch_tool = self.launch_tools.get(item.key, "")
            if item.launch_tool and item.launch_tool not in available_launch_tools(item):
                item.launch_tool = ""
            custom = self.names.get(item.key, "")
            if (
                custom
                and item.provider_title
                and item.provider_title != custom
                and item.key not in self.local_names
            ):
                # Renamed in the harness since this name was published; the harness wins.
                custom = ""
            if custom:
                item.title = custom
                item.named = True
                item.renamed = True
            item.hidden = item.key in self.hidden

    def save(self) -> None:
        with self.lock:
            self._save()

    def tidy_checkpoints(self) -> None:
        """Move long inline bookmark records out of the state file, and sweep old ones.

        Saves only when something moved and no other process wrote the file since
        it was read: this runs unasked, so it must not undo someone else's change.
        """
        from .jsonl_tracking import has_inline_records, referenced_records, sweep_records

        with self.lock:
            sections = [self.conversations, self.supervisors, self.bridges]
            if has_inline_records(sections) and _file_stamp(self.path) == self._loaded_stamp:
                self._save()
            referenced = referenced_records(sections)
        sweep_records(referenced)

    def _save(self) -> None:
        from .jsonl_tracking import externalize_checkpoints

        # Records inline make the state megabytes long; they move out as it is written.
        externalize_checkpoints([self.conversations, self.supervisors, self.bridges])
        fastjson.write_atomic(
            self.path,
            {
                "version": 7,
                "names": self.names,
                "local_names": sorted(self.local_names),
                "original_names": self.original_names,
                "hidden": sorted(self.hidden),
                "launch_tools": self.launch_tools,
                "bridges": self.bridges,
                "conversations": self.conversations,
                "session_conversations": self.session_conversations,
                "supervisors": self.supervisors,
            },
            indent=True,
            newline=True,
        )
        self._loaded_stamp = _file_stamp(self.path)

    def remember_original_name(self, item: Session) -> None:
        """Keep the pre-rename provider title stable across provider reloads."""
        key = self.stable_key(item.key)
        if key not in self.original_names:
            self.original_names[key] = {
                "title": item.original_title or item.title,
                "named": item.original_named,
            }

    def original_name(self, item: Session) -> tuple[str, bool]:
        remembered = self.original_names.get(self.stable_key(item.key))
        if remembered is None:
            return item.original_title, item.original_named
        return str(remembered["title"]), bool(remembered["named"])

    def set_name(self, item: Session, name: str, *, published: bool = True) -> None:
        value = normalize_space(name)[:200]
        key = self.stable_key(item.key)
        if value:
            self.names[key] = value
        else:
            self.names.pop(key, None)
        if value and not published:
            self.local_names.add(key)
        else:
            self.local_names.discard(key)
        self.save()

    def set_hidden(self, item: Session, hidden: bool) -> None:
        key = self.stable_key(item.key)
        if hidden:
            self.hidden.add(key)
        else:
            self.hidden.discard(key)
        self.save()

    def set_launch_tool(self, item: Session, launch_tool: str) -> None:
        with self.lock:
            key = self.stable_key(item.key)
            choice = launch_tool in available_launch_tools(item) and launch_tool != item.tool
            if launch_tool and choice:
                self.launch_tools[key] = launch_tool
            else:
                self.launch_tools.pop(key, None)
            self.save()

    def bridge_for(self, item: Session, tool: str) -> str:
        """The id of an existing bridged copy that is still worth resuming.

        A copy is a snapshot.  Once the source has moved on, resuming the old
        copy would silently continue from a stale conversation, so the record
        is discarded and the caller makes a fresh one.
        """
        entry = self.bridges.get(self.stable_key(item.key), {}).get(tool)
        if not entry:
            return ""
        storage = str(entry.get("storage", ""))
        session_id = str(entry.get("session_id", ""))
        if not session_id or not storage:
            return ""
        availability = native_session_availability(tool, NativeRef(session_id, storage))
        if availability == "unknown":
            raise BridgeError(
                f"the recorded {tool_label(tool)} copy {session_id} could not be verified; "
                "restore storage access or retry; refusing to create a duplicate"
            )
        if availability == "compressed":
            raise BridgeError(
                f"the recorded {tool_label(tool)} copy {session_id} is compressed; "
                "decompress it first; refusing to create a duplicate"
            )
        if availability != "available":
            return ""
        recorded = entry.get("source_updated")
        if not isinstance(recorded, (int, float)) or item.updated > float(recorded) + 1:
            return ""
        return str(entry["session_id"])

    def set_bridge(
        self,
        item: Session,
        tool: str,
        session_id: str,
        storage: str,
        *,
        source_checkpoint: Checkpoint,
        target_checkpoint: Checkpoint | None,
        save: bool = True,
    ) -> None:
        key = self.stable_key(item.key)
        self.bridges.setdefault(key, {})[tool] = {
            "session_id": session_id,
            "storage": storage,
            "source_updated": item.updated,
        }
        conversation_id, source_member = self._ensure_conversation(item)
        conversation = self.conversations[conversation_id]
        if self._member_changed(source_member):
            generation = (
                max(int(member.get("generation", 0)) for member in conversation["members"].values())
                + 1
            )
            frontier = str(uuid.uuid4())
        else:
            generation = int(source_member.get("generation", 0))
            frontier = str(source_member.get("frontier", "")) or str(uuid.uuid4())
        source_member.update(
            self._member_from_session(
                item,
                generation=generation,
                frontier=frontier,
                checkpoint=source_checkpoint,
            )
        )
        target_key = self._member_key(tool, session_id)
        target = replace(
            item,
            slug="",
            tool=tool,
            session_id=session_id,
            storage=storage,
            resume_id=session_id,
            source="interactive",
            auxiliary=False,
            origin="cross",
            parent_id="",
            launch_targets={tool: session_id},
            launch_tool="",
        )
        from .references import assign_sessions

        assign_sessions([item, target], self.slugs)
        conversation["members"][target_key] = self._member_from_session(
            target,
            generation=generation,
            frontier=frontier,
            checkpoint=target_checkpoint,
        )
        self.session_conversations[target_key] = conversation_id
        self._sessions_by_key[item.key] = item
        self._sessions_by_key[target_key] = target
        self.handles.link(item, target)
        if save:
            self.save()


def publish_name(
    item: Session,
    name: str,
    *,
    original_title: str | None = None,
    original_named: bool | None = None,
) -> str:
    """Record a rename in the provider's own store; return a note or "".

    Claude honours the last ``custom-title`` entry in a transcript and Codex
    the last ``thread_name`` for a thread id, so a rename can be published by
    appending a single line to append-only data the provider already owns.
    """
    restored_generated = False
    if not name:
        original_title = item.original_title if original_title is None else original_title
        original_named = item.original_named if original_named is None else original_named
        # A published title can be superseded but never withdrawn, so a reset
        # republishes whatever the session showed before the rename.  Where the
        # provider only ever generated that title, republishing records it as an
        # explicit one -- the lesser evil, because the alternative leaves the
        # provider showing a name this utility has already dropped.
        if not original_title:
            return "provider title left unchanged; there is no earlier title to restore"
        name = original_title
        restored_generated = not original_named
    try:
        try:
            adapter = REGISTRY.get(item.tool)
        except KeyError:
            return f"unknown harness {item.tool!r}; name kept local only"
        publisher = adapter.publish_name
        if isinstance(publisher, Unsupported):
            return (
                f"{adapter.label} cannot publish titles: {publisher.reason}; name kept local only"
            )
        note = publisher(item, name)
    except (BridgeError, OSError) as error:
        return f"could not update the provider title: {error}"
    if note:
        return note
    # The harness shows this name now, so nothing this utility shows overrides it.
    item.provider_title = name
    if restored_generated:
        label = tool_label(item.tool)
        return f"restored {name!r}; {label} now records it as an explicit title"
    return note


def rename_session(state: UserState, item: Session, name: str) -> str:
    """Rename a session and every other copy of its conversation.

    Each copy is renamed in its own harness, so whichever one is opened next
    shows the same name in its tab.  A reset restores each copy's own title.
    """
    notes = [_rename_one(state, item, name)]
    for copy in state.conversation_copies(item):
        note = _rename_one(state, copy, name)
        if note:
            notes.append(f"{tool_label(copy.tool)} copy: {note}")
    return "; ".join(note for note in notes if note)


def _rename_one(state: UserState, item: Session, name: str) -> str:
    """Rename locally and in provider storage while preserving reset history."""
    value = normalize_space(name)[:200]
    state.remember_original_name(item)
    original_title, original_named = state.original_name(item)
    note = publish_name(
        item,
        value,
        original_title=original_title,
        original_named=original_named,
    )
    # A name the harness could not record is kept here until it can; any other
    # yields once the harness is renamed.
    state.set_name(item, value, published=item.provider_title == value)
    return note


def strip_extended_prefix(value: str) -> str:
    r"""Drop Win32's extended-length prefix from a recorded path.

    Codex stores most Windows thread directories as ``\\?\C:\...``.  The prefix
    is valid for Win32 file APIs but not for a process working directory:
    cmd.exe refuses it and silently falls back to the Windows directory.  Strip
    it before the path reaches a human, ``os.chdir``, or a rendered command.
    """
    if value.startswith("\\\\?\\UNC\\"):
        return "\\\\" + value[8:]
    if value.startswith("\\\\?\\"):
        return value[4:]
    return value


def short_path(value: str) -> str:
    if not value:
        return "(unknown directory)"
    value = strip_extended_prefix(value)
    try:
        path = Path(value).expanduser()
        if path == HOME:
            return "~"
        return "~/" + str(path.relative_to(HOME))
    except (ValueError, OSError):
        return value


# Titles are drawn and grouped on every redraw; cleaning one is pure, so remember it.
_clean_title = functools.lru_cache(maxsize=16_384)(clean_prompt)


def display_title(session: Session) -> str:
    title = _clean_title(session.title)
    if title and title == getattr(session, "handle", ""):
        # The handle has its own column; show what the session is about.
        from .handle_titles import description

        title = _clean_title(description(session)) or title
    if not title:
        title = f"Untitled {tool_label(session.tool)} session"
    return title


def agent_tag(session: Session) -> str:
    """Label agent threads that borrowed their opening message.

    Codex copies the parent's first user message into every subagent it
    spawns, so a fan-out of five renders as five identical lines.  This legacy
    helper retains the parent fragment for callers that explicitly request the
    diagnostic tag; ordinary rows use ``_normal_agent_tag`` below.
    """
    if session.source == "subagent":
        nickname = session.agent_nickname or "sub"
        parent = session.parent_id[:8]
        return f"[{nickname}<{parent}] " if parent else f"[{nickname}] "
    if session.source == "non-interactive":
        return "[exec] "
    return ""


def _normal_agent_tag(session: Session) -> str:
    """Return the human-facing agent tag without exposing a parent ID."""
    if session.source == "subagent":
        return f"[{session.agent_nickname or 'sub'}] "
    return agent_tag(session)


def display_list_title(session: Session) -> str:
    """Make generated/unnamed titles explicit without a separate flag column."""
    title = display_title(session)
    return _normal_agent_tag(session) + (title if session.named else f"*- {title}")


def title_disambiguators(sessions: Iterable[Session]) -> dict[str, str]:
    """Return collision-only human labels without exposing native IDs."""
    groups: dict[str, list[Session]] = {}
    for item in sessions:
        groups.setdefault(display_title(item).casefold(), []).append(item)

    labels: dict[str, str] = {}
    for group in groups.values():
        if len(group) < 2:
            continue
        ordered = sorted(group, key=lambda item: (item.created, item.updated, item.tool, item.key))
        used: dict[str, int] = {}
        for item in ordered:
            stamp = exact_time(item.created)
            ordinal = used.get(stamp, 0) + 1
            used[stamp] = ordinal
            labels[item.key] = f"[{stamp}{f' · {ordinal}' if ordinal > 1 else ''}]"
    return labels


def conversation_status(session: Session) -> str:
    """A stable, non-title label for the session's conversation position."""
    if session.conversation_blocker:
        return session.conversation_blocker
    if session.diverged:
        return "diverged branch"
    if session.superseded:
        return "superseded copy"
    if session.conversation_id:
        return "latest copy"
    return "standalone"


def connection_label(session: Session) -> str:
    return "linked" if session.conversation_id else "standalone"


def history_lines(history: list[dict[str, Any]]) -> list[str]:
    """The details pane's account of every harness the conversation ran in, with dates."""
    if len(history) < 2:
        return []
    labels = [tool_label(str(step.get("tool", "")), short=False) for step in history]
    width = max(len(label) for label in labels)
    lines = []
    for index, (step, label) in enumerate(zip(history, labels)):
        when = exact_time(float(step["at"])) if step.get("at") else "date not recorded"
        # Both leads are as wide, so the names and the dates line up.
        lead = "History    " if index == 0 else "         → "
        lines.append(f"{lead}{label:<{width}}  {when}")
    return lines


def history_letter(tool: str) -> str:
    """The one letter a harness goes by in the HISTORY column."""
    adapter = REGISTRY.get(tool) if tool in REGISTRY else None
    if adapter is not None and adapter.letter:
        return adapter.letter
    return (adapter.short_label if adapter is not None else tool or "?")[:1].upper()


def route_label(history: list[dict[str, Any]], width: int = 0) -> str:
    """``C→A→C`` for a conversation that moved between harnesses; "" if it never did.

    When it does not fit in ``width``, the most recent steps are kept.
    """
    if len(history) < 2:
        return ""
    letters = [history_letter(str(step.get("tool", ""))) for step in history]
    route = "→".join(letters)
    if width and len(route) > width:
        route = "…" + route[len(route) - width + 1 :].lstrip("→")
    return route


def copy_status(status: str) -> str:
    return {
        "standalone": "",
        "independent thread": "",
        "latest copy": "latest",
        "superseded copy": "superseded",
        "diverged branch": "diverged",
    }.get(status, status)


@functools.lru_cache(maxsize=32_768)
def project_identity(value: str) -> str:
    """Return the presentation identity for a project directory.

    This deliberately normalizes a path, rather than reducing it to its basename:
    two repositories called ``project`` are still two different projects.  The only
    filesystem check is a bounded ``.git`` ancestor probe; it never mutates state
    and falls back to lexical normalization on any error.
    """
    if not normalize_space(value):
        return "(unknown project)"
    value = strip_extended_prefix(os.path.expanduser(value))
    lexical = os.path.normcase(os.path.abspath(os.path.normpath(value)))
    # A repository root is a better project identity than the current subdir,
    # but probing is deliberately limited to ancestors and failure-safe.
    try:
        candidate = Path(lexical).resolve(strict=False)
        for parent in (candidate, *candidate.parents):
            if (parent / ".git").exists():
                return os.path.normcase(str(parent))
        return os.path.normcase(str(candidate))
    except (OSError, RuntimeError, ValueError):
        return lexical


def _projects_related(left: str, right: str) -> bool:
    """Whether two known project identities are equal or ancestor/descendant."""
    if not left or not right or left == "(unknown project)" or right == "(unknown project)":
        return False
    try:
        common = os.path.commonpath((left, right))
    except (OSError, ValueError):
        return False
    return common == left or common == right


def _common_project_path(projects: Iterable[str]) -> str:
    """Return the deterministic common project root for a presentation group."""
    known = sorted({project for project in projects if project and project != "(unknown project)"})
    if not known:
        return "(unknown project)"
    try:
        return os.path.commonpath(known)
    except (OSError, ValueError):
        return known[0]


@functools.lru_cache(maxsize=16_384)
def _title_key(title: str) -> str:
    return normalize_space(title).casefold()


@functools.lru_cache(maxsize=16_384)
def _ancestor_paths(project: str) -> tuple[str, ...]:
    return tuple(str(ancestor) for ancestor in Path(project).parents)


def _independent_group_key(item: Session) -> tuple[str, str]:
    """Make unknown-cwd independent sessions permanently presentation-distinct."""
    project = project_identity(item.cwd)
    if project == "(unknown project)":
        project = f"{project}:{item.key}"
    return project, _title_key(display_title(item))


def activity_counts(session: Session) -> tuple[int, int, int]:
    """Read the neutral activity metrics, retaining compatibility with old models."""
    values: list[int] = []
    for name, fallback in (
        ("turn_count", getattr(session, "message_count", 0)),
        ("compaction_count", 0),
        ("prompt_count", getattr(session, "message_count", 0)),
    ):
        try:
            values.append(max(0, int(getattr(session, name, fallback))))
        except (TypeError, ValueError):
            values.append(0)
    return values[0], values[1], values[2]


def activity_label(session: Session) -> str:
    """Compact activity display: transcript turns, compactions, semantic prompts."""
    turns, compactions, prompts = activity_counts(session)
    return f"{turns}t {compactions}c {prompts}p"


@dataclass(frozen=True, slots=True)
class ViewRow:
    """An immutable presentation row backed by one or more exact native sessions."""

    row_id: str
    members: tuple[Session, ...]
    all_members: tuple[Session, ...]
    representative: Session
    target: Session | None
    status: str
    title: str
    project: str
    expandable: bool = False
    expanded: bool = False
    actionable: bool = True
    collision_label: str = ""
    depth: int = 0

    @property
    def is_group(self) -> bool:
        return len(self.members) > 1 or self.expandable

    @property
    def session(self) -> Session:
        """The exact native session used for an actionable collapsed row."""
        if self.target is None:
            raise ValueError("synthetic view rows have no native target")
        return self.target


def _view_row_id(items: tuple[Session, ...], *, kind: str, key: str) -> str:
    if kind == "tracked":
        return f"conversation:{key}"
    if kind == "independent":
        return f"threads:{key}"
    return f"session:{items[0].key}"


def _view_representative(items: tuple[Session, ...]) -> Session:
    """Choose from state-provided lineage flags, never from title/path heuristics."""
    heads = [item for item in items if not item.superseded]
    if not heads:
        heads = list(items)
    return sorted(heads, key=lambda item: (-item.updated, item.tool, item.session_id))[0]


def blocks_actions(item: Session) -> bool:
    """A compressed conversation is whole, so a row can still act on it."""
    return bool(item.conversation_blocker) and item.conversation_blocker != "compressed"


def _tracked_target(items: tuple[Session, ...]) -> Session | None:
    """Default to the most recently updated current copy, including divergent ones."""
    if any(blocks_actions(item) for item in items):
        return None
    heads = tuple(item for item in items if not item.superseded)
    return _view_representative(heads) if heads else None


def _tracked_status(items: tuple[Session, ...], target: Session | None) -> str:
    blocker = next((item.conversation_blocker for item in items if item.conversation_blocker), "")
    if blocker:
        return blocker
    if any(item.diverged for item in items):
        return "diverged branch"
    if target is not None:
        return "latest copy"
    if items and all(item.superseded for item in items):
        return "superseded copy"
    return conversation_status(_view_representative(items))


def build_view_rows(
    sessions: Iterable[Session],
    expanded: Iterable[str] = (),
    visible_keys: Iterable[str] | None = None,
) -> tuple[ViewRow, ...]:
    """Build stable conversation-centered rows without mutating any session.

    Tracked members group only by their utility conversation id.  After those
    logical rows are built, equal-title rows in the same project family may be
    wrapped in a presentation-only container.  A family is formed only by
    equal or ancestor/descendant project paths; it never creates lineage.
    """
    source = tuple(sessions)
    visible = None if visible_keys is None else frozenset(visible_keys)
    expanded_ids = frozenset(expanded)
    tracked: dict[str, list[Session]] = {}
    independent: dict[tuple[str, str], list[Session]] = {}
    order: list[tuple[str, str | tuple[str, str] | Session]] = []
    for item in source:
        if item.conversation_id:
            if item.conversation_id not in tracked:
                tracked[item.conversation_id] = []
            tracked[item.conversation_id].append(item)

    eligible = source if visible is None else tuple(item for item in source if item.key in visible)
    # Stage 2 projects eligible children without changing the full tracked
    # membership or its authoritative head. Stage 3 groups only this result.
    eligible_keys = {item.key for item in eligible}
    eligible_tracked = {
        conversation_id: tuple(item for item in members if item.key in eligible_keys)
        for conversation_id, members in tracked.items()
    }
    ordered_tracked: set[str] = set()
    for item in eligible:
        if item.conversation_id:
            if item.conversation_id not in ordered_tracked:
                order.append(("tracked", item.conversation_id))
                ordered_tracked.add(item.conversation_id)
            continue
        group_key = _independent_group_key(item)
        if group_key not in independent:
            independent[group_key] = []
            order.append(("independent", group_key))
        independent[group_key].append(item)

    # First build the real logical rows.  Presentation containers are applied
    # below so a mixed tracked/untracked group can contain a tracked aggregate
    # without changing that aggregate's conversation semantics.
    logical_rows: list[ViewRow] = []
    for kind, key in order:
        if kind == "tracked":
            all_members = tuple(tracked[key])  # type: ignore[index]
            members = eligible_tracked[key]  # type: ignore[index]
            if not members:
                continue
            row_id = _view_row_id(members, kind=kind, key=key)  # type: ignore[arg-type]
            representative = _view_representative(all_members)
            target = _tracked_target(all_members)
            logical_rows.append(
                ViewRow(
                    row_id,
                    members,
                    all_members,
                    representative,
                    target,
                    _tracked_status(all_members, target),
                    display_title(representative),
                    project_identity(representative.cwd),
                    expandable=len(all_members) > 1,
                    actionable=target is not None,
                )
            )
            continue

        members = tuple(independent[key])  # type: ignore[index]
        all_members = members
        if len(members) == 1:
            item = members[0]
            logical_rows.append(
                ViewRow(
                    _view_row_id(members, kind="single", key=""),
                    members,
                    all_members,
                    item,
                    item,
                    "standalone",
                    display_title(item),
                    project_identity(item.cwd),
                )
            )
            continue
        group_key = "\x1f".join(key)  # type: ignore[arg-type]
        row_id = _view_row_id(members, kind="independent", key=group_key)
        logical_rows.append(
            ViewRow(
                row_id,
                members,
                all_members,
                _view_representative(members),
                None,
                "independent thread",
                display_title(members[0]),
                project_identity(members[0].cwd),
                expandable=True,
                actionable=False,
            )
        )

    def add_logical_row(rows: list[ViewRow], logical: ViewRow, depth: int = 0) -> None:
        logical = replace(logical, depth=depth)
        expanded_here = logical.expandable and logical.row_id in expanded_ids
        rows.append(replace(logical, expanded=True) if expanded_here else logical)
        if not expanded_here:
            return
        rows.extend(
            ViewRow(
                f"{logical.row_id}/member:{item.key}",
                (item,),
                (item,),
                item,
                None if blocks_actions(item) else item,
                conversation_status(item)
                if logical.status != "independent thread"
                else "independent thread",
                display_title(item),
                project_identity(item.cwd),
                actionable=not blocks_actions(item),
                depth=depth + 1,
            )
            for item in logical.members
        )

    # Find connected components within each title.  This permits a project root
    # and a child such as ``root``/``root/harness`` to share one stable family,
    # while sibling directories with no direct ancestor relation stay separate.
    title_indexes: dict[str, list[int]] = {}
    for index, row in enumerate(logical_rows):
        title_indexes.setdefault(_title_key(row.title), []).append(index)

    components: dict[int, tuple[int, ...]] = {}
    for indexes in title_indexes.values():
        # Union exact and ancestor paths through a path index. Walking parent
        # chains is bounded by path depth, unlike comparing every same-title
        # row with every other row.
        parents = {index: index for index in indexes}

        def find(index: int) -> int:
            root = index
            while parents[root] != root:
                root = parents[root]
            while parents[index] != index:
                next_index = parents[index]
                parents[index] = root
                index = next_index
            return root

        def union(left: int, right: int) -> None:
            left_root, right_root = find(left), find(right)
            if left_root != right_root:
                parents[max(left_root, right_root)] = min(left_root, right_root)

        by_project: dict[str, int] = {}
        for index in indexes:
            project = logical_rows[index].project
            if project == "(unknown project)":
                continue
            duplicate = by_project.get(project)
            if duplicate is not None:
                union(index, duplicate)
            else:
                by_project[project] = index

        for project, index in by_project.items():
            for ancestor in _ancestor_paths(project):
                ancestor_index = by_project.get(ancestor)
                if ancestor_index is not None:
                    union(index, ancestor_index)
                    break

        grouped: dict[int, list[int]] = {}
        for index in indexes:
            grouped.setdefault(find(index), []).append(index)
        for component in grouped.values():
            if len(component) > 1:
                ordered = tuple(sorted(component))
                components[ordered[0]] = ordered

    rows: list[ViewRow] = []
    consumed: set[int] = set()
    for index, logical in enumerate(logical_rows):
        if index in consumed:
            continue
        component = components.get(index)
        if component is None:
            add_logical_row(rows, logical)
            continue
        consumed.update(component)
        children = tuple(logical_rows[child] for child in component)
        if any(any(member.conversation_id for member in child.members) for child in children):
            flattened: list[ViewRow] = []
            for child in children:
                if child.status != "independent thread":
                    flattened.append(child)
                    continue
                flattened.extend(
                    ViewRow(
                        _view_row_id((member,), kind="single", key=""),
                        (member,),
                        (member,),
                        member,
                        member,
                        "standalone",
                        display_title(member),
                        project_identity(member.cwd),
                    )
                    for member in child.members
                )
            children = tuple(flattened)
        native_members = tuple(member for child in children for member in child.members)
        native_all_members = tuple(member for child in children for member in child.all_members)
        project = _common_project_path(child.project for child in children)
        title = display_title(_view_representative(native_members))
        row_id = "project:" + "\x1f".join((project, normalize_space(title).casefold()))
        expanded_here = row_id in expanded_ids
        rows.append(
            ViewRow(
                row_id,
                native_members,
                native_all_members,
                _view_representative(native_all_members),
                None,
                "independent thread",
                title,
                project,
                expandable=True,
                expanded=expanded_here,
                actionable=False,
            )
        )
        if expanded_here:
            for child in children:
                add_logical_row(rows, child, depth=1)
    labels = view_collision_labels(row for row in rows if "/member:" not in row.row_id)
    return tuple(
        replace(row, collision_label=label)
        if (label := labels.get(row.row_id, "")) != row.collision_label
        else row
        for row in rows
    )


def pair_supervisor_rows(rows: tuple[ViewRow, ...]) -> tuple[ViewRow, ...]:
    """Move each supervisor row, with its expanded copies, directly under its target."""
    blocks: list[list[ViewRow]] = []
    for row in rows:
        if blocks and row.row_id.startswith(blocks[-1][0].row_id + "/member:"):
            blocks[-1].append(row)
        else:
            blocks.append([row])
    targets = {
        member.supervised_by
        for block in blocks
        for member in block[0].all_members
        if member.supervised_by
    }
    moved: dict[str, list[ViewRow]] = {}
    kept: list[list[ViewRow]] = []
    for block in blocks:
        record_id = next((m.supervises for m in block[0].all_members if m.supervises), "")
        if record_id in targets:
            moved[record_id] = block
        else:
            kept.append(block)
    if not moved:
        return rows
    last_target_block: dict[str, int] = {}
    for index, block in enumerate(kept):
        for member in block[0].all_members:
            if member.supervised_by:
                last_target_block[member.supervised_by] = index
    paired: list[ViewRow] = []
    for index, block in enumerate(kept):
        paired.extend(block)
        for record_id, target_index in last_target_block.items():
            if target_index == index:
                paired.extend(moved.get(record_id, ()))
    return tuple(paired)


def view_collision_labels(rows: Iterable[ViewRow]) -> dict[str, str]:
    """Use human start times for duplicate titles; native IDs never enter this label."""
    groups: dict[str, list[ViewRow]] = {}
    for row in rows:
        groups.setdefault(normalize_space(row.title).casefold(), []).append(row)
    labels: dict[str, str] = {}
    for group in groups.values():
        if len(group) < 2:
            continue
        ordered = sorted(
            group,
            key=lambda row: (
                row.representative.created,
                row.representative.updated,
                row.project,
                row.row_id,
            ),
        )
        used: dict[str, int] = {}
        for row in ordered:
            stamp = exact_time(row.representative.created)
            ordinal = used.get(stamp, 0) + 1
            used[stamp] = ordinal
            labels[row.row_id] = f"[{stamp}{f' · {ordinal}' if ordinal > 1 else ''}]"
    return labels


def codex_resume_target(session_id: str, source: str, parent_id: str) -> str:
    """Compatibility helper for callers that reason about Codex parent threads."""
    return parent_id if source == SourceKind.SUBAGENT and parent_id else session_id


def load_codex_sessions() -> list[Session]:
    """Compatibility wrapper around the registered Codex discovery capability."""
    context = HarnessContext.create()
    adapter = REGISTRY.get("codex")
    discover = adapter.discover
    if isinstance(discover, Unsupported):
        return []
    return [session_from_native(item) for item in discover(context, use_cache=True)]


def load_claude_sessions(
    use_cache: bool = True,
    codex_refs: dict[str, list[str]] | None = None,
) -> list[Session]:
    """Compatibility wrapper around the registered Claude discovery capability."""
    context = HarnessContext.create(use_cache=use_cache)
    adapter = REGISTRY.get("claude")
    discover = adapter.discover
    if isinstance(discover, Unsupported):
        return []
    native = list(discover(context, use_cache=use_cache))
    if codex_refs is not None:
        for (tool, session_id), (tokens, _) in context.evidence.items():
            if tool == "claude":
                codex_refs[session_id] = list(tokens)
    return [session_from_native(item) for item in native]


def session_from_native(item: NativeSession) -> Session:
    """Apply neutral utility defaults to one adapter-owned discovery record."""
    auxiliary = item.archived or item.source is not SourceKind.INTERACTIVE
    if item.source is SourceKind.INTERACTIVE:
        origin = "human"
    elif item.source is SourceKind.SDK:
        origin = "cross"
    else:
        origin = "agent"
    # A name the harness holds is kept whole, since it is compared with the harness;
    # a title made from a prompt is only a label.
    title = item.title if item.named else item.title[:PROMPT_LABEL_CHARS]
    return Session(
        tool=item.tool,
        session_id=item.session_id,
        title=title,
        cwd=item.cwd,
        updated=item.updated,
        created=item.created,
        preview=item.preview[:PROMPT_LABEL_CHARS],
        named=item.named,
        storage=item.storage,
        source=item.source,
        auxiliary=auxiliary,
        origin=origin,
        resume_id=item.resume_id or item.session_id,
        parent_id=item.parent_id,
        original_title=title,
        original_named=item.named,
        provider_title=title,
        message_count=item.message_count,
        compressed=item.compressed,
        agent_nickname=item.agent_nickname,
        turn_count=item.turn_count,
        compaction_count=item.compaction_count,
        prompt_count=item.prompt_count,
    )


def reconcile_evidence(sessions: list[Session], context: HarnessContext) -> None:
    """Resolve candidate IDs against discovered rows or verified native existence."""
    by_key = {(item.tool, item.session_id): item for item in sessions}
    by_id: dict[str, list[Session]] = {}
    for item in sessions:
        by_id.setdefault(item.session_id, []).append(item)
    by_folded_id: dict[str, list[Session]] = {}
    for item in sessions:
        by_folded_id.setdefault(item.session_id.casefold(), []).append(item)
    for key in context.origin_hints:
        target = by_key.get(key)
        if target is not None and target.source is SourceKind.NON_INTERACTIVE:
            target.origin = "cross"
    locate_cache: dict[tuple[str, str], bool] = {}
    probes = 0
    probe_limit_reported = False
    incomplete_publishers: list[str] = []

    def evidence_rank(
        entry: tuple[tuple[str, str], tuple[list[str], bool]],
    ) -> tuple[bool, float, str, str]:
        publisher = by_key.get(entry[0])
        tool, session_id = entry[0]
        return (
            publisher is None,
            -(publisher.updated if publisher is not None else 0),
            tool,
            session_id,
        )

    for (publisher_tool, publisher_id), (tokens, truncated) in sorted(
        context.evidence.items(), key=evidence_rank
    ):
        publisher = by_key.get((publisher_tool, publisher_id))
        if publisher_tool not in REGISTRY:
            record_warning(
                f"ID evidence came from unavailable harness {publisher_tool}:{publisher_id}; "
                "ignored"
            )
            continue
        if truncated:
            incomplete_publishers.append(f"{publisher_tool}:{publisher_id}")
        for token in tokens:
            # Native writers always mint a fresh target id. An own-id token is
            # therefore transcript metadata, not evidence that an unrelated
            # harness with the same namespaced id is a causal counterpart.
            if token.casefold() == publisher_id.casefold():
                continue
            discovered = [item for item in by_id.get(token, []) if item.tool != publisher_tool]
            if not discovered:
                raw = token.encode("ascii", errors="ignore")
                discovered = [
                    item
                    for item in by_folded_id.get(token.casefold(), [])
                    if item.tool != publisher_tool
                    and any(
                        pattern.flags & re.I and pattern.fullmatch(raw)
                        for pattern in REGISTRY.get(item.tool).id_patterns
                    )
                ]
            # Transcript text is only a heuristic counterpart signal.  Keep
            # legacy bridge discovery for writer-created/imported artifacts,
            # but never let text alone join two human/agent sessions.
            if (
                discovered
                and not (publisher is not None and publisher.source is SourceKind.NON_INTERACTIVE)
                and not any(item.source is SourceKind.NON_INTERACTIVE for item in discovered)
            ):
                continue
            if not discovered and (
                publisher is None or publisher.source is not SourceKind.NON_INTERACTIVE
            ):
                continue
            resolved: list[tuple[str, str, Session | None]] = [
                (item.tool, item.session_id, item) for item in discovered
            ]
            if not resolved:
                raw = token.encode("ascii", errors="ignore")
                for adapter in REGISTRY.adapters():
                    if adapter.name == publisher_tool or not any(
                        pattern.fullmatch(raw) for pattern in adapter.id_patterns
                    ):
                        continue
                    resolver = adapter.resolve
                    if isinstance(resolver, Unsupported):
                        continue
                    cache_key = (adapter.name, token)
                    if cache_key not in locate_cache:
                        indexed = context.native_refs.get(cache_key)
                        if indexed:
                            locate_cache[cache_key] = True
                        elif adapter.name in context.complete_native_indexes:
                            locate_cache[cache_key] = False
                        elif probes >= MAX_EXISTENCE_PROBES_PER_PASS:
                            if not probe_limit_reported:
                                record_warning(
                                    "native existence probes were capped for this discovery "
                                    "pass; some positive counterpart lookups were skipped"
                                )
                                probe_limit_reported = True
                            continue
                        else:
                            probes += 1
                            try:
                                locate_cache[cache_key] = resolver(token) is not None
                            except OSError:
                                locate_cache[cache_key] = False
                    exists = locate_cache[cache_key]
                    if exists:
                        resolved.append((adapter.name, token, by_key.get((adapter.name, token))))
            # An existence probe has no discovered target row to establish
            # the bridge-artifact side, so only a non-interactive publisher
            # may create this legacy mapping.
            if not resolved or (
                not discovered
                and (publisher is None or publisher.source is not SourceKind.NON_INTERACTIVE)
            ):
                continue
            identities = {(tool, session_id) for tool, session_id, _ in resolved}
            if len(identities) != 1:
                continue
            identity = next(iter(identities))
            target_tool, target_id = identity
            target = next(
                (item for tool, session_id, item in resolved if (tool, session_id) == identity),
                None,
            )
            if publisher is not None:
                publisher.launch_targets.setdefault(target_tool, target_id)
            if target is not None:
                if target.source is SourceKind.NON_INTERACTIVE:
                    target.origin = "cross"
                if publisher is not None:
                    target.launch_targets.setdefault(publisher_tool, publisher.session_id)
    if incomplete_publishers:
        examples = ", ".join(incomplete_publishers[:3])
        remainder = len(incomplete_publishers) - 3
        if remainder > 0:
            examples += f", and {remainder} more"
        record_warning(
            f"ID evidence was truncated or incomplete for {len(incomplete_publishers)} "
            f"session(s) ({examples}); negative counterpart conclusions were suppressed"
        )


def collect_scratch_origin_hints(sessions: list[Session], context: HarnessContext) -> None:
    """Match non-interactive cwd evidence against each publisher's declared scratch shape."""
    for publisher in REGISTRY.adapters():
        if not publisher.scratch_patterns:
            continue
        for item in sessions:
            if item.tool == publisher.name or item.source is not SourceKind.NON_INTERACTIVE:
                continue
            if any(pattern.search(item.cwd) for pattern in publisher.scratch_patterns):
                context.mark_cross_origin(item.tool, item.session_id, publisher.name)


def dedupe_sessions(sessions: Iterable[Session]) -> list[Session]:
    """Prefer the newest duplicate while retaining equal IDs from different harnesses."""
    unique: dict[tuple[str, str], Session] = {}
    for item in sessions:
        key = (item.tool, item.session_id)
        current = unique.get(key)
        item_rank = (item.updated, item.created, item.storage, item.title, item.cwd)
        current_rank = (
            (current.updated, current.created, current.storage, current.title, current.cwd)
            if current is not None
            else None
        )
        if current_rank is None or item_rank > current_rank:
            unique[key] = item
    return list(unique.values())


def load_sessions(
    use_cache: bool = True,
    state: UserState | None = None,
    config: LaunchConfig | None = None,
) -> list[Session]:
    clear_warnings()
    with trace_stage("discovery.provider_commands"):
        commands = (
            {name: tuple(config.provider_command(name)) for name in REGISTRY.names()}
            if config is not None
            else None
        )
    with trace_stage("discovery.context"):
        context = HarnessContext.create(use_cache=use_cache, provider_commands=commands)
    sessions: list[Session] = []
    for adapter in REGISTRY.adapters():
        discover = adapter.discover
        if isinstance(discover, Unsupported):
            continue
        try:
            with trace_stage(f"discovery.provider.{adapter.name}"):
                native_rows = list(discover(context, use_cache=use_cache))
        except OSError as error:
            record_warning(f"could not discover {adapter.label} sessions: {error}")
            continue
        for native in native_rows:
            if native.tool != adapter.name:
                record_warning(
                    f"{adapter.label} discovery returned a foreign {native.tool!r} row; ignored"
                )
                continue
            if native.source not in adapter.source_kinds:
                record_warning(
                    f"{adapter.label} discovery returned undeclared source {native.source.value!r}; "
                    "ignored"
                )
                continue
            sessions.append(session_from_native(native))
    with trace_stage("discovery.deduplicate"):
        result = dedupe_sessions(sessions)
    with trace_stage("discovery.origin_hints"):
        collect_scratch_origin_hints(result, context)
    with trace_stage("discovery.reconcile"):
        reconcile_evidence(result, context)
    if state is not None:
        with trace_stage("discovery.apply_state"):
            state.apply(result)
    with trace_stage("discovery.liveness"):
        detect_open_sessions(result, context=context)
    return result


def _catalog_signature() -> list[dict[str, Any]]:
    return [
        {"name": adapter.name, "order": adapter.order, "home": str(adapter.home)}
        for adapter in REGISTRY.adapters()
    ]


_SESSION_FIELDS = tuple(
    field.name
    for field in fields(Session)
    if field.name not in {"slug", "handle", "project_handle", "session_role"}
)
# Fields a catalog row leaves out when they only repeat the title.
_TITLE_COPIES = ("original_title", "provider_title")


def save_session_catalog(sessions: Iterable[Session], path: Path = CATALOG_CACHE_FILE) -> None:
    """Persist a safe first-paint catalog; live and utility-owned state is recomputed.

    Which copy of a conversation is current is kept, so the first paint groups
    copies as the last refresh did without reading their transcripts.
    """
    rows: list[dict[str, Any]] = []
    names = _SESSION_FIELDS
    for item in sessions:
        # A shallow copy is enough: the rows are only serialised, never changed.
        payload = {name: getattr(item, name) for name in names}
        payload.update(
            renamed=False,
            hidden=False,
            launch_tool="",
            is_open=False,
            open_pid=0,
        )
        for name in _TITLE_COPIES:
            if payload[name] == payload["title"]:
                del payload[name]
        rows.append(payload)
    document = {
        "version": CATALOG_CACHE_VERSION,
        "registry": _catalog_signature(),
        "sessions": rows,
    }
    try:
        fastjson.write_atomic(path, document)
    except OSError:
        pass


def load_session_catalog(
    state: UserState | None = None,
    path: Path = CATALOG_CACHE_FILE,
) -> list[Session]:
    """Load the last complete catalog without touching any provider-owned storage."""
    if path == CATALOG_CACHE_FILE and not path.exists():
        path = LEGACY_CATALOG_FILE
    try:
        document = fastjson.read(path)
    except (OSError, ValueError):
        return []
    if (
        not isinstance(document, dict)
        or document.get("version") not in (1, CATALOG_CACHE_VERSION)
        or document.get("registry") != _catalog_signature()
        or not isinstance(document.get("sessions"), list)
    ):
        return []
    field_names = {field.name for field in fields(Session)}
    titles_once = document["version"] == CATALOG_CACHE_VERSION
    migratable_fields = {
        "compressed",
        "turn_count",
        "compaction_count",
        "prompt_count",
        "conversation_blocker",
        "provider_title",
        "slug",
        "handle",
        "project_handle",
        "session_role",
    }
    result: list[Session] = []
    for payload in document["sessions"][:100_000]:
        if not isinstance(payload, dict):
            continue
        if titles_once:
            for name in _TITLE_COPIES:
                if name not in payload:
                    payload[name] = payload.get("title", "")
        keys = set(payload)
        missing = field_names - keys
        if keys - field_names or missing - migratable_fields:
            continue
        if missing:
            message_count = payload.get("message_count")
            if not isinstance(message_count, int) or isinstance(message_count, bool):
                continue
            defaults = {
                "compressed": False,
                "turn_count": message_count,
                "compaction_count": 0,
                "prompt_count": message_count,
                "conversation_blocker": "",
                "provider_title": "",
                "slug": "",
                "handle": "",
                "project_handle": "",
                "session_role": "",
            }
            payload = {**payload, **{name: defaults[name] for name in missing}}
        try:
            item = Session(**payload)
        except (TypeError, ValueError):
            continue
        if item.tool in REGISTRY:
            item.is_open = False
            item.open_pid = 0
            result.append(item)
    result = dedupe_sessions(result)
    if state is not None:
        # A catalog from before copy status was saved has none to keep.
        state.apply(result, check_copies=not titles_once)
    return result


def upgrade_native_storage(
    session: Session,
    config: LaunchConfig,
    state: UserState | None = None,
) -> tuple[str, ...]:
    """Let a harness bring its own stored session up to date before resuming it.

    A harness can change how it stores a conversation, leaving older sessions
    readable but missing newer abilities.  Only the recording harness knows
    that, so this asks it, and only when the resume is native: a copy opened
    elsewhere is that harness's own new session.  Upgrading can rewrite the
    stored history, so every conversation position recorded against this
    session is handed over and replaced by the harness's translation.
    """
    tool = active_launch_tool(session)
    if tool != session.tool or session.resume_target != session.session_id:
        # A row resumed through another thread (a subagent's parent) is not
        # the storage this row describes; that thread upgrades when opened.
        return ()
    try:
        adapter = REGISTRY.get(tool)
    except KeyError:
        return ()
    hook = adapter.upgrade_storage
    if isinstance(hook, Unsupported):
        return ()
    tracked: dict[str, dict[str, Any]] = {}
    if state is not None:
        for conversation_id, conversation in state.conversations.items():
            member = conversation.get("members", {}).get(session.key)
            if isinstance(member, dict):
                tracked[conversation_id] = member

    def report(message: str) -> None:
        print(f"sessions: {message}…", file=sys.stderr, flush=True)

    try:
        result = hook(
            session_id=session.session_id,
            storage=session.storage,
            command=tuple(config.provider_command(tool)),
            report=report,
            checkpoints={
                conversation_id: member.get(
                    "protected_checkpoint", member.get("checkpoint", member.get("cursor"))
                )
                for conversation_id, member in tracked.items()
            },
        )
    except (BridgeError, OSError, ValueError) as error:
        return (f"could not update {adapter.label} storage: {error}",)
    relocated = False
    for conversation_id, checkpoint in result.checkpoints.items():
        member = tracked.get(conversation_id)
        if member is not None:
            member["checkpoint"] = checkpoint
            member["cursor"] = checkpoint
            relocated = True
    if relocated and state is not None:
        state.save()
    return tuple(str(notice) for notice in result.notices if str(notice).strip())


from .folder_trust import trust_launch  # noqa: E402


def which_with_retry(name: str, *, wait: float = 15.0, step: float = 0.5) -> str | None:
    """shutil.which, retried briefly: a harness's npm or native auto-update can
    remove its launcher for a few seconds, which fails launches that coincide."""
    found = shutil.which(name)
    deadline = time.monotonic() + wait
    while found is None and time.monotonic() < deadline:
        time.sleep(step)
        found = shutil.which(name)
    return found


def record_launch(
    session: Session,
    argv: Iterable[str],
    executable: str = "",
    *,
    path: Path | None = None,
) -> None:
    """Append what this launch asked a harness to reopen.

    Every harness resolves the id it is handed through its own index, so when
    the wrong conversation appears there is otherwise nothing that records
    which one was requested.  Logging is best effort: a launch never fails
    because its own audit trail could not be written.
    """
    from .session_rules import redacted_command

    path = LAUNCH_LOG_FILE if path is None else path
    tool = active_launch_tool(session)
    entry = {
        "at": dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z"),
        "tool": tool,
        "selected_id": session.session_id,
        "resume_target": session.resume_target,
        "title": display_title(session),
        "cwd": strip_extended_prefix(session.cwd),
        "storage": strip_extended_prefix(session.storage),
        "executable": executable,
        "argv": redacted_command(list(argv)),
    }
    line = json.dumps(entry, ensure_ascii=False, separators=(",", ":"))
    try:
        from .cuebook import events as _cue

        _cue.launch(session, tool, entry["cwd"], time.time())
    except Exception:
        pass
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            kept = [row for row in path.read_text(encoding="utf-8").splitlines() if row.strip()]
        except (OSError, UnicodeError):
            kept = []
        kept = kept[-(LAUNCH_LOG_ENTRIES - 1) :] if LAUNCH_LOG_ENTRIES > 1 else []
        path.write_text("\n".join([*kept, line]) + "\n", encoding="utf-8")
        try:
            path.chmod(0o600)
        except OSError:
            pass
    except (OSError, UnicodeError):
        pass


def read_launch_log(limit: int = 20, path: Path | None = None) -> list[dict[str, Any]]:
    """Return the most recent launch records, newest last, ignoring damaged lines."""
    path = LAUNCH_LOG_FILE if path is None else path
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return []
    entries: list[dict[str, Any]] = []
    for row in lines:
        if not row.strip():
            continue
        try:
            parsed = json.loads(row)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            entries.append(parsed)
    return entries[-limit:] if limit > 0 else entries


def launch_log_output(entries: list[dict[str, Any]]) -> None:
    """Print the launch history that shows which id each resume actually asked for."""
    if not entries:
        print(f"sessions: no launches recorded yet in {LAUNCH_LOG_FILE}")
        return
    for entry in entries:
        selected = str(entry.get("selected_id", ""))
        target = str(entry.get("resume_target", ""))
        redirect = f" → {target}" if target and target != selected else ""
        print(f"{entry.get('at', '')}  {tool_label(str(entry.get('tool', '')))}")
        print(f"  chose     {selected}{redirect}  {entry.get('title', '')}")
        print(f"  directory {entry.get('cwd', '')}")
        argv = entry.get("argv")
        if isinstance(argv, list):
            print(f"  ran       {subprocess.list2cmdline([str(part) for part in argv])}")


# Refreshes whose results are out but whose catalog may still be being written.
_SAVING: set["SessionRefresh"] = set()


def finish_catalog_saves(timeout: float = 10.0) -> None:
    """Let a refresh that already has its result finish writing the catalog.

    One still discovering is left behind: waiting for it would make quitting slow.
    """
    for refresh in list(_SAVING):
        refresh.wait_saved(timeout)


class SessionRefresh:
    """One background provider refresh with a pollable, single-consumer result."""

    def __init__(
        self,
        *,
        use_cache: bool,
        state: UserState,
        config: LaunchConfig,
        catalog_path: Path = CATALOG_CACHE_FILE,
        stop_detached: bool = False,
        tidy: bool = False,
    ) -> None:
        self._stop_detached = stop_detached
        self._cleanup = True
        self._tidy = tidy
        self._use_cache = use_cache
        self._state = state
        self._config = config
        self._catalog_path = catalog_path
        self._done = threading.Event()
        self._saved = threading.Event()
        self._taken = False
        self._sessions: list[Session] | None = None
        self._warnings: tuple[str, ...] = ()
        self._error = ""
        self._thread = threading.Thread(
            target=self._run,
            name="ai-sessions-refresh",
            daemon=True,
        )
        self._thread.start()

    def _run(self) -> None:
        if self._tidy:
            from .housekeeping import remove_obsolete_caches, sweep_temporary_files

            try:
                sweep_temporary_files((APP_CACHE_DIR, STATE_FILE.parent))
                remove_obsolete_caches(APP_CACHE_DIR)
            except Exception:
                pass
        try:
            sessions = load_sessions(
                use_cache=self._use_cache,
                state=self._state,
                config=self._config,
            )
            notes = list(load_warnings())
            if self._stop_detached and self._cleanup:
                from .detached import cleanup_note, stop_detached

                if note := cleanup_note(*stop_detached(sessions)):
                    notes.insert(0, note)
            self._sessions = sessions
            self._warnings = tuple(notes)
        except Exception as error:
            self._error = f"refresh failed: {error}"
            self._done.set()
            self._saved.set()
            return
        # The browser can use the result while the catalog for the next start is
        # written; writing it took half a second of the wait.
        _SAVING.add(self)
        self._done.set()
        try:
            save_session_catalog(sessions, self._catalog_path)
            if self._tidy and self._state is not None:
                self._state.tidy_checkpoints()
        except Exception:
            pass
        finally:
            self._saved.set()
            _SAVING.discard(self)

    def ready(self) -> bool:
        return self._done.is_set()

    def wait_saved(self, timeout: float | None = None) -> bool:
        return self._saved.wait(timeout)

    def outlive_browser(self) -> None:
        """Let a launch go ahead while this refresh finishes behind it.

        Its result then only updates the catalog for the next start.  Stopping
        sessions that lost their terminal is left to that start too: by the time
        this refresh would get there, its view of the processes is old.
        """
        self._cleanup = False

    def wait(self) -> None:
        self._saved.wait()

    def take(self, *, wait: bool = False) -> tuple[list[Session] | None, tuple[str, ...], str]:
        if wait:
            self._done.wait()
        if not self._done.is_set() or self._taken:
            return None, (), ""
        self._taken = True
        return self._sessions, self._warnings, self._error


def detect_open_sessions(
    sessions: Iterable[Session], *, context: HarnessContext | None = None
) -> bool:
    """Fan one shared host snapshot through registered adapter liveness hooks.

    Returns False when part of the answer could not be established.
    """
    session_list = list(sessions)
    for item in session_list:
        item.is_open = False
        item.open_pid = 0
    pending: list[tuple[HarnessAdapter, list[Session]]] = []
    for adapter in REGISTRY.adapters():
        if isinstance(adapter.inspect_liveness, Unsupported):
            continue
        own = [
            item
            for item in session_list
            if item.tool == adapter.name and item.source in adapter.liveness_source_kinds
        ]
        if own:
            pending.append((adapter, own))
    if not pending:
        return True
    shared = context or HarnessContext.create()
    with trace_stage("liveness.process_snapshot"):
        populate_liveness_context(shared)
    snapshot = immutable_liveness_context(shared)
    live_pids = {process.pid for process in snapshot.process_snapshot}
    complete = bool(live_pids)
    for adapter, own in pending:
        hook = adapter.inspect_liveness
        assert not isinstance(hook, Unsupported)
        views = tuple(LivenessSession(item.session_id, item.source, item.storage) for item in own)
        try:
            with trace_stage(f"liveness.provider.{adapter.name}"):
                detected = hook(snapshot, adapter.home, views)
            if not isinstance(detected, Mapping):
                raise TypeError("liveness hook did not return a mapping")
            pairs = tuple(detected.items())
        except Exception as error:
            record_warning(f"could not inspect {adapter.label} liveness: {error}")
            complete = False
            continue
        by_id = {item.session_id: item for item in own}
        for session_id, pid in pairs:
            item = by_id.get(session_id) if isinstance(session_id, str) else None
            if (
                item is None
                or item.source not in adapter.liveness_source_kinds
                or not isinstance(pid, int)
                or isinstance(pid, bool)
                or pid <= 0
                or pid not in live_pids
            ):
                continue
            item.is_open = True
            item.open_pid = pid
    return complete


def process_environment(pid: int) -> dict[str, str]:
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return {}
    result: dict[str, str] = {}
    for entry in raw.split(b"\0"):
        if b"=" not in entry:
            continue
        key, value = entry.split(b"=", 1)
        result[key.decode("utf-8", "replace")] = value.decode("utf-8", "replace")
    return result


def process_parent(pid: int) -> int:
    try:
        value = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        fields = value[value.rfind(")") + 2 :].split()
        return int(fields[1])
    except (OSError, ValueError, IndexError):
        return 0


def process_state(pid: int) -> str:
    if IS_WINDOWS:
        return ""
    try:
        value = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        fields = value[value.rfind(")") + 2 :].split()
        return fields[0]
    except (OSError, IndexError):
        return ""


def process_ancestry(pid: int) -> list[int]:
    result: list[int] = []
    seen: set[int] = set()
    while pid > 1 and pid not in seen:
        seen.add(pid)
        result.append(pid)
        pid = process_parent(pid)
    return result


def run_capture(
    argv: list[str], env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            argv,
            env=env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None


# Terminals that can run a command, in the order they are probed.  kitty is
# first because the bundled launcher uses it, and its --class/--title shape is
# what window-position restorers key off, so a respawned window lands where the
# user left it.
TERMINAL_PROBES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "kitty",
        (
            "--detach",
            "--class",
            "kitty-tmux-{session}",
            "--title",
            "tmux:{session}",
            "--",
            "bash",
            "-lc",
            "{script}",
        ),
    ),
    ("wezterm", ("start", "--", "bash", "-lc", "{script}")),
    ("ghostty", ("-e", "bash", "-lc", "{script}")),
    ("alacritty", ("-T", "tmux:{session}", "-e", "bash", "-lc", "{script}")),
    ("gnome-terminal", ("--title", "tmux:{session}", "--", "bash", "-lc", "{script}")),
    ("konsole", ("-e", "bash", "-lc", "{script}")),
    ("xterm", ("-T", "tmux:{session}", "-e", "bash", "-lc", "{script}")),
)


def tmux_attach_command(session: str, window_id: str, pane_id: str) -> str:
    """A shell command attaching to a session with the right pane selected.

    Selection travels with the attach rather than preceding it, so nothing
    else can move the session between the two steps.
    """
    parts = ["tmux", "attach-session", "-t", shlex.quote(session)]
    if window_id:
        parts += ["\\;", "select-window", "-t", shlex.quote(window_id)]
    if pane_id:
        parts += ["\\;", "select-pane", "-t", shlex.quote(pane_id)]
    return " ".join(parts)


def terminal_argv(
    config: LaunchConfig | None, session: str, window_id: str, pane_id: str
) -> list[str]:
    """Resolve the terminal to spawn: configured, then $TERMINAL, then probed."""
    script = tmux_attach_command(session, window_id, pane_id)
    fields = {"session": session, "window": window_id, "pane": pane_id, "script": script}

    def expand(template: Iterable[str]) -> list[str]:
        rendered: list[str] = []
        for argument in template:
            for key, value in fields.items():
                argument = argument.replace("{" + key + "}", value)
            rendered.append(argument)
        return rendered

    configured = list(config.terminal_command) if config and config.terminal_command else []
    if configured:
        # A configured command may name the session itself rather than take
        # the prepared script, so only append one when it asked for neither.
        if not any("{script}" in argument for argument in configured):
            configured = configured + ["bash", "-lc", script]
        return expand(configured)
    preferred = os.environ.get("TERMINAL", "").strip()
    if preferred and shutil.which(preferred):
        return expand([preferred, "-e", "bash", "-lc", "{script}"])
    for name, template in TERMINAL_PROBES:
        if shutil.which(name):
            return expand([name, *template])
    return []


def spawn_terminal(argv: list[str], env: dict[str, str]) -> bool:
    """Start a terminal detached from this process and from the curses screen."""
    try:
        subprocess.Popen(  # noqa: S603
            argv,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except (OSError, ValueError):
        return False
    return True


def focus_open_session(item: Session, config: LaunchConfig | None = None) -> tuple[bool, str]:
    """Select an open session's tmux pane and raise its desktop terminal."""
    if IS_WINDOWS:
        from .platforms.windows import process_exists

        if not item.is_open or not item.open_pid or not process_exists(item.open_pid):
            return False, "That session is no longer open. Press Ctrl-R to refresh."
        return False, (
            f"Already open in Windows Terminal (PID {item.open_pid}); "
            "exact tab focusing is not supported."
        )
    if not item.is_open or not item.open_pid or not process_start_token(item.open_pid):
        return False, "That session is no longer open. Press Ctrl-R to refresh."

    process_env = process_environment(item.open_pid)
    pane_id = process_env.get("TMUX_PANE", "")
    tmux_session = ""
    tmux_window = ""
    window_id = ""
    roots: list[int] = []
    # How many clients tmux reports on this session, and whether it answered
    # at all.  Spawning a second client on a session that already has one
    # leaves two windows fighting over one pane, and tmux sizes to the
    # smallest, so the difference between "none attached" and "attached but
    # unreachable" decides whether recovery is safe.
    attached = 0
    clients_known = False

    if pane_id:
        info = run_capture(
            [
                "tmux",
                "display-message",
                "-p",
                "-t",
                pane_id,
                "#{session_name}\t#{window_id}\t#{window_index}\t#{pane_id}",
            ]
        )
        if not info or info.returncode != 0 or not info.stdout.strip():
            return False, f"Session is open, but tmux pane {pane_id} could not be located."
        fields = info.stdout.strip().split("\t")
        if len(fields) < 4:
            return (
                False,
                f"Session is open, but tmux returned incomplete pane metadata for {pane_id}.",
            )
        tmux_session, window_id, tmux_window, pane_id = fields[:4]
        selected_window = run_capture(["tmux", "select-window", "-t", window_id])
        selected_pane = run_capture(["tmux", "select-pane", "-t", pane_id])
        if (
            not selected_window
            or selected_window.returncode != 0
            or not selected_pane
            or selected_pane.returncode != 0
        ):
            return False, f"Could not select tmux target {tmux_session}:{tmux_window}.{pane_id}."

        clients = run_capture(["tmux", "list-clients", "-F", "#{client_session}\t#{client_pid}"])
        if clients and clients.returncode == 0:
            clients_known = True
            for line in clients.stdout.splitlines():
                parts = line.split("\t", 1)
                if len(parts) == 2 and parts[0] == tmux_session:
                    attached += 1
                    try:
                        roots.append(int(parts[1]))
                    except ValueError:
                        pass
    if not roots:
        roots.append(item.open_pid)

    # Match an ancestor process to _NET_WM_PID. This avoids guessing from a
    # title and works for Kitty, GNOME Terminal, and other EWMH terminals.
    ancestors: list[int] = []
    for root in roots:
        for pid in process_ancestry(root):
            if pid not in ancestors:
                ancestors.append(pid)
    displays: list[str] = []
    for pid in ancestors:
        display = process_environment(pid).get("DISPLAY", "")
        if display and display not in displays:
            displays.append(display)
    fallback_display = process_env.get("DISPLAY", "")
    if fallback_display and fallback_display not in displays:
        displays.append(fallback_display)

    for display in displays:
        desktop_env = dict(os.environ)
        desktop_env["DISPLAY"] = display
        windows = run_capture(["wmctrl", "-lpGx"], env=desktop_env)
        if not windows or windows.returncode != 0:
            continue
        candidates: list[str] = []
        title_fallback: list[str] = []
        for line in windows.stdout.splitlines():
            parts = line.split(None, 8)
            if len(parts) < 3:
                continue
            try:
                owner_pid = int(parts[2])
            except ValueError:
                continue
            if owner_pid in ancestors:
                candidates.append(parts[0])
            elif (
                attached and tmux_session and len(parts) > 8 and parts[8] == f"tmux:{tmux_session}"
            ):
                # The title is a launcher convention, not a tmux fact: it is
                # fixed at launch and survives switch-client, so it is only
                # worth trusting as a last resort while a client really is on
                # this session.  Equality on the title field keeps session 2
                # from matching a window titled tmux:21.
                title_fallback.append(parts[0])
        for desktop_window in candidates + title_fallback:
            focused = run_capture(["wmctrl", "-i", "-a", desktop_window], env=desktop_env)
            if focused and focused.returncode == 0:
                # wmctrl activation is asynchronous under Mutter. xdotool's
                # --sync makes Enter feel immediate when it is available.
                run_capture(
                    ["xdotool", "windowactivate", "--sync", desktop_window],
                    env=desktop_env,
                )
                location = (
                    f"tmux {tmux_session}:{tmux_window} pane {pane_id}"
                    if tmux_session
                    else f"terminal process {item.open_pid}"
                )
                if process_state(item.open_pid) in ("T", "t"):
                    note = (
                        f"AI Sessions: {display_title(item)} is suspended in {location}; "
                        "quit the current foreground program to Bash, run `jobs -l`, "
                        "then use `fg %N` with the listed job number."
                    )
                    if pane_id:
                        run_capture(["tmux", "display-message", "-t", pane_id, note])
                    return True, (
                        f"Focused {location}; suspended—quit its foreground program, "
                        "then run `jobs -l` and `fg %N` in that pane's Bash shell."
                    )
                return True, f"Focused {location}."

    if tmux_session:
        manual = f"tmux attach-session -t {shlex.quote(tmux_session)}"
        if clients_known and not attached:
            # Nothing is displaying this session: the terminal died while the
            # server, the shells and the harness kept running.  This is the
            # recoverable case, and the only one where opening a client is
            # safe -- a second client on an already-attached session leaves
            # two windows fighting over one pane.
            display = displays[0] if displays else os.environ.get("DISPLAY", "")
            if not display:
                return False, (
                    f"tmux {tmux_session}:{tmux_window} is alive with no terminal attached, "
                    f"and there is no display to open one on. Run:  {manual}"
                )
            argv = terminal_argv(config, tmux_session, window_id, pane_id)
            if not argv:
                return False, (
                    f"tmux {tmux_session}:{tmux_window} is alive with no terminal attached, "
                    "and no terminal emulator was found to open one. Set [terminal] command "
                    f"in {CONFIG_FILE}, or run:  {manual}"
                )
            desktop_env = dict(os.environ)
            desktop_env["DISPLAY"] = display
            if spawn_terminal(argv, desktop_env):
                return True, (
                    f"tmux {tmux_session}:{tmux_window} had no terminal attached; "
                    f"opened {Path(argv[0]).name} on it."
                )
            return False, (
                f"tmux {tmux_session}:{tmux_window} is alive with no terminal attached, "
                f"and {Path(argv[0]).name} could not be started. Run:  {manual}"
            )
        return (
            False,
            f"Selected tmux {tmux_session}:{tmux_window} pane {pane_id}. A terminal is attached "
            f"to it but its window could not be raised, so no second one was opened — it may be "
            f"on another display, on Wayland, or remote. Switch to it, or run:  {manual}",
        )
    return False, (
        f"The session is open in terminal process {item.open_pid}, but its desktop window "
        "could not be identified and it is not in tmux, so there is nothing to reattach to."
    )


def query_words(query: str) -> tuple[str, ...]:
    return tuple(word for word in query.casefold().split() if word)


def query_match(
    session: Session, query: str, words: tuple[str, ...] | None = None
) -> tuple[bool, int]:
    if words is None:
        words = query_words(query)
    if not words:
        return True, 0
    haystack, title, cwd = search_fields(session)
    score = 0
    for word in words:
        if word.startswith("tool:"):
            wanted = word[5:]
            if wanted and not session.tool.startswith(wanted):
                return False, 0
            score += 25
            continue
        if word.startswith("dir:"):
            wanted = word[4:]
            if wanted and wanted not in cwd:
                return False, 0
            score += 15
            continue
        if word.startswith("name:"):
            wanted = word[5:]
            if wanted and wanted not in title:
                return False, 0
            score += 20
            continue
        if word.startswith("origin:"):
            wanted = word[7:]
            if wanted and not session.origin.startswith(wanted):
                return False, 0
            score += 20
            continue
        if word.startswith("launch:"):
            wanted = word[7:]
            if wanted and not any(
                item.startswith(wanted) for item in available_launch_tools(session)
            ):
                return False, 0
            score += 20
            continue
        if word.startswith("harness:"):
            wanted = word[8:]
            if wanted and not any(
                item.startswith(wanted) for item in available_launch_tools(session)
            ):
                return False, 0
            score += 20
            continue
        if word in ("hidden:true", "is:hidden"):
            if not session.hidden:
                return False, 0
            score += 10
            continue
        if word in ("hidden:false", "is:visible"):
            if session.hidden:
                return False, 0
            score += 10
            continue
        if word in ("open:true", "is:open"):
            if not session.is_open:
                return False, 0
            score += 25
            continue
        if word in ("open:false", "is:closed"):
            if session.is_open:
                return False, 0
            score += 10
            continue
        if word not in haystack:
            return False, 0
        if title.startswith(word):
            score += 30
        elif word in title:
            score += 20
        elif word in cwd:
            score += 10
        else:
            score += 3
    return True, score


def compression_matches(item: Session, compression: str) -> bool:
    return compression == "both" or item.compressed == (compression == "compressed")


def filtered_sessions(
    sessions: Iterable[Session],
    tool: str = "all",
    tools: Iterable[str] | None = None,
    directory: str = "",
    query: str = "",
    origin: str = "human",
    visibility: str = "visible",
    include_auxiliary: bool | None = None,
    sort_mode: str = "recent",
    compression: str = "both",
) -> list[Session]:
    # Backward compatibility for scripts written against v1.
    if include_auxiliary:
        origin = "all"
    words = query_words(query)
    matches: list[tuple[int, Session]] = []
    for item in sessions:
        if origin != "all" and item.origin != origin:
            continue
        if visibility == "visible" and item.hidden:
            continue
        if visibility == "hidden" and not item.hidden:
            continue
        if not compression_matches(item, compression):
            continue
        if tools is not None:
            if item.tool not in tools:
                continue
        elif tool != "all" and item.tool != tool:
            continue
        if directory and item.cwd != directory:
            continue
        matched, score = query_match(item, query, words)
        if matched:
            matches.append((score, item))
    if query:
        return [
            item
            for _, item in sorted(
                matches,
                key=lambda pair: (
                    -pair[0],
                    -pair[1].updated,
                    pair[1].tool,
                    pair[1].session_id,
                ),
            )
        ]
    if sort_mode == "title":
        return [
            item
            for _, item in sorted(
                matches,
                key=lambda pair: (
                    display_title(pair[1]).casefold(),
                    -pair[1].updated,
                    pair[1].tool,
                    pair[1].session_id,
                ),
            )
        ]
    if sort_mode == "directory":
        return [
            item
            for _, item in sorted(
                matches,
                key=lambda pair: (
                    pair[1].cwd.casefold(),
                    -pair[1].updated,
                    pair[1].tool,
                    pair[1].session_id,
                ),
            )
        ]
    if sort_mode == "messages":
        return [
            item
            for _, item in sorted(
                matches,
                key=lambda pair: (
                    -pair[1].message_count,
                    -pair[1].updated,
                    pair[1].tool,
                    pair[1].session_id,
                ),
            )
        ]
    if sort_mode == "open":
        return [
            item
            for _, item in sorted(
                matches,
                key=lambda pair: (
                    not pair[1].is_open,
                    -pair[1].updated,
                    pair[1].tool,
                    pair[1].session_id,
                ),
            )
        ]
    return [
        item
        for _, item in sorted(
            matches,
            key=lambda pair: (-pair[1].updated, pair[1].tool, pair[1].session_id),
        )
    ]


def relative_time(value: float) -> str:
    if not value:
        return "unknown"
    seconds = max(0, dt.datetime.now().timestamp() - value)
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{int(seconds // 60)}m ago"
    if seconds < 86_400:
        return f"{int(seconds // 3600)}h ago"
    if seconds < 604_800:
        return f"{int(seconds // 86_400)}d ago"
    date = dt.datetime.fromtimestamp(value)
    if date.year == dt.datetime.now().year:
        return date.strftime("%b %d")
    return date.strftime("%Y-%m-%d")


def updated_age(value: float, *, now: float | None = None) -> str:
    """Show enough precision to distinguish updates on the same day."""
    if not value:
        return "unknown"
    minutes = int(max(0, (dt.datetime.now().timestamp() if now is None else now) - value) // 60)
    if not minutes:
        return "just now"
    days, remainder = divmod(minutes, 1440)
    hours, minutes = divmod(remainder, 60)
    if days:
        return f"{days}d {hours}h {minutes}m"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def blocked_row_message(row: ViewRow) -> str:
    problem = row.representative.conversation_blocker
    if problem == "compressed":
        return "This session is compressed. Press Z to decompress it."
    if problem:
        return (
            f"Linked history validation blocked ({problem}); the transcript exists, "
            "but its latest copy cannot be verified. Enter to recover this copy; i for details."
        )
    if row.representative.diverged:
        return "Copies have separate histories. Expand this group to choose a native session."
    return "Expand this group and choose a native session first."


def exact_time(value: float) -> str:
    if not value:
        return "unknown"
    # ``%Z`` is platform- and locale-dependent; Windows can emit a long name
    # such as "Coordinated Universal Time".  A numeric offset stays compact
    # and unambiguous on every supported platform.
    return dt.datetime.fromtimestamp(value).astimezone().strftime("%Y-%m-%d %H:%M %z")


def ellipsize(value: str, width: int) -> str:
    value = normalize_space(value)
    if width <= 0:
        return ""
    if len(value) <= width:
        return value
    if width == 1:
        return "…"
    return value[: width - 1] + "…"


def column_cell(value: str, width: int) -> str:
    """Render one exact-width table cell with a visible trailing gutter."""
    if width <= 0:
        return ""
    return ellipsize(value, max(0, width - 1)).ljust(width)


def row_handle(row: ViewRow) -> str:
    """Copies share their logical handle, including an unannotated representative."""
    return getattr(row.representative, "handle", "") or next(
        (getattr(item, "handle", "") for item in row.all_members if getattr(item, "handle", "")),
        "",
    )


def ellipsize_with_suffix(value: str, suffix: str, width: int) -> str:
    """Clip a title while keeping its collision suffix visible when space permits."""
    if not suffix:
        return ellipsize(value, width)
    if width <= len(suffix):
        if width <= 1:
            return ellipsize(suffix, width)
        # Collision ordinals live at the end; preserve that distinguishing
        # portion when an exceptionally narrow row cannot show the full date.
        return "…" + suffix[-(width - 1) :]
    separator = " "
    title_width = width - len(separator) - len(suffix)
    return ellipsize(value, title_width) + separator + suffix


def check_before_open(sessions: list[Session], chosen: Iterable[Session], state: UserState) -> bool:
    """Bring what opening ``chosen`` depends on up to date, without a full refresh.

    Opening needs to know which copy of the conversation is current and whether any
    of it is open somewhere.  Both are read here for these sessions alone, every copy
    in their conversations, and a supervisor's target.  Returns False when the
    saved list cannot answer (a copy it has never seen), so a full refresh is needed.
    """
    from .retention import sync_storage

    chosen = tuple(chosen)
    by_key = {item.key: item for item in sessions}
    involved = {item.key: item for item in chosen}
    records = {
        record for item in chosen for record in (item.supervises, item.supervised_by) if record
    }
    if records:
        for item in sessions:
            if item.supervises in records or item.supervised_by in records:
                involved[item.key] = item
    conversations: set[str] = set()
    with state.lock:
        for item in list(involved.values()):
            conversation_id = item.conversation_id or state.conversation_id_for(item)
            if not conversation_id:
                continue
            conversations.add(conversation_id)
            members = state.conversations.get(conversation_id, {}).get("members", {})
            for key, record in members.items():
                member = by_key.get(key)
                if member is not None:
                    involved[key] = member
                elif _recorded_copy_exists(record):
                    # A copy made after the list was saved; only a refresh knows it.
                    return False
    for item in involved.values():
        sync_storage(item)
    if conversations:
        state.check_conversations(conversations, sessions)
    detect_open_sessions(list(involved.values()))
    return True


# What a reread of a few sessions brings up to date.  How sessions relate to each
# other (origin, parent, conversation) needs every session, so it waits for the full
# refresh; the user's own names and choices are applied again afterwards.
_REREAD_FIELDS = (
    "title",
    "cwd",
    "updated",
    "created",
    "preview",
    "named",
    "storage",
    "compressed",
    "original_title",
    "original_named",
    "provider_title",
    "message_count",
    "turn_count",
    "compaction_count",
    "prompt_count",
    "agent_nickname",
)
# A search that matches more than this is left to the full refresh.
QUICK_REREAD_LIMIT = 300


@dataclass(slots=True)
class Reread:
    """Fresh details of a few sessions, made on another thread, applied on the UI's."""

    fields: dict[str, dict[str, Any]]
    open: dict[str, tuple[bool, int]]
    statuses: dict[str, dict[str, Any]]


def reread_sessions(
    targets: Sequence[Session], state: UserState, config: LaunchConfig | None = None
) -> Reread:
    """Reread ``targets`` from their harnesses without changing any of them."""
    commands = (
        {name: tuple(config.provider_command(name)) for name in REGISTRY.names()}
        if config is not None
        else None
    )
    context = HarnessContext.create(use_cache=True, provider_commands=commands)
    wanted = {item.key for item in targets}
    refs: dict[str, list[NativeRef]] = {}
    for item in targets:
        if item.storage:  # One with no file of its own waits for the full refresh.
            refs.setdefault(item.tool, []).append(NativeRef(item.session_id, item.storage))
    fields: dict[str, dict[str, Any]] = {}
    for adapter in REGISTRY.adapters():
        wanted_refs = refs.get(adapter.name)
        if not wanted_refs:
            continue
        try:
            if not isinstance(adapter.rediscover, Unsupported):
                natives = list(adapter.rediscover(context, wanted_refs))
            elif not isinstance(adapter.discover, Unsupported):
                natives = list(adapter.discover(context, use_cache=True))
            else:
                continue
        except Exception:
            continue
        for native in natives:
            if native.tool != adapter.name:
                continue
            session = session_from_native(native)
            if session.key in wanted:
                fields[session.key] = {name: getattr(session, name) for name in _REREAD_FIELDS}
    copies = [replace(item) for item in targets]
    for copy in copies:
        if copy.key in fields:
            for name, value in fields[copy.key].items():
                setattr(copy, name, value)
    detect_open_sessions(copies)
    conversations = {
        conversation_id
        for item in targets
        if (conversation_id := item.conversation_id or state.conversation_id_for(item))
    }
    return Reread(
        fields=fields,
        open={copy.key: (copy.is_open, copy.open_pid) for copy in copies},
        statuses=state.conversation_statuses(conversations),
    )


class QuickReread:
    """A reread of the rows a search matched, ready long before the full refresh."""

    def __init__(
        self, targets: Sequence[Session], state: UserState, config: LaunchConfig | None
    ) -> None:
        self._targets = tuple(targets)
        self._state = state
        self._config = config
        self._done = threading.Event()
        self._result: Reread | None = None
        self._thread = threading.Thread(target=self._run, name="ai-sessions-reread", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        try:
            self._result = reread_sessions(self._targets, self._state, self._config)
        except Exception:
            self._result = None
        finally:
            self._done.set()

    def ready(self) -> bool:
        return self._done.is_set()

    def result(self) -> Reread | None:
        return self._result


def remembered_session(entry: dict[str, Any], sessions: Iterable[Session]) -> Session | None:
    """Resolve terminal memory by harness and native ID, never by conversation head."""
    wanted = str(entry.get("session_id", ""))
    tool = str(entry.get("tool", ""))
    home = entry.get("home")
    if home:
        try:
            expected = REGISTRY.get(tool).home
            if os.path.normcase(os.path.abspath(home)) != os.path.normcase(
                os.path.abspath(expected)
            ):
                return None
        except (KeyError, TypeError, ValueError):
            return None
    matches = [
        item
        for item in sessions
        if (
            item.session_id == wanted
            or (item.supervises and wanted == f"supervisor-{item.supervises}")
        )
        and (not tool or item.tool == tool)
    ]
    return matches[0] if len(matches) == 1 else None


def reopen_from_catalog(state: UserState) -> tuple[Session, list[Session]] | None:
    """The session this tab last ran, found in the saved list instead of by a full scan.

    None when the tab ran nothing, the session is not in the list (one started
    since it was saved), or the list cannot vouch for it; the caller then scans.
    """
    from .detached import closed, interrupted, remembered, terminal_id, unique_pane_key

    terminal = terminal_id()
    if not terminal:
        return None
    recent = closed()
    records = {**remembered(), **recent}
    pane_key = unique_pane_key(terminal, records)
    entry = recent.get(pane_key)
    if entry is None:
        lost = interrupted()
        pane_key = unique_pane_key(terminal, {**records, **lost})
        entry = lost.get(pane_key)
    if entry is None:
        return None
    sessions = load_session_catalog(state)
    item = remembered_session(entry, sessions)
    if item is None or not check_before_open(sessions, [item], state):
        return None
    return item, sessions


def _recorded_copy_exists(record: Any) -> bool:
    """Whether a conversation's recorded copy still has its file, or may have one.

    A copy whose transcript is gone is missing from every refresh too, so it is no
    reason to wait for one.  Without a recorded file it cannot be ruled out.
    """
    from .compression import resolve_storage

    storage = record.get("storage") if isinstance(record, dict) else ""
    if not isinstance(storage, str) or not storage:
        return True
    try:
        return resolve_storage(Path(storage)) is not None
    except (OSError, ValueError):
        return True


_NAVIGATION_KEYS = frozenset(
    (
        curses.KEY_UP,
        curses.KEY_DOWN,
        curses.KEY_PPAGE,
        curses.KEY_NPAGE,
        curses.KEY_HOME,
        curses.KEY_END,
        "\x10",
        "\x0e",
    )
)


class Browser(ProjectsView):
    def __init__(
        self,
        screen: Any,
        sessions: list[Session],
        state: UserState,
        launch_config: LaunchConfig,
        use_cache: bool = True,
        refresh: SessionRefresh | None = None,
    ) -> None:
        self.screen = screen
        self.sessions = sessions
        self.state = state
        self._handle_stamp = _file_stamp(state.slugs.path)
        self.launch_config = launch_config
        self.use_cache = use_cache
        self.refresh = refresh
        self.quick: QuickReread | None = None
        self.exact_native_selection = False
        self._quick_list: int | None = None
        self._quick_started = False
        # Rows are cached only while the key loop says nothing can have changed them.
        self._rows_memo = False
        self._rows_generation = 0
        self._rows_key: tuple[Any, ...] | None = None
        self._rows_value: tuple[ViewRow, ...] = ()
        self._excluded_key: tuple[Any, ...] | None = None
        self._excluded_value = 0
        # (everything but the query, the query, what it matched), for narrowing.
        self._matches: tuple[tuple[Any, ...], str, list[Session]] | None = None
        self._tools = set(REGISTRY.names())
        self.origin = "human"
        self.visibility = "visible"
        self.compression = "both"
        self.directory = ""
        self.query = ""
        self.sort_mode = "recent"
        self.selected = 0
        self.offset = 0
        self.expanded: set[str] = set()
        self.project_focus = ""
        self.searching = False
        self._projects_init()
        self.message = (
            "Loading sessions…"
            if refresh is not None and not sessions
            else "Refreshing sessions…"
            if refresh is not None
            else ""
        )
        self.result: Session | None = None
        self.pairs = self._pair_layout()
        self.setup_colors()

    @property
    def tools(self) -> frozenset[str]:
        return frozenset(self._tools)

    @tools.setter
    def tools(self, values: Iterable[str]) -> None:
        available = set(REGISTRY.names())
        selected = {value for value in values if value in available}
        self._tools = selected or available

    @property
    def tool(self) -> str:
        available = set(REGISTRY.names())
        if self._tools == available:
            return "all"
        if len(self._tools) == 1:
            return next(iter(self._tools))
        return "multiple"

    @tool.setter
    def tool(self, value: str) -> None:
        if value == "all":
            self._tools = set(REGISTRY.names())
        elif value in REGISTRY:
            self._tools = {value}

    def _set_input_timeout(self, milliseconds: int) -> None:
        timeout = getattr(self.screen, "timeout", None)
        if timeout is not None:
            timeout(milliseconds)

    def run_modal(self, action: Any) -> None:
        """Suspend refresh polling while a modal owns keyboard input."""
        self._set_input_timeout(-1)
        try:
            action()
        finally:
            self._set_input_timeout(100 if self.refresh is not None else 1000)

    def delete_selected(self) -> None:
        """Review and delete the selected native session through the existing CLI."""
        if self.view == "projects":
            row = self.selected_project_row()
            item = row.item if row else None
        else:
            row = self.selected_row()
            item = row.representative if row else None
        if item is None:
            self.message = "Select a session to delete."
            return
        self.finish_refresh()
        from .deletion import main as delete_main

        curses.def_prog_mode()
        curses.endwin()
        try:
            code = delete_main([f"{item.tool}:{item.session_id}"])
            input("\nPress Enter to return to the sessions browser: ")
        finally:
            curses.reset_prog_mode()
            self.screen.keypad(True)
            self.screen.erase()
        if code == 0:
            self.sessions = [s for s in self.sessions if s.key != item.key]
            self._project_list = None
            self.quick = None
            self.invalidate_rows()
            self.keep_selection()
            self.begin_refresh()
            self.message = "Session deleted; refreshing the list."
        else:
            self.message = "Deletion cancelled or refused; session retained."

    def apply_refresh(self, *, wait: bool = False) -> bool:
        if self.refresh is None:
            return False
        sessions, warnings, error = self.refresh.take(wait=wait)
        if sessions is None and not error:
            return False
        previous = self.selected_id()
        previous_parent = previous.split("/member:", 1)[0] if "/member:" in previous else ""
        self.refresh = None
        self._set_input_timeout(1000)
        if error:
            self.message = error + "; press Ctrl-R to retry"
            return True
        assert sessions is not None
        # The refresh applied saved choices when it started.  Anything chosen
        # since -- a launch harness picked with x, a rename, a hide -- would
        # otherwise vanish here, and Enter would resume the native harness.
        self.state.apply_choices(sessions)
        self.sessions = sessions
        self.invalidate_rows()
        # A disappeared child cannot retain launch intent or selection. Restore
        # its aggregate only when that exact stable parent still exists.
        self.keep_selection(previous, fallback_id=previous_parent)
        live_ids = {row.row_id for row in self.view_rows()}
        self.expanded.intersection_update(row_id for row_id in live_ids if "/member:" not in row_id)
        self.message = "; ".join(warnings) or "Sessions refreshed."
        return True

    def refresh_handles(self) -> bool:
        """Read external registry edits without rediscovering native sessions."""
        stamp = _file_stamp(self.state.slugs.path)
        if stamp == self._handle_stamp:
            return False
        self._project_list = None
        from .references import native_key

        previous = self.selected_id()
        before = [(item.handle, item.project_handle, item.session_role) for item in self.sessions]
        try:
            keys = [native_key(item.tool, item.session_id) for item in self.sessions]
            self.state._inherit_supervisor_projects(self.sessions)
            metadata = self.state.handles.metadata_for(keys)
        except (OSError, ValueError) as error:
            self._handle_stamp = stamp
            self.message = f"Could not refresh handles: {error}"
            return True
        changed = before != [
            (item.handle, item.project_handle, item.session_role) for item in self.sessions
        ]
        for item, key in zip(self.sessions, keys):
            for field, value in metadata.get(key, {}).items():
                if getattr(item, field) != value:
                    setattr(item, field, value)
                    changed = True
        if changed:
            from .handle_titles import sync_quietly

            sync_quietly(self.state, self.sessions)
        self._handle_stamp = _file_stamp(self.state.slugs.path)
        if changed:
            self.invalidate_rows()
            self.keep_selection(previous)
        return changed

    def check_before_open(self, row: ViewRow) -> bool:
        """Bring what opening ``row`` depends on up to date, without the full refresh.

        Returns False when the saved list cannot answer, so the caller waits for
        the full refresh instead.
        """
        checked = check_before_open(self.sessions, row.all_members, self.state)
        if checked and len(row.all_members) > 1 and any(item.diverged for item in row.all_members):
            # Head validation alone does not refresh cached recency. Before
            # choosing among separate histories, reread just these copies.
            fresh = reread_sessions(list(row.all_members), self.state, self.launch_config)
            if any(item.key not in fresh.fields for item in row.all_members):
                checked = False
            else:
                for item in row.all_members:
                    item.updated = fresh.fields[item.key]["updated"]
        self.invalidate_rows()
        return checked

    def start_quick_reread(self) -> None:
        """Reread what the search shows now, so it is current before the full refresh."""
        self._quick_started = True
        if self.refresh is None or not self.query:
            return
        by_key = {item.key: item for item in self.sessions}
        targets: dict[str, Session] = {}
        for row in self.view_rows():
            for item in row.all_members:
                targets[item.key] = item
                conversation_id = item.conversation_id
                members = self.state.conversations.get(conversation_id, {}).get("members", {})
                for key in members if conversation_id else ():
                    if key in by_key:
                        targets[key] = by_key[key]
            if len(targets) > QUICK_REREAD_LIMIT:
                return
        if targets:
            self._quick_list = id(self.sessions)
            self.quick = QuickReread(list(targets.values()), self.state, self.launch_config)

    def apply_quick_reread(self) -> bool:
        """Bring the searched rows up to date once their reread is in; True if it was."""
        if self.quick is None or not self.quick.ready():
            return False
        result = self.quick.result()
        self.quick = None
        if result is None or self._quick_list != id(self.sessions):
            return False  # Failed, or the full refresh already replaced every row.
        by_key = {item.key: item for item in self.sessions}
        changed: list[Session] = []
        for key, values in result.fields.items():
            item = by_key.get(key)
            if item is None:
                continue
            for name, value in values.items():
                setattr(item, name, value)
            changed.append(item)
        for key, (is_open, pid) in result.open.items():
            item = by_key.get(key)
            if item is not None:
                item.is_open, item.open_pid = is_open, pid
        with self.state.lock:
            self.state.apply_choices(changed)
        self.state.apply_conversation_statuses(result.statuses, self.sessions)
        self.invalidate_rows()
        return True

    def finish_refresh(self) -> None:
        if self.refresh is None:
            return
        self.message = "Finishing session refresh…"
        self.draw()
        self.apply_refresh(wait=True)

    def begin_refresh(self) -> None:
        if self.refresh is not None:
            self.message = "A session refresh is already running."
            return
        self.refresh = SessionRefresh(
            use_cache=self.use_cache,
            state=self.state,
            config=self.launch_config,
        )
        self.message = "Refreshing sessions…"
        self._set_input_timeout(100)

    @staticmethod
    def _pair_layout() -> dict[str, int]:
        names = [
            "accent",
            *(adapter.name for adapter in REGISTRY.adapters()),
            "selected",
            "primary",
            "warning",
            "success",
            "muted",
            "human",
            "cross",
            "agent",
            "hidden",
            "timestamp",
            "messages",
            "supervisor",
        ]
        return {name: number for number, name in enumerate(names, 1)}

    def setup_colors(self) -> None:
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        self.screen.keypad(True)
        try:
            terminal_has_colors = curses.has_colors()
        except curses.error:
            terminal_has_colors = False
        self.colors_enabled = bool(
            not os.environ.get("NO_COLOR")
            and os.environ.get("TERM", "") != "dumb"
            and terminal_has_colors
        )
        self.initialized_pairs: set[int] = set()
        if not self.colors_enabled:
            return
        try:
            curses.start_color()
            curses.use_default_colors()
        except curses.error:
            pass
        provider_count = len(REGISTRY.adapters())
        if getattr(curses, "COLORS", 0) >= 256:
            provider_palette = (75, 176, 39, 208, 111, 141, 45)
            colors = [45]
            colors.extend(
                provider_palette[index % len(provider_palette)] for index in range(provider_count)
            )
            colors.extend((-1, -1, 214, 82, 245, 114, 215, 141, 245, 110, 223, 213))
            backgrounds = [-1] * len(colors)
            backgrounds[self.pairs["selected"] - 1] = 45
            colors[self.pairs["selected"] - 1] = 16
        else:
            provider_palette = (curses.COLOR_BLUE, curses.COLOR_MAGENTA, curses.COLOR_CYAN)
            colors = [curses.COLOR_CYAN]
            colors.extend(
                provider_palette[index % len(provider_palette)] for index in range(provider_count)
            )
            colors.extend(
                (
                    curses.COLOR_BLACK,
                    -1,
                    curses.COLOR_YELLOW,
                    curses.COLOR_GREEN,
                    curses.COLOR_WHITE,
                    curses.COLOR_GREEN,
                    curses.COLOR_YELLOW,
                    curses.COLOR_CYAN,
                    curses.COLOR_WHITE,
                    curses.COLOR_CYAN,
                    curses.COLOR_YELLOW,
                    curses.COLOR_MAGENTA,
                )
            )
            backgrounds = [-1] * len(colors)
            backgrounds[self.pairs["selected"] - 1] = curses.COLOR_CYAN
        for number, (foreground, background) in enumerate(zip(colors, backgrounds), 1):
            if number >= getattr(curses, "COLOR_PAIRS", 0):
                break
            try:
                curses.init_pair(number, foreground, background)
                self.initialized_pairs.add(number)
            except curses.error:
                pass

    def style(self, name: str = "primary", attrs: int = 0, selected: bool = False) -> int:
        pair = self.pairs.get("selected" if selected else name, self.pairs["primary"])
        if self.colors_enabled and pair in self.initialized_pairs:
            return attrs | curses.color_pair(pair)
        if selected:
            return attrs | curses.A_REVERSE | curses.A_BOLD
        return attrs

    def add(self, y: int, x: int, value: str, style: int = 0, width: int | None = None) -> None:
        height, total_width = self.screen.getmaxyx()
        if y < 0 or y >= height or x < 0 or x >= total_width:
            return
        available = max(0, total_width - x - (1 if y == height - 1 else 0))
        if width is not None:
            available = min(available, max(0, width))
        try:
            self.screen.addnstr(y, x, value, available, style)
        except curses.error:
            pass

    def current(self, compression: str | None = None) -> list[Session]:
        compression = compression or self.compression
        pool: Iterable[Session] = self.sessions
        base = (
            self._rows_generation,
            id(self.sessions),
            len(self.sessions),
            None if self.tools is None else tuple(sorted(self.tools)),
            self.directory,
            self.origin,
            self.visibility,
            self.sort_mode,
            compression,
        )
        previous = self._matches if self._rows_memo else None
        if (
            previous is not None
            and previous[0] == base
            and previous[1]
            and self.query.startswith(previous[1])
            and ":" not in self.query
        ):
            # Adding characters only narrows a plain-word search: every word still
            # has to match, and a longer word matches a subset of what it did.
            # Filters such as ``is:open`` change meaning once complete, so a query
            # with one always starts again from every session.
            pool = previous[2]
        items = filtered_sessions(
            pool,
            tools=self.tools,
            directory=self.directory,
            query=self.query,
            origin=self.origin,
            visibility=self.visibility,
            sort_mode=self.sort_mode,
            compression=compression,
        )
        if self._rows_memo and compression == self.compression:
            self._matches = (base, self.query, items)
        if self.project_focus:
            focus = project_identity(self.project_focus)
            items = [item for item in items if _projects_related(focus, project_identity(item.cwd))]
        return items

    def _rows_cache_key(self) -> tuple[Any, ...]:
        tools = self.tools
        return (
            self._rows_generation,
            id(self.sessions),
            len(self.sessions),
            self.query,
            None if tools is None else tuple(sorted(tools)),
            self.directory,
            self.origin,
            self.visibility,
            self.sort_mode,
            self.compression,
            self.project_focus,
            frozenset(self.expanded),
        )

    def invalidate_rows(self) -> None:
        self._rows_generation += 1

    def view_rows(self) -> tuple[ViewRow, ...]:
        if not self._rows_memo:
            return self._build_rows()
        key = self._rows_cache_key()
        if key != self._rows_key:
            self._rows_value = self._build_rows()
            self._rows_key = key
        return self._rows_value

    def _keeps_rows(self, key: object) -> bool:
        """Whether handling ``key`` can only move the cursor or edit the search.

        Every other key may rename, hide, retarget or reload sessions in place, so
        its handler runs uncached and the rows are rebuilt after it.
        """
        if key in _NAVIGATION_KEYS or key == "\x1b":
            # Escape leaves the search, clears the query or quits.
            return True
        if self.searching:
            if key in ("\x7f", "\b", "\x15", "\x17", curses.KEY_BACKSPACE):
                return True
            return isinstance(key, str) and len(key) == 1 and key.isprintable()
        return key in ("j", "k", "g", "G")

    def _build_rows(self) -> tuple[ViewRow, ...]:
        eligible = self.current()
        keys = [item.key for item in eligible]
        records = {item.supervised_by for item in eligible if item.supervised_by}
        if records and self.visibility != "hidden":
            keys.extend(
                item.key
                for item in self.sessions
                if item.supervises in records
                and not item.hidden
                and compression_matches(item, self.compression)
            )
        return pair_supervisor_rows(
            build_view_rows(self.sessions, expanded=self.expanded, visible_keys=keys)
        )

    def keep_selection(self, previous_id: str = "", *, fallback_id: str = "") -> None:
        if self.view == "projects":
            self.keep_project_selection(previous_id)
            return
        items = self.view_rows()
        if previous_id:
            member_parent = previous_id.split("/member:", 1)[0] if "/member:" in previous_id else ""
            for index, item in enumerate(items):
                if item.row_id == previous_id:
                    self.selected = index
                    break
            else:
                parent_id = fallback_id or member_parent
                if parent_id:
                    for index, item in enumerate(items):
                        if item.row_id == parent_id:
                            self.selected = index
                            break
                    else:
                        self.selected = min(self.selected, max(0, len(items) - 1))
                else:
                    # Callers such as hide/unhide retain the stable native key,
                    # while expanded rows retain the /member row id.  all_members
                    # lets the former fall back to its surviving aggregate rather
                    # than whatever sibling happens to occupy the old index.
                    for index, item in enumerate(items):
                        if any(member.key == previous_id for member in item.all_members):
                            self.selected = index
                            break
                    else:
                        self.selected = min(self.selected, max(0, len(items) - 1))
        else:
            self.selected = min(self.selected, max(0, len(items) - 1))

    def selected_id(self) -> str:
        items = self.project_rows() if self.view == "projects" else self.view_rows()
        if items and 0 <= self.selected < len(items):
            return items[self.selected].row_id
        return ""

    def selected_row(self) -> ViewRow | None:
        rows = self.view_rows()
        return rows[self.selected] if rows and 0 <= self.selected < len(rows) else None

    def selected_target(self) -> Session | None:
        row = self.selected_row()
        return row.target if row is not None and row.actionable else None

    def toggle_expansion(self, *, collapse: bool = False) -> bool:
        row = self.selected_row()
        if row is None or not row.expandable:
            return False
        if collapse or row.row_id in self.expanded:
            self.expanded.discard(row.row_id)
        else:
            self.expanded.add(row.row_id)
        self.keep_selection(row.row_id)
        return True

    def draw(self) -> None:
        if self.view == "projects":
            self.draw_projects()
            return
        self.screen.erase()
        height, width = self.screen.getmaxyx()
        rows = self.view_rows()
        if height < 12 or width < 40:
            self.add(0, 0, "Terminal too small", self.style("warning", curses.A_BOLD))
            self.add(2, 0, "Resize to at least 40 columns × 12 rows.")
            self.screen.refresh()
            return

        self.add(0, 1, "AI SESSIONS", self.style("accent", curses.A_BOLD))
        open_count = sum(item.is_open for item in self.sessions)
        mode_text = f"Launch: {self.launch_config.mode.upper()}"
        mode_style = "warning" if self.launch_config.mode == "dangerous" else "success"
        self.add(0, 14, mode_text, self.style(mode_style, curses.A_BOLD))
        if self.quick is not None:
            refresh_text = " · updating matches"
        elif self.refresh is not None:
            refresh_text = " · refreshing"
        else:
            refresh_text = ""
        excluded = self.compressed_excluded()
        excluded_text = f" · {excluded} compressed" if excluded else ""
        count_text = (
            f"{open_count} open · {len(rows)} shown{excluded_text} · "
            f"{len(self.sessions)} indexed{refresh_text}"
        )
        count_room = width - 34
        if len(count_text) > count_room:
            count_text = f"{open_count} open · {len(rows)} shown{refresh_text}"
        if len(count_text) > count_room:
            count_text = f"{len(rows)} shown{refresh_text}"
        count_text = ellipsize(count_text, count_room)
        self.add(0, width - len(count_text) - 2, count_text, self.style("muted"))

        tool_text = tool_filter_label(self.tools)
        dir_text = "All directories" if not self.directory else short_path(self.directory)
        filters = (
            f"{tool_text}  ·  {ORIGIN_LABELS[self.origin]}  ·  "
            f"{VISIBILITY_LABELS[self.visibility]}  ·  "
            f"{COMPRESSION_LABELS[self.compression]}  ·  "
            f"{ellipsize(dir_text, max(10, width // 4))}  ·  {SORT_LABELS[self.sort_mode]}"
        )
        self.add(1, 1, filters, self.style("muted"), width - 2)
        if self.project_focus:
            focus = "PROJECT FOCUS " + short_path(self.project_focus)
            self.add(
                2,
                max(1, width - len(focus) - 2),
                focus,
                self.style("success", curses.A_BOLD),
                width - 2,
            )

        prompt_style = self.style("accent" if self.searching else "primary", curses.A_BOLD)
        prompt = "Search › " + self.query
        if not self.query and not self.searching:
            prompt += "Ctrl-F or / to search"
        self.add(2, 1, prompt, prompt_style, width - 2)

        # Leave two list rows visible even at the minimum terminal height.
        detail_height = min(7, height - 7)
        list_top = 4
        footer_row = height - 1
        detail_top = height - detail_height - 1
        visible_rows = max(1, detail_top - list_top)
        self.selected = min(self.selected, max(0, len(rows) - 1))
        if self.selected < self.offset:
            self.offset = self.selected
        if self.selected >= self.offset + visible_rows:
            self.offset = self.selected - visible_rows + 1
        self.offset = min(self.offset, max(0, len(rows) - visible_rows))

        # Keep the handle beside a useful title. Admit metadata only after
        # reserving their space; exceptionally long handles are clipped.
        handle_width = min(
            19,
            max(7, max((len(row_handle(row)) + 1 for row in rows), default=7)),
            max(7, width // 3),
        )
        tool_width = min(tool_column_width(8) + 1, max(9, width // 8)) if width >= 60 else 0
        open_width = 5 if width >= 80 else 0
        updated_width = 11 if width >= 60 else 0
        minimum_title = max(24, width // 2)
        # Drop secondary metadata before shortening the title below a useful phrase.
        if width - 5 - handle_width - tool_width - updated_width - open_width < 24:
            tool_width = 0
        budget = width - 5 - handle_width - tool_width - open_width - updated_width - minimum_title
        optional = []
        for preferred in (19, 18, 7, 10, 11, 10, min(34, width // 5)):
            allocated = preferred if budget >= preferred else 0
            optional.append(allocated)
            budget -= allocated
            if not allocated:
                # Keep column priority stable as the terminal grows.
                budget = -1
        (
            status_width,
            activity_width,
            origin_width,
            time_width,
            connection_width,
            history_width,
            directory_width,
        ) = optional
        title_width = (
            width - 5 - handle_width - tool_width - open_width - updated_width - sum(optional)
        )
        heading = "   " + "".join(
            column_cell(label, cell_width)
            for label, cell_width in (
                ("TOOL", tool_width),
                ("OPEN", open_width),
                ("HANDLE", handle_width),
                ("TITLE", title_width),
                ("UPDATED", updated_width),
                ("STATUS", status_width),
                ("ACTIVITY", activity_width),
                ("ORIGIN", origin_width),
                ("STARTED", time_width),
                ("CONNECTION", connection_width),
                ("HISTORY", history_width),
                ("DIRECTORY", directory_width),
            )
        )
        self.add(3, 1, heading, self.style("muted", curses.A_BOLD), width - 2)

        if not rows:
            empty_text = (
                "Loading sessions from installed tools…"
                if self.refresh is not None and not self.sessions
                else "No sessions match these filters."
            )
            self.add(list_top + 1, 3, empty_text, self.style("warning"))
            self.add(
                list_top + 3,
                3,
                "Esc clears the search; t chooses tools; d changes directory.",
                self.style("muted"),
            )
            if excluded:
                self.add(
                    list_top + 4,
                    3,
                    f"{excluded} compressed sessions match; z shows them.",
                    self.style("warning"),
                )
        else:
            for row, view_row in enumerate(rows[self.offset : self.offset + visible_rows]):
                index = self.offset + row
                y = list_top + row
                selected = index == self.selected
                item = view_row.representative
                marker = (
                    "›"
                    if selected
                    else ("⊘" if any(member.hidden for member in view_row.members) else " ")
                )
                expander = "▾" if view_row.expanded else ("▸" if view_row.expandable else " ")
                item_tool_label = tool_label(item.tool)
                origin_label = ORIGIN_LABELS[item.origin]
                directory = short_path(item.cwd)
                paused = item.is_open and process_state(item.open_pid) in ("T", "t")
                dim = curses.A_DIM if item.hidden and not selected else 0
                x = 1

                def segment(value: str, color: str = "primary", attrs: int = 0) -> None:
                    nonlocal x
                    self.add(y, x, value, self.style(color, attrs | dim, selected=selected))
                    x += len(value)

                marker_color = "hidden" if item.hidden else "primary"
                segment(
                    f"{marker}{expander} ",
                    marker_color,
                    curses.A_BOLD if marker.strip() else 0,
                )
                segment(column_cell(item_tool_label, tool_width), item.tool, curses.A_BOLD)
                open_symbol = "Ⅱ" if paused else ("●" if item.is_open else "")
                segment(
                    column_cell(open_symbol, open_width),
                    "warning" if paused else "success",
                    curses.A_BOLD,
                )
                segment(column_cell(row_handle(view_row) or "—", handle_width), "accent")
                title = _normal_agent_tag(item) + view_row.title
                is_supervisor = any(member.supervises for member in view_row.all_members)
                if is_supervisor:
                    title = f"{SUPERVISOR_GLYPH} {title}"
                elif any(
                    member.supervised_by and not member.superseded
                    for member in view_row.all_members
                ):
                    title = f"{SUPERVISED_GLYPH} {title}"
                if view_row.status == "independent thread":
                    title += f" ({len(view_row.members)} threads)"
                elif len(view_row.all_members) > 1:
                    title += f" ({len(view_row.all_members) - 1} copies)"
                if view_row.collision_label:
                    title += " " + view_row.collision_label
                if not item.named:
                    title = "*- " + title
                title_prefix = "  " * min(view_row.depth, 4) + "↳ " if view_row.depth else ""
                room = max(0, title_width)
                title_color = "supervisor" if is_supervisor else "primary"
                segment(
                    title_prefix + column_cell(title, max(0, room - len(title_prefix))),
                    title_color,
                    curses.A_BOLD,
                )
                segment(column_cell(updated_age(item.updated), updated_width), "timestamp")
                status = view_row.status
                if status_width:
                    segment(
                        column_cell(status_label(item, status), status_width),
                        "muted"
                        if status == "standalone" or item.compressed
                        else ("success" if status == "latest copy" else "warning"),
                        curses.A_BOLD,
                    )
                if activity_width:
                    segment(column_cell(activity_label(item), activity_width), "messages")
                if origin_width:
                    segment(column_cell(origin_label, origin_width), item.origin, curses.A_BOLD)
                if time_width:
                    segment(column_cell(relative_time(item.created), time_width), "muted")
                if connection_width:
                    segment(column_cell(connection_label(item), connection_width), "muted")
                if history_width:
                    route = route_label(
                        self.state.history(item.conversation_id) if item.conversation_id else [],
                        history_width - 1,
                    )
                    segment(column_cell(route, history_width), "muted")
                if directory_width:
                    segment(column_cell(directory, directory_width), "muted")

        for x in range(1, width - 1):
            self.add(detail_top, x, "─", self.style("muted", curses.A_DIM))
        if rows:
            selected_row = rows[self.selected]
            item = selected_row.representative
            missing = bool(item.cwd and not Path(item.cwd).is_dir())
            name_badge = " · utility name" if item.renamed else (" · named" if item.named else "")
            source_badge = f" · {item.source}" if item.source != "interactive" else ""
            hidden_badge = " · hidden" if item.hidden else ""
            if item.compressed:
                hidden_badge += " · compressed"
            launch_tool = tool_label(active_launch_tool(item))
            if session_needs_bridge(item):
                launch_tool += " (bridged copy)"
            if item.is_open and process_state(item.open_pid) in ("T", "t"):
                open_badge = f" · PAUSED in terminal (PID {item.open_pid})"
            else:
                open_badge = f" · OPEN now (PID {item.open_pid})" if item.is_open else ""
            self.add(
                detail_top + 1,
                2,
                (f"Handle {row_handle(selected_row)} · " if row_handle(selected_row) else "")
                + f"{tool_label(item.tool)} · {ORIGIN_LABELS[item.origin]}"
                f"{self.supervision_role(item)} · launch via {launch_tool} · "
                f"{activity_label(item)}{name_badge}{source_badge}{hidden_badge}{open_badge}",
                self.style(item.origin, curses.A_BOLD),
                width - 4,
            )
            self.add(
                detail_top + 2,
                2,
                f"Started    {exact_time(item.created)}  ·  Updated {exact_time(item.updated)}",
                self.style("timestamp"),
                width - 4,
            )
            path_style = self.style("warning" if missing else "primary")
            path_note = "  [directory missing]" if missing else ""
            self.add(
                detail_top + 3,
                2,
                "Directory  " + short_path(item.cwd) + path_note,
                path_style,
                width - 4,
            )
            self.add(
                detail_top + 4,
                2,
                f"Status     {selected_row.status} · Activity {activity_label(item)}",
                self.style("muted"),
                width - 4,
            )
            latest_user_message = clean_prompt(item.preview)
            detail_row = detail_top + 5
            if item.parent_id and item.resume_target != item.session_id:
                self.add(
                    detail_row,
                    2,
                    "Opens      parent session " + item.resume_target,
                    self.style("warning"),
                    width - 4,
                )
                detail_row += 1
            elif item.parent_id:
                self.add(
                    detail_row,
                    2,
                    "Parent     " + item.parent_id + " · resumes this child directly",
                    self.style("muted"),
                    width - 4,
                )
                detail_row += 1
            if latest_user_message:
                label = "Latest user message  "
                self.add(
                    detail_row,
                    2,
                    label + ellipsize(latest_user_message, width - len(label) - 4),
                    self.style("primary"),
                    width - 4,
                )

        footer = self.message or (
            "Enter open  m messages  t tools  i details  f focus  Space/Right expand  Left collapse  "
            "Ctrl-F search  r rename  R rules  h hide  Del delete  Z compress  P projects  q quit  ? help"
        )
        if not self.message and len(footer) > width - 2:
            footer = "Enter open  m messages  / search  t tools  R rules  q quit  ? help"
            if len(footer) > width - 2:
                footer = "Enter open  m messages  t tools  R rules  ? help  q quit"
            if len(footer) > width - 2:
                footer = "Enter open m msgs t tools R rules ? help q quit"
        self.add(footer_row, 1, footer, self.style("accent", curses.A_BOLD), width - 2)
        if self.searching:
            try:
                curses.curs_set(1)
                cursor_x = min(width - 2, len("Search › ") + len(self.query) + 1)
                self.screen.move(2, cursor_x)
            except curses.error:
                pass
        else:
            try:
                curses.curs_set(0)
            except curses.error:
                pass
        self.screen.refresh()

    def cycle_tool(self, backwards: bool = False) -> None:
        previous = self.selected_id()
        order = tool_order()
        index = order.index(self.tool) if self.tool in order else 0
        self.tool = order[(index + (-1 if backwards else 1)) % len(order)]
        if self.directory and not any(
            item.cwd == self.directory and item.tool in self.tools for item in self.sessions
        ):
            self.directory = ""
        self.keep_selection(previous)

    def rules_picker(self) -> None:
        rules = list(self.launch_config.rules)
        selected = 0
        path_input: str | None = None
        notice = ""
        enter = ("\n", "\r", curses.KEY_ENTER)
        while True:
            self.screen.erase()
            height, width = self.screen.getmaxyx()
            available = max(1, width - 4)
            visible = max(1, height - 8)
            offset = max(0, selected - visible + 1)
            self.add(1, 2, "Session rules", self.style("accent", curses.A_BOLD), available)
            help_text = "↑↓ select · Space toggle · a add · d remove · Enter save · Esc cancel"
            if path_input is not None:
                help_text = "Paste a Markdown file path · Enter add · Esc cancel"
            self.add(2, 2, help_text, self.style("muted"), available)
            if path_input is not None:
                self.add(4, 2, "Path › " + path_input[-max(1, available - 7) :], width=available)
            elif not rules:
                self.add(
                    4, 2, "No rules configured. Press a to add a Markdown file.", width=available
                )
            else:
                for index in range(offset, min(offset + visible, len(rules))):
                    rule = rules[index]
                    enabled = "On" if rule.enabled else "Off"
                    path = self.launch_config.rule_path(rule.path)
                    status = "" if path.is_file() else " · file missing"
                    line = f"{enabled}{status}  {rule.path}"
                    self.add(
                        4 + index - offset,
                        2,
                        line,
                        self.style("primary", selected=index == selected),
                        available,
                    )
            self.add(
                height - 2,
                2,
                notice or "Rules apply when Sessions launches a conversation.",
                self.style("warning" if notice else "muted"),
                available,
            )
            try:
                curses.curs_set(int(path_input is not None))
                if path_input is not None:
                    self.screen.move(4, min(max(0, width - 2), 9 + len(path_input)))
            except (AttributeError, curses.error):
                pass
            self.screen.refresh()
            key = self.screen.get_wch()
            notice = ""
            if path_input is not None:
                if key == "\x1b":
                    path_input = None
                elif key in enter:
                    value = path_input.strip().strip('"')
                    try:
                        path = self.launch_config.rule_path(value)
                        existing = any(
                            self.launch_config.rule_path(rule.path) == path for rule in rules
                        )
                        if path.suffix.lower() not in {".md", ".markdown"} or not path.is_file():
                            notice = (
                                "File unavailable. Enter the path to an existing Markdown file."
                            )
                        elif existing:
                            notice = "That file is already in the list."
                        else:
                            rules.append(RuleFile(str(path)))
                            selected = len(rules) - 1
                            path_input = None
                    except (OSError, ValueError, RuntimeError):
                        notice = "File unavailable. Check the path and try again."
                elif key in (curses.KEY_BACKSPACE, "\x7f", "\b"):
                    path_input = path_input[:-1]
                elif key == "\x15":
                    path_input = ""
                elif isinstance(key, str) and key.isprintable():
                    path_input += key
            elif key == "\x1b":
                return
            elif key in enter:
                try:
                    saved = LaunchConfig.load(self.launch_config.path)
                    saved.rules = rules
                    saved.save()
                except (OSError, ValueError):
                    notice = (
                        "Could not save rules. Check access to the Sessions config and try again."
                    )
                    continue
                self.launch_config.rules = rules
                self.message = "Session rules saved."
                return
            elif key in (curses.KEY_UP, "k"):
                selected = max(0, selected - 1)
            elif key in (curses.KEY_DOWN, "j"):
                selected = min(max(0, len(rules) - 1), selected + 1)
            elif key == "a":
                path_input = ""
            elif key == " " and rules:
                rules[selected] = replace(rules[selected], enabled=not rules[selected].enabled)
            elif key == "d" and rules:
                rules.pop(selected)
                selected = min(selected, max(0, len(rules) - 1))

    def tool_picker(self) -> None:
        adapters = list(REGISTRY.adapters())
        if not adapters:
            self.message = "No session tools are registered."
            return
        previous = self.selected_id()
        pending = set(self.tools)
        selected = 0
        notice = ""
        while True:
            self.screen.erase()
            height, width = self.screen.getmaxyx()
            box_width = min(70, max(30, width - 4))
            left = max(0, (width - box_width) // 2)
            visible = max(1, height - 8)
            offset = min(max(0, selected - visible + 1), max(0, len(adapters) - visible))
            self.add(1, left, "TOOLS — CHOOSE WHAT TO SHOW", self.style("accent", curses.A_BOLD))
            self.add(
                3,
                left,
                "Space toggle · a all · Enter apply · Esc cancel",
                self.style("muted"),
                box_width,
            )
            for row, adapter in enumerate(adapters[offset : offset + visible]):
                index = offset + row
                checked = "x" if adapter.name in pending else " "
                marker = "›" if index == selected else " "
                self.add(
                    5 + row,
                    left,
                    f"{marker} [{checked}] {adapter.label}",
                    self.style(adapter.name, curses.A_BOLD, selected=index == selected),
                    box_width,
                )
            summary = tool_filter_label(pending)
            self.add(
                min(height - 2, 5 + min(visible, len(adapters)) + 1),
                left,
                notice or f"Showing: {summary}",
                self.style("warning" if notice else "muted"),
                box_width,
            )
            self.screen.refresh()
            key = self.screen.get_wch()
            notice = ""
            if key == "\x1b":
                self.message = "Tool filter unchanged."
                return
            if key in (curses.KEY_UP, "k"):
                selected = max(0, selected - 1)
            elif key in (curses.KEY_DOWN, "j"):
                selected = min(len(adapters) - 1, selected + 1)
            elif key == " ":
                name = adapters[selected].name
                if name in pending:
                    pending.remove(name)
                else:
                    pending.add(name)
            elif key == "a":
                pending = {adapter.name for adapter in adapters}
            elif key in ("\n", "\r", curses.KEY_ENTER):
                if not pending:
                    notice = "Choose at least one tool; press a to restore all tools."
                    continue
                self.tools = pending
                if self.directory and not any(
                    item.cwd == self.directory and item.tool in self.tools for item in self.sessions
                ):
                    self.directory = ""
                self.keep_selection(previous)
                self.message = f"Showing {tool_filter_label(self.tools)}."
                return

    def cycle_origin(self, backwards: bool = False) -> None:
        previous = self.selected_id()
        index = ORIGIN_ORDER.index(self.origin)
        self.origin = ORIGIN_ORDER[(index + (-1 if backwards else 1)) % len(ORIGIN_ORDER)]
        self.keep_selection(previous)

    def toggle_compression(self) -> None:
        """``Z``: compress what is plain in the selected row, or restore all of it."""
        from .retention import can_compress, compress_session, decompress_session

        self.finish_refresh()
        row = self.selected_row()
        if row is None:
            return
        previous = row.row_id
        known = detect_open_sessions(self.sessions) is not False
        members = [item for item in row.all_members if can_compress(item)]
        if not members:
            self.message = "Sessions from this harness cannot be compressed."
            return
        plain = [item for item in members if not item.compressed]
        if plain:
            if not known:
                self.message = "Could not tell which sessions are open, so nothing changed."
                return
            ready = [item for item in plain if not item.is_open]
            if not ready:
                self.message = "This session is open, so it stays uncompressed."
                return
            verb, change = "Compress", compress_session
        else:
            ready, verb, change = members, "Decompress", decompress_session
        self.message = f"{verb}ing {len(ready)} session(s)…"
        self.draw()
        notes: list[str] = []
        try:
            for item in ready:
                notes.append(change(item) or "")
        except CompressionError as error:
            self.message = str(error)
        else:
            self.message = f"{verb}ed {len(ready)} session(s). z changes which are shown."
            self.message = " ".join((self.message, *filter(None, notes)))
        self.state.apply(self.sessions)
        self.keep_selection(previous)
        self.begin_refresh()

    def restore_to_open(self, row: ViewRow, chosen: Session) -> Session | None:
        """Ask to decompress what opening ``row`` needs; return the session to open."""
        from .retention import decompress_session, needs_restore, sync_storage

        for item in (*row.all_members, chosen):
            sync_storage(item)
        needed = [item for item in row.all_members if needs_restore(item) and not item.superseded]
        if needs_restore(chosen) and chosen not in needed:
            needed.append(chosen)
        if not needed:
            return chosen
        self.message = f"Y Decompress/open · Esc cancel · {display_title(chosen)}"
        self.draw()
        key = self.confirmation_key()
        self.message = ""
        if not isinstance(key, str) or key.casefold() != "y":
            self.message = "Left compressed; nothing changed."
            return None
        self.message = "Decompressing…"
        self.draw()
        notes: list[str] = []
        try:
            for item in needed:
                notes.append(decompress_session(item))
        except CompressionError as error:
            self.message = str(error)
            return None
        self.message = " ".join(filter(None, notes))
        self.state.apply(self.sessions)
        return chosen

    def compressed_excluded(self) -> int:
        """How many sessions match everything but the compression filter."""
        if self.compression != "uncompressed":
            return 0
        if not self._rows_memo:
            return len(self.current("compressed"))
        key = self._rows_cache_key()
        if self._excluded_key != key:
            self._excluded_value = len(self.current("compressed"))
            self._excluded_key = key
        return self._excluded_value

    def cycle_compression(self) -> None:
        previous = self.selected_id()
        index = COMPRESSION_ORDER.index(self.compression)
        self.compression = COMPRESSION_ORDER[(index + 1) % len(COMPRESSION_ORDER)]
        self.keep_selection(previous)

    def cycle_visibility(self, backwards: bool = False) -> None:
        previous = self.selected_id()
        index = VISIBILITY_ORDER.index(self.visibility)
        self.visibility = VISIBILITY_ORDER[
            (index + (-1 if backwards else 1)) % len(VISIBILITY_ORDER)
        ]
        self.keep_selection(previous)

    def cycle_launch_tool(self) -> None:
        item = self.selected_target()
        row = self.selected_row()
        if item is None and row is not None and not row.expandable and len(row.members) == 1:
            item = row.representative
        if item is None:
            if self.selected_row() is not None:
                self.message = blocked_row_message(self.selected_row())
            return
        before = active_launch_tool(item)
        cycle_session_launch_tool(item)
        selected = active_launch_tool(item)
        self.state.set_launch_tool(item, selected)
        if selected == before:
            self.message = (
                "Only one launch harness is available: this session has no readable "
                "transcript to copy across."
            )
        elif session_needs_bridge(item, selected):
            self.message = (
                f"Launching {tool_label(selected)}: a copy of this conversation will be "
                "created there, with tool calls summarised inline."
            )
        else:
            self.message = f"Launching {tool_label(selected)} for this session."

    def cycle_sort(self) -> None:
        previous = self.selected_id()
        order = ("recent", "title", "directory", "messages", "open")
        self.sort_mode = order[(order.index(self.sort_mode) + 1) % len(order)]
        self.keep_selection(previous)

    def cycle_launch_mode(self) -> None:
        mode = self.launch_config.cycle_mode()
        if mode == "dangerous":
            self.message = "DANGEROUS launch mode: provider safeguards will be bypassed."
        elif mode == "custom":
            if self.launch_config.custom_args_missing():
                self.message = (
                    "Custom launch mode has no arguments configured; provider defaults apply."
                )
            else:
                self.message = "Custom launch mode selected; arguments come from config.toml."
        else:
            self.message = "Safe launch mode: provider permission defaults apply."

    def directory_picker(self) -> None:
        counts: dict[str, int] = {}
        eligible = filtered_sessions(
            self.sessions,
            tools=self.tools,
            origin=self.origin,
            visibility=self.visibility,
            compression=self.compression,
        )
        for item in eligible:
            if item.cwd:
                counts[item.cwd] = counts.get(item.cwd, 0) + 1
        all_options = [""] + sorted(counts, key=lambda value: short_path(value).casefold())
        search = ""
        selected = 0
        try:
            selected = all_options.index(self.directory)
        except ValueError:
            pass
        while True:
            options = [
                option
                for option in all_options
                if not search or search.casefold() in short_path(option).casefold()
            ]
            if not options:
                selected = 0
            else:
                selected = min(selected, len(options) - 1)
            self.screen.erase()
            height, width = self.screen.getmaxyx()
            box_width = min(max(54, width - 16), 86)
            box_height = min(max(10, height - 8), 24)
            top = max(0, (height - box_height) // 2)
            left = max(0, (width - box_width) // 2)
            self.add(top, left, "┌" + "─" * (box_width - 2) + "┐", self.style("accent"), box_width)
            for y in range(top + 1, top + box_height - 1):
                self.add(y, left, "│", self.style("accent"))
                self.add(y, left + box_width - 1, "│", self.style("accent"))
            self.add(
                top + box_height - 1,
                left,
                "└" + "─" * (box_width - 2) + "┘",
                self.style("accent"),
                box_width,
            )
            self.add(
                top + 1,
                left + 2,
                "CHOOSE DIRECTORY",
                self.style("accent", curses.A_BOLD),
                box_width - 4,
            )
            self.add(top + 2, left + 2, "Filter › " + search, self.style("primary"), box_width - 4)
            rows = box_height - 6
            offset = max(0, min(selected - rows + 1, len(options) - rows))
            for row, option in enumerate(options[offset : offset + rows]):
                index = offset + row
                label = "All directories" if not option else short_path(option)
                count = sum(counts.values()) if not option else counts.get(option, 0)
                count_text = f"{count:>3}"
                line = f"{'›' if index == selected else ' '} {ellipsize(label, box_width - 10):<{box_width - 10}}{count_text}"
                style = self.style("primary", curses.A_BOLD, selected=index == selected)
                self.add(top + 4 + row, left + 2, line, style, box_width - 4)
            self.add(
                top + box_height - 2,
                left + 2,
                "Type to filter · Enter choose · Esc cancel",
                self.style("muted"),
                box_width - 4,
            )
            self.screen.refresh()
            key = self.screen.get_wch()
            if key == "\x1b":
                return
            if key in ("\n", "\r", curses.KEY_ENTER):
                if options:
                    previous = self.selected_id()
                    self.directory = options[selected]
                    self.project_focus = ""
                    self.keep_selection(previous)
                return
            if key in (curses.KEY_UP, "\x10"):
                selected = max(0, selected - 1)
            elif key in (curses.KEY_DOWN, "\x0e"):
                selected = min(max(0, len(options) - 1), selected + 1)
            elif key in (curses.KEY_BACKSPACE, "\x7f", "\b"):
                search = search[:-1]
                selected = 0
            elif isinstance(key, str) and key.isprintable():
                search += key
                selected = 0

    def name_prompt(self, item: Session) -> str | None:
        value = self.state.names.get(item.key, "")
        while True:
            self.screen.erase()
            height, width = self.screen.getmaxyx()
            box_width = min(max(56, width - 12), 88)
            top = max(1, height // 2 - 4)
            left = max(0, (width - box_width) // 2)
            self.add(top, left, "┌" + "─" * (box_width - 2) + "┐", self.style("accent"), box_width)
            for y in range(top + 1, min(height - 1, top + 7)):
                self.add(y, left, "│", self.style("accent"))
                self.add(y, left + box_width - 1, "│", self.style("accent"))
            self.add(
                top + 7, left, "└" + "─" * (box_width - 2) + "┘", self.style("accent"), box_width
            )
            self.add(
                top + 1,
                left + 2,
                "RENAME SESSION",
                self.style("accent", curses.A_BOLD),
                box_width - 4,
            )
            self.add(
                top + 2,
                left + 2,
                "Original: "
                + ellipsize(
                    self.state.original_name(item)[0] or display_title(item), box_width - 14
                ),
                self.style("muted"),
                box_width - 4,
            )
            self.add(top + 4, left + 2, "Name › " + value, curses.A_BOLD, box_width - 4)
            self.add(
                top + 6,
                left + 2,
                "Enter save · empty restores original · Esc cancel",
                self.style("muted"),
                box_width - 4,
            )
            try:
                curses.curs_set(1)
                self.screen.move(top + 4, min(left + box_width - 3, left + 9 + len(value)))
            except curses.error:
                pass
            self.screen.refresh()
            key = self.screen.get_wch()
            if key == "\x1b":
                return None
            if key in ("\n", "\r", curses.KEY_ENTER):
                return normalize_space(value)[:200]
            if key in (curses.KEY_BACKSPACE, "\x7f", "\b"):
                value = value[:-1]
            elif key == "\x15":
                value = ""
            elif key == "\x17":
                value = value.rstrip().rsplit(" ", 1)[0] if " " in value.rstrip() else ""
            elif isinstance(key, str) and key.isprintable() and len(value) < 200:
                value += key

    def focus_selected_project(self) -> None:
        row = self.selected_row()
        if row is None:
            return
        if self.project_focus:
            previous = self.selected_id()
            self.project_focus = ""
            self.directory = ""
            self.keep_selection(previous)
            self.message = "Showing all projects."
            return
        previous = self.selected_id()
        self.project_focus = (
            row.project if row.project != "(unknown project)" else row.representative.cwd
        )
        if not self.project_focus:
            self.message = "This session has no known project directory."
            return
        self.directory = ""
        self.keep_selection(previous)
        self.message = f"Focused project: {short_path(self.project_focus)}. Press f to reset."

    def details(self) -> None:
        """Show inspectable lineage and native identity without putting IDs in rows."""
        row = self.selected_row()
        if row is None:
            return
        eligible = {item.key for item in self.current()}
        members = row.all_members
        lines = [
            "CONVERSATION DETAILS",
            f"Project    {row.project}",
            f"Thread     {row.title}",
            f"Handle     {row_handle(row) or '(not assigned)'}",
            f"Project handle  {getattr(row.representative, 'project_handle', '') or '(not assigned)'}",
            f"Role       {getattr(row.representative, 'session_role', '') or '(not assigned)'}",
            f"Slug       {row.representative.slug or '(not assigned)'}",
            f"Status     {row.status}",
            f"Members    {len(members)} (shown {len(row.members)})",
            *history_lines(
                self.state.history(row.representative.conversation_id)
                if row.representative.conversation_id
                else []
            ),
            "Lineage / related threads",
            "",
        ]
        for item in members:
            filtered = " · filtered/hidden" if item.key not in eligible else ""
            prompt = ellipsize(clean_prompt(item.preview), max(1, self.screen.getmaxyx()[1] - 14))
            lines.extend(
                (
                    f"{connection_label(item)} {copy_status(conversation_status(item))} · {tool_label(item.tool)} · "
                    f"{exact_time(item.updated)}{filtered}",
                    f"Slug       {item.slug or '(not assigned)'}",
                    f"Handle     {getattr(item, 'handle', '') or row_handle(row) or '(not assigned)'}",
                    f"Harness    {item.tool} · Native ID {item.session_id}",
                    f"Storage    {item.storage or '(unknown)'}",
                    f"Dates      {exact_time(item.created)} → {exact_time(item.updated)}",
                    f"Activity  {activity_label(item)}",
                    f"Prompt    {prompt}",
                    *self.supervision_lines(item),
                    "",
                )
            )
        reset_id = next(
            (
                record_id
                for item in members
                for record_id in (item.supervised_by or item.supervises,)
                if record_id and not self.state.supervisors.get(record_id, {}).get("archived")
            ),
            "",
        )
        self._set_input_timeout(-1)
        try:
            self.screen.erase()
            height, width = self.screen.getmaxyx()
            self.add(1, 2, lines[0], self.style("accent", curses.A_BOLD), width - 4)
            for index, line in enumerate(lines[1 : max(1, height - 3)], 2):
                line_style = (
                    "muted" if line.startswith(("Harness", "Storage", "Dates")) else "primary"
                )
                self.add(index, 2, line, self.style(line_style), width - 4)
            prompt_line = (
                "R resets this supervisor · any other key returns"
                if reset_id
                else "Press any key to return"
            )
            self.add(height - 2, 2, prompt_line, self.style("muted"), width - 4)
            self.screen.refresh()
            key = self.screen.get_wch()
            if reset_id and key == "R":
                confirm = (
                    "Y reset supervisor · Esc cancel · Archives its ledger; S starts a new one."
                )
                self.add(height - 2, 2, confirm.ljust(max(0, width - 4)), self.style("warning"))
                self.screen.refresh()
                if self.screen.get_wch() == "y":
                    self.reset_supervisor(reset_id)
                else:
                    self.message = "Reset cancelled."
        finally:
            self._set_input_timeout(100 if self.refresh is not None else 1000)

    def supervised_target_name(self, supervisor: Session) -> str:
        """The current title of the session that ``supervisor`` watches."""
        record = self.state.supervisors.get(supervisor.supervises, {})
        conversation = str(record.get("target_conversation", ""))
        target = next(
            (
                other
                for other in self.sessions
                if conversation and other.conversation_id == conversation and not other.superseded
            ),
            None,
        )
        return display_title(target) if target is not None else "(session not found)"

    def supervision_role(self, item: Session) -> str:
        """The details-pane words that say which side of a pair ``item`` is."""
        if item.supervises:
            return f" · SUPERVISOR of {self.supervised_target_name(item)!r}"
        if item.supervised_by and not item.superseded:
            return " · MAIN SESSION (has a supervisor)"
        return ""

    def supervision_lines(self, item: Session) -> tuple[str, ...]:
        """The details lines that say who supervises ``item`` or what it supervises."""
        lines: list[str] = []
        if item.supervised_by:
            record = self.state.supervisors.get(item.supervised_by, {})
            lines.append(
                f"Oversight  supervised by a {tool_label(str(record.get('tool', '')))} "
                f"supervisor (record {item.supervised_by[:8]})"
            )
        if item.supervises:
            record = self.state.supervisors.get(item.supervises, {})
            name = self.supervised_target_name(item)
            retired = " (reset)" if record.get("archived") else ""
            lines.append(f"Oversight  supervises {name!r}{retired}")
        return tuple(lines)

    def reset_supervisor(self, record_id: str) -> None:
        """Archive a supervisor: the next ``S`` on its target creates a fresh one."""
        from .supervisor.store import load_hook_state, save_hook_state

        record = self.state.supervisors.get(record_id)
        if record is None:
            return
        record["archived"] = True
        hook_state = load_hook_state(record_id)
        if hook_state is not None:
            hook_state.reset = True
            save_hook_state(hook_state)
        self.state.save()
        self.state.apply(self.sessions)
        self.message = "Supervisor reset. Press S on the session to start a new one."

    def supervisor_picker(
        self, adapters: list[HarnessAdapter], default: str, target: Session
    ) -> str:
        """Choose the harness for a new supervisor; empty when cancelled."""
        if not adapters:
            return ""
        selected = next((i for i, adapter in enumerate(adapters) if adapter.name == default), 0)
        while True:
            self.screen.erase()
            _height, width = self.screen.getmaxyx()
            box_width = min(70, max(30, width - 4))
            left = max(0, (width - box_width) // 2)
            heading = "SUPERVISOR — CHOOSE A HARNESS"
            self.add(1, left, heading, self.style("accent", curses.A_BOLD))
            self.add(
                3,
                left,
                f"Supervising {ellipsize(display_title(target), max(10, box_width - 12))}",
                self.style("muted"),
                box_width,
            )
            hint = "↑/↓ choose · Enter create and open · Esc cancel"
            self.add(4, left, hint, self.style("muted"))
            for row, adapter in enumerate(adapters):
                marker = "›" if row == selected else " "
                suffix = " (default)" if adapter.name == default else ""
                self.add(
                    6 + row,
                    left,
                    f"{marker} {adapter.label}{suffix}",
                    self.style(adapter.name, curses.A_BOLD, selected=row == selected),
                    box_width,
                )
            self.screen.refresh()
            key = self.screen.get_wch()
            if key == "\x1b":
                return ""
            if key in (curses.KEY_UP, "k"):
                selected = max(0, selected - 1)
            elif key in (curses.KEY_DOWN, "j"):
                selected = min(len(adapters) - 1, selected + 1)
            elif key in ("\n", "\r", curses.KEY_ENTER):
                return adapters[selected].name

    def supervise_selected(self) -> tuple[str, Session] | None:
        """Handle ``S``; return a ``(action, session)`` for the caller to carry out."""
        from .supervisor.create import (
            SupervisorError,
            can_supervise,
            create_supervisor,
            default_supervisor_tool,
            supports_supervising,
        )

        self.finish_refresh()
        row = self.selected_row()
        if row is None:
            return None
        item = row.representative
        if item.supervises:
            return self.go_to_supervised_target(item)
        target = self.selected_target()
        if target is None:
            self.message = blocked_row_message(row)
            return None
        conversation = target.conversation_id
        if target.supervised_by or (
            conversation and self.state.supervisor_for_conversation(conversation)
        ):
            return ("supervise", target)
        if not supports_supervising(target.tool):
            self.message = f"{tool_label(target.tool)} sessions cannot be supervised yet."
            return None
        adapters = [adapter for adapter in REGISTRY.adapters() if can_supervise(adapter.name)]
        default = default_supervisor_tool(target.tool, self.launch_config)
        chosen: list[str] = []
        self.run_modal(lambda: chosen.append(self.supervisor_picker(adapters, default, target)))
        if not chosen[0]:
            self.message = "Supervisor cancelled."
            return None
        try:
            with redirect_stderr(io.StringIO()):
                create_supervisor(self.state, target, chosen[0])
        except SupervisorError as error:
            self.message = str(error)
            return None
        self.state.apply(self.sessions)
        return ("supervise", target)

    def go_to_supervised_target(self, supervisor: Session) -> tuple[str, Session] | None:
        """``S`` on a supervisor row: select its target, and launch it only when closed."""
        record = self.state.supervisors.get(supervisor.supervises, {})
        conversation = str(record.get("target_conversation", ""))
        keys = {
            other.key
            for other in self.sessions
            if conversation and other.conversation_id == conversation
        }
        if not keys:
            self.message = "The supervised session is not in the list."
            return None
        for attempt in range(2):
            rows = self.view_rows()
            index = next(
                (i for i, r in enumerate(rows) if any(m.key in keys for m in r.members)), None
            )
            if index is not None:
                break
            if attempt == 0:
                self.origin = "all"
                self.visibility = "all"
                self.compression = "both"
                self.tools = set(REGISTRY.names())
                self.directory = ""
                self.project_focus = ""
                self.query = ""
        else:
            self.message = "The supervised session is not in the list."
            return None
        self.selected = index
        row = rows[index]
        target = row.target
        if target is None:
            self.message = blocked_row_message(row)
            return None
        if target.is_open:
            self.message = "Target is open in another tab; switch with Ctrl+Tab."
            return None
        if target.cwd and not Path(target.cwd).is_dir():
            target = self.confirm_missing(target)
            if target is None:
                return None
        return ("launch", target)

    def rename_selected(self) -> None:
        self.finish_refresh()
        item = self.selected_target()
        if item is None:
            if self.selected_row() is not None:
                self.message = blocked_row_message(self.selected_row())
            return
        value = self.name_prompt(item)
        if value is None:
            return
        note = rename_session(self.state, item, value)
        self.state.apply(self.sessions)
        self.message = note or ("Name saved." if value else "Original name restored.")

    def toggle_hidden(self) -> None:
        self.finish_refresh()
        item = self.selected_target()
        if item is None:
            if self.selected_row() is not None:
                self.message = blocked_row_message(self.selected_row())
            return
        previous = item.key
        if item.hidden:
            self.state.set_hidden(item, False)
            self.state.apply(self.sessions)
            self.keep_selection(previous)
            self.message = "Session restored to visible sessions."
            return
        self.message = f"Y hide · Esc cancel · {display_title(item)}"
        self.draw()
        key = self.confirmation_key()
        if isinstance(key, str) and key.casefold() == "y":
            self.state.set_hidden(item, True)
            self.state.apply(self.sessions)
            self.keep_selection(previous)
            self.message = "Session hidden. Use v to view hidden sessions."
        else:
            self.message = "Hide cancelled."

    def help(self) -> None:
        import textwrap

        lines = [
            ("Enter", "Open", "Focus an open session; otherwise resume it"),
            ("Space/Right", "Expand", "Expand a conversation or independent thread group"),
            ("Left", "Collapse", "Collapse the selected group"),
            ("i", "Details", "Show project, status, activity, lineage, native IDs, and storage"),
            ("m", "Messages", "Preview messages from the selected session"),
            ("f", "Project", "Focus the selected project; press again to show all projects"),
            *PROJECT_HELP,
            ("↑/↓ or j/k", "Move", "Move through sessions"),
            ("PgUp/PgDn", "Jump", "Move by a page; Home/End jump"),
            ("ACTIVITY", "Activity", "xt yc zp = turns, compactions, semantic user prompts"),
            ("STARTED", "Started", "When the session began; UPDATED is its latest activity"),
            ("OPEN", "Live status", "● running or Ⅱ paused in a live terminal"),
            ("Ctrl-F or /", "Search", "Enter search mode; command keys are then search text"),
            (
                "is:open",
                "Search filters",
                "Search syntax also supports tool:, dir:, name:, and origin:",
            ),
            (
                "Tab",
                "Tool preset",
                "Cycle single-tool presets: All → "
                + " → ".join(adapter.short_label for adapter in REGISTRY.adapters()),
            ),
            ("t", "Tools", "Choose any combination of tools to show"),
            ("o", "Origins", "Cycle Human → Cross → Agent → Super(visor) → All origins"),
            (
                "S",
                "Supervisor",
                "Open or create the supervisor of the selected session; "
                "on a supervisor, go to its target",
            ),
            ("v", "Visibility", "Cycle Visible → Hidden → Visible + hidden"),
            ("z", "Compression", "Cycle Uncompressed → Compressed → both"),
            ("Z", "Compress", "Compress the selected session, or decompress it"),
            (
                "A",
                "Show all",
                "Show every session: all origins, visible and hidden, compressed or not",
            ),
            ("H", "Hidden", "Show every hidden session across all origins"),
            ("r", "Rename", "Rename; an empty name restores the vendor/original title"),
            ("h", "Hide", "Hide or unhide the selected native session (never deletes it)"),
            ("Delete / D", "Delete", "Review and permanently delete the selected native session"),
            ("d", "Directory", "Choose a directory from a searchable list"),
            ("s", "Sort", "Sort by recent, title, directory, messages ↓, or open first"),
            ("p", "Launch mode", "Cycle Safe → Dangerous → Custom launch mode"),
            ("R", "Rules", "Add, toggle, or remove rule files for session launches"),
            ("Ctrl-R", "Refresh", "Refresh the session index"),
            ("x", "Harness", "Cycle launch harness; the other one gets a bridged copy"),
            ("Esc", "Clear search", "Leave search mode, then clear an active search"),
            ("Symbols", "Legend", "*- unnamed · › selected · ⊘ hidden · ● open · Ⅱ paused."),
            ("y / other", "Confirmation", "Press y to confirm; any other key cancels"),
            ("q", "Quit", "Quit"),
        ]
        if getattr(self, "view", "sessions") == "projects":
            lines = [*PROJECT_HELP, *(line for line in lines if line not in PROJECT_HELP)]
        offset = 0
        while True:
            height, width = self.screen.getmaxyx()
            # Reserve two header and two footer rows; leave the last column unused.
            available = max(1, width - 2)
            key_width = min(11, max(1, available // 3))
            title_width = min(13, max(1, available // 4))
            description_width = max(1, available - key_width - title_width - 2)
            rows = []
            for key, title, description in lines:
                columns = [
                    textwrap.wrap(value, column_width) or [""]
                    for value, column_width in (
                        (key, key_width),
                        (title, title_width),
                        (description, description_width),
                    )
                ]
                for index in range(max(map(len, columns))):
                    rows.append(
                        tuple(column[index] if index < len(column) else "" for column in columns)
                    )
            page = max(1, height - 4)
            maximum = max(0, len(rows) - page)
            offset = max(0, min(offset, maximum))
            self.screen.erase()
            self.add(0, 0, "AI SESSIONS — HELP", self.style("accent", curses.A_BOLD), available)
            self.add(
                1,
                0,
                "Key".ljust(key_width + 1) + "Action".ljust(title_width + 1) + "Description",
                self.style("muted"),
                available,
            )
            for y, (key, title, description) in enumerate(rows[offset : offset + page], 2):
                self.add(y, 0, key, self.style("accent", curses.A_BOLD), key_width)
                self.add(y, key_width + 1, title, curses.A_BOLD, title_width)
                self.add(y, key_width + title_width + 2, description, 0, description_width)
            self.add(
                height - 2, 0, "Up/Down PgUp/PgDn Home/End: scroll", self.style("muted"), available
            )
            self.add(
                height - 1,
                0,
                f"q/Esc: back  {offset + 1}-{min(offset + page, len(rows))}/{len(rows)}",
                self.style("muted"),
                available,
            )
            self.screen.refresh()
            try:
                key = self.screen.get_wch()
            except curses.error:
                continue
            if key in ("q", "\x1b"):
                return
            if key in (curses.KEY_DOWN, "j"):
                offset += 1
            elif key in (curses.KEY_UP, "k"):
                offset -= 1
            elif key == curses.KEY_NPAGE:
                offset += page
            elif key == curses.KEY_PPAGE:
                offset -= page
            elif key == curses.KEY_HOME:
                offset = 0
            elif key == curses.KEY_END:
                offset = maximum

    def confirmation_key(self):
        self._set_input_timeout(-1)
        try:
            while True:
                try:
                    return self.screen.get_wch()
                except curses.error:
                    continue
        finally:
            self._set_input_timeout(100 if self.refresh is not None else 1000)

    def preview_selected(self) -> None:
        from .conversation_view import run

        row = self.selected_row()
        if row is not None:
            run(self.screen, row.representative)

    def confirm_missing(self, item: Session) -> Session | None:
        self.message = "Y open from ~ · Esc cancel · Saved directory is missing."
        self.draw()
        key = self.confirmation_key()
        self.message = ""
        if isinstance(key, str) and key.casefold() == "y":
            return replace(item, cwd=str(HOME))
        return None

    def confirm_recovery(self, row: ViewRow) -> Session | None:
        item = row.representative
        self.message = (
            "Y recover copy · Esc cancel · "
            f"{tool_label(item.tool)} → {tool_label(active_launch_tool(item))}; other copies kept."
        )
        self.draw()
        while True:
            try:
                key = self.screen.get_wch()
                break
            except curses.error:
                continue
        if not isinstance(key, str) or key.casefold() != "y":
            self.message = "Recovery cancelled; nothing changed."
            return None
        try:
            chosen = self.state.recover_session(item)
        except (BridgeError, OSError) as error:
            self.message = str(error)
            return None
        self.sessions = [chosen if member.key == chosen.key else member for member in self.sessions]
        self.state.apply(self.sessions)
        self.message = "Recovered this copy; other histories were preserved separately."
        return chosen

    def confirm_take_over(self, item: Session) -> Session | None:
        """Stop the process running ``item`` elsewhere so it can resume here."""
        from .detached import is_busy
        from .platforms.windows import is_detached, process_started, stop_process_tree

        pid = item.open_pid
        started = process_started(pid)
        if not started:
            return item
        since = dt.datetime.fromtimestamp(started).strftime("%b %d %H:%M")
        detached = is_detached(pid)
        # A detached copy that is between turns has nothing left to lose.
        if not detached or is_busy(item):
            where = (
                "lost its terminal but is still working"
                if detached
                else "is already running in another terminal"
            )
            self.message = (
                f"Y stop & resume · Esc cancel · This session {where} (PID {pid}, since {since})."
            )
            self.draw()
            while True:
                try:
                    key = self.screen.get_wch()
                    break
                except curses.error:
                    continue
            if not (isinstance(key, str) and key.casefold() == "y"):
                self.message = "Left the running session alone."
                return None
        self.message = f"Stopping PID {pid}..."
        self.draw()
        problem = stop_process_tree(pid, started)
        if problem:
            self.message = problem
            return None
        return replace(item, is_open=False, open_pid=0)

    def open_view_row(self, chosen_row: ViewRow) -> Session | None:
        """Carry out Enter on one session row; return the session to launch, if any."""
        chosen = chosen_row.target
        if chosen is None:
            if chosen_row.expandable:
                self.expanded.add(chosen_row.row_id)
                self.keep_selection(chosen_row.row_id)
                self.message = "Group expanded; choose a native session."
                return None
            elif (
                chosen_row.representative.conversation_blocker or chosen_row.representative.diverged
            ) and len(chosen_row.members) == 1:
                chosen = self.confirm_recovery(chosen_row)
                if chosen is None:
                    return None
            else:
                self.message = blocked_row_message(chosen_row)
                return None
        chosen = self.restore_to_open(chosen_row, chosen)
        if chosen is None:
            return None
        if chosen.is_open and IS_WINDOWS:
            # Windows Terminal cannot be asked to raise one tab, so
            # resume here instead, once the running copy has stopped:
            # two writers on one session interleave its history.
            chosen = self.confirm_take_over(chosen)
            detect_open_sessions(self.sessions)
            if chosen is None:
                return None
        elif chosen.is_open:
            focused, message = focus_open_session(chosen, self.launch_config)
            if focused:
                # The desktop focus moves away from this browser, but
                # keep it alive so returning to its terminal preserves
                # the current query, filters, and selection.
                self.message = message
                detect_open_sessions(self.sessions)
                return None
            self.message = message
            detect_open_sessions(self.sessions)
            return None
        if chosen.cwd and not Path(chosen.cwd).is_dir():
            chosen = self.confirm_missing(chosen)
        if chosen:
            self.exact_native_selection = (
                len(chosen_row.all_members) == 1 and active_launch_tool(chosen) == chosen.tool
            )
            return chosen
        return None

    def run(self) -> Session | None:
        self._set_input_timeout(100 if self.refresh is not None else 1000)
        rows_changed = True
        idle = False
        while True:
            if rows_changed:
                self.invalidate_rows()
                rows_changed = False
            self._rows_memo = True
            # While waiting for the refresh, input times out ten times a second.  An
            # unchanged screen is not redrawn then: the redraws competed with the
            # refresh for the interpreter and made it several times slower.
            changed = self.apply_refresh()
            changed = self.apply_quick_reread() or changed
            changed = self.refresh_handles() or changed
            if changed or not idle:
                self.draw()
            if not self._quick_started:
                self.start_quick_reread()
            idle = False
            try:
                key = self.screen.get_wch()
            except curses.error:
                idle = True
                continue
            self.message = ""
            if not self._keeps_rows(key):
                self._rows_memo = False
                rows_changed = True
            rows = self._current_rows()
            page = max(1, self.screen.getmaxyx()[0] - 12)

            if key == curses.KEY_DC or (not self.searching and key == "D"):
                self.run_modal(self.delete_selected)
            elif key in (curses.KEY_UP, "\x10") or (not self.searching and key == "k"):
                self.selected = max(0, self.selected - 1)
            elif key in (curses.KEY_DOWN, "\x0e") or (not self.searching and key == "j"):
                self.selected = min(max(0, len(rows) - 1), self.selected + 1)
            elif key == curses.KEY_PPAGE:
                self.selected = max(0, self.selected - page)
            elif key == curses.KEY_NPAGE:
                self.selected = min(max(0, len(rows) - 1), self.selected + page)
            elif key == curses.KEY_HOME or (not self.searching and key == "g"):
                self.selected = 0
            elif key == curses.KEY_END or (not self.searching and key == "G"):
                self.selected = max(0, len(rows) - 1)
            elif not self.searching and key == "P":
                self.toggle_view()
            elif self.handles_project_key(key):
                outcome = self.project_key(key)
                if outcome is not None:
                    return outcome
            elif not self.searching and key in (" ", curses.KEY_RIGHT):
                if not self.toggle_expansion():
                    self.message = (
                        blocked_row_message(self.selected_row())
                        if self.selected_row()
                        and self.selected_row().representative.conversation_blocker
                        else "This row has no expandable members."
                    )
            elif not self.searching and key == curses.KEY_LEFT:
                row = self.selected_row()
                if row is not None and "/member:" in row.row_id:
                    parent_id = row.row_id.split("/member:", 1)[0]
                    self.expanded.discard(parent_id)
                    self.keep_selection(parent_id)
                elif not self.toggle_expansion(collapse=True):
                    self.message = "This row is not expanded."
            elif key in ("\n", "\r", curses.KEY_ENTER):
                rows = self.view_rows()
                if rows and self.refresh is not None:
                    # Only what this row depends on is checked, so Enter does not wait
                    # for every other session to be reread.
                    row_id = rows[self.selected].row_id
                    try:
                        checked = self.check_before_open(rows[self.selected])
                    except Exception:
                        checked = False
                    if checked:
                        self.keep_selection(row_id)
                    else:
                        self.finish_refresh()
                rows = self.view_rows()
                if rows:
                    chosen = self.open_view_row(rows[self.selected])
                    if chosen is not None:
                        return chosen
            elif key == "\t":
                self.cycle_tool()
            elif key == curses.KEY_BTAB:
                self.cycle_tool(backwards=True)
            elif key == "\x1b":
                if self.searching:
                    self.searching = False
                elif self.query:
                    previous = self.selected_id()
                    self.query = ""
                    self.keep_selection(previous)
                else:
                    return None
            elif key in (curses.KEY_BACKSPACE, "\x7f", "\b"):
                if self.query:
                    previous = self.selected_id()
                    self.query = self.query[:-1]
                    self.keep_selection(previous)
                self.searching = True
            elif key == "\x15":  # Ctrl-U
                self.query = ""
                self.selected = 0
            elif key == "\x17":  # Ctrl-W
                self.query = (
                    self.query.rstrip().rsplit(" ", 1)[0] if " " in self.query.rstrip() else ""
                )
                self.selected = 0
            elif not self.searching and key == "q":
                return None
            elif not self.searching and key == "?":
                self.run_modal(self.help)
            elif not self.searching and key == "t":
                self.run_modal(self.tool_picker)
            elif not self.searching and key == "d":
                self.run_modal(self.directory_picker)
            elif not self.searching and key == "s":
                self.cycle_sort()
            elif not self.searching and key == "p":
                self.cycle_launch_mode()
            elif not self.searching and key == "R":
                self.run_modal(self.rules_picker)
            elif not self.searching and key == "o":
                self.cycle_origin()
            elif not self.searching and key == "v":
                self.cycle_visibility()
            elif not self.searching and key == "x":
                self.cycle_launch_tool()
            elif not self.searching and key == "i":
                self.run_modal(self.details)
            elif not self.searching and key == "m":
                self.run_modal(self.preview_selected)
            elif not self.searching and key == "S":
                outcome = self.supervise_selected()
                if outcome is not None:
                    return outcome
            elif not self.searching and key == "f":
                self.focus_selected_project()
            elif not self.searching and key == "r":
                self.rename_selected()
            elif not self.searching and key == "h":
                self.toggle_hidden()
            elif not self.searching and key == "z":
                self.cycle_compression()
            elif not self.searching and key == "Z":
                self.toggle_compression()
            elif not self.searching and key == "A":
                self.tool = "all"
                self.origin = "all"
                self.visibility = "all"
                self.compression = "both"
                self.directory = ""
                self.project_focus = ""
                self.query = ""
                self.keep_selection()
            elif not self.searching and key == "H":
                self.tool = "all"
                self.origin = "all"
                self.visibility = "hidden"
                self.compression = "both"
                self.directory = ""
                self.project_focus = ""
                self.query = ""
                self.keep_selection()
            elif not self.searching and key == "a":
                # Kept as a quick v1-compatible All/Human toggle.
                previous = self.selected_id()
                self.origin = "all" if self.origin != "all" else "human"
                self.keep_selection(previous)
            elif key == "\x12":  # Ctrl-R
                self.begin_refresh()
            elif key == "\x06" or (not self.searching and key == "/"):  # Ctrl-F or /
                self.searching = True
            elif isinstance(key, str) and key.isprintable():
                previous = self.selected_id()
                self.searching = True
                self.query += key
                self.keep_selection(previous)


def custom_mode_notice(config: LaunchConfig, provider: str | None = None) -> str:
    """Explain why custom launch mode is adding nothing to the provider command."""
    if provider is not None:
        provider_label = tool_label(provider)
        setting = (
            f"launch.custom.{provider}_args"
            if provider in ("claude", "codex")
            else f"[launch.providers.{provider}] custom_args"
        )
        return (
            f"sessions: custom launch mode has no arguments configured for {provider_label}, "
            f"so it starts with provider defaults; set {setting} in {config.path}"
        )
    return (
        "sessions: custom launch mode has no arguments configured, so sessions "
        "start with provider defaults; set launch.custom.claude_args or "
        f"launch.custom.codex_args in {config.path}"
    )


def command_for(session: Session, config: LaunchConfig) -> list[str]:
    """Build the resume command; the session must already resume in that tool.

    Storage quirks such as subagent parents and non-interactive visibility
    describe how the *recording* provider filed the session, so they apply
    only when resuming there.  A bridged copy is an ordinary new session.
    """
    tool = active_launch_tool(session)
    if session.conversation_id and tool != session.tool:
        raise BridgeError(
            f"{tool_label(tool)} cannot trust a heuristic counterpart for tracked conversation "
            f"{session.conversation_id[:8]}; resolve and bridge the conversation first"
        )
    if session_needs_bridge(session, tool):
        raise BridgeError(
            f"{tool_label(tool)} cannot resume a "
            f"{tool_label(session.tool)} session id directly; "
            "bridge a copy across first"
        )
    native = tool == session.tool
    try:
        adapter = REGISTRY.get(tool)
    except KeyError:
        raise BridgeError(f"unknown harness: {tool}") from None
    resume = adapter.resume_args
    if isinstance(resume, Unsupported):
        raise BridgeError(f"{adapter.label} cannot resume sessions: {resume.reason}")
    try:
        source = SourceKind(session.source)
    except ValueError:
        raise BridgeError(f"invalid source kind for {session.tool}: {session.source!r}") from None
    try:
        source_adapter = REGISTRY.get(session.tool)
    except KeyError:
        raise BridgeError(f"unknown recording harness: {session.tool}") from None
    if source not in source_adapter.source_kinds:
        raise BridgeError(f"{session.tool} does not declare source kind {source.value!r}")
    argv = config.provider_prefix(tool)
    provider_prefix_length = len(config.provider_command(tool))
    argv += resume(
        session_id=session.launch_target(tool),
        source=source,
        resume_id=session.resume_target,
        parent_id=session.parent_id,
        native=native,
    )
    argv += resume_name_args(session, tool)
    from .messaging.launch import arguments as messaging_arguments
    from .session_rules import apply_rules
    from .team_policy import team_rule, team_session

    extra = ""
    if team_session(getattr(session, "session_role", "")):
        argv += list(REGISTRY.get(tool).no_question_args)
        extra = team_rule()
    argv = messaging_arguments(argv, tool, prefix_length=provider_prefix_length)
    return apply_rules(
        config, tool, argv, prefix_length=provider_prefix_length, cwd=session.cwd, extra=extra
    )


def resume_name_args(session: Session, tool: str) -> list[str]:
    """Launch arguments that keep a named session's name visible after it resumes."""
    from .handle_titles import launch_title, titled_by_handle

    title = _clean_title(session.title)
    if titled_by_handle(session):
        title = launch_title(session, title)
    elif not session.named or not title or session.source == "subagent":
        return []
    hook = REGISTRY.get(tool).resume_name_args
    return [] if isinstance(hook, Unsupported) else hook(title)


def compressed_message(session: Session) -> str:
    return (
        f"{tool_label(session.tool)} session {session.session_id} is compressed; decompress it "
        f"first: sessions --decompress {session.session_id}, or Z in the browser"
    )


def prepare_launch(
    session: Session,
    *,
    state: UserState | None = None,
    config: LaunchConfig | None = None,
    tool_calls: bool = True,
    latest_window: bool = True,
    exact_native: bool = False,
) -> tuple[Session, str]:
    """Ensure the selected harness has something to resume; return a note.

    Reuses a previously bridged copy while the source has not moved on, so
    repeatedly launching the same pairing continues one conversation rather
    than spawning a new snapshot each time.
    """
    from .retention import decompress_session, needs_restore, sync_storage

    tool = active_launch_tool(session)
    conversation_id = session.conversation_id
    sync_storage(session)
    if session.compressed:
        raise BridgeError(compressed_message(session))
    if needs_restore(session):
        try:
            leftover = decompress_session(session)
        except CompressionError as error:
            raise BridgeError(str(error)) from error
        if leftover:
            print(f"sessions: {leftover}", file=sys.stderr)
    if exact_native:
        if tool != session.tool:
            raise BridgeError("an exact native reopen cannot switch harnesses")
        # Terminal memory already identifies the branch. Reopening it is not a
        # request to select a conversation head or follow legacy counterpart hints.
        return replace(
            session, launch_tool="", launch_targets={session.tool: session.session_id}
        ), ""
    if state is not None:
        source, target, conversation_id = state.resolve_launch(session, tool)
        for resolved in (source, target):
            if resolved is not None and resolved.compressed:
                raise BridgeError(compressed_message(resolved))
        if target is not None:
            target.launch_tool = ""
            state.note_handoff(conversation_id, target.tool, target.session_id)
            if target.key == session.key:
                return target, ""
            return target, (
                f"Continuing the {tool_label(tool)} copy—the current materialization of "
                f"conversation {conversation_id[:8]} ({target.session_id})."
            )
        session = source
        session.launch_tool = tool
    if tool == session.tool:
        return session, ""
    stale = ""
    # Transcript-derived launch targets are only legacy counterpart hints. A
    # tracked conversation's members are authoritative, so never let an
    # unrelated hint override the head resolution above.
    recorded = session.launch_target(tool) if not conversation_id else ""
    if recorded:
        if native_session_exists(tool, recorded):
            return session, ""
        # The reference was matched out of transcript text, so it may never
        # have been a session at all.  Fall through and make a real one.
        stale = (
            f"The recorded {tool_label(tool)} counterpart {recorded} does not exist; "
            "copying the conversation across instead. "
        )

    def attach(session_id: str, storage: str = "") -> Session:
        if storage:
            target = replace(
                session,
                slug="",
                tool=tool,
                session_id=session_id,
                storage=storage,
                source="interactive",
                auxiliary=False,
                origin="cross",
                resume_id=session_id,
                parent_id="",
                launch_targets={tool: session_id},
                launch_tool="",
                # The bridge just named the copy; the source's harness title is not its own.
                provider_title="",
            )
            if state is not None:
                from .references import assign_sessions

                assign_sessions([target], state.slugs)
            return target
        return replace(
            session,
            launch_targets={**session.launch_targets, tool: session_id},
            launch_tool=tool,
        )

    if state is not None and not conversation_id:
        existing = state.bridge_for(session, tool)
        if existing:
            return attach(existing), (
                f"{stale}Continuing the {tool_label(tool)} copy of this session ({existing})."
            )
        conversation_id = state.conversation_id_for(session, create=True)
    target_cwd = strip_extended_prefix(session.cwd) or str(HOME)
    target_command = tuple(
        config.provider_command(tool) if config is not None else REGISTRY.get(tool).default_command
    )
    prepared = prepare_target(
        tool,
        command=target_command,
        cwd=target_cwd,
        options=config.provider_options(tool) if config is not None else None,
    )
    budget = resolve_budget(
        tool,
        max_tokens=config.bridge_max_tokens if config is not None else None,
        max_chars=config.bridge_max_chars if config is not None else None,
        migrated=config.bridge_max_chars_migrated if config is not None else False,
        policy=prepared.budget_policy,
    )
    if state is not None:
        # Settle the history before the copy exists, so the copy's step is dated.
        state.history(conversation_id)
    result = bridge(
        source_tool=session.tool,
        target_tool=tool,
        session_id=session.session_id,
        storage=session.storage,
        cwd=target_cwd,
        title=session.title,
        budget=budget,
        prepared_target=prepared,
        target_command=target_command,
        tool_calls=tool_calls,
        latest_window=latest_window,
        conversation_id=conversation_id,
        allow_lossy=config.bridge_allow_lossy if config is not None else False,
    )
    if state is not None:
        # One write for both: the state file is rewritten whole each time.
        with state.lock:
            state.set_bridge(
                session,
                tool,
                result.session_id,
                result.storage,
                source_checkpoint=result.source_checkpoint,
                target_checkpoint=result.target_checkpoint,
                save=False,
            )
            state.note_handoff(conversation_id, tool, result.session_id, save=False)
            state.save()
    carried = (
        f"{result.turns} source message(s), assembled as {result.written_turns} target message(s)"
    )
    if result.calls:
        carried += f" and {result.calls} summarised tool call(s)"
    dropped = f", {result.dropped} older message(s) dropped to fit" if result.dropped else ""
    truncated = (
        f", {result.truncated} anchor message(s) truncated to fit" if result.truncated else ""
    )
    budget_notice = (
        f" Applied bridge budget: approximately {result.budget.tokens:,} tokens / "
        f"{result.budget.chars:,} projected characters ({result.budget.origin})."
    )
    if result.budget.clamped:
        budget_notice += " The configured token budget was raised to the safe bridge minimum."
    if result.budget.origin == "target-default":
        budget_notice += (
            " This target policy replaces the previous global 950,000-character ceiling; "
            "set bridge.max_tokens to choose a different ceiling."
        )
    elif result.budget.origin == "target-default-migrated":
        budget_notice += " Migrated the legacy 950,000-character default to target policy."
    elif result.budget.over_policy:
        budget_notice += (
            " The legacy max_chars override exceeds target policy; delete it or set "
            "max_tokens to change this."
        )
    note = (
        f"{stale}Copied {carried} into a new {tool_label(tool)} session "
        f"{result.session_id}{dropped}{truncated}.{budget_notice}"
    )
    if result.notices:
        note += " " + " ".join(result.notices)
    return attach(result.session_id, result.storage), note


def ask(question: str) -> bool:
    if os.environ.get("AI_SESSIONS_TAKE_OVER") == "1":
        print(f"sessions: {question} yes (taking over)", file=sys.stderr)
        return True
    try:
        return input(f"sessions: {question} [y/N] ").strip().casefold() in ("y", "yes")
    except (EOFError, OSError):
        return False


def make_room(session: Session, others: Iterable[Session]) -> bool:
    """Stop what would share this terminal or this session with the new launch.

    A harness left detached in this tab garbles the next one's input, and a
    second copy of ``session`` elsewhere would interleave its history.  Both
    are stopped quietly when idle; anything working, or still attached to
    another terminal, is only stopped if the user says so.
    """
    from .detached import detached_sessions, is_busy
    from .platforms.windows import console_pids, is_detached, process_started, stop_process_tree

    candidates = [item for item in others if item.key != session.key]
    candidates.append(session)
    known = detect_open_sessions(candidates)
    here = set(console_pids())
    targets = [item for item in detached_sessions(candidates) if item.open_pid in here]
    if session.is_open and all(item.open_pid != session.open_pid for item in targets):
        targets.append(session)
    from .workspaces.launch import is_managed_pane

    if (targets or not known) and is_managed_pane():
        print(
            "sessions: workspace launch skipped; a session is running or liveness is unknown.",
            file=sys.stderr,
        )
        return False
    for item in targets:
        title = display_title(item)
        detached = is_detached(item.open_pid)
        if not detached and not ask(
            f"{title!r} is open in another terminal (PID {item.open_pid}). Stop it and resume here?"
        ):
            print("sessions: left the running session alone.", file=sys.stderr)
            return False
        if (
            detached
            and is_busy(item)
            and not ask(
                f"{title!r} lost its terminal but is still working (PID {item.open_pid}). Stop it?"
            )
        ):
            print("sessions: left it running; try again once it is idle.", file=sys.stderr)
            return False
        started = process_started(item.open_pid)
        problem = stop_process_tree(item.open_pid, started) if started else ""
        if problem:
            print(f"sessions: {problem}", file=sys.stderr)
            return False
        if detached:
            print(f"sessions: stopped {title!r}, which had lost its terminal.", file=sys.stderr)
        item.is_open = False
        item.open_pid = 0
    return True


def _adopt_account_copy(session: Session, tool: str, pid: int, started: float) -> Session:
    """Follow only a verified native fork created by this process."""
    adapter = REGISTRY.get(tool)
    current = adapter.current_session
    forked_from = adapter.forked_from
    if not callable(current) or not callable(forked_from):
        return session
    ref = current(pid, started)
    if (
        not ref
        or ref.session_id == session.session_id
        or forked_from(ref.storage) != session.session_id
    ):
        return session
    copy = replace(
        session,
        session_id=ref.session_id,
        storage=ref.storage,
        launch_targets={},
        launch_tool="",
        _resume_account_args=(),
    )
    from .handles import HandleStore

    HandleStore().link(session, copy)
    if session.supervises:
        from .supervisor.store import load_hook_state, save_hook_state

        hook_state = load_hook_state(session.supervises)
        if hook_state is None or hook_state.native_session_id != session.session_id:
            raise ValueError("supervisor identity changed while adopting the account copy")
        offset = os.stat(ref.storage).st_size
        save_hook_state(replace(hook_state, native_session_id=ref.session_id, own_offset=offset))
    from .detached import remember

    remember(copy, tool, pid, started)
    return copy


def run_harness(session: Session, command: list[str], *, env: dict[str, str] | None = None) -> int:
    from .workspaces.launch import launch_slot

    try:
        with launch_slot(session, active_launch_tool(session)):
            return _run_harness(session, command, **({"env": env} if env is not None else {}))
    except ValueError as error:
        print(f"sessions: {error}", file=sys.stderr)
        return 2


def _run_harness(session: Session, command: list[str], *, env: dict[str, str] | None = None) -> int:
    """Run the harness here and remember that this tab runs ``session``.

    A harness that declares ``contain_launch`` runs inside a kill-on-close
    job so it cannot outlive this launcher; one that may start a daemon
    other windows share is left out, since that daemon must outlive it.
    """
    from .detached import mark_closed, remember, terminal_id, was_detached
    from .platforms.windows import KillOnCloseJob, process_started

    tool = active_launch_tool(session)
    from .messaging.launch import prepare as prepare_messaging

    prepare_messaging(command, tool)
    kwargs = {"env": env} if env is not None else {}
    if REGISTRY.get(tool).contain_launch:
        process, job = KillOnCloseJob.start(command, **kwargs)
    else:
        process, job = subprocess.Popen(command, **kwargs), None  # noqa: S603
    started = process_started(process.pid)
    remember(session, tool, process.pid, started)
    try:
        while True:
            try:
                code = process.wait(timeout=1 if session._resume_account_args else None)
                break
            except subprocess.TimeoutExpired:
                try:
                    session = _adopt_account_copy(session, tool, process.pid, started)
                except (OSError, ValueError) as error:
                    print(f"sessions: could not track account copy: {error}", file=sys.stderr)
            except KeyboardInterrupt:
                # Ctrl-C reaches the harness through the shared console;
                # it decides what that means.
                continue
    finally:
        if job is not None:
            job.release()
    global _restart_into
    wanted = mark_closed(process.pid)
    if wanted is not None:
        _restart_into = wanted
        where = f" in {tool_label(wanted, short=False)}" if wanted and wanted != tool else ""
        print(f"sessions: restarting {display_title(session)!r}{where}…", file=sys.stderr)
    elif was_detached(process.pid):
        print(
            f"sessions: detached {display_title(session)!r}; "
            "run `sessions --reattach` to bring it back here, or open it in any terminal.",
            file=sys.stderr,
        )
    elif terminal_id():
        print(
            f"sessions: closed {display_title(session)!r}; "
            "run `sessions --reopen` to open it again here.",
            file=sys.stderr,
        )
    return code


# Set when the harness that just exited was stopped by `sessions --restart`:
# the harness to reopen it in, or "" for the one it ran in.
_restart_into: str | None = None
_requested_backend: str | None = None


def restart_here(launch_tool: str = "", *, reference: str | None = None) -> int:
    """Stop the harness this command runs inside, so its launcher reopens the session.

    Meant for ``! sessions --restart`` typed in the harness itself.  The
    launcher that started the harness waits for it, sees the request, and
    reopens the session the way ``--reopen`` does, with settings, names and
    login read afresh.  ``launch_tool`` names another harness to reopen it
    in, copying the conversation across first.
    """
    from . import launch_backends
    from .detached import (
        _live_remembered,
        closed,
        remembered,
        request_restart,
        running_here,
        stop_for_restart,
        terminal_id,
        unique_pane_key,
    )

    if reference:
        matches = [
            (key, entry)
            for key, entry in remembered().items()
            if reference
            in (entry.get("session_id"), f"{entry.get('tool')}:{entry.get('session_id')}")
            and entry.get("new_launcher")
            and _live_remembered(entry)
            and launch_backends.attach_spec(
                entry["tool"], launch_backends.recorded(entry["tool"], entry["session_id"])
            )
        ]
        if len(matches) != 1:
            print("sessions: no unique live pilot session matches that exact ID.", file=sys.stderr)
            return 2
        found = matches[0]
    else:
        found = running_here()
    if found is None:
        terminal = terminal_id()
        if terminal:
            recent = closed()
            pane = unique_pane_key(terminal, {**remembered(), **recent})
            if pane in recent:
                return main(["--reopen", *(["--launch-tool", launch_tool] if launch_tool else [])])
        print(
            "sessions: --restart works inside a session that `sessions` opened in Windows "
            "Terminal or in a pane with one saved closed session. Use `ses open HANDLE` "
            "to choose a specific session.",
            file=sys.stderr,
        )
        return 2
    key, entry = found
    tool = str(entry.get("tool", ""))
    attach = launch_backends.attach_spec(
        tool, launch_backends.recorded(tool, entry.get("session_id"))
    )
    target_tool, backend_name = launch_backends.split(launch_tool)
    if attach and launch_tool:
        print("sessions: restart the Qwen4 pilot without a harness override.", file=sys.stderr)
        return 2
    if backend_name:
        try:
            record = launch_backends.prepare(
                target_tool, backend_name, cwd=entry.get("cwd") or os.getcwd()
            )
            launch_backends.environment(target_tool, record)
        except ValueError as error:
            print(f"sessions: {error} Nothing was stopped.", file=sys.stderr)
            return 2
    if launch_tool == tool:
        launch_tool = ""
    if launch_tool and target_tool not in REGISTRY.bridge_targets():
        # Checked before anything stops, so a session is never closed for nothing.
        print(
            f"sessions: {tool_label(launch_tool, short=False)} cannot take a conversation "
            "from another harness; the session was left running.",
            file=sys.stderr,
        )
        return 2
    if entry.get("restart_error"):
        print(f"sessions: {entry['restart_error']}", file=sys.stderr)
        return 2
    target_adapter = REGISTRY.get(target_tool or tool)
    interactive_override = getattr(target_adapter, "interactive_command", None)
    if callable(interactive_override):
        try:
            interactive_override(list(target_adapter.default_command))
        except (OSError, ValueError) as error:
            print(f"sessions: {error} Nothing was stopped.", file=sys.stderr)
            return 2
    # The pilot launched with a preallocated native ID and isolated storage.
    # Its native claims are intentionally absent from the regular profile.
    if entry.get("new_launcher") and not attach:
        from .detached import remember
        from .new_session import _identify
        from .platforms.windows import process_started

        if process_started(int(entry["pid"])) != float(entry["started"]):
            print(
                "sessions: the original client process is gone; nothing was stopped.",
                file=sys.stderr,
            )
            return 2
        try:
            current = _identify(
                REGISTRY.get(tool),
                int(entry["pid"]),
                float(entry["started"]),
                str(entry.get("cwd") or os.getcwd()),
            )
        except (OSError, ValueError):
            current = None
        if current is None:
            adapter = REGISTRY.get(tool)
            hooks = adapter.messaging
            sid = (
                os.environ.get(hooks.sender_environment, "")
                if hooks and hooks.sender_environment
                else ""
            )
            if sid and sid == entry.get("session_id"):
                from .new_session import _from_ref

                ref = adapter.resolve(sid)
                if ref is not None:
                    current = _from_ref(adapter, ref, str(entry.get("cwd") or os.getcwd()))
        if current is None:
            print(
                "sessions: could not verify the current session; retry shortly. Nothing was stopped.",
                file=sys.stderr,
            )
            return 2
        remember(
            current,
            tool,
            int(entry["pid"]),
            float(entry["started"]),
            terminal=key,
            new_launcher=True,
        )
        entry = {**entry, "session_id": current.session_id, "title": current.title}
    names = REGISTRY.get(tool).liveness_executables if tool in REGISTRY else frozenset()
    request_restart(key, launch_tool)
    where = (
        f" in {launch_tool if backend_name else tool_label(launch_tool, short=False)}"
        if launch_tool
        else ""
    )
    print(f"sessions: restarting {entry.get('title') or entry.get('session_id')!r}{where}…")
    sys.stdout.flush()
    problem = stop_for_restart(int(entry["pid"]), float(entry.get("started", 0) or 0), names)
    if problem:
        print(f"sessions: {problem}", file=sys.stderr)
        return 1
    return 0


def detach_main(argv: list[str]) -> int:
    """Stop a session's harness in whichever terminal runs it, keeping the conversation.

    With no session named, the one this command runs inside is detached
    (``! ses detach``).  The tab keeps its record, so ``sessions --reattach``
    brings it back there; ``ses open HANDLE`` resumes it anywhere else.
    """
    parser = argparse.ArgumentParser(
        prog="sessions detach",
        description=(
            "Stop a session's harness in the terminal running it. The conversation is kept: "
            "sessions --reattach brings it back to that terminal, and ses open HANDLE resumes "
            "it in any other."
        ),
    )
    parser.add_argument(
        "session",
        nargs="?",
        help="handle, slug or ID (default: the session this command runs inside)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="detach even in the middle of a turn; the reply in progress is lost",
    )
    parser.add_argument("--dry-run", action="store_true", help="show what would be detached")
    args = parser.parse_args(argv)
    if not IS_WINDOWS:
        print(
            "sessions: detach is for Windows; elsewhere use your terminal multiplexer.",
            file=sys.stderr,
        )
        return 2
    from .detached import (
        _turn_state,
        cancel_detach,
        live_entry,
        request_detach,
        running_here,
        stop_for_restart,
    )

    inside = args.session is None
    if inside:
        found = running_here()
        if found is None:
            print(
                "sessions: this shell is not inside a session that `sessions` opened. "
                "Name one instead, such as: ses detach lego-wrk-1",
                file=sys.stderr,
            )
            return 2
        key, entry = found
        name = str(entry.get("title") or entry.get("session_id") or "")
        reopen = "sessions --reattach"
    else:
        from .handle_lookup import catalog
        from .references import resolve_session

        try:
            items, state = catalog()
            item = resolve_session(args.session, items, store=state.slugs)
        except (OSError, ValueError, KeyError) as error:
            print(f"sessions: {error}", file=sys.stderr)
            return 2
        name = display_title(item)
        found = live_entry(item.tool, item.session_id)
        if found is None and item.launch_tool and item.launch_tool != item.tool:
            found = live_entry(item.launch_tool, item.launch_target(item.launch_tool) or "")
        if found is None:
            print(
                f"sessions: {name!r} is not running in a terminal that `sessions` opened; "
                "nothing to detach.",
                file=sys.stderr,
            )
            return 1
        key, entry = found
        reopen = f"ses open {item.handle}" if item.handle else "sessions --reattach"
        if not args.force:
            probe = replace(item, open_pid=int(entry["pid"]), tool=str(entry["tool"]))
            if _turn_state(probe) == "working":
                print(
                    f"sessions: {name!r} is in the middle of a turn; wait for it to finish, "
                    "or pass --force (the reply in progress is lost).",
                    file=sys.stderr,
                )
                return 1
    tool = str(entry.get("tool", ""))
    if args.dry_run:
        print(f"Would detach {name!r} ({tool_label(tool)}, PID {entry.get('pid')}).")
        return 0
    names = REGISTRY.get(tool).liveness_executables if tool in REGISTRY else frozenset()
    request_detach(key)
    print(f"sessions: detaching {name!r}…")
    sys.stdout.flush()
    problem = stop_for_restart(int(entry["pid"]), float(entry.get("started", 0) or 0), names)
    if problem:
        cancel_detach(key)
        print(f"sessions: {problem}", file=sys.stderr)
        return 1
    if not inside:
        print(f"sessions: detached {name!r}. Bring it back with {reopen}.")
    return 0


def tidy_launched_title(session: Session) -> None:
    """Drop the ``(from …)`` suffixes older bridges gave a copy, before it opens.

    The hand-offs they recorded are kept in the conversation's history, which
    ``UserState.apply`` captures first.  Only the harness's own name is tidied,
    and nothing else is pushed to it: a name chosen in the harness stands.
    """
    if not session.provider_title or active_launch_tool(session) != session.tool:
        return
    tidy = base_title(session.provider_title)
    if not tidy or tidy == session.provider_title:
        return
    note = publish_name(session, tidy)
    if note:
        print(f"sessions: {note}", file=sys.stderr)
    elif not session.renamed:
        session.title = tidy


def launch_preview(
    cwd: str, argv: list[str], *, rule_environment: tuple[Path, str] | None = None
) -> str:
    if rule_environment is not None:
        config_path, tool = rule_environment
        # Rebuild the environment on replay without printing existing environment values.
        code = (
            "import shutil, subprocess, sys; from pathlib import Path; "
            "from ai_sessions.config import LaunchConfig; "
            "env = LaunchConfig.load(Path(sys.argv[1])).rules_environment(sys.argv[2]); "
            "executable = shutil.which(sys.argv[3]) or sys.argv[3]; "
            "raise SystemExit(subprocess.call([executable, *sys.argv[4:]], env=env))"
        )
        argv = [sys.executable, "-c", code, str(config_path.resolve()), tool, *argv]

    if not IS_WINDOWS:
        return f"cd -- {shlex.quote(cwd)} && " + shlex.join(argv)
    from .session_rules import redacted_command

    if rule_environment is not None or redacted_command(argv) != argv:

        def quoted(arg: str) -> str:
            return "'" + arg.replace("'", "''") + "'"

        return f"Set-Location -LiteralPath {quoted(cwd)}; & " + " ".join(map(quoted, argv))
    return f"Set-Location -LiteralPath {subprocess.list2cmdline([cwd])}; " + (
        subprocess.list2cmdline(argv)
    )


def launch(
    session: Session,
    config: LaunchConfig,
    dry_run: bool = False,
    state: UserState | None = None,
    others: Iterable[Session] = (),
    *,
    exact_native: bool = False,
) -> int:
    from . import launch_backends

    source_record = launch_backends.recorded(session.tool, session.session_id)
    target_tool = active_launch_tool(session)
    if launch_backends.attach_spec(session.tool, source_record) or (
        _requested_backend
        and launch_backends.spec_for(target_tool, _requested_backend).get("attach")
    ):
        print(
            "sessions: Qwen4 attach requires the managed launcher; ordinary resume is unavailable.",
            file=sys.stderr,
        )
        return 2
    requested = session
    # A dry run still bridges, because the point of printing the command is
    # that it can be pasted and run, and it cannot name a copy that does not
    # exist yet.  Writing the copy is inert until something resumes it.
    try:
        session, note = prepare_launch(
            session,
            state=state,
            config=config,
            tool_calls=config.bridge_tool_calls,
            latest_window=config.bridge_latest_window,
            **({"exact_native": True} if exact_native else {}),
        )
    except BridgeError as error:
        print(f"sessions: {error}", file=sys.stderr)
        return 2
    tool = active_launch_tool(session)
    env = config.rules_environment(tool)
    session_id = session.launch_target(tool) or session.session_id
    backend = launch_backends.recorded(tool, session_id)
    if launch_backends.attach_spec(tool, backend):
        print(
            "sessions: Qwen4 attach requires the managed launcher; ordinary resume is unavailable.",
            file=sys.stderr,
        )
        return 2
    if _requested_backend:
        try:
            backend = launch_backends.prepare(tool, _requested_backend, cwd=session.cwd)
        except (OSError, ValueError) as error:
            print(f"sessions: {error}", file=sys.stderr)
            return 2
    if not dry_run and not backend and not _resume_preflight(session, tool, env):
        return 2
    if dry_run:
        if backend:
            print(
                f"sessions: this session runs on backend {backend['backend']} "
                f"({backend['model']}); its key is added from DevSecrets at launch",
                file=sys.stderr,
            )
    else:
        try:
            if backend:
                env = dict(os.environ if env is None else env)
                env.update(launch_backends.environment(tool, backend))
                if _requested_backend:
                    launch_backends.remember(tool, session_id, backend)
                print(
                    f"sessions: resuming on {backend['backend']} ({backend['model']}).",
                    file=sys.stderr,
                )
        except (OSError, ValueError) as error:
            print(f"sessions: {error}", file=sys.stderr)
            return 2
    if IS_WINDOWS and not dry_run and not make_room(requested, others):
        return 1
    if note:
        print(f"sessions: {note}", file=sys.stderr)
    if not dry_run:
        note_opened(session)
        for notice in upgrade_native_storage(session, config, state):
            print(f"sessions: {notice}", file=sys.stderr)
        tidy_launched_title(session)
    try:
        argv = command_for(session, config)
    except (OSError, ValueError) as error:
        print(f"sessions: {error}", file=sys.stderr)
        return 2
    argv[1:1] = getattr(session, "_resume_account_args", ())
    cwd = strip_extended_prefix(session.cwd) or str(HOME)
    if config.custom_args_missing(tool):
        print(custom_mode_notice(config, tool), file=sys.stderr)
    if dry_run:
        rule_environment = (config.path, tool) if env is not None else None
        print(launch_preview(cwd, argv, rule_environment=rule_environment))
        return 0
    from .harnesses import native_clients
    from .session_rules import attach_rules

    try:
        os.chdir(cwd)
        native_client = native_clients.for_tool(tool)
        if native_client is not None and len(config.provider_command(tool)) == 1:
            from .new_session import run as run_managed

            if native_client.can_resume(NativeRef(session.session_id, session.storage)):
                record_launch(session, argv, shutil.which(argv[0]) or "")
                try:
                    return run_managed(tool, argv[1:], config=config, seeded=session)
                except ValueError as error:
                    print(f"sessions: {error}", file=sys.stderr)
                    return 2
        with ExitStack() as resources:
            if IS_WINDOWS:
                # npm ships claude/codex as .cmd shims, and CreateProcess only ever
                # appends .exe when searching PATH -- it does not honour PATHEXT.
                # Resolve the shim the way the shell would before handing it over,
                # or the launch fails with WinError 2 for a command that plainly
                # works when typed.
                executable = which_with_retry(argv[0])
                if executable is None:
                    print(f"sessions: {argv[0]!r} is not on PATH", file=sys.stderr)
                    return 127
                attach_rules(REGISTRY.get(tool), argv, session, resources)
                trust_launch(tool, cwd, argv)
                record_launch(session, argv, executable)
                kwargs = {"env": env} if env is not None else {}
                return run_harness(session, [executable, *argv[1:]], **kwargs)
            trust_launch(tool, cwd, argv)
            record_launch(session, argv, shutil.which(argv[0]) or "")
            if attach_rules(REGISTRY.get(tool), argv, session, resources):
                return run_harness(session, argv, env=env)
            if env is not None:
                os.execvpe(argv[0], argv, env)
            else:
                os.execvp(argv[0], argv)
    except OSError as error:
        print(f"sessions: could not launch {argv[0]!r}: {error}", file=sys.stderr)
        return 127
    return 127


def _resume_preflight(session: Session, tool: str, env=None) -> bool:
    guard = REGISTRY.get(tool).guard_resume
    if isinstance(guard, Unsupported) or not session.storage:
        return True
    try:
        session._resume_account_args = tuple(
            guard(NativeRef(session.launch_target(tool), session.storage), env) or ()
        )
    except (OSError, ValueError) as error:
        print(f"sessions: {error}", file=sys.stderr)
        return False
    return True


def supervisor_hook_files() -> tuple[Path, Path, Path]:
    """Claude settings, Codex hooks, and the Grok supervisor hook file."""
    from .harnesses import claude as claude_harness
    from .harnesses import codex as codex_harness
    from .harnesses.grok import grok_home

    return (
        claude_harness.ADAPTER.home / "settings.json",
        codex_harness.ADAPTER.home / "hooks.json",
        grok_home() / "hooks" / "sessions-supervisor.json",
    )


def _native_session_stored(adapter: HarnessAdapter, session_id: str) -> bool:
    if not session_id:
        return False
    if isinstance(adapter.resolve, Unsupported):
        return True
    return adapter.resolve(session_id) is not None


def supervise_session(
    item: Session,
    config: LaunchConfig,
    state: UserState,
    tool: str | None = None,
    dry_run: bool = False,
) -> int:
    """Open the supervisor of ``item``, creating it (on ``tool`` or the default) if needed."""
    from .supervisor.create import SupervisorError, create_supervisor, default_supervisor_tool

    conversation_id = state.conversation_id_for(item)
    record_id = state.supervisor_for_conversation(conversation_id) if conversation_id else None
    if record_id is None:
        try:
            record_id = create_supervisor(
                state, item, tool or default_supervisor_tool(item.tool, config)
            )
        except SupervisorError as error:
            print(f"sessions: {error}", file=sys.stderr)
            return 2
    return launch_supervisor(record_id, config, state, dry_run)


def _restore_native_session(adapter: HarnessAdapter, tool: str, session_id: str) -> bool:
    """Decompress a session about to be resumed; False when that failed and was reported."""
    from .retention import decompress_session, needs_restore

    resolve = adapter.resolve
    ref = None if isinstance(resolve, Unsupported) or not session_id else resolve(session_id)
    if ref is None:
        return True
    placeholder = Session(tool, session_id, "", "", 0.0, 0.0, "", False, ref.storage)
    if not needs_restore(placeholder):
        return True
    try:
        leftover = decompress_session(placeholder)
    except CompressionError as error:
        print(f"sessions: {error}", file=sys.stderr)
        return False
    if leftover:
        print(f"sessions: {leftover}", file=sys.stderr)
    return True


def launch_supervisor(
    record_id: str,
    config: LaunchConfig,
    state: UserState,
    dry_run: bool = False,
    root: Path | None = None,
) -> int:
    """Start a new supervisor session, or resume an existing one by its native id."""
    from .handle_titles import enabled as handle_titles_enabled
    from .harnesses import native_clients
    from .references import native_key
    from .supervisor.context import supervisor_dir as supervisor_folder
    from .supervisor.create import ENV_VAR, supervisor_title
    from .supervisor.store import load_hook_state, save_hook_state

    record = state.supervisors.get(record_id)
    hook_state = load_hook_state(record_id, root)
    if record is None or hook_state is None:
        print(f"sessions: no supervisor record {record_id!r}", file=sys.stderr)
        return 2
    tool = str(record.get("tool", ""))
    if tool not in REGISTRY:
        print(f"sessions: unknown supervisor harness {tool!r}", file=sys.stderr)
        return 2
    adapter = REGISTRY.get(tool)
    cwd = strip_extended_prefix(str(record.get("cwd", ""))) or str(HOME)
    title = supervisor_title(record)
    if hook_state.native_session_id and handle_titles_enabled():
        key = native_key(tool, hook_state.native_session_id)
        title = state.handles.metadata_for([key]).get(key, {}).get("handle") or title
    if not dry_run and not _restore_native_session(adapter, tool, hook_state.native_session_id):
        return 2
    # Resume only a native session the harness actually stored; one that was started and quit
    # before its first prompt has nothing to resume, so it starts again under the same id.
    stored = None
    native_client = native_clients.for_tool(tool)
    if native_client is not None and hook_state.native_session_id:
        stored = native_client.resolve_local(hook_state.native_session_id, cwd)
    fresh = not (stored or _native_session_stored(adapter, hook_state.native_session_id))
    if fresh and not dry_run and not isinstance(adapter.create_session, Unsupported):
        # This harness cannot name a session it starts, so store one already named and
        # resume it; the tab shows the name from the start and no title is generated.
        try:
            created = adapter.create_session(cwd=cwd, name=title)
        except (BridgeError, OSError, ValueError) as error:
            print(f"sessions: could not create the supervisor session: {error}", file=sys.stderr)
            return 2
        hook_state = replace(hook_state, native_session_id=created.session_id)
        save_hook_state(hook_state, root)
        record["published_title"] = title
        state.save()
        stored = created
        fresh = False
    resolve = adapter.resolve
    if (
        stored is None
        and not fresh
        and hook_state.native_session_id
        and not isinstance(resolve, Unsupported)
    ):
        stored = resolve(hook_state.native_session_id)
    session = Session(
        tool=tool,
        session_id=hook_state.native_session_id or f"supervisor-{record_id}",
        title=title,
        cwd=cwd,
        updated=0,
        created=float(record.get("created", 0) or 0),
        preview="",
        named=True,
        storage=stored.storage if stored is not None else "",
        origin="supervisor",
    )
    session.supervises = record_id
    if not fresh and not dry_run and not _resume_preflight(session, tool):
        return 2
    if not dry_run and hook_state.native_session_id:
        from .references import assign_sessions

        assign_sessions([session], state.slugs)
    if fresh:
        hook = adapter.new_session_args
        if isinstance(hook, Unsupported):
            print(f"sessions: {adapter.label} cannot start supervisors", file=sys.stderr)
            return 2
        chosen = hook_state.native_session_id or None
        args = hook(session_id=chosen, name=title)
        if chosen and chosen not in args and not dry_run:
            # The harness picks its own id, so the hook must bind the new session afresh.
            save_hook_state(replace(hook_state, native_session_id=""), root)
        if not dry_run:
            record["published_title"] = title
            state.save()
        argv = config.provider_prefix(tool) + args
        from .messaging.launch import arguments as messaging_arguments
        from .session_rules import apply_rules

        prefix_length = len(config.provider_command(tool))
        argv = messaging_arguments(argv, tool, prefix_length=prefix_length)
        try:
            argv = apply_rules(config, tool, argv, prefix_length=prefix_length, cwd=cwd)
        except (OSError, ValueError) as error:
            print(f"sessions: {error}", file=sys.stderr)
            return 2
    else:
        if not dry_run and record.get("published_title") != title:
            # Supervisors made before names were published carry a generated title.
            note = publish_name(session, title)
            if note:
                print(f"sessions: {note}", file=sys.stderr)
            else:
                record["published_title"] = title
                state.save()
        try:
            argv = command_for(session, config)
        except (BridgeError, OSError, ValueError) as error:
            print(f"sessions: {error}", file=sys.stderr)
            return 2
        argv[1:1] = getattr(session, "_resume_account_args", ())
    # Providers may need per-thread preparation instead of extra CLI directories.
    # The supervisor reads its briefs and writes its ledger outside the project.
    folder = str(supervisor_folder(record_id, root))
    with ExitStack() as resources:
        try:
            if not isinstance(adapter.supervisor_launch, Unsupported):
                argv = adapter.supervisor_launch(
                    argv,
                    session_id=hook_state.native_session_id,
                    cwd=cwd,
                    directory=folder,
                    dry_run=dry_run,
                    resources=resources,
                )
            elif not isinstance(adapter.extra_dir_args, Unsupported):
                argv += adapter.extra_dir_args(folder)
        except (BridgeError, OSError) as error:
            print(f"sessions: could not prepare the supervisor folder: {error}", file=sys.stderr)
            return 2
        if config.custom_args_missing(tool):
            print(custom_mode_notice(config, tool), file=sys.stderr)
        if dry_run:
            print(launch_preview(cwd, argv))
            return 0
        os.environ[ENV_VAR] = record_id
        try:
            os.chdir(cwd)
            executable = which_with_retry(argv[0])
            if executable is None:
                print(f"sessions: {argv[0]!r} is not on PATH", file=sys.stderr)
                return 127
            trust_launch(tool, cwd, argv)
            record_launch(session, argv, executable)
            note_opened(session)
            if native_client is not None:
                from .new_session import run as run_managed

                return run_managed(
                    tool,
                    argv[len(config.provider_command(tool)) :],
                    config=config,
                    seeded=session,
                    supervisor_directory=Path(folder),
                )
            if IS_WINDOWS:
                return run_harness(session, [executable, *argv[1:]])
            if not isinstance(adapter.supervisor_launch, Unsupported):
                process = subprocess.Popen(argv)
                while True:
                    try:
                        return process.wait()
                    except KeyboardInterrupt:
                        continue  # The terminal child interprets Ctrl-C.
            os.execvp(argv[0], argv)
        except OSError as error:
            print(f"sessions: could not launch {argv[0]!r}: {error}", file=sys.stderr)
        return 127


def open_again(
    item: Session,
    config: LaunchConfig,
    state: UserState,
    others: Iterable[Session],
    dry_run: bool = False,
    *,
    exact_native: bool = False,
) -> int:
    """Resume ``item`` in this tab, the way it was first opened.

    A supervisor goes through its own launch, which gives it its folder and
    its name, in the harness chosen for it. Lifecycle reopen and explicit native
    copy selections pin that branch; conversation defaults continue the latest
    updated head.
    """
    if item.supervises and _requested_backend:
        print(
            "sessions: backend switching for supervisor sessions is not supported yet.",
            file=sys.stderr,
        )
        return 2
    if not item.supervises:
        return launch(
            item,
            config,
            dry_run=dry_run,
            state=state,
            others=others,
            exact_native=exact_native,
        )
    tool = active_launch_tool(item)
    if not dry_run and tool == item.tool and not _resume_preflight(item, tool):
        return 2
    if IS_WINDOWS and not dry_run and not make_room(item, others):
        return 1
    if tool != item.tool:
        if dry_run:
            print(f"sessions: the supervisor would be copied to {tool_label(tool, short=False)}")
            return 0
        problem = move_supervisor(item, tool, state)
        if problem:
            # Never open it in a harness other than the one asked for.
            print(f"sessions: {problem}", file=sys.stderr)
            return 2
    return launch_supervisor(item.supervises, config, state, dry_run)


def move_supervisor(item: Session, tool: str, state: UserState) -> str:
    """Carry the supervisor ``item`` into ``tool``; return why it could not, or ""."""
    from .supervisor.store import load_hook_state, save_hook_state

    record_id = item.supervises
    record = state.supervisors.get(record_id)
    hook_state = load_hook_state(record_id)
    if record is None or hook_state is None:
        return f"no supervisor record {record_id!r}"
    label = tool_label(tool, short=False)
    try:
        target, note = prepare_launch(item, state=state)
    except BridgeError as error:
        return f"could not copy the supervisor to {label}: {error}"
    session_id = target.session_id if target.tool == tool else target.launch_targets.get(tool, "")
    if not session_id:
        return f"could not copy the supervisor to {label}"
    # The new native copy must own the same handle before launch_supervisor looks
    # it up; waiting for the next catalog refresh leaves the old title in place.
    member = target if target.tool == tool else replace(target, tool=tool, session_id=session_id)
    try:
        state.handles.link(item, member)
    except (OSError, ValueError) as error:
        return f"could not link the supervisor handle: {error}"
    try:
        # Its hook looks for compaction only in what the supervisor writes from here on.
        offset = os.stat(target.storage).st_size if target.storage else 0
    except OSError:
        offset = 0
    save_hook_state(replace(hook_state, native_session_id=session_id, own_offset=offset))
    record["tool"] = tool
    # The copy carries the name, but its harness has not been given it yet.
    record.pop("published_title", None)
    state.set_launch_tool(item, "")
    state.save()
    if note:
        print(f"sessions: {note}", file=sys.stderr)
    return ""


REOPEN_CHOICES = 10


def choose_reopen(sessions: list[Session]) -> Session | None:
    """The session this tab last ran, or one the user picks from those recently closed.

    In a tab that ran a session, that session, whether it was closed or lost;
    elsewhere the sessions closed most recently in any tab, newest first.
    """
    from .detached import closed, interrupted, remembered, terminal_id, unique_pane_key

    recent = closed()
    terminal = terminal_id()
    if terminal:
        lost = interrupted()
        pane_key = unique_pane_key(terminal, {**remembered(), **recent, **lost})
        entry = recent.get(pane_key) or lost.get(pane_key)
        if entry is not None:
            item = remembered_session(entry, sessions)
            if item is None:
                print(
                    f"sessions: this tab last ran {entry.get('title') or entry.get('session_id')!r}, "
                    "which no longer exists.",
                    file=sys.stderr,
                )
            return item
        if pane_key:
            print("sessions: the session in this tab is still running.", file=sys.stderr)
            return None
    choices: list[Session] = []
    for entry in recent.values():
        item = remembered_session(entry, sessions)
        if item is not None and not item.is_open and item not in choices:
            choices.append(item)
    choices = choices[:REOPEN_CHOICES]
    if not choices:
        print(
            "sessions: no recorded session for this terminal. Open the exact session by its "
            "name or handle; use `sessions new codex` for tracked launches and --reopen "
            "after exiting. Direct native launches may have no reopen history."
            if terminal
            else "sessions: no recently closed session to reopen.",
            file=sys.stderr,
        )
        return None
    if len(choices) == 1 and not terminal:
        return choices[0]
    print("Recently closed sessions:")
    for index, item in enumerate(choices, 1):
        print(f"  {index}. {display_title(item)}  [{tool_label(item.tool)}]")
        print(f"     {short_path(item.cwd)}")
    try:
        answer = input("Reopen which? [1] ").strip() or "1"
        return choices[int(answer) - 1]
    except (EOFError, OSError, ValueError, IndexError):
        print("sessions: nothing reopened.", file=sys.stderr)
        return None


def choose_reattach(sessions: list[Session]) -> Session | None:
    """The session this terminal lost, or one the user picks from those that lost theirs.

    In order: a harness still detached in this very tab; the session this
    tab last ran, if its harness has since gone; otherwise every session
    that lost its terminal, newest first.
    """
    from .detached import detached_sessions, interrupted, remembered, terminal_id, unique_pane_key
    from .platforms.windows import console_pids

    detached = detached_sessions(sessions)
    here = set(console_pids())
    for item in detached:
        if item.open_pid in here:
            return item
    by_id = {item.session_id: item for item in sessions}
    detached_ids = {item.session_id for item in detached}

    def available(session_id: str) -> Session | None:
        item = by_id.get(session_id)
        # Something resumed it elsewhere since; that copy is not lost.
        if item is None or (item.is_open and session_id not in detached_ids):
            return None
        return item

    lost = interrupted()
    terminal = terminal_id()
    pane_key = unique_pane_key(terminal, {**remembered(), **lost}) if terminal else ""
    if pane_key in lost and (item := available(lost[pane_key]["session_id"])):
        return item
    choices: list[Session] = list(detached)
    for entry in sorted(lost.values(), key=lambda entry: -float(entry.get("at", 0) or 0)):
        item = available(str(entry.get("session_id", "")))
        if item is not None and item not in choices:
            choices.append(item)
    if not choices:
        print("sessions: no session has lost its terminal; nothing to reattach.", file=sys.stderr)
        return None
    if len(choices) == 1:
        return choices[0]
    print("Sessions that lost their terminal:")
    for index, item in enumerate(choices, 1):
        state = "detached, still running" if item.session_id in detached_ids else "interrupted"
        print(f"  {index}. {display_title(item)}  [{tool_label(item.tool)}, {state}]")
        print(f"     {short_path(item.cwd)}")
    try:
        answer = input("Reattach which? [1] ").strip() or "1"
        return choices[int(answer) - 1]
    except (EOFError, OSError, ValueError, IndexError):
        print("sessions: nothing reattached.", file=sys.stderr)
        return None


def status_label(item: Session, status: str) -> str:
    return "compressed" if item.compressed else copy_status(status)


def list_output(items: list[Session], as_json: bool = False) -> None:
    if as_json:
        print(json.dumps([asdict(item) for item in items], indent=2, ensure_ascii=False))
        return
    if not items:
        print("No sessions found.")
        return
    try:
        terminal_width = os.get_terminal_size().columns if sys.stdout.isatty() else 120
    except OSError:
        terminal_width = 120
    conversation_width = 17
    activity_width = 18
    tool_width = tool_column_width(8)
    run_width = tool_column_width(6)
    handle_width = max(6, max(len(getattr(item, "handle", "")) for item in items))
    title_width = max(32, terminal_width - 142 - handle_width - (tool_width - 8) - (run_width - 6))
    title_suffixes = title_disambiguators(items)
    print(
        f"{'TOOL':<{tool_width}} {'RUN':<{run_width}} {'ORIGIN':<7} "
        f"{'OPEN':<5} {'ACTIVITY':<{activity_width}} {'STATE':<8} "
        f"{'CONNECTION':<11} {'STATUS':<{conversation_width}} {'STARTED':<12} {'UPDATED':<17} "
        f"{'HANDLE':<{handle_width}} {'TITLE':<{title_width}} DIRECTORY"
    )
    for item in items:
        paused = item.is_open and process_state(item.open_pid) in ("T", "t")
        open_symbol = "Ⅱ" if paused else ("●" if item.is_open else "")
        rendered_title = ellipsize_with_suffix(
            display_list_title(item), title_suffixes.get(item.key, ""), title_width
        )
        print(
            f"{tool_label(item.tool):<{tool_width}} "
            f"{tool_label(active_launch_tool(item)):<{run_width}} "
            f"{ORIGIN_LABELS[item.origin]:<7} {open_symbol:<5} "
            f"{activity_label(item):<{activity_width}} "
            f"{('hidden' if item.hidden else 'visible'):<8} "
            f"{connection_label(item):<11} "
            f"{status_label(item, conversation_status(item)):<{conversation_width}} "
            f"{relative_time(item.created):<12} {updated_age(item.updated):<17} "
            f"{getattr(item, 'handle', '') or '—':<{handle_width}} "
            f"{rendered_title:<{title_width}} "
            f"{short_path(item.cwd)}"
        )
        if item.slug:
            print(f"  slug: {item.slug}")


def sessions_are_known(sessions: list[Session]) -> bool:
    """Update which sessions are open; False when that could not be established."""
    try:
        return detect_open_sessions(sessions) is not False
    except Exception as error:
        record_warning(f"could not inspect open sessions: {error}")
        return False


def compress_idle(sessions: list[Session], config: LaunchConfig, *, dry_run: bool) -> int:
    """Run idle compression once, or show what it would do."""
    days = config.compress_after_days
    if not days:
        print("sessions: idle compression is off (retention.compress_after_days = 0)")
        return 0
    if dry_run:
        preview = run_sweep(sessions, days, dry_run=True)
        print(
            f"sessions: would compress {preview.compressed} session(s), "
            f"{preview.bytes_before / 1e9:.2f} GB, idle for {days} days or more"
        )
        return 0
    if not acquire_lock():
        print("sessions: idle compression is already running")
        return 0
    try:
        result = run_sweep(sessions, days, refresh=sessions_are_known)
        save_session_catalog(sessions)
    finally:
        release_lock()
    print(
        f"sessions: compressed {result.compressed} session(s), "
        f"{result.bytes_before / 1e9:.2f} GB to {result.bytes_after / 1e9:.2f} GB"
    )
    for failure in result.failures:
        print(f"sessions: {failure}", file=sys.stderr)
    return 0


def build_parser() -> argparse.ArgumentParser:
    from .launch_backends import variants

    parser = argparse.ArgumentParser(
        prog="sessions",
        usage="sessions [OPTIONS]  |  sessions COMMAND ...  (ses is the same program)",
        description=textwrap.dedent(
            """            Search, browse, and resume local Claude Code, Codex, OpenCode, and Grok sessions.

            Start here:
              ses onboard                          new to this PC? the two-screen primer
              ses                                  browse sessions and resume one
              ses project list                     project handles and their folders
              ses new claude --project lego        new session in a project (lego-ses-N)
              ses new codex -p lego --role wrk     new worker in a project (lego-wrk-N)
              ses list lego                        a project's sessions and handles
              ses open lego-wrk-2                  resume one by handle
              ses recent NAME                      recently launched sessions
              ses cuebook status                   each project's Cuebook (QBook) space
              ses claude-auth NAME_OR_EMAIL        switch Claude account (subscription sign-in)

            Commands (each has --help): new, list, open, recent, project, handle,
            whoami (same as identify), detach, layout, send, reply, thread, messaging, desk,
            workspace, delete, restart/reset, loop, claude-auth, onboard, cuebook.
            Separate tool: cloudwork --help.
            """
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=textwrap.dedent(
            """
            Messaging:
              sessions messaging install
              sessions messaging status
              sessions thread create review --members planner worker reviewer
              sessions thread read review
              sessions send codex:<session-id> --message "Migration finished"
              sessions reply <message-id> --message "Received"
              sesres  (shorthand for sessions --restart)
              sesres --grok  (restart this session in Grok, from any harness)
              ses whoami / ses identify  (this session's handle, title, folder and terminal)
              ses detach [HANDLE]  (stop a session in its terminal; --reattach brings it back)
              sessions restart / sessions reset  (same as --restart / --reset)

            New native sessions:
              sessions new codex
              sessions new claude
              sessions new grok
              sessions new opencode
              sessions new codex -- --model MODEL
              ses list elev
              ses open elev-mgr
              ses desk elev-sup --codex
              ses project list
              ses handle assign SESSION --project elev --role wrk --number 11

            Workspaces:
              sessions workspace save my-project
              sessions workspace bind my-project pane-0 <session-slug-or-id>
              sessions workspace restore my-project
              sessions workspace clone my-project another-project

            Permanent deletion (interactive typed confirmation):
              ses delete HANDLE --dry-run
              ses delete HANDLE
              ses delete HANDLE --all-copies

            Search examples:
              sessions --list --tool codex
              sessions --list --origin cross
              sessions --list --origin agent
              sessions --list --query is:open --sort open
              sessions --list --visibility hidden
              sessions --list --directory options-app --query "pricing"
              sessions --query "tool:claude origin:agent dir:ascolais"

            Interactive keys: o filters by origin, v filters hidden sessions,
            x switches launch harness for the selected session, Ctrl-F starts
            search, r renames, h hides/unhides, q quits, and ? shows all
            shortcuts.
            """
        ),
    )
    parser.add_argument(
        "--list", action="store_true", help="print matching sessions instead of opening the browser"
    )
    parser.add_argument("--json", action="store_true", help="emit JSON (implies --list)")
    parser.add_argument("--tool", choices=tool_order(), default="all", help="initial tool filter")
    parser.add_argument(
        "--origin", choices=ORIGIN_ORDER, default="human", help="filter by who launched the session"
    )
    parser.add_argument(
        "--compression",
        choices=COMPRESSION_ORDER,
        default="both",
        help="filter by whether sessions are compressed on disk",
    )
    parser.add_argument(
        "--visibility",
        choices=VISIBILITY_ORDER,
        default="visible",
        help="filter visible or hidden sessions",
    )
    parser.add_argument(
        "--directory", default="", help="filter to directories containing this text"
    )
    parser.add_argument("--query", "-q", default="", help="initial search query")
    parser.add_argument("--sort", choices=tuple(SORT_LABELS), default="recent", help="sort order")
    parser.add_argument("--include-auxiliary", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument(
        "--no-cache",
        action="store_true",
        help="rebuild provider metadata without discovery caches",
    )
    parser.add_argument(
        "-o",
        "--resume",
        metavar="ID_OR_SLUG",
        help="resume an exact session ID, slug or named session",
    )
    parser.add_argument(
        "--reattach",
        action="store_true",
        help=(
            "Windows: resume the session this terminal lost (or pick one that lost its "
            "terminal), stopping any copy left running detached"
        ),
    )
    parser.add_argument(
        "--reopen",
        action="store_true",
        help=(
            "Windows: resume the session this terminal last ran, after you closed it, to pick "
            "up new settings, names or a new login (in a new tab, pick a recently closed one)"
        ),
    )
    parser.add_argument(
        "--restart",
        "--reset",
        dest="restart",
        action="store_true",
        help=(
            "Windows: restart the running managed session or reopen the recorded closed one "
            "in this pane. Add a harness flag to continue it in that harness."
        ),
    )
    parser.add_argument(
        "--launch-tool",
        choices=[*REGISTRY.names(), *variants()],
        help=(
            "resume in this harness instead of the recording one; a session from the "
            "other CLI is copied across first"
        ),
    )
    for name in [*REGISTRY.names(), *variants()]:
        flag = f"--{name}"
        if flag in parser._option_string_actions:
            continue
        parser.add_argument(
            flag,
            dest="launch_tool",
            action="store_const",
            const=name,
            help=f"same as --launch-tool {name}, as in `! sessions --restart {flag}`",
        )
    parser.add_argument(
        "--supervise",
        metavar="ID_OR_SLUG",
        help=(
            "open the supervisor session for this session, creating it if needed; "
            "--launch-tool picks the supervisor's harness"
        ),
    )
    parser.add_argument(
        "--target-log",
        metavar="REF",
        help="print target context (supervisor record, session ID/slug or conversation)",
    )
    parser.add_argument(
        "--since",
        metavar="ISO_TIME",
        help="with --target-log: best-effort only, exchanges carry no timestamps",
    )
    parser.add_argument(
        "--tail", type=int, default=20, metavar="N", help="with --target-log: last N exchanges"
    )
    parser.add_argument(
        "--install-hooks",
        action="store_true",
        help="register the supervisor hooks in the Claude and Codex hook files",
    )
    parser.add_argument(
        "--uninstall-hooks",
        action="store_true",
        help="remove the supervisor hooks from the Claude and Codex hook files",
    )
    parser.add_argument(
        "--rename",
        nargs=2,
        metavar=("ID_OR_SLUG", "NEW_NAME"),
        help="rename a session and update its native title where supported; empty name resets it",
    )
    parser.add_argument(
        "--set-slug",
        nargs=2,
        metavar=("REF", "NEW_SLUG"),
        help="set a unique session slug independently of its display name",
    )
    parser.add_argument(
        "--launch-log",
        nargs="?",
        type=int,
        const=20,
        metavar="COUNT",
        help="print the last resumes with the exact id and command sent to the harness",
    )
    parser.add_argument("--hide", metavar="ID_OR_SLUG", help="hide a session from the normal view")
    parser.add_argument("--unhide", metavar="ID_OR_SLUG", help="restore a hidden session")
    parser.add_argument("--compress", metavar="ID_OR_SLUG", help="compress a session on disk")
    parser.add_argument("--decompress", metavar="ID_OR_SLUG", help="restore a compressed session")
    parser.add_argument(
        "--compress-idle",
        action="store_true",
        help="compress sessions idle for the configured days; --dry-run previews it",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="print the resume command instead of running it"
    )
    parser.add_argument(
        "--launch-mode", choices=LAUNCH_MODES, help="override the configured launch mode"
    )
    parser.add_argument(
        "--set-launch-mode", choices=LAUNCH_MODES, help="save the default launch mode and exit"
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run ``sessions``, reopening the session for as long as ``--restart`` asks."""
    global _restart_into
    _restart_into = None
    from .references import SlugRegistryError

    def invoke(arguments):
        try:
            return _main(arguments)
        except SlugRegistryError as error:
            print(f"sessions: {error}", file=sys.stderr)
            return 2

    code = invoke(argv)
    if _restart_into is not None:
        # Keep a launch mode chosen on the command line; everything else is read afresh.
        mode = build_parser().parse_known_args(argv)[0].launch_mode
        kept = ["--launch-mode", mode] if mode else []
        while _restart_into is not None:
            into, _restart_into = _restart_into, None
            code = invoke(["--reopen", *kept, *(["--launch-tool", into] if into else [])])
    return code


def _main(argv: list[str] | None = None) -> int:
    global _requested_backend
    _requested_backend = None
    raw = sys.argv[1:] if argv is None else argv
    if raw and raw[0] in ("restart", "reset"):
        raw = ["--restart", *raw[1:]]
        argv = raw
    if IS_WINDOWS:
        # Windows PowerShell and SSH sessions may still expose a legacy code
        # page even though Windows Terminal itself is Unicode-capable.
        for stream in (sys.stdout, sys.stderr):
            reconfigure = getattr(stream, "reconfigure", None)
            if reconfigure:
                try:
                    reconfigure(encoding="utf-8", errors="replace")
                except (OSError, ValueError):
                    pass
    if raw and raw[0] == "cuebook":
        from .cuebook.cli import main as cuebook_main

        return cuebook_main(raw[1:])
    if raw and raw[0] == "onboard":
        from .onboard import main as onboard_main

        return onboard_main(raw[1:])
    if raw[:2] == ["new", "project"]:
        from .handles_cli import main as handles_main

        return handles_main(["project", "add", *raw[2:]])
    if raw and raw[0] == "claude-auth":
        from .harnesses.claude import auth_main

        return auth_main(raw[1:])
    if raw and raw[0] == "new":
        from .new_session import main as new_main

        return new_main(raw[1:])
    if raw and raw[0] == "inbox":
        from .desk.inbox import main as inbox_main

        return inbox_main(raw[1:])
    if raw and raw[0] == "desk":
        from .desk.cli import main as desk_main

        return desk_main(raw[1:])
    if raw and raw[0] in ("identify", "identity"):
        from .handle_lookup import identify

        return identify(raw[1:])
    if raw and raw[0] == "detach":
        return detach_main(raw[1:])
    if raw and raw[0] == "team":
        from .team_up import dispatch as team_main

        return team_main(raw[1:])
    if raw and raw[0] == "layout":
        from .layout import main as layout_main

        return layout_main(raw[1:])
    if raw and raw[0] == "loop":
        from .opencode_loop import main as loop_main

        return loop_main(raw[1:])
    if raw and raw[0] in ("list", "open", "project", "handle", "whoami", "recent"):
        from .handles_cli import main as handles_main

        return handles_main(raw)
    if raw and raw[0] == "delete":
        from .deletion import main as deletion_main

        return deletion_main(raw[1:])
    if raw and raw[0] == "workspace":
        from .workspaces.cli import main as workspace_main

        return workspace_main(raw[1:])
    if raw and raw[0] in ("send", "reply", "messaging", "thread"):
        from .messaging.cli import main as messaging_main

        return messaging_main(raw)
    try:
        locale.setlocale(locale.LC_ALL, "")
    except locale.Error:
        pass
    args = build_parser().parse_args(argv)
    if args.restart:
        if not IS_WINDOWS:
            print(
                "sessions: --restart is for Windows; elsewhere sessions hands the terminal to "
                "the harness and is not there to reopen it.",
                file=sys.stderr,
            )
            return 2
        return (
            restart_here(args.launch_tool or "", reference=args.resume)
            if args.resume
            else restart_here(args.launch_tool or "")
        )
    if args.launch_tool:
        from .launch_backends import split

        args.launch_tool, _requested_backend = split(args.launch_tool)
    if args.launch_log is not None:
        launch_log_output(read_launch_log(args.launch_log))
        return 0
    if args.install_hooks or args.uninstall_hooks:
        from .supervisor import install as hook_install

        action = hook_install.install if args.install_hooks else hook_install.uninstall
        for notice in action(*supervisor_hook_files()):
            print(f"sessions: {notice}")
        return 0
    with trace_stage("startup.user_state"):
        state = UserState()
    if args.target_log:
        from .supervisor.create import SupervisorError, target_log

        try:
            output = target_log(state, args.target_log, args.since, args.tail)
        except SupervisorError as error:
            print(f"sessions: {error}", file=sys.stderr)
            return 2
        print(output)
        return 0
    with trace_stage("startup.config"):
        launch_config = LaunchConfig.load()
    if args.set_launch_mode:
        launch_config.set_mode(args.set_launch_mode)
        print(f"Launch mode saved: {launch_config.mode}")
        if launch_config.custom_args_missing():
            print(custom_mode_notice(launch_config), file=sys.stderr)
        return 0
    if args.launch_mode:
        launch_config.mode = args.launch_mode
    tui_mode = bool(
        not (
            args.list
            or args.json
            or args.resume
            or args.supervise
            or args.reattach
            or args.reopen
            or args.rename
            or args.set_slug
            or args.hide
            or args.unhide
            or args.compress
            or args.decompress
            or args.compress_idle
        )
        and sys.stdin.isatty()
        and sys.stdout.isatty()
    )
    background_refresh: SessionRefresh | None = None
    reopened: tuple[Session, list[Session]] | None = None
    if args.reopen and IS_WINDOWS and not args.no_cache and not tui_mode:
        # Restarting reopens one known session; finding it needs no scan of them all.
        try:
            reopened = reopen_from_catalog(state)
        except Exception:
            reopened = None
    if tui_mode:
        sessions = [] if args.no_cache else load_session_catalog(state)
        background_refresh = SessionRefresh(
            use_cache=not args.no_cache,
            state=state,
            config=launch_config,
            stop_detached=IS_WINDOWS,
            tidy=True,
        )
    elif reopened is not None:
        sessions = reopened[1]
    else:
        with trace_stage("discovery.total"):
            sessions = load_sessions(
                use_cache=not args.no_cache,
                state=state,
                config=launch_config,
            )
        if not args.compress_idle:
            # Idle compression changes sessions, and saves the catalog once it has.
            with trace_stage("catalog.save"):
                save_session_catalog(sessions)
        for note in load_warnings():
            print(f"sessions: {note}", file=sys.stderr)

    def resolve(target: str) -> Session | None:
        from .references import resolve_session

        try:
            return resolve_session(target, sessions, store=state.slugs)
        except ValueError as error:
            print(f"sessions: {error}", file=sys.stderr)
            return None

    if args.set_slug:
        from .references import native_key

        target, new_slug = args.set_slug
        item = resolve(target)
        if item is None:
            return 2
        try:
            slug = state.slugs.set_slug(native_key(item.tool, item.session_id), new_slug)
        except ValueError as error:
            print(f"sessions: {error}", file=sys.stderr)
            return 2
        item.slug = slug
        print(f"Session slug: {slug}")
        return 0

    for operation, target in (("hide", args.hide), ("unhide", args.unhide)):
        if target:
            item = resolve(target)
            if item is None:
                return 2
            state.set_hidden(item, operation == "hide")
            state.apply(sessions)
            print(f"{display_title(item)}: {'hidden' if operation == 'hide' else 'visible'}")
    if args.rename:
        target, new_name = args.rename
        item = resolve(target)
        if item is None:
            return 2
        note = rename_session(state, item, new_name)
        state.apply(sessions)
        print(f"Session name: {display_title(item)}")
        if note:
            print(f"sessions: {note}", file=sys.stderr)
    for action, target in (("compress", args.compress), ("decompress", args.decompress)):
        if target:
            from . import retention

            item = resolve(target)
            if item is None:
                return 2
            if action == "compress" and not sessions_are_known(sessions):
                print(
                    "sessions: could not tell which sessions are open, so nothing changed",
                    file=sys.stderr,
                )
                return 2
            try:
                note = getattr(retention, f"{action}_session")(item)
            except CompressionError as error:
                print(f"sessions: {error}", file=sys.stderr)
                return 2
            print(f"{display_title(item)}: {action}ed")
            if note:
                print(f"sessions: {note}", file=sys.stderr)
    if args.hide or args.unhide or args.rename or args.compress or args.decompress:
        return 0
    if args.compress_idle:
        return compress_idle(sessions, launch_config, dry_run=args.dry_run)

    directory = ""
    if args.directory:
        needle = str(Path(args.directory).expanduser()).casefold()
        candidates = {
            item.cwd
            for item in sessions
            if needle in item.cwd.casefold() or needle in short_path(item.cwd).casefold()
        }
        if len(candidates) == 1:
            directory = next(iter(candidates))
        else:
            # Multiple partial directory matches should remain visible, so fold
            # the directory term into the general search rather than choosing.
            args.query = (args.query + " dir:" + args.directory.casefold()).strip()

    selected_origin = "all" if args.include_auxiliary else args.origin

    if args.resume:
        item = resolve(args.resume)
        if item is None:
            return 2
        if args.launch_tool and not supports_launch_tool(item, args.launch_tool):
            if item.compressed:
                print(f"sessions: {compressed_message(item)}", file=sys.stderr)
                return 2
            tools = ", ".join(sorted({tool_label(tool) for tool in available_launch_tools(item)}))
            print(
                f"sessions: --launch-tool={args.launch_tool} is not available for "
                f"that session (available: {tools})",
                file=sys.stderr,
            )
            return 2
        if args.launch_tool:
            item = replace(item, launch_tool=args.launch_tool)
        return open_again(item, launch_config, state, sessions, args.dry_run)

    if args.supervise:
        if args.supervise in state.supervisors:
            return launch_supervisor(args.supervise, launch_config, state, args.dry_run)
        item = resolve(args.supervise)
        if item is None:
            return 2
        return supervise_session(item, launch_config, state, args.launch_tool, args.dry_run)

    if args.reattach:
        if not IS_WINDOWS:
            print(
                "sessions: --reattach is for Windows; elsewhere sessions hands the terminal "
                "to the harness, so nothing is left running detached.",
                file=sys.stderr,
            )
            return 2
        item = choose_reattach(sessions)
        if item is None:
            return 1
        if args.launch_tool and args.launch_tool != item.tool:
            if supports_launch_tool(item, args.launch_tool):
                item = replace(item, launch_tool=args.launch_tool)
                return open_again(item, launch_config, state, sessions, args.dry_run)
            print(
                f"sessions: {display_title(item)!r} cannot be copied to "
                f"{tool_label(args.launch_tool, short=False)}; reattaching it in "
                f"{tool_label(item.tool, short=False)}.",
                file=sys.stderr,
            )
        return open_again(item, launch_config, state, sessions, args.dry_run)

    if args.reopen:
        if not IS_WINDOWS:
            print(
                "sessions: --reopen is for Windows; elsewhere sessions hands the terminal to "
                "the harness and cannot see it exit.",
                file=sys.stderr,
            )
            return 2
        item = reopened[0] if reopened is not None else choose_reopen(sessions)
        if item is None:
            return 1
        # Saved cross-harness preferences must not redirect a remembered tab.
        item = replace(item, launch_tool=item.tool)
        if args.launch_tool and args.launch_tool != item.tool:
            if supports_launch_tool(item, args.launch_tool):
                item = replace(item, launch_tool=args.launch_tool)
            else:
                # The harness is already closed, so reopening where it was beats nothing.
                print(
                    f"sessions: {display_title(item)!r} cannot be copied to "
                    f"{tool_label(args.launch_tool, short=False)}; reopening it in "
                    f"{tool_label(item.tool, short=False)}.",
                    file=sys.stderr,
                )
        return open_again(
            item,
            launch_config,
            state,
            sessions,
            args.dry_run,
            exact_native=active_launch_tool(item) == item.tool,
        )

    if args.list or args.json or not (sys.stdin.isatty() and sys.stdout.isatty()):
        with trace_stage("list.filter_sort"):
            items = filtered_sessions(
                sessions,
                tool=args.tool,
                directory=directory,
                query=args.query,
                origin=selected_origin,
                visibility=args.visibility,
                sort_mode=args.sort,
                compression=args.compression,
            )
        try:
            with trace_stage("list.render"):
                list_output(items, as_json=args.json)
        except BrokenPipeError:
            return 0
        return 0

    loaded: list[Session] = sessions
    unfinished: SessionRefresh | None = None
    exact_native_selection = False

    # Only the interactive browser keeps titles equal to handles as it refreshes.
    from .handle_titles import sync_quietly

    state.sync_handle_titles = True
    sync_quietly(state, sessions)

    def wrapped(screen: Any) -> Session | None:
        nonlocal loaded, unfinished, exact_native_selection
        browser = Browser(
            screen,
            sessions,
            state=state,
            launch_config=launch_config,
            use_cache=not args.no_cache,
            refresh=background_refresh,
        )
        browser.tool = args.tool
        browser.origin = selected_origin
        browser.visibility = args.visibility
        browser.compression = args.compression
        browser.directory = directory
        browser.query = args.query
        browser.sort_mode = args.sort
        # stderr is unusable once curses owns the screen, so the same notes
        # ride in on the status line instead of vanishing.
        browser.message = "; ".join(load_warnings())
        try:
            return browser.run()
        finally:
            loaded = browser.sessions
            unfinished = browser.refresh
            exact_native_selection = getattr(browser, "exact_native_selection", False)

    if launch_config.compress_after_days and not args.dry_run:
        start_background_sweep()
    selected = curses.wrapper(wrapped)
    try:
        if isinstance(selected, tuple):
            action, selected = selected
            if action == "supervise":
                return supervise_session(selected, launch_config, state, "", args.dry_run)
            if action == "new":
                from .projects_view import start_project_session

                return start_project_session(*selected, launch_config, args.dry_run)
        if not selected:
            return 0
        if unfinished is None:
            # Enter on a supervisor row must open it as a supervisor, with its folder and name.
            return open_again(
                selected,
                launch_config,
                state,
                loaded,
                args.dry_run,
                **({"exact_native": True} if exact_native_selection else {}),
            )
        # Chosen before the refresh finished.  It carries on behind the launch, kept
        # off the shared state until the launch is done with it, and is waited for
        # so the next start in this tab does not race it.
        unfinished.outlive_browser()
        try:
            with state.lock:
                return open_again(
                    selected,
                    launch_config,
                    state,
                    loaded,
                    args.dry_run,
                    **({"exact_native": True} if exact_native_selection else {}),
                )
        finally:
            unfinished.wait()
    finally:
        finish_catalog_saves()


if __name__ == "__main__":
    raise SystemExit(main())
