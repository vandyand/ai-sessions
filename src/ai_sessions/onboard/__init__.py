"""`ses onboard`: a starter deck for a new session in this environment.

The text lives in the markdown files beside this module. Markers in them are
filled at run time:

- ``{doc:NAME.md}``   a file in agent-docs, shown with "(missing)" when absent
- ``{file:~/PATH}``   any file, same check
- ``{skill:NAME}``    a Claude Code or Codex skill, "(not installed)" when absent
- ``{gen:NAME}``      a generated section (machines, still_ask, ...)

The command list (`ses onboard commands`) is generated from the live parsers.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import textwrap
from importlib import resources
from pathlib import Path

TOPICS = (
    "env",
    "rules",
    "sessions",
    "roles",
    "messaging",
    "desk",
    "queue",
    "ledger",
    "types",
    "commands",
)
ROLES = ("wrk", "rch", "mgr", "sup", "desk", "ses")
TYPES = ("build", "research", "explore")
ROLE_NAMES = {
    "worker": "wrk",
    "helper": "wrk",
    "researcher": "rch",
    "manager": "mgr",
    "supervisor": "sup",
    "session": "ses",
}

HINT = "New here? Run `ses onboard` (add --role/--type) for this environment's primer."

MARKER = re.compile(r"\{(doc|file|skill|gen):([^{}]+)\}")

# Files a project might keep its finish line in, matched case-insensitively.
FINISH_LINE = re.compile(
    r"(north[-_ ]?star|mission|finish[-_ ]?line|charter|spec)[^/\\]*\.md$", re.I
)
FINISH_DIRS = ("", "docs", "specs", "openspec")
STALE = re.compile(r"history|archive|worktree|backup|\d{4}-\d{2}-\d{2}", re.I)


def home() -> Path:
    return Path(os.environ.get("AI_SESSIONS_ONBOARD_HOME") or Path.home())


def agent_docs() -> Path:
    return Path(os.environ.get("AI_SESSIONS_AGENT_DOCS") or home() / "agent-docs")


def _shown(path: Path) -> str:
    try:
        return "~" + os.sep + str(path.relative_to(home()))
    except ValueError:
        return str(path)


def _content(name: str) -> str:
    return resources.files(__package__).joinpath(f"{name}.md").read_text(encoding="utf-8")


def normalize_role(role: str | None) -> str:
    if not role:
        return ""
    value = role.strip().lower()
    return ROLE_NAMES.get(value, value)


class Renderer:
    """Fills markers and remembers every reference it checked."""

    def __init__(self, project: dict | None = None):
        self.refs: list[dict] = []
        self.project = project

    def _ref(self, kind: str, name: str, path: Path | None, exists: bool) -> None:
        entry = {"kind": kind, "name": name, "exists": exists}
        if path is not None:
            entry["path"] = str(path)
        if entry not in self.refs:
            self.refs.append(entry)

    def doc(self, name: str) -> str:
        path = agent_docs() / name
        exists = path.is_file()
        self._ref("doc", name, path, exists)
        return _shown(path) + ("" if exists else " (missing)")

    def file(self, name: str) -> str:
        path = home() / name[2:] if name.startswith("~/") else Path(name)
        exists = path.is_file()
        self._ref("file", name, path, exists)
        return _shown(path) + ("" if exists else " (missing)")

    def skill(self, name: str) -> str:
        roots = (home() / ".claude" / "skills", home() / ".codex" / "skills")
        found = next((root / name for root in roots if (root / name / "SKILL.md").is_file()), None)
        self._ref("skill", name, found, found is not None)
        return name if found else f"{name} (not installed)"

    def gen(self, name: str) -> str:
        if name == "machines":
            return machines_text()
        if name == "machines_path":
            return machines_path_text()
        if name == "still_ask":
            from ..team_policy import STILL_ASK

            return STILL_ASK
        if name == "queue_doc":
            return "docs/JOB_QUEUE.md in the ai-sessions repo (github.com/vandyand/ai-sessions)"
        return f"(unknown section {name})"

    def fill(self, text: str) -> str:
        return MARKER.sub(lambda m: getattr(self, m.group(1))(m.group(2).strip()), text)

    def page(self, name: str) -> str:
        return self.fill(_content(name)).strip()


def _machines() -> tuple[Path | None, dict]:
    """machines.json without creating it; the built-in defaults when it is absent."""
    try:
        from ..jobqueue import machines
    except Exception:
        return None, {}
    path = machines.path()
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
    except (OSError, ValueError):
        data = json.loads(json.dumps(machines.DEFAULTS))
    settings = getattr(machines, "SETTINGS", frozenset())
    return path, {
        name: entry
        for name, entry in data.items()
        if name not in settings and isinstance(entry, dict)
    }


def machines_path_text() -> str:
    path, _ = _machines()
    return _shown(path) if path else "(unknown)"


def machines_text(entries: dict | None = None) -> str:
    if entries is None:
        _, entries = _machines()
    if not entries:
        return "(no machines.json found; run `cloudwork machines`)"
    lines = []
    for name, entry in entries.items():
        kind = str(entry.get("kind") or "").lower()
        if kind in ("modal", "colab"):
            what = f"paid {kind}, opt-in"
        elif str(entry.get("mode", "")).lower() == "manual":
            what = "manual, not scheduled"
        else:
            gpu = f", GPU {entry.get('vram')}" if entry.get("gpus") else ""
            os_name = entry.get("os", "linux")
            what = f"{os_name}, {entry.get('cpus', '?')} CPUs, {entry.get('mem', '?')}{gpu}"
        note = first_clause(str(entry.get("note") or ""))
        lines.append(f"- {name}: {what}" + (f". {note}" if note else ""))
    return "\n".join(lines)


def first_clause(text: str) -> str:
    text = " ".join(text.split())
    return text.split("; ", 1)[0].rstrip(".")


def find_project(handle: str) -> dict | None:
    from ..handles import HandleStore
    from ..handles_cli import find_project as lookup

    try:
        return lookup(HandleStore(), handle)
    except (ValueError, OSError):
        return None


def project_from_cwd(cwd: str) -> dict | None:
    """The project whose folder holds cwd (the deepest match), or None."""
    from ..handles import HandleStore

    here = os.path.normcase(os.path.abspath(cwd))
    best, depth = None, -1
    try:
        projects = HandleStore().projects()
    except Exception:
        return None
    for project in projects:
        if project.get("unfiled"):
            continue
        for folder in project.get("folders") or ():
            if folder.startswith("\\\\") or folder.startswith("<"):
                continue
            root = os.path.normcase(os.path.abspath(folder))
            if root in (os.path.normcase(str(home())), os.path.dirname(root)):
                continue
            if (here == root or here.startswith(root.rstrip(os.sep) + os.sep)) and len(
                root
            ) > depth:
                best, depth = project, len(root)
    return best


def _labels() -> dict[str, str]:
    """{"tool:session_id": handle} for every session with a handle."""
    from ..handles import HandleStore

    try:
        return HandleStore().display_handles()
    except Exception:
        return {}


def team_handles(project: str, labels: dict[str, str] | None = None) -> list[str]:
    """The project's team handles (desk, sup, mgr, wrk, rch), lowest numbers first."""
    labels = _labels() if labels is None else labels
    prefix = project.casefold() + "-"
    rank = {"desk": 0, "sup": 1, "mgr": 2, "wrk": 3, "rch": 4}
    rows = []
    for label in set(labels.values()):
        parts = str(label).rsplit("-", 2)
        if len(parts) != 3 or not label.casefold().startswith(prefix) or parts[1] not in rank:
            continue
        number = int(parts[2]) if parts[2].isdigit() else 0
        rows.append((rank[parts[1]], number, label))
    return [label for *_, label in sorted(rows)]


