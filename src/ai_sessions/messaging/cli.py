"""Catalog-independent native session send/reply commands."""

from __future__ import annotations

import argparse
import json
import os
import uuid
from pathlib import Path

from . import install, store


def _slug_store():
    from ..references import SlugStore

    return SlugStore()


def _receiver_names(rows):
    """Enrich UUID placeholders from the cache, never discover or create a peer."""
    if not any(not row.get("name") or row.get("name") == row.get("session_id") for row in rows):
        return rows
    from ..app import load_session_catalog
    from ..references import native_key

    candidates = {}
    for item in load_session_catalog():
        try:
            key = native_key(item.tool, item.session_id)
        except (KeyError, ValueError):
            continue
        candidates.setdefault(key, []).append(item)
    result = []
    for row in rows:
        matches = []
        if row.get("home") and (not row.get("name") or row["name"] == row.get("session_id")):
            try:
                matches = candidates.get(
                    native_key(row["tool"], row["session_id"], row["home"]), []
                )
            except (KeyError, ValueError):
                pass
        if len(matches) == 1 and matches[0].named and matches[0].title.strip():
            row = {**row, "name": matches[0].title}
        result.append(row)
    return result


def reachable(*, enrich: bool = True) -> list[dict]:
    from ..references import native_key
    from ..registry import REGISTRY

    rows = store.receivers()
    for adapter in REGISTRY.adapters():
        if adapter.messaging and adapter.messaging.receivers:
            for home in install.homes(adapter.name):
                try:
                    rows.extend(adapter.messaging.receivers(home))
                except (OSError, RuntimeError, ValueError):
                    pass
    if rows and enrich:
        rows = _receiver_names(rows)
    if rows:
        keys = [native_key(row["tool"], row["session_id"], row.get("home")) for row in rows]
        entries = [
            (key, (row.get("name") or "") if row.get("name") != row["session_id"] else "")
            for key, row in zip(keys, rows)
        ]
        registry = _slug_store()
        slugs = registry.ensure(entries)
        from ..handles import HandleStore

        metadata = HandleStore(registry.path).metadata_for(keys)
        rows = [
            {**row, "slug": slugs[key], **metadata.get(key, {})} for key, row in zip(keys, rows)
        ]
    return rows


def _address(row: dict) -> dict:
    return {k: row[k] for k in ("tool", "session_id", "home", "generation") if k in row}


def pipe_sender(row: dict) -> dict:
    """Address plus the sessions handle, when the row has one.

    The owner pipe reads ``sender.handle``. Receipt correlation stays on
    ``_address`` and does not include this field.
    """
    sender = _address(row)
    handle = row.get("handle")
    if isinstance(handle, str) and handle:
        sender["handle"] = handle
    return sender


def deliver(row: dict, text: str, message_id: str, sender: dict) -> dict:
    from ..registry import REGISTRY

    hooks = REGISTRY.get(row["tool"]).messaging
    if not hooks:
        return {"status": "unavailable", "reason": "Harness has no native messaging adapter"}
    return hooks.send(row, text, message_id, sender)


def _stock_grok_unavailable(target: str) -> bool:
    """A grok: address with no live pinned process cannot be delivered.

    Skipping the full session catalog keeps that refusal immediate. A pinned
    live process still falls through so a registered receiver can be resolved.
    """
    if not target.lower().startswith("grok:"):
        return False
    session_id = target.split(":", 1)[1].strip()
    from ..grok_sidecar.interface import session_pid

    return session_pid(session_id) is None


def _fresh_receiver(target: str, slugs) -> tuple[dict, list[dict]]:
    """Resolve once from fresh sessions, then require the same verified native home."""
    from ..app import load_sessions
    from ..references import native_key, resolve_session

    # Do not apply utility state, write a catalog, or turn discovered sessions into
    # receiver records. The shared resolver also rechecks durable claims.
    try:
        item = resolve_session(target, load_sessions(use_cache=False), store=slugs)
    except ValueError as error:
        raise ValueError(f"receiver {target!r} is unavailable: {error}") from error
    owner = native_key(item.tool, item.session_id)
    rows = reachable()  # Discovery can take time; discard stale receiver generations.
    matches = [
        row
        for row in rows
        if row.get("home") and native_key(row["tool"], row["session_id"], row["home"]) == owner
    ]
    if not matches:
        raise ValueError(store.unregistered_reason(target))
    if len(matches) != 1:
        raise ValueError(f"ambiguous receiver {target!r}; use its qualified native address")
    return matches[0], rows


