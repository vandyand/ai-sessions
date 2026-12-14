"""Project desk commands; observation never sends team messages."""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from ..harnesses.desk_support import DEFAULT_TOOL, TOOLS
from .runtime import Activity, ensure_observer, folder, serialized, status, stop_observer
from .store import Store


def resolve_sources(supervisor: str, additional: list[str]) -> tuple[list[dict], str]:
    from ..app import load_session_catalog, load_sessions
    from ..references import SlugStore, native_key, resolve_session

    items = load_session_catalog()
    if not items:
        items = load_sessions()
    slugs = SlugStore()
    rows, seen = [], set()
    cwd = ""
    for i, reference in enumerate([supervisor, *additional]):
        item = resolve_session(reference, items, store=slugs)
        if item.compressed:
            raise ValueError(f"{item.title} is compressed; decompress it before observing")
        if not item.storage:
            raise ValueError(f"{item.title} has no readable native transcript")
        if i == 0:
            cwd = str(Path(item.cwd or ".").resolve())
        if item.key in seen:
            continue
        seen.add(item.key)
        rows.append(
            {
                "tool": item.tool,
                "session_id": item.session_id,
                "home": native_key(item.tool, item.session_id).home,
                "storage": str(Path(item.storage).resolve()),
                "title": item.title,
                "role": "supervisor" if i == 0 else "team",
            }
        )
    return rows, cwd


QUIET_SECONDS = 6 * 3600


def team_references(store, name) -> list[str]:
    """Team-role sessions in the supervisor's project, as native session IDs."""
    from ..handles import HandleStore

    snapshot = store.get(name)
    primary = snapshot["sources"][0]
    handles = HandleStore()
    labels = handles.display_handles()
    supervisor = labels.get(f"{primary['tool']}:{primary['session_id']}", "")
    project = supervisor.rsplit("-", 2)[0] if supervisor.count("-") >= 2 else ""
    if not project:
        raise ValueError("the supervisor has no project handle; add team sessions by name")
    team = sorted(
        {
            handle
            for handle in labels.values()
            if handle.startswith(project + "-") and handle.split("-")[-2] in ("wrk", "rch", "mgr")
        }
    )
    found = []
    for handle in team:
        try:
            key = handles.current_key(handle)
        except ValueError:
            key = None
        if key is not None:
            found.append(f"{key.tool}:{key.session_id}")
    return found


def edit_sources(store, name, add=(), remove=(), *, team=False) -> dict:
    snapshot = store.get(name)
    current = [dict(s) for s in snapshot["sources"][1:]]
    references = list(add) + (team_references(store, name) if team else [])
    if references:
        primary = snapshot["sources"][0]
        new, _ = resolve_sources(f"{primary['tool']}:{primary['session_id']}", references)
        for source in new[1:]:
            if not any(
                s["tool"] == source["tool"] and s["session_id"] == source["session_id"]
                for s in current
            ):
                current.append(source)
    for reference in remove:
        token = reference.split(":", 1)[-1].casefold()
        matches = [
            s
            for s in current
            if s["session_id"].casefold().startswith(token)
            or _source_handle(s).casefold() == reference.casefold()
        ]
        if not matches:
            try:
                from ..app import load_session_catalog
                from ..references import SlugStore, resolve_session

                item = resolve_session(reference, load_session_catalog(), store=SlugStore())
                matches = [s for s in current if s["session_id"] == item.session_id]
            except Exception:
                matches = []
        if not matches:
            raise ValueError(f"{reference} is not a watched team session of {name}")
        current = [s for s in current if s not in matches]
    if references or remove:
        snapshot = store.set_team_sources(name, current)
    return snapshot


def _source_handle(source) -> str:
    try:
        from ..handles import HandleStore

        return HandleStore().display_handles().get(f"{source['tool']}:{source['session_id']}") or ""
    except Exception:
        return ""


