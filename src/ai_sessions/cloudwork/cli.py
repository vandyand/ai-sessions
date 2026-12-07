"""cloudwork CLI: start, list, status, log, steer, pull and watch cloud workers."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import asdict

from . import claude_cloud, codex_cloud, routines, store
from .brief import wrap_task
from .logstate import classify, parse_log

NAME = re.compile(r"^[a-z0-9][a-z0-9\-]{0,40}$")
NOTIFY_STATES = {"done", "question", "blocked", "error", "idle", "permission"}


def _text_arg(value: str | None, path: str | None) -> str:
    if path:
        with open(path, encoding="utf-8") as handle:
            return handle.read()
    if not value:
        raise SystemExit("give the text or a file")
    return value


def github_remote(cwd: str, run=subprocess.run) -> str:
    """The checkout's origin as an https GitHub URL, or "" when it is not on GitHub."""
    try:
        result = run(
            ["git", "remote", "get-url", "origin"],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=20,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    url = (result.stdout or "").strip()
    match = re.match(
        r"^(?:git@github\.com:|https://github\.com/|ssh://git@github\.com/)([\w.\-]+/[\w.\-]+?)(?:\.git)?/?$",
        url,
    )
    return f"https://github.com/{match.group(1)}.git" if match else ""


def cmd_start(args) -> int:
    if not NAME.match(args.name):
        raise SystemExit("name must be lowercase letters, digits and dashes (max 41)")
    if args.name in store.load() and not args.replace:
        raise SystemExit(f"worker {args.name!r} exists; pass --replace")
    task = _text_arg(args.task, args.task_file)
    branch = f"cloudwork/{args.name}"
    cwd = os.path.abspath(args.cwd)
    remote = github_remote(cwd)
    brief = wrap_task(task, args.name, branch, remote=remote)
    url = ""
    if args.harness == "claude":
        if args.session:
            # Adopt a run the supervisor started itself with RemoteTrigger run (the official routines API;
            # creating/running routines needs an interactive session's approval, so a headless relay can't).
            if not claude_cloud.SESSION.fullmatch(args.session):
                raise SystemExit(f"not a cloud session id: {args.session!r}")
            claude_cloud.steer(args.session, brief, cwd)
            remote_id, url = args.session, f"https://claude.ai/code/{args.session}"
        elif args.via == "routine":
            if not remote:
                raise SystemExit("--via routine needs a GitHub origin remote")
            remote_id, url = routines.start(brief, remote, cwd)
        else:
            remote_id, url = claude_cloud.start(brief, cwd)
    else:
        if not args.env:
            raise SystemExit("--env is required for codex (`cloudwork envs` lists them)")
        # Best-of-N = N independent threads, each its own worker and branch (name-1, name-2, ...).
        names = (
            [args.name]
            if args.attempts <= 1
            else [f"{args.name}-{i}" for i in range(1, args.attempts + 1)]
        )
        for name in names:
            if name in store.load() and not args.replace:
                raise SystemExit(f"worker {name!r} exists; pass --replace")
        started = []
        for name in names:
            branch = f"cloudwork/{name}"
            thread_id = codex_cloud.start(wrap_task(task, name, branch, remote=remote), args.env)
            worker = store.Worker(
                name=name,
                harness="codex",
                remote_id=thread_id,
                cwd=cwd,
                branch=branch,
                task=task,
                owner=args.owner,
                created=time.time(),
                env=args.env,
                url=f"https://chatgpt.com/codex/cloud/{thread_id}",
            )
            store.save(worker, replace=args.replace)
            started.append(worker)
        for worker in started:
            print(
                json.dumps(asdict(worker))
                if args.json
                else f"started {worker.name}: {worker.remote_id}"
            )
        return 0
    worker = store.Worker(
        name=args.name,
        harness=args.harness,
        remote_id=remote_id,
        cwd=cwd,
        branch=branch,
        task=task,
        owner=args.owner,
        created=time.time(),
        env=args.env,
        url=url,
    )
    store.save(worker, replace=args.replace)
    print(json.dumps(asdict(worker)) if args.json else f"started {args.name}: {remote_id}\n{url}")
    return 0


def refresh(worker: store.Worker) -> store.Worker:
    if worker.harness == "claude":
        state, detail = classify(parse_log(claude_cloud.fetch_log(worker.remote_id, worker.cwd)))
    else:
        state, detail = codex_cloud.status(worker.remote_id)
    return store.update(worker.name, state=state, summary=detail)


def _pick(args) -> list[store.Worker]:
    workers = store.load()
    if getattr(args, "name", None):
        if args.name not in workers:
            raise SystemExit(f"no worker {args.name!r}")
        return [workers[args.name]]
    owner = getattr(args, "owner", None)
    return [w for w in workers.values() if not owner or w.owner == owner]


def _show(workers, as_json: bool) -> None:
    if as_json:
        print(json.dumps([asdict(w) for w in workers], indent=2))
        return
    for w in workers:
        print(f"{w.name:24} {w.harness:6} {w.state:9} {w.branch:28} {w.summary[:80]}")


def cmd_list(args) -> int:
    _show(_pick(args), args.json)
    return 0


def cmd_status(args) -> int:
    out = []
    for worker in _pick(args):
        try:
            out.append(refresh(worker))
        except Exception as exc:  # keep going across workers
            print(f"{worker.name}: status failed: {exc}", file=sys.stderr)
            out.append(worker)
    _show(out, args.json)
    return 0


def cmd_log(args) -> int:
    worker = _pick(args)[0]
    if worker.harness == "claude":
        print(claude_cloud.fetch_log(worker.remote_id, worker.cwd))
    else:
        print(codex_cloud.log(worker.remote_id))
    return 0


def cmd_steer(args) -> int:
    worker = _pick(args)[0]
    message = _text_arg(args.message, args.message_file)
    if worker.harness == "codex":
        codex_cloud.send(worker.remote_id, message)
    else:
        claude_cloud.steer(worker.remote_id, message, worker.cwd)
    store.update(worker.name, state="running", notified_state="")
    print(f"sent to {worker.name}")
    return 0


def cmd_pull(args) -> int:
    worker = _pick(args)[0]  # both harnesses push cloudwork/<name>; fetch it
    git = shutil.which("git") or "git"
    result = subprocess.run(
        [git, "fetch", "origin", f"{worker.branch}:{worker.branch}"],
        cwd=worker.cwd,
        capture_output=True,
        text=True,
    )
    print((result.stdout + result.stderr).strip() or f"fetched {worker.branch}")
    return result.returncode


def _notify(worker: store.Worker, sender: str) -> None:
    text = (
        f"cloudwork: worker {worker.name} ({worker.harness}) is now {worker.state.upper()}. "
        f"{worker.summary} | branch {worker.branch} | {worker.url} | "
        f"next: cloudwork log {worker.name} / steer / pull"
    )
    sessions = shutil.which("sessions") or "sessions"
    subprocess.run(
        [sessions, "send", worker.owner, "--from", sender, "--message", text],
        capture_output=True,
        text=True,
        timeout=60,
    )


def watch_once(args, refresh_fn=refresh, notify_fn=_notify) -> list[store.Worker]:
    changed = []
    for worker in _pick(args):
        if worker.state in ("done", "error") and worker.notified_state == worker.state:
            continue  # settled; skip the slow fetch
        try:
            worker = refresh_fn(worker)
        except Exception as exc:
            print(f"{worker.name}: status failed: {exc}", file=sys.stderr)
            continue
        if worker.state in NOTIFY_STATES and worker.notified_state != worker.state:
            if worker.owner and not args.no_send:
                notify_fn(worker, args.sender or worker.owner)
            worker = store.update(worker.name, notified_state=worker.state)
            changed.append(worker)
    return changed


def cmd_watch(args) -> int:
    while True:
        changed = watch_once(args)
        if changed:
            _show(changed, args.json)
        if args.once:
            return 0
        time.sleep(args.interval)


def cmd_env_create(args) -> int:
    cwd = os.path.abspath(args.cwd)
    remote = github_remote(cwd)
    if not remote:
        raise SystemExit("this checkout's origin is not on GitHub")
    repo = remote.removeprefix("https://github.com/").removesuffix(".git")
    name = args.name or repo.split("/")[1]
    if any(env.get("name") == name for env in codex_cloud.environments()):
        raise SystemExit(f"an environment named {name!r} already exists (`cloudwork envs`)")
    ref = (
        args.ref
        or subprocess.run(
            ["gh", "api", f"repos/{repo}", "--jq", ".default_branch"],
            capture_output=True,
            text=True,
            timeout=60,
        ).stdout.strip()
    )
    if not ref:
        raise SystemExit("could not read the default branch; pass --ref")
    script = (
        _text_arg(None, args.install_script_file)
        if args.install_script_file
        else codex_cloud.default_install_script(cwd, repo.split("/")[1])
    )
    print(
        json.dumps(
            codex_cloud.create_environment(name, repo, ref, script, args.github_link), indent=2
        )
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="cloudwork", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("start", help="start a cloud worker")
    p.add_argument("--harness", choices=("claude", "codex"), required=True)
    p.add_argument("--name", required=True)
    p.add_argument("--cwd", default=".")
    p.add_argument(
        "--session",
        help="Claude: adopt a cse_/session_ id from RemoteTrigger run and send it the brief",
    )
    p.add_argument(
        "--via",
        choices=("pty", "routine"),
        default="pty",
        help="Claude launch when no --session: pseudo-console (default) or headless routine relay "
        "(works only where routine runs are pre-approved)",
    )
    p.add_argument("--env", help="Codex cloud environment id")
    p.add_argument(
        "--attempts", type=int, default=1, help="Codex best-of-N (N workers named NAME-1..N)"
    )
    p.add_argument("--owner", help="supervisor address (harness:session-id) to notify")
    p.add_argument("--replace", action="store_true")
    p.add_argument("--json", action="store_true")
    p.add_argument("task", nargs="?")
    p.add_argument("--task-file")
    p.set_defaults(func=cmd_start)

    p = sub.add_parser("envs", help="list Codex cloud environments")
    p.set_defaults(func=lambda args: print(json.dumps(codex_cloud.environments(), indent=2)) or 0)

    p = sub.add_parser(
        "env-create", help="create a private, secret-free Codex environment for this repo"
    )
    p.add_argument("--cwd", default=".")
    p.add_argument("--name", help="environment name (default: the repo name)")
    p.add_argument("--ref", help="branch to check out (default: the repo's GitHub default branch)")
    p.add_argument(
        "--install-script-file", help="setup script (default: guessed from package.json/pyproject)"
    )
    p.add_argument(
        "--github-link", default="", help="ChatGPT GitHub link id (default: reuse an existing one)"
    )
    p.set_defaults(func=cmd_env_create)

    for name, func, helptext in (
        ("list", cmd_list, "list workers from the store"),
        ("status", cmd_status, "fetch and classify state"),
    ):
        p = sub.add_parser(name, help=helptext)
        p.add_argument("name", nargs="?")
        p.add_argument("--owner")
        p.add_argument("--json", action="store_true")
        p.set_defaults(func=func)

    p = sub.add_parser("log", help="print the worker's transcript log")
    p.add_argument("name")
    p.set_defaults(func=cmd_log)

    p = sub.add_parser("steer", help="send a follow-up message (Claude)")
    p.add_argument("name")
    p.add_argument("message", nargs="?")
    p.add_argument("--message-file")
    p.set_defaults(func=cmd_steer)

    p = sub.add_parser("pull", help="fetch the worker's branch (Claude) or apply its diff (Codex)")
    p.add_argument("name")
    p.set_defaults(func=cmd_pull)

    p = sub.add_parser("watch", help="notify owners when a worker finishes, asks or fails")
    p.add_argument("--owner")
    p.add_argument("--sender", help="--from address for sessions send (default: the owner)")
    p.add_argument("--once", action="store_true")
    p.add_argument("--interval", type=int, default=300)
    p.add_argument("--no-send", action="store_true")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_watch, name=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