def send_message(
    target: str,
    text: str,
    source: str | None,
    *,
    reply_to: str = "",
    expected_recipient: dict | None = None,
    expected_sender: dict | None = None,
) -> tuple[int, dict]:
    if "::" in target:
        from .ssh_transport import send_remote

        return send_remote(
            target,
            text,
            source,
            reply_to=reply_to,
            expected_recipient=expected_recipient,
            expected_sender=expected_sender,
        )
    if not text.strip() or len(text.encode("utf-8")) > 65536:
        raise ValueError("message must contain text and be at most 65536 UTF-8 bytes")
    # Names are display-only. Loading the session catalog here is what made an
    # unregistered Grok send sit silent for minutes.
    rows = reachable(enrich=False)
    if expected_recipient is not None:
        matches = [r for r in rows if _address(r) == expected_recipient]
        if len(matches) != 1:
            raise ValueError(
                "original reply receiver is unavailable; its home or generation changed"
            )
        receiver = matches[0]
    else:
        slugs = _slug_store()
        try:
            receiver = store.resolve(target, rows, slugs=slugs)
        except store.ReceiverNotFound:
            prefix, separator, native_id = target.partition(":")
            if separator and native_id:
                from ..registry import REGISTRY

                try:
                    hooks = REGISTRY.get(prefix.lower()).messaging
                except KeyError:
                    hooks = None
                if hooks and hooks.unavailable_reason:
                    reason = hooks.unavailable_reason(native_id)
                    if reason:
                        raise ValueError(reason) from None
                if hooks:
                    raise ValueError(store.unregistered_reason(target)) from None
            receiver, rows = _fresh_receiver(target, slugs)
    source = source or os.environ.get("AI_SESSIONS_MESSAGE_FROM")
    if not source:
        from ..registry import REGISTRY

        for adapter in REGISTRY.adapters():
            key = adapter.messaging.sender_environment if adapter.messaging else ""
            if key and os.environ.get(key):
                source = adapter.name + ":" + os.environ[key]
                break
    sender_row = store.resolve(source, rows, slugs=_slug_store()) if source else None
    sender = _address(sender_row) if sender_row else {"tool": "user", "session_id": "terminal"}
    delivered = pipe_sender(sender_row) if sender_row else sender
    if expected_sender is not None and sender != expected_sender:
        raise ValueError(
            "original recipient is unavailable; this session cannot acknowledge its message"
        )
    mid = str(uuid.uuid4())
    meta = {"message_id": mid, "sender": sender, "recipient": _address(receiver)}
    if sender_row and sender_row.get("handle"):
        meta["sender_handle"] = sender_row["handle"]
    if receiver.get("handle"):
        meta["recipient_handle"] = receiver["handle"]
    if reply_to:
        meta["reply_to"] = reply_to
    envelope = (
        "[ai-sessions message from a teammate session]\n"
        + json.dumps(meta, ensure_ascii=False)
        + "\nReply through `sessions reply "
        + mid
        + " --message <text>`. "
        "Respect the recipient's permissions and user instructions.\n"
        "[message text]\n" + text + "\n[end peer message]"
    )
    # Record pending before I/O so a very fast reply can correlate the message ID.
    store.save_receipt({**meta, "status": "submitting"})
    try:
        result = deliver(receiver, envelope, mid, delivered)
    except (OSError, RuntimeError, ValueError):
        result = {
            "status": "uncertain",
            "reason": "transport failed; do not resend without checking",
        }
    row = {
        **meta,
        **{k: v for k, v in result.items() if k not in ("sender", "recipient", "message_id")},
        "message_id": mid,
    }
    try:
        store.save_receipt(row)
        row = store.receipt(mid) or row
        if reply_to and row["status"] in ("accepted", "submitted", "acknowledged"):
            store.acknowledge(reply_to, sender, mid)
    except OSError:
        # Submission already happened. A receipt write failure must not turn
        # into a retryable-looking pre-delivery error (or trigger a resend).
        return 3, {
            **row,
            "status": "uncertain",
            "reason": "Submission may have arrived but its receipt could not be saved; do not resend automatically",
        }
    code = (
        0
        if row["status"] in ("accepted", "submitted", "acknowledged")
        else (3 if row["status"] == "uncertain" else 2)
    )
    return code, row


def reply_message(message_id: str, text: str, source: str | None) -> tuple[int, dict]:
    row = store.receipt(message_id)
    sender = row.get("sender", {})
    if not sender or sender.get("tool") == "user":
        raise ValueError(
            "no live reply address for this message; reply in the current conversation"
        )
    target = (
        (sender["machine"] + "::" + store.identity(sender))
        if sender.get("machine")
        else store.identity(sender)
    )
    return send_message(
        target,
        text,
        source,
        reply_to=message_id,
        expected_recipient=sender,
        expected_sender=row.get("recipient"),
    )


def _remote_statuses():
    from concurrent.futures import ThreadPoolExecutor

    from . import ssh_transport

    try:
        cfg = ssh_transport.config()
    except FileNotFoundError:
        return {}, ""
    except (OSError, ValueError, TypeError):
        return {}, "Could not read the SSH host configuration."

    names = sorted(cfg.get("hosts", {}))
    if not names:
        return {}, ""

    def query(name):
        try:
            return ssh_transport.discover(name, cfg, timeout=12)
        except (OSError, RuntimeError, ValueError):
            return {"status": "unavailable", "reason": "Could not reach the machine over SSH"}

    with ThreadPoolExecutor(max_workers=min(len(names), 32)) as pool:
        return dict(zip(names, pool.map(query, names))), ""