def source_rows(snapshot, *, now=None) -> list[dict]:
    from ..handles import HandleStore

    now = time.time() if now is None else now
    try:
        labels = HandleStore().display_handles()
    except Exception:
        labels = {}
    rows = []
    from .observer import _desk_sources

    try:
        desk = _desk_sources(snapshot)
    except Exception:
        desk = []
    for source in [*snapshot["sources"], *desk]:
        try:
            modified = Path(source["storage"]).stat().st_mtime
        except (OSError, KeyError):
            modified = None
        rows.append(
            dict(
                tool=source["tool"],
                session_id=source["session_id"],
                handle=labels.get(f"{source['tool']}:{source['session_id']}", ""),
                role=source.get("role", "team"),
                modified=modified,
                quiet=modified is not None and now - modified >= QUIET_SECONDS,
            )
        )
    return rows


def positive_seconds(value):
    try:
        number = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError("interval must be a number") from None
    if not 5 <= number <= 3600:
        raise argparse.ArgumentTypeError("interval must be between 5 and 3600 seconds")
    return number


def watch(
    store, name: str, interval: float, stop: threading.Event, activity=None, dormancy=None
) -> None:
    from .dormancy import Dormancy

    finished = threading.Event()
    workers = []

    class Stopping:
        def is_set(self):
            return finished.is_set() or stop.is_set()

    stopping = Stopping()
    if dormancy is None:

        def publish(since):
            if activity is not None:
                activity["dormant_since"] = since

        dormancy = Dormancy(store, name, publish=publish)

    def asleep() -> bool:
        """While the desk is dormant, park this loop until it wakes or stops."""
        if not dormancy.dormant:
            return False
        dormancy.wait_awake(stopping, 60)
        return True

    if store is not None:

        def deliver():
            from .notifications import drain

            while not stopping.is_set():
                if asleep():
                    continue
                try:
                    drain(store, name, stop=stopping)
                    health = "ok"
                except Exception:
                    health = "error"
                if activity is not None:
                    try:
                        if activity.get("outbox") != health:
                            activity["outbox"] = health
                        activity["outbox_checked_at"] = time.time()
                    except OSError:
                        pass
                finished.wait(5)

        def check_wake():
            from .wake import WakeStore, run_configured

            outcome = None
            while not stopping.is_set():
                # An unconfigured wake pilot has nothing to poll while the desk sleeps.
                if outcome == "unconfigured" and asleep():
                    continue
                try:
                    outcome = run_configured(store, name, now=time.time, stop=stopping)
                    if outcome != "unconfigured":
                        WakeStore(store).record_poll(name, outcome)
                except Exception:
                    outcome = None
                    try:
                        WakeStore(store).record_poll(name, "unavailable")
                    except (OSError, RuntimeError, ValueError):
                        pass
                finished.wait(max(1, min(interval, 60)))

        def check_answers():
            from . import answer_check

            while not stopping.is_set():
                if asleep():
                    continue
                try:
                    if answer_check.enabled() and answer_check.due(store, name):
                        answer_check.check(store, name)
                except Exception:
                    pass
                finished.wait(60)

        def check_activity():
            from . import activity

            while not stopping.is_set():
                if asleep():
                    continue
                try:
                    if os.environ.get("AI_SESSIONS_DESK_ACTIVITY", "1") != "0":
                        activity.refresh(store, name)
                except Exception:
                    pass
                finished.wait(activity.INTERVAL)

        for target, worker_name in (
            (deliver, "desk-outbox"),
            (check_wake, "desk-wake"),
            (check_answers, "desk-answers"),
            (check_activity, "desk-activity"),
        ):
            worker = threading.Thread(target=target, name=worker_name, daemon=True)
            workers.append(worker)
            worker.start()
    try:
        _watch(store, name, interval, stop, activity, dormancy)
    finally:
        finished.set()
        dormancy.wake()
        for worker in workers:
            worker.join(timeout=1)