def project_desks(project: str, labels: dict[str, str] | None = None) -> list[str]:
    """Desks named after the project, or watching one of its sessions."""
    try:
        from ..desk.store import Store

        desks = Store(readonly=True).list()
    except Exception:
        return []
    labels = _labels() if labels is None else labels
    prefix = project.casefold() + "-"
    found = []
    for desk in desks:
        name = str(desk.get("name", ""))
        watched = (
            labels.get(f"{source.get('tool')}:{source.get('session_id')}", "")
            for source in desk.get("sources") or ()
            if isinstance(source, dict)
        )
        if name.casefold() == project.casefold() or name.casefold().startswith(prefix):
            found.append(name)
        elif any(label.casefold().startswith(prefix) for label in watched):
            found.append(name)
    return found


def finish_line_docs(folders: list[str], limit: int = 3) -> list[Path]:
    """Likely finish-line docs, best first: plain names before dated or history copies."""
    found: list[Path] = []
    for folder in folders:
        for sub in FINISH_DIRS:
            directory = Path(folder) / sub
            try:
                entries = sorted(directory.iterdir()) if directory.is_dir() else []
            except OSError:
                continue
            found.extend(
                p
                for p in entries
                if p.is_file() and FINISH_LINE.search(p.name) and not STALE.search(p.name)
            )
    found.sort(key=lambda p: (len(p.stem), str(p).casefold()))
    return found[:limit]


def project_text(project: dict) -> str:
    handle = str(project.get("handle", ""))
    folders = [str(f) for f in project.get("folders") or ()]
    labels = _labels()
    handles = team_handles(handle, labels)
    desks = project_desks(handle, labels)
    docs = finish_line_docs(folders)
    shown = 12
    lines = [f"## Your project: {handle}", ""]
    lines.append("- Folders: " + (", ".join(folders) or "(none)"))
    lines.append("- Team: " + (", ".join(handles[:shown]) or "(no team handles yet)"))
    if len(handles) > shown:
        lines[-1] += f" (+{len(handles) - shown} more)"
    lines[-1] += f". All sessions: ses list {handle}"
    if desks:
        lines.append("- Desk: " + ", ".join(desks) + f". Briefing: ses desk view {desks[0]}")
    else:
        lines.append(f"- Desk: none. A supervisor starts one: ses desk {handle}-sup-1")
    if docs:
        lines.append("- Finish line: " + ", ".join(str(p) for p in docs))
    else:
        lines.append(
            "- Finish line: no north star, spec or mission doc found. Ask for one, or write it."
        )
    return "\n".join(lines)


