"""Native launch arguments for the shared, local rule files."""

from __future__ import annotations

import os
import subprocess
from contextlib import ExitStack
from pathlib import Path
from typing import TYPE_CHECKING

from .capabilities import HarnessAdapter
from .model import Session
from .registry import REGISTRY

if TYPE_CHECKING:
    from .config import LaunchConfig


def pop_option(args: list[str], name: str, start: int) -> str | None:
    """Remove a native option before the prompt separator, preserving its value."""
    stop = args.index("--", start) if "--" in args[start:] else len(args)
    for index in range(start, stop):
        arg = args[index]
        if arg.startswith(name + "="):
            return args.pop(index).partition("=")[2]
        if arg == name and index + 1 < stop:
            del args[index]
            return args.pop(index)
    return None


def _read_rule(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8-sig").strip()
    except (OSError, UnicodeError):
        return ""


def apply_rules(
    config: LaunchConfig,
    provider: str | HarnessAdapter,
    command: list[str],
    *,
    prefix_length: int = 1,
    cwd: str = "",
    extra: str = "",
) -> list[str]:
    adapter = REGISTRY.get(provider) if isinstance(provider, str) else provider
    prepare = getattr(adapter, "rule_arguments", None)
    if not callable(prepare):
        return command
    parts = [text for path in config.enabled_rule_paths() if (text := _read_rule(path))]
    if extra:
        parts.append(extra)
    if not parts:
        return command
    from .onboard import HINT

    parts.append(HINT)

    args = list(command)
    prepare(args, "\n\n".join(parts), prefix_length, config.path.resolve().parent, cwd)
    if os.name == "nt":
        command_length = len(subprocess.list2cmdline(args).encode("utf-16-le")) // 2
        limit = 8191 if Path(args[0]).suffix.casefold() in {".cmd", ".bat"} else 32766
        if command_length > limit:
            raise ValueError(
                f"{adapter.label} command is too long. Disable or shorten a session rule file."
            )
    return args


def attach_rules(
    adapter: HarnessAdapter, command: list[str], session: Session | None, resources: ExitStack
) -> bool:
    prepare = getattr(adapter, "attach_rules", None)
    return bool(session is not None and callable(prepare) and prepare(command, session, resources))


def redacted_command(command: list[str]) -> list[str]:
    """Keep injected rule text out of the launch history."""
    args = list(command)
    stop = args.index("--") if "--" in args else len(args)
    for index in range(1, stop):
        arg = args[index]
        if args[index - 1] == "--rules":
            args[index] = "[rules]"
        elif arg.startswith("--rules="):
            args[index] = "--rules=[rules]"
        elif arg.startswith("developer_instructions=") and args[index - 1] in ("-c", "--config"):
            args[index] = "developer_instructions=[rules]"
    return args