def _watch(
    store, name: str, interval: float, stop: threading.Event, activity=None, dormancy=None
) -> None:
    from .observer import refresh

    failures = 0
    while not stop.is_set():
        if dormancy is not None and dormancy.dormant:
            # Stat-only check; the full pass resumes as soon as anything changes.
            if not dormancy.check_wake():
                stop.wait(interval)
                continue
        started = time.monotonic()
        if activity is not None:
            activity["busy"] = True
        result = None
        try:
            result = refresh(store, name, stop=stop)
            failures = failures + 1 if result.get("error") else 0
        except (OSError, RuntimeError, ValueError) as error:
            failures += 1
            store.fail(name, f"Observer unavailable ({type(error).__name__}).")
        finally:
            if activity is not None:
                activity["busy"] = False
        if dormancy is not None and result is not None and dormancy.after_pass(result):
            failures = 0
        delay = min(900, interval * (2 ** min(failures, 4))) if failures else interval
        stop.wait(max(1, delay - (time.monotonic() - started)))


def source_matches_target(source, target, members):
    """Match saved identity without guessing a legacy source's harness home."""
    from ..references import NativeKey

    if source.get("role", "supervisor") != "supervisor":
        return False
    if "home" in source:
        return NativeKey(source["tool"], source["session_id"], source["home"]) in members
    storage = Path(source["storage"]).expanduser().resolve()
    if (source["tool"], source["session_id"]) == (target.tool, target.session_id):
        if storage == Path(target.storage).expanduser().resolve():
            return True
    # Historical linked members may be absent from the current catalog. Only
    # their persisted homes can establish which native identity owned this path.
    if not Path(source["storage"]).expanduser().is_absolute():
        return False
    candidates = [
        member
        for member in members
        if (member.tool, member.session_id) == (source["tool"], source["session_id"])
        and storage.is_relative_to(Path(member.home).resolve())
    ]
    return len(candidates) == 1


def target_desks(store, item, state):
    from ..references import native_key

    handles = getattr(state, "handles", None)
    members = set(handles.lookup_members(item.handle) or ()) if handles and item.handle else set()
    members.add(native_key(item.tool, item.session_id))
    matches = [
        record
        for record in store.list()
        if any(source_matches_target(source, item, members) for source in record["sources"][:1])
    ]
    if len(matches) > 1:
        raise ValueError("Multiple desks observe this logical session; use a saved desk name")
    return matches


def update_target(store, record, item):
    from ..references import native_key

    source = dict(
        tool=item.tool,
        session_id=item.session_id,
        storage=item.storage,
        home=native_key(item.tool, item.session_id).home,
        title=item.title,
    )
    if any(
        record["sources"][0].get(key) != source[key]
        for key in ("tool", "session_id", "storage", "home")
    ):
        store.update_primary_source(record["name"], record["revision"], source)
        store.export(record["name"])


def ensure_record(store, item, state):
    """Both entry points serialize creation and preserve linked source membership."""
    from ..references import native_key

    with serialized(store.root / ".observers" / "records.lock"):
        matches = target_desks(store, item, state)
        if matches:
            update_target(store, matches[0], item)
            return matches[0]["name"]
        name = item.handle or item.slug or item.session_id
        store.create(
            name,
            [
                {
                    "tool": item.tool,
                    "session_id": item.session_id,
                    "storage": item.storage,
                    "home": native_key(item.tool, item.session_id).home,
                    "role": "supervisor",
                    "title": item.title,
                }
            ],
            str(Path(item.cwd or ".").resolve()),
        )
        store.export(name)
        return name


def _live_desk_member(members):
    from ..detached import _live_remembered, remembered
    from ..references import native_key

    live = set()
    for entry in remembered().values():
        tool, session_id, home = (entry.get(field) for field in ("tool", "session_id", "home"))
        if not all(isinstance(value, str) and value for value in (tool, session_id, home)):
            continue
        key = native_key(tool, session_id, home)
        if key in members and key == native_key(tool, session_id) and _live_remembered(entry):
            live.add(key)
    return next(iter(live)) if len(live) == 1 else None


