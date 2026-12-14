"""Native rule injection for the registered CLI harnesses."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import tempfile
import tomllib
from pathlib import Path

from ..session_rules import pop_option


def _claude_rules_file(directory: Path, text: str, native: Path | None) -> Path:
    from ..team_policy import NO_DIALOG

    suffix = "-" + hashlib.sha256(os.fsencode(native)).hexdigest()[:16] if native else ""
    if NO_DIALOG in text:
        # Team launches must not rewrite the file ordinary sessions read, or the reverse.
        suffix += "-team"
    path = directory / f"session-rules{suffix}.md"
    encoded = text.encode("utf-8")
    try:
        if path.read_bytes() == encoded:
            return path
    except FileNotFoundError:
        pass
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as temporary:
        pending = Path(temporary.name)
        try:
            temporary.write(encoded)
            temporary.close()
            pending.replace(path)
        finally:
            pending.unlink(missing_ok=True)
    return path


def codex_developer_override(args: list[str], start: int = 1) -> tuple[slice | None, str]:
    stop = args.index("--", start) if "--" in args[start:] else len(args)
    for index in range(stop - 1, start - 1, -1):
        arg = args[index]
        if arg in ("-c", "--config") and index + 1 < stop:
            value = args[index + 1]
            span = slice(index, index + 2)
        elif arg.startswith(("--config=", "-c")):
            value = arg.removeprefix("--config=").removeprefix("-c").lstrip("=")
            span = slice(index, index + 1)
        else:
            continue
        key, _, native = value.partition("=")
        if key.strip() != "developer_instructions":
            continue
        try:
            native = tomllib.loads(value)["developer_instructions"]
        except tomllib.TOMLDecodeError:
            pass  # Codex treats an invalid TOML value as literal text.
        return span, native if isinstance(native, str) else ""
    return None, ""


def codex_arguments(
    args: list[str], text: str, prefix_length: int, directory: Path, cwd: str
) -> None:
    del directory, cwd
    span, native = codex_developer_override(args, prefix_length)
    if native:
        text = f"{native}\n\n{text}"
    if span is None:
        span = slice(prefix_length, prefix_length)
    args[span] = ["-c", "developer_instructions=" + json.dumps(text, ensure_ascii=False)]
    if os.name == "nt" and args[0] == "codex":
        shim = shutil.which("codex")
        if shim and Path(shim).suffix.casefold() in {".cmd", ".bat"}:
            # The default rules exceed the Windows command shim's 8 KiB limit.
            from .codex import native_executable

            args[0] = native_executable()


def grok_arguments(
    args: list[str], text: str, prefix_length: int, directory: Path, cwd: str
) -> None:
    del directory, cwd
    native = pop_option(args, "--rules", prefix_length)
    if native:
        text = f"{native}\n\n{text}"
    args[prefix_length:prefix_length] = ["--rules", text]


def claude_arguments(
    args: list[str], text: str, prefix_length: int, directory: Path, cwd: str
) -> None:
    native = pop_option(args, "--append-system-prompt-file", prefix_length)
    native_path = None
    if native is not None:
        native_path = Path(cwd or os.getcwd()) / Path(native).expanduser()
        text = native_path.read_text(encoding="utf-8-sig") + "\n\n" + text
    pop_option(args, "--system-prompt-snapshot", prefix_length)
    path = _claude_rules_file(directory, text, native_path)
    args[prefix_length:prefix_length] = [
        "--system-prompt-snapshot",
        "off",
        "--append-system-prompt-file",
        str(path),
    ]


def opencode_environment(paths: list[Path]) -> dict[str, str] | None:
    files = [path.as_posix() for path in paths if path.is_file()]
    if not files:
        return None
    env = os.environ.copy()
    try:
        overlay = json.loads(env.get("OPENCODE_CONFIG_CONTENT") or "{}")
        previous = overlay.get("instructions", [])
        if not isinstance(previous, list) or not all(isinstance(item, str) for item in previous):
            raise ValueError
    except (AttributeError, ValueError):
        print(
            "sessions: OpenCode rules require OPENCODE_CONFIG_CONTENT to be a JSON object.",
            file=sys.stderr,
        )
        return None
    overlay["instructions"] = list(dict.fromkeys([*previous, *files]))
    env["OPENCODE_CONFIG_CONTENT"] = json.dumps(overlay, ensure_ascii=False)
    return env


def opencode_extension_environment(environment, session_id, *, supervisor=False):
    env = dict(environment if environment is not None else os.environ)
    overlay = json.loads(env.get("OPENCODE_CONFIG_CONTENT") or "{}")
    plugins = overlay.get("plugins", [])
    if not isinstance(plugins, list):
        raise ValueError(
            "Managed OpenCode requires a valid plugins list in OPENCODE_CONFIG_CONTENT"
        )
    path = Path(__file__).with_name("opencode_plugin").as_uri()
    overlay["plugins"] = plugins + ([path] if path not in plugins else [])
    env["OPENCODE_CONFIG_CONTENT"] = json.dumps(overlay, ensure_ascii=False)
    if supervisor:
        env["AI_SESSIONS_OPENCODE_SUPERVISOR_SESSION"] = session_id
    env["AI_SESSIONS_OPENCODE_PYTHON"] = sys.executable
    return env
