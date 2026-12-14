"""`ses cuebook`: each project's Cuebook (QBook) space, the project's ledger."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys

from . import binding

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _project(name: str) -> dict:
    project = binding.project_named(name) if name else binding.project_for_folder(os.getcwd())
    if project is None:
        raise SystemExit(
            f"ses cuebook: no project {name!r}"
            if name
            else "ses cuebook: this folder is in no project"
        )
    return project


def cmd_status(args) -> int:
    rows = []
    bound = binding.load()
    for project in binding.projects():
        if project.get("unfiled"):
            continue
        record = bound.get(str(project["id"]))
        rows.append(
            {
                "project": project["handle"],
                "bound": bool(record),
                "plan": (record or {}).get("plan", ""),
                "space_secret": (record or {}).get("space_id", ""),
            }
        )
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    width = max([len(r["project"]) for r in rows] + [7])
    for row in rows:
        state = (
            f"bound  plan {row['plan']}"
            if row["bound"]
            else "not yet (binds when a session starts there)"
        )
        print(f"{row['project']:<{width}}  {state}")
    return 0


def cmd_provision(args) -> int:
    from . import provision

    project = _project(args.project)
    record = provision.ensure(project, create=True)
    print(f"{project['handle']}: bound; plan {record['plan']}; vault entry {record['space_id']}")
    return 0


def cmd_bind(args) -> int:
    from . import provision

    project = _project(args.project)
    record = provision.bind_existing(project, args.space)
    print(f"{project['handle']}: bound to the {args.space} space; plan {record['plan']}")
    return 0


def cmd_unbind(args) -> int:
    project = _project(args.project)
    print("unbound" if binding.unbind(project) else "was not bound")
    return 0


def cmd_mcp(args) -> int:
    from .mcp_proxy import main

    for stream in (sys.stdin, sys.stdout):
        try:
            stream.reconfigure(encoding="utf-8", newline="\n")
        except (AttributeError, ValueError):
            pass
    return main(args.project)


def cmd_import_beads(args) -> int:
    from . import beads_import

    project = binding.project_named(args.project)
    if project is None and not args.dry_run:
        raise SystemExit(f"ses cuebook: no project {args.project!r}")
    try:
        report = beads_import.run(
            project or args.project,
            os.path.abspath(args.source),
            dry_run=args.dry_run,
            open_only=args.open_only,
            limit=args.limit,
            say=(lambda line: print(line, file=sys.stderr)) if args.json else print,
        )
    except beads_import.BeadsError as error:
        raise SystemExit(f"ses cuebook import-beads: {error}") from None
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print(beads_import.summary(report))
    if report.get("error_count") or not report.get("verify", {"ok": True})["ok"]:
        return 1
    return 0


def _ses() -> str:
    return shutil.which("ses") or shutil.which("sessions") or "ses"


def install_commands(ses: str) -> list[list[str]]:
    from ..harnesses.opencode import native_executable

    claude = shutil.which("claude") or "claude"
    codex = shutil.which("codex") or "codex"
    commands = [
        [claude, "mcp", "remove", "--scope", "user", "cuebook"],
        [claude, "mcp", "add", "--scope", "user", "cuebook", "--", ses, "cuebook", "mcp"],
        [codex, "mcp", "remove", "cuebook"],
        [codex, "mcp", "add", "cuebook", "--", ses, "cuebook", "mcp"],
    ]
    try:
        opencode = native_executable()
    except OSError:
        return commands
    commands.append([opencode, "mcp", "add", "--global", "cuebook", "--", ses, "cuebook", "mcp"])
    return commands


def cmd_install(args) -> int:
    ses = _ses()
    failed = 0
    commands = install_commands(ses)
    for command in commands:
        removing = "remove" in command
        result = subprocess.run(
            command, capture_output=True, text=True, timeout=60, creationflags=NO_WINDOW
        )
        if result.returncode and not removing:
            failed += 1
            print(f"failed: {' '.join(command[1:])}: {(result.stderr or result.stdout).strip()}")
    if not failed:
        print(f"Cuebook registered. New sessions start `{ses} cuebook mcp`.")
    return 1 if failed else 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="ses cuebook",
        description="Each ses project's Cuebook (QBook) space: its plan, tasks and append-only "
        "ledger. Sessions reach it through the `cuebook` MCP server; keys stay in the vault.",
    )
    actions = parser.add_subparsers(dest="action")
    status = actions.add_parser("status", help="Which projects have a space")
    status.add_argument("--json", action="store_true")
    status.set_defaults(func=cmd_status)
    provision = actions.add_parser("provision", help="Create the project's space and keys now")
    provision.add_argument("project", nargs="?", default="")
    provision.set_defaults(func=cmd_provision)
    bind = actions.add_parser(
        "bind", help="Use an existing space (vault entries CUEBOOK_SELF_<SPACE>_SPACE_ID/_KEY)"
    )
    bind.add_argument("project")
    bind.add_argument("--space", required=True, help="the vault stem, e.g. LEGO")
    bind.set_defaults(func=cmd_bind)
    unbind = actions.add_parser("unbind", help="Forget the binding (the space is kept)")
    unbind.add_argument("project")
    unbind.set_defaults(func=cmd_unbind)
    mcp = actions.add_parser("mcp", help="Run the Cuebook stdio MCP server")
    mcp.add_argument("--project", default="")
    mcp.set_defaults(func=cmd_mcp)
    beads = actions.add_parser(
        "import-beads",
        help="Copy a Beads project's issues into the project's plan (reruns skip what is there)",
    )
    beads.add_argument("project")
    beads.add_argument("--from", dest="source", required=True, help="the Beads project folder")
    beads.add_argument("--dry-run", action="store_true", help="build and check, no network")
    beads.add_argument("--open-only", action="store_true", help="issues not closed (+ targets)")
    beads.add_argument("--limit", type=int, default=None, help="at most N issues (+ targets)")
    beads.add_argument("--json", action="store_true")
    beads.set_defaults(func=cmd_import_beads)
    install = actions.add_parser(
        "install", help="Register Cuebook for Claude Code, Codex, and installed OpenCode v2"
    )
    install.set_defaults(func=cmd_install)
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        args = parser.parse_args(["status", *argv])
    return args.func(args)