def resolve_desk_name(store, reference, *, update=False, create=False):
    from ..handles import HandleStore

    try:
        saved = store.get(reference)
    except KeyError:
        saved = None
    # A saved name that is also a session handle must follow its linked copy.
    live = None
    if saved is not None:
        handles = HandleStore()
        try:
            current = handles.current_key(reference)
        except ValueError:
            # A retired/unavailable handle must not invalidate an existing desk name.
            return reference
        if current is None:
            return reference
        members = set(handles.lookup_members(reference) or ())
        if len(members) > 1:
            live = _live_desk_member(members)
    from ..handles_cli import catalog
    from ..references import native_key, resolve_session

    items, state = catalog()
    slugs = getattr(state, "slugs", None)
    target = f"{live.tool}:{live.session_id}" if live else reference
    try:
        item = resolve_session(target, items, store=slugs)
    except ValueError:
        # Switching harnesses can move the canonical handle before the saved
        # catalog sees the new copy. Refresh only for a known, missing key.
        key = live or HandleStore(slugs.path if slugs is not None else None).current_key(reference)
        if key is None or any(native_key(row.tool, row.session_id) == key for row in items):
            raise
        from ..app import load_sessions, save_session_catalog

        items = load_sessions(state=state)
        item = resolve_session(target, items, store=slugs)
        if native_key(item.tool, item.session_id) != key:
            raise ValueError(f"Handle {reference!r} changed during discovery; try again") from None
        save_session_catalog(items)
    if live and native_key(item.tool, item.session_id) != live:
        raise ValueError(f"The running copy of {reference!r} changed during discovery; try again")
    matches = target_desks(store, item, state)
    if not matches and create:
        if item.compressed or not item.storage:
            raise ValueError("Decompress the selected session before observing its desk")
        return ensure_record(store, item, state)
    if not matches:
        raise ValueError(f"No desk for this session yet; run ses desk {reference} first")
    record = matches[0]
    if saved is not None and saved["name"] != record["name"]:
        raise ValueError("Desk name conflicts with a session handle; use the qualified native ID")
    if update:
        if item.compressed or not item.storage:
            raise ValueError("Decompress the selected session before observing its desk")
        update_target(store, record, item)
    return record["name"]


def desk_conversation_updated(tool: str, binding: dict) -> float | None:
    from ..capabilities import Unsupported
    from ..discovery import HarnessContext
    from ..references import native_key
    from ..registry import REGISTRY

    try:
        session_id = binding["session_id"]
        home = binding["home"]
        if (
            not session_id
            or not home
            or native_key(tool, session_id, home) != native_key(tool, session_id)
        ):
            return None
        adapter = REGISTRY.get(tool)
        if isinstance(adapter.rediscover, Unsupported):
            return None
        ref = adapter.resolve(session_id)
        if ref is None:
            return None
        matches = adapter.rediscover(HarnessContext.create(), [ref])
        matches = [item for item in matches if item.tool == tool and item.session_id == session_id]
        if len(matches) != 1:
            return None
        updated = float(matches[0].updated)
        return updated if math.isfinite(updated) and updated > 0 else None
    except (OSError, RuntimeError, ValueError, TypeError, KeyError):
        return None


def default_desk_tool(record: dict, fallback: str) -> str:
    agents = record.get("agents", {})
    if not agents:
        return fallback
    if len(agents) == 1:
        return next(iter(agents))
    updates = {tool: desk_conversation_updated(tool, binding) for tool, binding in agents.items()}
    if any(updated is None for updated in updates.values()):
        raise ValueError(
            "Cannot determine the most recent Desk conversation. Choose a harness with "
            + ", ".join(f"--{name}" for name in TOOLS)
        )
    return max(updates, key=lambda tool: (updates[tool], tool == fallback, tool))


