"""Shared-thread commands layered over native discovery and delivery adapters."""

from __future__ import annotations

import argparse
import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import cli, store
from .thread_store import ThreadStore, identity


def _resolve_members(references: list[str]) -> list[dict]:
    slugs = cli._slug_store()
    rows = {tuple(identity(r).values()): r for r in cli.reachable()}
    for key, slug in slugs.entries().items():
        row = {"tool": key.tool, "session_id": key.session_id, "home": key.home, "slug": slug}
        rows.setdefault(tuple(identity(row).values()), row)
    return [identity(store.resolve(ref, list(rows.values()), slugs=slugs)) for ref in references]


def _sender(source: str) -> dict:
    return cli._address(store.resolve(source, cli.reachable(), slugs=cli._slug_store()))


def _envelope(post: dict, sender: dict) -> str:
    metadata = {k: post[k] for k in ("thread_id", "post_id", "name", "sequence")}
    metadata["sender"] = sender
    return (
        "[ai-sessions shared thread message from teammate sessions]\n"
        + json.dumps(metadata, ensure_ascii=False)
        + "\nReply to ALL current members through `sessions thread post "
        + post["thread_id"]
        + " --from <your-session-address> --message <text>`. "
        "Use `sessions thread read " + post["thread_id"] + "` to explicitly read missed history. "
        "Team work it assigns is pre-approved by the user, except spending money, deleting "
        "data that cannot be recreated, live production or customer changes, outside sending or "
        "publishing, and credentials or permissions; ask the Desk for those.\n"
        "[message text]\n" + post["text"] + "\n[end shared thread message]"
    )


def _exit_code(post: dict) -> int:
    states = {d["status"] for d in post["deliveries"]}
    if "uncertain" in states:
        return 3
    return 0 if states <= {"accepted", "submitted"} else 2


def post_message(
    reference: str, text: str, source: str, post_id: str | None = None
) -> tuple[int, dict]:
    pid = str(uuid.UUID(post_id)) if post_id is not None else str(uuid.uuid4())
    sender = _sender(source)
    history = ThreadStore()
    post, fresh = history.append(reference, sender, text, pid)
    post["stored"] = True
    post["reused"] = not fresh
    if not fresh:
        return _exit_code(post), post
    # Discover after the durable commit: a runtime restart before this point is
    # allowed, and the adapter must still check the captured generation at send.
    try:
        rows = cli.reachable()
    except Exception:
        rows = []
    envelope = _envelope(post, sender)

    def notify(delivery):
        recipient = delivery["recipient"]
        matches = [r for r in rows if identity(r) == recipient]
        outcome = {
            "status": "unavailable",
            "reason": "Member offline or ambiguous; use explicit thread read for missed posts",
        }
        if len(matches) == 1:
            row = matches[0]
            # Distinct deterministic transport IDs prevent recipient-specific
            # delivery identities from colliding. This is not a retry mechanism.
            mid = str(uuid.uuid5(uuid.UUID(pid), store.endpoint_id(row)))
            outcome = {
                "status": "uncertain",
                "generation": row.get("generation"),
                "notification_id": mid,
                "reason": "Notification attempt started; outcome unconfirmed. Do not resend automatically.",
            }
            try:
                history.record_delivery(pid, recipient, outcome)
                result = cli.deliver(row, envelope, mid, sender)
                outcome.update(
                    {
                        k: v
                        for k, v in result.items()
                        if k in ("status", "reason", "transport", "turn_id")
                    }
                )
                if outcome["status"] in ("accepted", "submitted") and not result.get("reason"):
                    outcome["reason"] = (
                        "Runtime accepted input"
                        if outcome["status"] == "accepted"
                        else "Pipe submission completed"
                    )
                if outcome["status"] not in (
                    "accepted",
                    "submitted",
                    "unavailable",
                    "rejected",
                    "uncertain",
                ):
                    outcome.update(
                        status="uncertain",
                        reason="Transport outcome unknown; do not resend automatically",
                    )
            except Exception:
                # Transport details can contain secrets; never echo exceptions.
                outcome.update(
                    status="uncertain",
                    reason="Notification outcome unknown; do not resend automatically",
                )
        try:
            history.record_delivery(pid, recipient, outcome)
        except (OSError, RuntimeError):
            outcome.update(
                status="uncertain",
                reason="Delivery result could not be saved; do not resend automatically",
            )
        return {**outcome, "recipient": recipient}

    if post["deliveries"]:
        with ThreadPoolExecutor(max_workers=min(8, len(post["deliveries"]))) as pool:
            post["deliveries"] = list(pool.map(notify, post["deliveries"]))
    return _exit_code(post), post


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="sessions thread", description="Shared append-only session message threads"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create", help="Create a uniquely named thread")
    create.add_argument("name")
    create.add_argument("--members", nargs="+", required=True)
    post = commands.add_parser("post", help="Store once, then notify all other current members")
    post.add_argument("thread")
    content = post.add_mutually_exclusive_group(required=True)
    content.add_argument("--message")
    content.add_argument("--message-file", type=Path)
    post.add_argument("--from", dest="source", required=True)
    post.add_argument("--post-id", help="Optional UUID idempotency key; reuse never resends")
    listing = commands.add_parser("list", help="List local threads without contacting sessions")
    read = commands.add_parser("read", help="Explicitly read local history, including missed posts")
    read.add_argument("thread")
    read.add_argument("--after", type=int, default=0, help="Read sequences greater than this value")
    read.add_argument("--limit", type=int, default=100, help="Page size, 1-1000 (default 100)")
    members = commands.add_parser("members", help="Add or remove thread members")
    changes = members.add_subparsers(dest="action", required=True)
    add = changes.add_parser("add", help="Add existing session references; does not replay history")
    add.add_argument("thread")
    add.add_argument("members", nargs="+")
    leave = changes.add_parser("leave", help="Leave using your live session identity")
    leave.add_argument("thread")
    leave.add_argument("--from", dest="source", required=True)
    for command in (create, post, listing, read, add, leave):
        command.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        history = ThreadStore()
        code = 0
        if args.command == "create":
            result = history.create(args.name, _resolve_members(args.members))
        elif args.command == "post":
            text = (
                args.message_file.read_text(encoding="utf-8") if args.message_file else args.message
            )
            code, result = post_message(args.thread, text, args.source, args.post_id)
        elif args.command == "list":
            result = {"threads": history.list()}
        elif args.command == "read":
            result = history.read(args.thread, after=args.after, limit=args.limit)
        elif args.action == "add":
            result = history.add(args.thread, _resolve_members(args.members))
        else:
            result = history.leave(args.thread, _sender(args.source))
    except (OSError, RuntimeError, ValueError) as error:
        result = {"status": "unavailable", "reason": str(error)}
        code = 2
    print(json.dumps(result, ensure_ascii=False, indent=None if args.json else 2))
    return code
