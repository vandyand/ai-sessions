"""Generate the command list from the live argparse trees of ses and cloudwork.

Each ``ses`` command builds its own parser inside its ``main``. To read it without
running the command, parsing is intercepted: the first parser asked to parse raises
with itself, and nothing after that runs.
"""

from __future__ import annotations

import argparse
import contextlib
import io
from collections.abc import Iterator

# The commands ses dispatches, in the order `ses --help` lists them. A test checks
# this against that help text, so a new command cannot be left out.
SES_COMMANDS = (
    "new",
    "list",
    "open",
    "recent",
    "project",
    "handle",
    "whoami",
    "identify",
    "detach",
    "layout",
    "send",
    "reply",
    "thread",
    "messaging",
    "desk",
    "workspace",
    "delete",
    "restart",
    "loop",
    "claude-auth",
    "onboard",
    "cuebook",
)

# Arguments that reach each command's parser; most commands take --help.
_PROBE = {"handle": ["assign"]}


class _Captured(Exception):
    def __init__(self, parser: argparse.ArgumentParser):
        super().__init__(parser.prog)
        self.parser = parser


@contextlib.contextmanager
def _intercept() -> Iterator[None]:
    original = argparse.ArgumentParser.parse_known_args, argparse.ArgumentParser.parse_args

    def grab(self, *args, **kwargs):
        raise _Captured(self)

    argparse.ArgumentParser.parse_known_args = grab
    argparse.ArgumentParser.parse_args = grab
    try:
        yield
    finally:
        argparse.ArgumentParser.parse_known_args, argparse.ArgumentParser.parse_args = original


def ses_parser(name: str) -> argparse.ArgumentParser | None:
    """The parser `ses NAME` uses, or None if it parses nothing."""
    from ..app import _main

    with _intercept(), contextlib.redirect_stdout(io.StringIO()):
        try:
            _main([name, *_PROBE.get(name, ["--help"])])
        except _Captured as captured:
            return captured.parser
        except SystemExit:
            return None
    return None


def _subparsers(parser: argparse.ArgumentParser):
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return action
    return None


def first_sentence(text: str | None, limit: int = 96) -> str:
    text = " ".join((text or "").split())
    if not text:
        return ""
    for stop in (". ", "; "):
        if stop in text:
            text = text.split(stop, 1)[0]
    text = text.rstrip(".")
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


def _children(parser: argparse.ArgumentParser) -> list[tuple[str, str]]:
    sub = _subparsers(parser)
    if sub is None:
        return []
    helps = {action.dest: action.help for action in sub._choices_actions}
    rows, seen = [], set()
    for name, child in sub.choices.items():
        if id(child) in seen:  # aliases share one parser
            continue
        seen.add(id(child))
        rows.append((name, first_sentence(helps.get(name) or child.description)))
    return rows


def _summary_from_option(parser: argparse.ArgumentParser, flag: str) -> str:
    for action in parser._actions:
        if flag in action.option_strings:
            text = action.help or ""
            text = text.split(": ", 1)[-1]  # drop a "typed inside a session as ...:" lead-in
            return first_sentence(text[:1].upper() + text[1:])
    return ""


def ses_rows() -> list[tuple[str, str]]:
    """(command, summary) for every ses command and its subcommands."""
    rows: list[tuple[str, str]] = []
    for name in SES_COMMANDS:
        if name == "onboard":
            from . import build_parser

            parser = build_parser()
        else:
            parser = ses_parser(name)
        if parser is None:
            rows.append((f"ses {name}", "(no parser found)"))
            continue
        sub = _subparsers(parser)
        if sub is not None and name in sub.choices:
            helps = {action.dest: action.help for action in sub._choices_actions}
            node = sub.choices[name]
            summary = first_sentence(helps.get(name) or node.description)
        elif name == "restart":
            node, summary = None, _summary_from_option(parser, "--restart")
        else:
            node, summary = parser, first_sentence(parser.description)
        rows.append((f"ses {name}", summary))
        if node is not None:
            rows.extend((f"ses {name} {child}", text) for child, text in _children(node))
    return rows


def cloudwork_rows() -> list[tuple[str, str]]:
    from ..cloudwork.cli import build_parser

    rows: list[tuple[str, str]] = []
    top = _subparsers(build_parser())
    helps = {action.dest: action.help for action in top._choices_actions}
    for name, child in top.choices.items():
        rows.append((f"cloudwork {name}", first_sentence(helps.get(name) or child.description)))
        rows.extend((f"cloudwork {name} {sub}", text) for sub, text in _children(child))
    return rows


def format_rows(rows: list[tuple[str, str]]) -> str:
    width = min(max((len(command) for command, _ in rows), default=0), 34)
    lines = []
    for command, summary in rows:
        if len(command) > width:
            lines.append(f"  {command}\n  {'':{width}}  {summary}".rstrip())
        else:
            lines.append(f"  {command:{width}}  {summary}".rstrip())
    return "\n".join(lines)


def render() -> tuple[str, dict]:
    ses = ses_rows()
    cloud = cloudwork_rows()
    text = "\n".join(
        [
            "# Every command",
            "",
            "Generated from the installed ses and cloudwork. `COMMAND --help` has the details.",
            "",
            "## ses (same as sessions)",
            "",
            format_rows(ses),
            "",
            "## cloudwork",
            "",
            format_rows(cloud),
            "",
            "Also: sesres restarts this session in place (same as ses restart).",
        ]
    )
    data = {
        "ses": [{"command": c, "summary": s} for c, s in ses],
        "cloudwork": [{"command": c, "summary": s} for c, s in cloud],
    }
    return text, data