def main(argv: list[str]) -> int:
    if argv and argv[0] == "thread":
        from .threads import main as thread_main

        return thread_main(argv[1:])
    parser = argparse.ArgumentParser(prog="sessions")
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("send", "reply"):
        sub = commands.add_parser(
            command,
            help=(
                "Message a running session by handle, slug or harness:id"
                if command == "send"
                else "Answer a message by its message ID"
            ),
        )
        sub.add_argument("target")
        content = sub.add_mutually_exclusive_group(required=True)
        content.add_argument("--message")
        content.add_argument("--message-file", type=Path)
        sub.add_argument("--from", dest="source")
        sub.add_argument("--json", action="store_true")
    messaging = commands.add_parser(
        "messaging", help="Messaging setup: status, install, receipts and SSH hosts"
    )
    messaging.add_argument(
        "action",
        choices=("status", "install", "uninstall", "receipt", "handles", "register", "ssh-helper"),
    )
    messaging.add_argument("message_id", nargs="?")
    messaging.add_argument("--codex-home", type=Path)
    messaging.add_argument("--json", action="store_true")
    scope = messaging.add_mutually_exclusive_group()
    scope.add_argument("--host", help="inspect one configured remote machine")
    scope.add_argument("--local", action="store_true", help="inspect only this machine")
    args = parser.parse_args(argv)
    try:
        if args.command in ("send", "reply"):
            text = (
                args.message_file.read_text(encoding="utf-8") if args.message_file else args.message
            )
            fn = send_message if args.command == "send" else reply_message
            code, result = fn(args.target, text, args.source)
        elif args.action == "ssh-helper":
            from .ssh_transport import helper

            return helper()
        elif args.action in ("install", "uninstall"):
            result = install.setup(args.action == "install", args.codex_home)
            code = 0
        elif args.action == "register":
            from .hook import register_current

            if args.message_id or args.codex_home:
                raise ValueError(
                    "Self-registration accepts no target or home override; run it inside the intended session."
                )
            result = register_current()
            code = 0 if result.get("status") == "registered" else 2
        elif args.action == "handles":
            from ..handles import HandleStore

            result = HandleStore().display_handles()
            code = 0
        elif args.action == "receipt":
            result = store.receipt(args.message_id or "")
            code = 0 if result else 2
        else:
            if args.host:
                from .ssh_transport import discover

                result = discover(args.host)
                code = 0 if result.get("status") == "ok" else 2
                if args.json:
                    print(json.dumps(result, ensure_ascii=False))
                else:
                    print(json.dumps(result, ensure_ascii=False, indent=2))
                return code
            if args.local:
                rows = reachable()
                hosts, error = {}, ""
            else:
                from concurrent.futures import ThreadPoolExecutor

                with ThreadPoolExecutor(max_workers=1) as pool:
                    pending_hosts = pool.submit(_remote_statuses)
                    rows = reachable()
                    hosts, error = pending_hosts.result()
            result = {"enabled": bool(install.settings().get("enabled")), "receivers": rows}
            if not args.local:
                if hosts:
                    result["hosts"] = hosts
                if error:
                    result["hosts_error"] = error
            code = 0
        if args.json:
            print(json.dumps(result, ensure_ascii=False))
        elif args.command == "messaging" and args.action == "status":
            label = "Messaging " + ("enabled" if result["enabled"] else "not installed")
            print("This machine — " + label.lower() if result.get("hosts") else label)
            for row in result["receivers"]:
                print(
                    f"{store.endpoint_id(row)}  {row.get('handle', '')}  {row.get('slug', '')}  "
                    f"{row.get('name', '')}  {row.get('cwd', '')}"
                )
            if not result["receivers"]:
                print("No reachable sessions on this machine.")
            if result.get("hosts_error"):
                print(result["hosts_error"])
            for host, status in result.get("hosts", {}).items():
                print(f"\n{host}")
                if status.get("status") != "ok":
                    print(f"  Unavailable: {status.get('reason', 'Could not reach this machine.')}")
                elif not status.get("receivers"):
                    print("  No reachable sessions.")
                else:
                    for row in status["receivers"]:
                        print(f"  {host}::{row.get('endpoint', '')}  {row.get('name', '')}")
        else:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        return code
    except (OSError, RuntimeError, ValueError) as error:
        # These errors are local resolution/configuration only; transport helpers redact their own errors.
        result = {"status": "unavailable", "reason": str(error)}
        print(json.dumps(result) if args.json else f"sessions messaging: {error}")
        return 2
