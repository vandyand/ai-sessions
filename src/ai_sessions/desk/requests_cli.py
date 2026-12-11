"""Coordinator entry point for explicit Desk requests."""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from pathlib import Path

from .requests import RequestStore
from .store import Store

GUIDE = """\
Coordinator decision requests

Only the designated coordinator can open or revise a request. Use this when the
human must make an approval, choice, or guidance decision; routine work stays in
the project tracker. Observed conversation alone does not create a decision.

Create a UTF-8 JSON file with kind, task, question, context, rationale, continues,
and a nonempty evidence list. Explain enough for someone returning without context.
For approval include scope and limit; for choice include at least two options, each
with a label and consequence. Recommendation and recommendation_reason are optional;
include the reason when recommending an option. A deadline and deferral_consequence
are optional when known.

Andrew answers in the decision inbox (`ses inbox`), a web page that shows each
request on its own card. Write every field so it stands alone: no "see above" or
"the checklist above"; paste the checklist into context and put paths or URLs in
evidence. A recommendation that starts with an option label lets him accept it in
one click. "Use your best judgment" answers any kind of request: decide and go
ahead. A free-text reply to a choice or approval arrives as a clarification;
answer it with reply, or revise or close the request.
Before deciding, Andrew can ask a read-only assistant about the request in the inbox.
That conversation comes with his answer: read it, it shows what he weighed.

  ses desk request open DESK REQUEST_ID --file request.json
  ses desk request list DESK
  ses desk request reply DESK REQUEST_ID --revision REV --turn TURN --text ANSWER
  ses desk request revise DESK REQUEST_ID --revision REV --turn TURN --file request.json
  ses desk request close DESK REQUEST_ID --revision REV --turn TURN --state superseded
  ses desk request delivery DESK

Clarification leaves the request unresolved. Reply to it using its current revision
and turn; revise a materially changed ask. If the coordinator changes, review and
revise earlier requests even when their wording stays the same. A message or
notification is not approval.
Delivery marked submitted is not proof that a recipient read or acted on it.
"""


def current_actor():
    from ..handle_lookup import current_identity
    from ..references import native_key

    tool, session_id = current_identity()
    return {"tool": tool, "session_id": session_id, "home": native_key(tool, session_id).home}


def main(argv=None, *, store=None):
    parser = argparse.ArgumentParser(prog="sessions desk request")
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("guide", help="Explain how coordinators create and update decisions")
    listing = actions.add_parser("list", help="Show explicit coordinator requests")
    listing.add_argument("desk")
    delivery = actions.add_parser("delivery", help="Show request and response delivery states")
    delivery.add_argument("desk")
    for name in ("open", "revise", "reply", "close", "answer", "clarify"):
        sub = actions.add_parser(
            name,
            help=("Record an explicit human response" if name in {"answer", "clarify"} else None),
        )
        sub.add_argument("desk")
        sub.add_argument("request_id")
        sub.add_argument("--operation", default=None)
        if name in {"open", "revise"}:
            sub.add_argument("--file", required=True, type=Path)
        elif name in {"reply", "answer", "clarify"}:
            sub.add_argument("--text", required=True)
        else:
            sub.add_argument("--state", choices=("superseded", "expired"), required=True)
        if name != "open":
            sub.add_argument("--revision", required=True, type=int)
            sub.add_argument("--turn", required=True, type=int)
    args = parser.parse_args(argv)
    if args.action == "guide":
        print(GUIDE)
        return 0
    try:
        store = store or Store()
        try:
            store.get(args.desk)
        except KeyError:
            from .cli import resolve_desk_name

            args.desk = resolve_desk_name(store, args.desk)
        requests = RequestStore(store)
        if args.action == "list":
            result = store.get(args.desk)["explicit_requests"]
        elif args.action == "delivery":
            result = {
                "handoffs": requests.handoffs(args.desk),
                "alerts": requests.alerts(args.desk),
            }
        else:
            operation = args.operation or str(uuid.uuid4())
            actor = current_actor() if args.action not in {"answer", "clarify"} else None
            if args.action in {"open", "revise"}:
                payload = json.loads(args.file.read_text(encoding="utf-8-sig"))
                if args.action == "open":
                    result = requests.open(args.desk, args.request_id, actor, payload, operation)
                else:
                    result = requests.revise(
                        args.desk,
                        args.request_id,
                        args.revision,
                        actor,
                        payload,
                        operation,
                        expected_turn=args.turn,
                    )
            elif args.action == "reply":
                result = requests.respond(
                    args.desk,
                    args.request_id,
                    args.revision,
                    actor,
                    args.text,
                    operation,
                    expected_turn=args.turn,
                )
            elif args.action == "close":
                result = requests.close(
                    args.desk,
                    args.request_id,
                    args.revision,
                    actor,
                    args.state,
                    operation,
                    expected_turn=args.turn,
                )
            else:
                method = requests.answer if args.action == "answer" else requests.clarify
                result = method(
                    args.desk,
                    args.request_id,
                    args.revision,
                    args.text,
                    operation,
                    expected_turn=args.turn,
                )
            try:
                store.export(args.desk)
            except OSError:
                print(
                    "Request saved, but the briefing files could not be updated.", file=sys.stderr
                )
            if args.action in {"open", "revise", "answer", "clarify"}:
                from .runtime import outbox_available

                if not outbox_available(store, args.desk):
                    print(
                        "Saved. The delivery worker is unavailable or not responding; delivery may "
                        f"wait. Check: ses desk status {json.dumps(args.desk)}",
                        file=sys.stderr,
                    )
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except (OSError, ValueError, RuntimeError, KeyError) as error:
        print(f"sessions desk request: {error}", file=sys.stderr)
        return 2