def open_target(argv) -> int:
    from ..handles_cli import catalog
    from ..references import resolve_session
    from .launch import open_agent

    parser = argparse.ArgumentParser(prog="ses desk")
    parser.add_argument("target", help="Session handle, slug or native ID to observe")
    tool = parser.add_mutually_exclusive_group()
    for name in TOOLS:
        tool.add_argument(f"--{name}", dest="tool", action="store_const", const=name)
    parser.add_argument("--model", help="model for a new Desk conversation")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        items, state = catalog()
        item = resolve_session(args.target, items, store=getattr(state, "slugs", None))
        if item.compressed or not item.storage:
            raise ValueError("Decompress the selected session before creating its desk")
        store = Store(readonly=args.dry_run)
        matches = target_desks(store, item, state)
        existing = next(iter(matches), None)
        name = existing["name"] if existing else item.handle or item.slug or item.session_id
        chosen_tool = args.tool or default_desk_tool(existing or {}, item.tool)
        model_option = {"model": args.model} if args.model is not None else {}
        if args.dry_run and existing is None:
            print(
                json.dumps(
                    {
                        "desk": name,
                        "target": item.key,
                        "tool": chosen_tool,
                        "create": True,
                        **model_option,
                    },
                    ensure_ascii=False,
                )
            )
            return 0
        if not args.dry_run:
            name = ensure_record(store, item, state)
            ensure_observer(store, name)
            print(
                f"Observer running. Status: ses desk status {args.target}; stop: ses desk stop {args.target}"
            )
        print(f"Briefing pane: ses desk view {args.target}")
        return open_agent(store, name, chosen_tool, dry_run=args.dry_run, **model_option)
    except (OSError, RuntimeError, ValueError, KeyError) as error:
        print(f"ses desk: {error}", file=sys.stderr)
        return 2


