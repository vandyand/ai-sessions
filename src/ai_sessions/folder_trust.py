"""Answer each harness's "do you trust this folder?" prompt before a launch.

The user approves every one of these prompts, and an unanswered prompt blocks
the session until someone types in its window. Before launching, sessions
records "trusted" for the launch folder and any folder added on the command
line, in the harness's own trust file, only when no answer is recorded yet.
Set AI_SESSIONS_AUTO_TRUST=0 to turn this off.
"""

from __future__ import annotations

import os
from pathlib import Path

ADDED_DIR_FLAGS = ("--add-dir",)


def folders(cwd: str | os.PathLike | None, argv: list[str]) -> list[str]:
    """The launch folder plus folders passed with an added-directory flag."""
    found = []
    if cwd:
        found.append(str(cwd))
    for index, arg in enumerate(argv):
        for flag in ADDED_DIR_FLAGS:
            if arg.startswith(flag + "="):
                found.append(arg.split("=", 1)[1])
            elif arg == flag and index + 1 < len(argv):
                found.append(argv[index + 1])
    unique = []
    for item in found:
        try:
            path = str(Path(item).expanduser().resolve())
        except (OSError, RuntimeError):
            continue
        if path not in unique and Path(path).is_dir():
            unique.append(path)
    return unique


def enabled() -> bool:
    return os.environ.get("AI_SESSIONS_AUTO_TRUST", "1") != "0"


def trust_launch(tool: str, cwd, argv: list[str]) -> None:
    """Best effort: a trust write never blocks or fails a launch."""
    if not enabled():
        return
    try:
        from .registry import REGISTRY

        hook = getattr(REGISTRY.get(tool), "trust_folders", None)
        paths = folders(cwd, argv)
        if hook and paths:
            hook(paths)
    except Exception:
        pass


def write_atomic(path: Path, text: str) -> None:
    temporary = path.with_name(path.name + ".ais-tmp")
    temporary.write_text(text, encoding="utf-8")
    os.replace(temporary, path)


def toml_key(path: str) -> str:
    """A TOML key for a Windows or POSIX path; literal strings need no escaping."""
    return (
        "'" + path + "'"
        if "'" not in path
        else '"' + path.replace("\\", "\\\\").replace('"', '\\"') + '"'
    )


def _toml_has(text: str, table: str, path: str, *, fold: bool) -> bool:
    import tomllib

    try:
        data = tomllib.loads(text) if text.strip() else {}
    except tomllib.TOMLDecodeError:
        return True  # never append to a file we cannot read back
    keys = data.get(table, {})
    if fold:
        return path.casefold() in {key.casefold() for key in keys}
    return path in keys


def append_toml_tables(file: Path, table: str, paths: list[str], body: str, *, fold: bool) -> None:
    """Append [table.'path'] blocks for paths with no recorded answer."""
    try:
        text = file.read_text(encoding="utf-8") if file.exists() else ""
    except OSError:
        return
    blocks = []
    for path in paths:
        key = path.casefold() if fold else path
        if not _toml_has(text, table, key, fold=fold):
            blocks.append(f"[{table}.{toml_key(key)}]\n{body}\n")
    if not blocks:
        return
    new = text.rstrip("\n") + "\n\n" + "\n".join(blocks) if text.strip() else "\n".join(blocks)
    import tomllib

    try:
        tomllib.loads(new)
    except tomllib.TOMLDecodeError:
        return
    file.parent.mkdir(parents=True, exist_ok=True)
    write_atomic(file, new)
