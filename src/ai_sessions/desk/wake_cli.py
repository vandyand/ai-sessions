"""Explicit opt-in controls for the bounded coordinator wake."""

from __future__ import annotations

import argparse
import sys
import time

from ..harnesses.desk_support import WAKE_TOOLS
from .store import Store
from .wake import (
    CuebookHTTP,
    CuebookTracker,
    WakeStore,
    _vault_token,
    coordinator_source,
    runtime_for,
)


def _coordinator(source):
    tool = source["tool"]
    if tool not in WAKE_TOOLS:
        raise ValueError("wake supports Codex and managed OpenCode coordinators")
    if tool == "opencode":
        from .wake_opencode import receiver_for

        receiver = receiver_for(source["session_id"], source.get("home"), source["storage"])
        if not receiver:
            raise ValueError("open the exact OpenCode coordinator with sessions messaging enabled")
        return {
            "tool": tool,
            "home": receiver["home"],
            "generation": receiver["generation"],
            "storage": receiver["storage"],
        }

    from ..harnesses.messaging_codex import _generation
    from ..harnesses.messaging_rpc import codex_home

    home = codex_home(source.get("home"))
    generation = _generation(home)
    if not generation:
        raise ValueError("the coordinator runtime is unavailable")
    return {"tool": tool, "home": str(home), "generation": generation}


def main(argv=None, *, store=None, start_observer=None):
    parser = argparse.ArgumentParser(prog="sessions desk wake")
    actions = parser.add_subparsers(dest="action", required=True)
    for action in ("status", "pause", "resume", "recover-prepared"):
        sub = actions.add_parser(action)
        sub.add_argument("desk")
    review = actions.add_parser(
        "review", help="Record an inspected, finished wake without retrying"
    )
    review.add_argument("desk")
    review.add_argument("--turn", required=True)
    review.add_argument("--reason", required=True)
    discard = actions.add_parser(
        "discard-uncertain", help="Review an unknown outcome without retrying"
    )
    discard.add_argument("desk")
    discard.add_argument("--token", required=True)
    discard.add_argument("--reason", required=True)
    discard.add_argument("--confirm-no-send-in-flight", action="store_true")
    configure = actions.add_parser("configure")
    configure.add_argument("desk")
    configure.add_argument("--url", required=True)
    configure.add_argument("--space", required=True)
    configure.add_argument("--plan", required=True)
    configure.add_argument("--event-prefix", action="append", required=True)
    configure.add_argument("--task", action="append", required=True)
    configure.add_argument("--vault-name", required=True)
    configure.add_argument("--minutes", type=int, default=60)
    args = parser.parse_args(argv)
    try:
        store = store or Store()
        try:
            snapshot = store.get(args.desk)
        except KeyError:
            from .cli import resolve_desk_name

            args.desk = resolve_desk_name(store, args.desk)
            snapshot = store.get(args.desk)
        name = snapshot["name"]
        wake = WakeStore(store)
        if args.action == "configure":
            if not 1 <= args.minutes <= 1440:
                raise ValueError("duration must be between 1 and 1440 minutes")
            source = coordinator_source(snapshot)
            coordinator = _coordinator(source)
            runtime = runtime_for(coordinator)
            if runtime.observe(source["session_id"])["state"] == "unavailable":
                raise ValueError("the coordinator session is not loaded")
            tracker = {
                "url": args.url,
                "space": args.space,
                "plan": args.plan,
                "prefixes": args.event_prefix,
                "eligible": args.task,
                "vault_name": args.vault_name,
            }
            http = CuebookHTTP(args.url, lambda: _vault_token(args.vault_name))
            adapter = CuebookTracker(
                http.get,
                args.space,
                args.plan,
                event_prefixes=args.event_prefix,
                eligible=args.task,
            )
            latest = http.get(adapter.root + "/events", {"after": "latest", "limit": 1})
            if type(latest.get("next")) is not int or latest.get("events") != []:
                raise ValueError("Cuebook could not establish a current event baseline")
            adapter.ready()
            wake.configure(
                name,
                source["session_id"],
                expires_at=time.time() + args.minutes * 60,
                tracker=tracker,
                baseline=latest["next"],
                expected_coordinator_epoch=snapshot["coordinator_epoch"],
                **coordinator,
            )
            if start_observer is None:
                from .runtime import ensure_observer

                start_observer = ensure_observer
            start_observer(store, name)
            print(f"Wake enabled for {name} for up to {args.minutes} minutes.")
        elif args.action in {"pause", "resume"}:
            wake.pause(name, args.action == "pause")
            print(f"Wake {args.action}d for {name}.")
        elif args.action == "recover-prepared":
            wake.cancel_prepared(name)
            print("Unsent wake reservation canceled; pending work remains available.")
        elif args.action == "discard-uncertain":
            if not args.confirm_no_send_in_flight:
                raise ValueError("inspect the coordinator and confirm no send is in flight first")
            wake.discard_uncertain(name, args.token, args.reason)
            print("Review recorded; the event will not be retried. No work is marked complete.")
        elif args.action == "review":
            config = wake.status(name)
            claim = (config or {}).get("claim") or {}
            if not config or not config["paused"]:
                raise ValueError("pause wake before recording a review")
            if claim.get("state") != "submitted" or claim.get("turn_id") != args.turn:
                raise ValueError("submitted turn changed; check status again")
            from ..harnesses.messaging_rpc import RPCError

            runtime = runtime_for(config)
            try:
                terminal = runtime.terminal_status(config["thread_id"], args.turn)
            except RPCError:
                raise RuntimeError("cannot verify the coordinator turn") from None
            if not terminal:
                raise ValueError("cannot verify the turn has ended; no review recorded")
            wake.mark_reviewed(name, args.turn, args.reason)
            print("Review recorded; the event is not retried and no work is marked complete.")
        else:
            config = wake.status(name)
            if not config:
                print("Wake is not configured.")
            else:
                claim = config.get("claim") or {}
                seconds = config["expires_at"] - time.time()
                remaining = max(0, int(seconds / 60))
                state = "paused" if config["paused"] else "expired" if seconds <= 0 else "enabled"
                last_check = config.get("last_poll", "not yet checked")
                if last_check == "not_acknowledged":
                    last_check = "turn ended without acknowledgment; review its outcome"
                print(
                    f"Wake: {state}; "
                    f"remaining: {remaining} minutes; "
                    f"last check: {last_check}; "
                    f"delivery: {claim.get('state', 'none')}."
                )
                if config.get("coordinator_changed"):
                    print("The coordinator changed. Reconfigure wake before resuming it.")
                if claim.get("state") == "uncertain":
                    print(
                        f"Wake outcome is unknown (token: {claim['token']}). Pause and inspect "
                        "the coordinator and sender before using discard-uncertain; it never retries."
                    )
                if last_check == "turn ended without acknowledgment; review its outcome":
                    print(
                        f"After inspecting turn {claim.get('turn_id')}, pause wake and use "
                        "ses desk wake review with --turn and --reason to record your review."
                    )
        return 0
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as error:
        print(f"sessions desk wake: {error}", file=sys.stderr)
        return 2