def main(argv=None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw and raw[0] == "request":
        from .requests_cli import main as request_main

        return request_main(raw[1:])
    if raw and raw[0] == "wake":
        from .wake_cli import main as wake_main

        return wake_main(raw[1:])
    actions = {
        "create",
        "show",
        "refresh",
        "watch",
        "view",
        "open",
        "list",
        "status",
        "stop",
        "check",
        "decisions",
        "history",
        "dismiss",
        "reply",
        "sources",
        "activity",
        "idle",
        "-h",
        "--help",
    }
    if raw and raw[0] not in actions:
        return open_target(raw)
    parser = argparse.ArgumentParser(
        prog="sessions desk", description="A quiet project conversation and live briefing."
    )
    commands = parser.add_subparsers(dest="action", required=True)
    create = commands.add_parser(
        "create", help="Choose the operational supervisor and team to observe"
    )
    create.add_argument("name")
    create.add_argument("--supervisor", required=True)
    create.add_argument("--source", action="append", default=[])
    descriptions = {
        "show": "Show the saved briefing",
        "refresh": "Update the briefing now",
        "watch": "Run background updates",
        "view": "Open the live briefing",
        "open": "Open the project conversation",
        "status": "Check background updates",
        "stop": "Stop background updates",
        "decisions": "List observer-inferred background questions for review",
        "history": "Page through closed background questions",
        "dismiss": "Dismiss one background question with a reason",
        "reply": "Answer a scoped context question from the Desk agent",
    }
    for action in descriptions:
        sub = commands.add_parser(action, help=descriptions[action])
        sub.add_argument("name", help="Session handle, native ID, slug, or saved desk name")
        if action in ("show", "decisions", "history"):
            sub.add_argument("--json", action="store_true")
        if action == "decisions":
            sub.add_argument(
                "--recheck",
                action="store_true",
                help="Check now whether your recent messages already answer pending questions",
            )
        if action == "history":
            sub.add_argument("--limit", type=int, default=50)
            sub.add_argument("--offset", type=int, default=0)
        if action == "dismiss":
            sub.add_argument("number", type=int, help="Number from the decisions listing")
            sub.add_argument(
                "--revision", type=int, required=True, help="Revision shown in that listing"
            )
            sub.add_argument("--reason", required=True)
        if action == "reply":
            sub.add_argument("entry")
            sub.add_argument("--message", required=True)
        if action == "refresh":
            sub.add_argument(
                "--retry-context",
                action="store_true",
                help="Retry preparation of missing decision background",
            )
        if action in ("watch", "view"):
            sub.add_argument("--interval", type=positive_seconds, default=60.0)
        if action == "view":
            sub.add_argument(
                "--watch",
                action=argparse.BooleanOptionalAction,
                default=True,
                help="Ensure background Haiku updates (default); --no-watch reads saved briefings only",
            )
        if action == "open":
            sub.add_argument("--tool", choices=TOOLS, default=DEFAULT_TOOL)
            sub.add_argument("--model", help="model for a new Desk conversation")
            sub.add_argument("--dry-run", action="store_true")
    activity_parser = commands.add_parser(
        "activity", help="What each watched session is doing now, and any question waiting on you"
    )
    activity_parser.add_argument("name", help="Session handle, native ID, slug, or saved desk name")
    activity_parser.add_argument("--json", action="store_true")
    sources_parser = commands.add_parser(
        "sources", help="List the sessions a desk watches, or add and remove team sessions"
    )
    sources_parser.add_argument("name", help="Session handle, native ID, slug, or saved desk name")
    sources_parser.add_argument("--add", action="append", default=[], metavar="SESSION")
    sources_parser.add_argument("--remove", action="append", default=[], metavar="SESSION")
    sources_parser.add_argument(
        "--add-team",
        action="store_true",
        help="Add every worker and manager in the supervisor's project",
    )
    sources_parser.add_argument("--json", action="store_true")
    idle_parser = commands.add_parser(
        "idle",
        help="Idle-worker nudges and dormancy settings for a desk",
        description="Nudge a worker that sits idle with no queue job running, and choose when "
        "a desk with no activity goes dormant. Without options, shows the settings.",
    )
    idle_parser.add_argument("name", help="Session handle, native ID, slug, or saved desk name")
    idle_parser.add_argument(
        "--nudge", choices=("on", "off"), help="turn idle-worker nudges on or off (default off)"
    )
    idle_parser.add_argument(
        "--minutes", type=float, help="idle minutes before a nudge (default 10)"
    )
    idle_parser.add_argument(
        "--lane",
        action="append",
        default=[],
        metavar="WORKER=FILE",
        help="lane queue file whose first open item a worker is told about; "
        "WORKER is its handle or tool:session-id; an empty FILE removes it",
    )
    pause = idle_parser.add_mutually_exclusive_group()
    pause.add_argument("--pause", action="store_true", help="hold nudges without losing settings")
    pause.add_argument("--resume", action="store_true", help="resume held nudges")
    idle_parser.add_argument(
        "--dormant-hours",
        type=float,
        help="hours without any watched transcript change before the desk goes dormant "
        "(default 48; 0 never)",
    )
    idle_parser.add_argument("--json", action="store_true")
    listing = commands.add_parser("list", help="List saved desks")
    listing.add_argument("--json", action="store_true")
    check = commands.add_parser("check", help="Check a watched source")
    commands.add_parser("request", help="Manage coordinator decisions")
    commands.add_parser("wake", help="Manage the optional coordinator wake pilot")
    check.add_argument("name", help="Grok session id or updates.jsonl path")
    args = parser.parse_args(argv)
    try:
        if args.action == "check":
            from ..harnesses.grok import resolve
            from .grok_projection import check as grok_check

            path = Path(args.name)
            if not path.is_file():
                ref = resolve(args.name)
                if ref is None:
                    print(f"ses desk: unknown grok session {args.name}", file=sys.stderr)
                    return 2
                path = Path(ref.storage)
            from .grok_projection import sync as grok_sync

            if path.name == "updates.jsonl":
                grok_sync(path)
            code, text = grok_check(path)
            print(text)
            return code
        store = Store()
        if args.action in (
            "show",
            "refresh",
            "watch",
            "view",
            "open",
            "status",
            "stop",
            "decisions",
            "history",
            "dismiss",
            "reply",
            "idle",
        ):
            args.name = resolve_desk_name(
                store,
                args.name,
                update=args.action in ("refresh", "watch")
                or (args.action == "open" and not args.dry_run)
                or (args.action == "view" and args.watch),
                create=args.action == "view" and args.watch,
            )
        if args.action == "reply":
            from ..handle_lookup import current_identity
            from ..references import native_key
            from .discussion import agent_reply

            tool, ident = current_identity()
            native = native_key(tool, ident)
            agent_reply(
                store,
                args.name,
                args.entry,
                args.message,
                dict(tool=tool, session_id=ident, home=native.home),
            )
            ensure_observer(store, args.name)
            print("Context reply saved; clarification will resume in the background.")
            return 0
        if args.action == "list":
            rows = store.list()
            print(
                json.dumps(rows, ensure_ascii=False)
                if args.json
                else "\n".join(row["name"] for row in rows) or "No project desks yet."
            )
        elif args.action == "activity":
            from .activity import cloud, load, markdown, team

            snapshot = store.get(args.name)
            clouds, _ = cloud(snapshot, previous=load(store, args.name))
            value = dict(checked_at=time.time(), team=team(snapshot), cloud=clouds)
            if args.json:
                print(json.dumps(dict(name=args.name, **value), ensure_ascii=False))
            else:
                print(markdown(value) or "No watched team sessions are readable.")
        elif args.action == "idle":
            from . import idle

            lanes = {}
            for entry in args.lane:
                worker, sep, path = entry.partition("=")
                if not sep or not worker.strip():
                    raise ValueError("--lane takes WORKER=FILE")
                if path.strip():
                    path = str(Path(path.strip()).expanduser().resolve())
                lanes[worker.strip()] = path.strip()
            changes = dict(
                nudge=None if args.nudge is None else args.nudge == "on",
                minutes=args.minutes,
                dormant_hours=args.dormant_hours,
                paused=True if args.pause else False if args.resume else None,
                lanes=lanes,
            )
            if lanes or any(v is not None for k, v in changes.items() if k != "lanes"):
                config = idle.save_config(store, args.name, **changes)
            else:
                config = idle.load_config(store, args.name)
            if args.json:
                print(json.dumps(dict(name=args.name, **config), ensure_ascii=False))
            else:
                state = (
                    "paused"
                    if config["nudge"] and config["paused"]
                    else "on"
                    if config["nudge"]
                    else "off"
                )
                print(
                    f"{args.name}: idle-worker nudges {state}, after {config['minutes']:g} min "
                    "idle with no queue job running."
                )
                for worker, path in sorted(config["lanes"].items()):
                    item = idle.next_item(path)
                    print(f"  {worker}: {path}" + (f" (next: {item})" if item else ""))
                hours = config["dormant_hours"]
                print(
                    f"Dormant after {hours:g} h with no watched transcript change."
                    if hours
                    else "Never goes dormant."
                )
                if not config["nudge"]:
                    print(f"Turn on: ses desk idle {args.name} --nudge on")
        elif args.action == "sources":
            from .time_format import eastern_time

            snapshot = edit_sources(store, args.name, args.add, args.remove, team=args.add_team)
            if args.add or args.remove or args.add_team:
                store.export(args.name)
            rows = source_rows(snapshot)
            if args.json:
                print(json.dumps(dict(name=args.name, sources=rows), ensure_ascii=False))
            else:
                print(f"{args.name} watches {len(rows)} sessions:")
                for row in rows:
                    when = (
                        eastern_time(datetime.fromtimestamp(row["modified"], timezone.utc))
                        if row["modified"]
                        else "unreadable"
                    )
                    role = row["role"].replace("_", " ")
                    name = row["handle"] or f"{row['tool']}:{row['session_id']}"
                    quiet = " · quiet" if row["quiet"] else ""
                    print(f"  {name:<16} {role:<18} last written {when}{quiet}")
                print(
                    "Add: ses desk sources NAME --add SESSION (or --add-team). "
                    "Remove: --remove SESSION."
                )
        elif args.action == "create":
            sources, cwd = resolve_sources(args.supervisor, args.source)
            store.create(args.name, sources, cwd)
            store.export(args.name)
            print(f"Created {args.name}. Open the conversation: sessions desk open {args.name}")
            print(f"In the adjacent pane: sessions desk view {args.name}")
        elif args.action in ("decisions", "dismiss"):
            from . import answer_check
            from .backlog import audit
            from .view import sanitize

            if args.action == "decisions" and args.recheck:
                answer_check.check(store, args.name)
            snapshot = store.get(args.name)
            rows = audit(snapshot)
            hints = answer_check.load(store, args.name).get("hints", {})
            for row in rows:
                if row["key"] in hints:
                    row["flags"].append(answer_check.flag(hints[row["key"]]))
                    row["possibly_answered"] = hints[row["key"]]
            if args.action == "dismiss":
                if args.number < 1 or args.number > len(rows):
                    raise ValueError("request number is unavailable; list decisions again")
                store.dismiss_decision(
                    args.name, rows[args.number - 1]["key"], args.revision, args.reason
                )
                store.export(args.name)
                print(
                    "Request dismissed; its original context and your reason are preserved in history."
                )
            elif args.json:
                print(
                    json.dumps(
                        dict(name=args.name, revision=snapshot["revision"], decisions=rows),
                        ensure_ascii=False,
                    )
                )
            else:
                from .activity import asking_text, team

                for row in team(snapshot):
                    if row.get("asking"):
                        print("Waiting now: " + sanitize(asking_text(row)))
                print(f"{args.name}: {len(rows)} pending requests; revision {snapshot['revision']}")
                if any(not row["age_known"] for row in rows):
                    print(
                        "Imported requests may have unknown original age; none are closed by age."
                    )
                for row in rows:
                    print(sanitize(f"{row['number']}. {row['summary']}"))
                    if row["flags"]:
                        print("   Review: " + "; ".join(row["flags"]))
                print("Dismiss with: ses desk dismiss HANDLE NUMBER --revision N --reason REASON")
        elif args.action == "history":
            from .store import _when
            from .view import sanitize

            rows = store.decision_history(args.name, limit=args.limit, offset=args.offset)
            if args.json:
                print(json.dumps(rows, ensure_ascii=False))
            else:
                for row in rows:
                    title = (row.get("details") or {}).get("summary") or row["decision"]["question"]
                    print(
                        sanitize(
                            f"{_when(row['recorded_at'])} · {row['decision']['status']} · {title}"
                        )
                    )
                    if row.get("note"):
                        print("   " + sanitize(row["note"]))
                print(
                    f"{len(rows)} history entries; --offset {args.offset + len(rows)} for the next page."
                )
        elif args.action == "show":
            row = store.get(args.name)
            if args.json:
                print(json.dumps(row, ensure_ascii=False, indent=2))
            else:
                from .view import sanitize

                print(
                    sanitize(row.get("review"))
                    or "No briefing yet. Run ses desk view to start live updates."
                )
                pending = [d for d in row.get("explicit_requests", []) if d["state"] == "open"]
                for decision in pending:
                    print(
                        "\n"
                        + sanitize(decision["request"]["question"])
                        + "\n"
                        + sanitize(decision["request"].get("context", ""))
                    )
                if row.get("error"):
                    print("\nUpdate unavailable: " + row["error"])
        elif args.action == "refresh":
            from .observer import refresh

            result = (
                refresh(store, args.name, force_details=True)
                if args.retry_context
                else refresh(store, args.name)
            )
            if result.get("error"):
                raise RuntimeError(result["error"])
            print(f"Updated {args.name}.")
        elif args.action == "open":
            from .launch import open_agent

            if not args.dry_run:
                ensure_observer(store, args.name)
            model_option = {"model": args.model} if args.model is not None else {}
            return open_agent(store, args.name, args.tool, dry_run=args.dry_run, **model_option)
        elif args.action == "watch":
            ensure_observer(store, args.name, args.interval)
            print(f"Observer running for {args.name}. Use ses desk stop {args.name} to stop.")
        elif args.action == "status":
            row = status(store, args.name)
            extra = {}
            if row.get("dormant_since"):
                from .time_format import eastern_time

                when = eastern_time(datetime.fromtimestamp(row["dormant_since"], timezone.utc))
                extra["dormant"] = (
                    f"dormant since {when}; wakes when a watched transcript changes "
                    "or a request or answer arrives"
                )
            print(
                json.dumps(
                    dict(row, **extra, log=str(folder(store, args.name) / "observer.log")),
                    ensure_ascii=False,
                )
            )
        elif args.action == "stop":
            row = stop_observer(store, args.name)
            print(f"Observer {row['state']} for {args.name}.")
        elif args.action == "view":
            from .view import run

            store.get(args.name)
            if args.watch:
                ensure_observer(store, args.name, args.interval)
                run(store, args.name, activity=Activity(store, args.name))
            else:
                run(store, args.name)
        return 0
    except KeyboardInterrupt:
        return 0
    except (OSError, RuntimeError, ValueError, KeyError) as error:
        print(f"sessions desk: {error}", file=sys.stderr)
        return 2