def next_commands(project: str, role: str, kind: str) -> str:
    deck = "ses onboard"
    if not role:
        deck += " --role wrk"
    if not kind:
        deck += " --type build"
    first = f"ses list {project}" if project else "ses whoami"
    rows = [
        (first, "your team and its handles"),
        (deck, "this primer tailored to your role and project type"),
        ("cloudwork queue", "what is running before you start heavy work"),
    ]
    if not project:
        rows[0] = ("ses whoami", "your handle, project and folder")
    if role and kind:
        rows[1] = ("ses onboard commands", "every ses and cloudwork command, one line each")
    width = max(len(c) for c, _ in rows)
    lines = ["## Next 3 commands", ""]
    lines += [f"{i}. {c:{width}}   {why}" for i, (c, why) in enumerate(rows, 1)]
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ses onboard",
        description=(
            "A starter deck for a new session in this environment. It covers the machines, the "
            "hard rules, the sessions framework, the job queue and task tracking in about two "
            "screens. A topic gives more on one part. --project, --role and --type tailor it."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=textwrap.dedent(
            """
            Topics: env, rules, sessions, roles, messaging, desk, queue, ledger, types, commands.
            `commands` is generated from the installed ses and cloudwork, so it is never stale.

            Examples:
              ses onboard                              the primer
              ses onboard --role wrk --type build      a worker on a build
              ses onboard --project lego               the lego team, desk and finish line
              ses onboard commands                     every command, one line each
              ses onboard types --type research        the research workflow
              ses onboard rules --json                 text plus the checked doc paths
            """
        ),
    )
    parser.add_argument(
        "topic",
        nargs="?",
        choices=TOPICS,
        metavar="TOPIC",
        help="one part in more depth: " + ", ".join(TOPICS) + " (default: the primer)",
    )
    parser.add_argument(
        "--project",
        "-p",
        metavar="P",
        help="project handle; shows its team, desk and finish-line doc (default: this folder's)",
    )
    parser.add_argument(
        "--role",
        "-r",
        metavar="R",
        help="your role: wrk, rch, mgr, sup, desk or ses; adds that role's loop",
    )
    parser.add_argument(
        "--type",
        "-t",
        dest="kind",
        choices=TYPES,
        metavar="TYPE",
        help="project type: build, research or explore; adds that workflow",
    )
    parser.add_argument(
        "--json", action="store_true", help="print JSON: text, references and their status"
    )
    return parser


def render(
    topic: str | None = None,
    *,
    project: str | None = None,
    role: str | None = None,
    kind: str | None = None,
    cwd: str | None = None,
) -> dict:
    """The page as {"topic", "text", "references", ...}."""
    role = normalize_role(role)
    if role and role not in ROLES:
        raise ValueError(f"unknown role {role!r}; use one of: {', '.join(ROLES)}")
    record = None
    if project:
        record = find_project(project)
        if record is None:
            raise ValueError(f"no project with handle {project!r}; see `ses project list`")
    elif topic is None:
        record = project_from_cwd(cwd or os.getcwd())
    handle = str(record["handle"]) if record else ""

    r = Renderer(record)
    data: dict = {"topic": topic or "primer", "role": role, "type": kind or "", "project": handle}
    parts: list[str] = []
    if topic == "commands":
        from .commands import render as commands

        text, rows = commands()
        parts.append(text)
        data.update(rows)
    elif topic == "roles":
        parts.append(r.page("roles"))
        parts += [r.page(f"role-{name}") for name in ([role] if role else ROLES)]
    elif topic == "types":
        parts.append(r.page("types"))
        parts += [r.page(f"type-{name}") for name in ([kind] if kind else TYPES)]
    elif topic:
        parts.append(r.page(topic))
    else:
        parts.append(r.page("primer"))
        if role:
            parts.append("# Your role\n\n" + r.page(f"role-{role}"))
        if kind:
            parts.append("# Your project type\n\n" + r.page(f"type-{kind}"))
        if record:
            parts.append(project_text(record))
        parts.append(next_commands(handle, role, kind or ""))
    data["text"] = "\n\n".join(parts).strip() + "\n"
    data["references"] = r.refs
    data["missing"] = [ref["name"] for ref in r.refs if not ref["exists"]]
    return data


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(sys.argv[1:] if argv is None else argv)
    try:
        data = render(args.topic, project=args.project, role=args.role, kind=args.kind)
    except ValueError as error:
        print(f"ses onboard: {error}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        sys.stdout.write(data["text"])
    return 0
