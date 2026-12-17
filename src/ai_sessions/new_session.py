"""Start native interactive sessions with exact identity tracking and restart."""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import time
import uuid
from contextlib import ExitStack, contextmanager
from functools import lru_cache
from pathlib import Path

from .capabilities import Unsupported
from .config import LaunchConfig
from .harnesses import native_clients
from .model import Session, SourceKind
from .registry import REGISTRY
from .session_rules import apply_rules, attach_rules


def option_specs(help_text):
    """Read option arity from the native executable's own help, not guesses."""
    specs = {}
    for line in help_text.splitlines():
        line = line.strip()
        if not line.startswith("-"):
            continue
        header = re.split(r"\s{2,}", line, maxsplit=1)[0]
        names = re.findall(r"(?<!\w)--?[A-Za-z][A-Za-z0-9-]*", header)
        typed_value = re.search(r"\s(?:string|integer|number|choice)(?:\s|$)", header) is not None
        for name in names:
            specs[name] = (
                typed_value or "<" in header or "[" in header,
                "..." in header,
                "[" in header,
            )
    return specs


def restart_options(arguments, specs, discard):
    """Keep CLI options; omit positional prompts, selectors, and one-time actions."""
    return [
        token
        for key, tokens in _option_groups(arguments, specs)
        if key not in discard
        for token in tokens
    ]


def _option_groups(arguments, specs):
    index = 0
    while index < len(arguments):
        token = arguments[index]
        index += 1
        if token == "--":
            break
        if not token.startswith("-") or token == "-":
            continue
        key = token.split("=", 1)[0]
        attached = "=" in token
        if key not in specs and len(key) > 2 and key[:2] in specs and specs[key[:2]][0]:
            key, attached = key[:2], True
        if key not in specs:
            raise ValueError("Native options could not be preserved safely for restart.")
        takes, variadic, optional = specs[key]
        values = []
        if takes and not attached:
            while index < len(arguments):
                value = arguments[index]
                if value.startswith("-") and (optional or variadic):
                    break
                values.append(value)
                index += 1
                if not variadic:
                    break
            if not values and not optional:
                raise ValueError("A native option is missing its value.")
        yield key, [token, *values]


@lru_cache(maxsize=16)
def _specs(executable, resume_command):
    specs = {}
    commands = [[executable, "--help"]]
    if resume_command and not resume_command.startswith("-"):
        commands.append([executable, resume_command, "--help"])
    for command in commands:
        result = subprocess.run(
            command, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10
        )
        if result.returncode:
            raise ValueError("Native help is unavailable; restart options cannot be verified.")
        specs.update(option_specs(result.stdout))
    return specs


def _started(pid):
    from .platforms.windows import process_started

    return process_started(pid)


# Set by `sessions new --project`: (project handle, role, session IDs already assigned).
_assignment: tuple[str, str | None, set[str]] | None = None
# Set by `sessions new --number`: the handle number to claim (lego-wrk-5).
_number: int | None = None
# Set by `sessions new --description`: shown beside the handle in session lists.
_description: str | None = None
_described: set[str] = set()
# Set by `sessions new HARNESS-BACKEND` (claude-deepseek): {"backend", "model"} remembered per session.
_backend: dict | None = None


# Sessions started with their handle as the native name: session ID -> handle.
_prenamed: dict[str, str] = {}


def _remember(item, tool, pid, started, restart_error, launch_key=None):
    from .detached import remember

    _assign(item)
    _describe(item)
    if _backend is not None:
        from .launch_backends import remember as remember_backend

        try:
            remember_backend(tool, item.session_id, _backend)
        except OSError as error:
            print(f"sessions: could not record the backend: {error}", file=sys.stderr)
    handle = _prenamed.get(item.session_id)
    if handle and not item.named:
        # The harness has the name before its transcript exists to show it.
        item.title = handle
    remember(
        item,
        tool,
        pid,
        started,
        terminal=launch_key,
        restart_error=restart_error,
        new_launcher=True,
    )


def _describe(item):
    """Record --description as the session's description (lists show it beside the handle)."""
    if not _description or item.session_id in _described:
        return
    _described.add(item.session_id)
    from .handles import EXPLICIT_DESCRIPTION, HandleStore

    try:
        store = HandleStore()
        store.ensure([item])
        store.record_title(item, _description, EXPLICIT_DESCRIPTION)
    except (OSError, ValueError) as error:
        print(f"sessions: could not save the description: {error}", file=sys.stderr)


def _assign(item, *, publish=True):
    """File a newly identified session under the project it was started for."""
    if _assignment is None:
        return
    project, role, done = _assignment
    if item.session_id in done:
        return
    done.add(item.session_id)
    from .handles import HandleStore

    try:
        options = {"number": _number} if _number is not None else {}
        HandleStore().assign(item, project, role=role, **options)
    except (OSError, ValueError) as error:
        print(f"sessions: could not file the session under {project}: {error}", file=sys.stderr)
        return
    if not publish:
        return
    from .app import UserState
    from .handle_titles import sync_quietly

    sync_quietly(UserState(), [item])


# Native options that already choose, name or skip an interactive conversation.
_OWN_IDENTITY = frozenset(
    ("--resume", "-r", "--continue", "-c", "--session-id", "--name", "-n", "--from-pr")
    + ("--fork-session", "--print", "-p", "--help", "-h", "--version", "-v", "-V")
)


@lru_cache(maxsize=16)
def _commands(executable):
    help_text = subprocess.run(
        [executable, "--help"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10,
    ).stdout
    return frozenset(re.findall(r"^\s{2}([a-z][a-z-]+)\s{2,}", help_text, re.MULTILINE))


def _name_before_launch(adapter, command, seeded, specs, cwd):
    """Give a project session its handle before the harness starts.

    A harness reads its conversation's name once, when it opens it, and titles
    its tab from that; a rename after launch reaches its files but not the
    running tab. A pre-created conversation (Codex) is renamed now; a harness
    that accepts a chosen ID and name (Claude) is started with both.
    """
    if _assignment is None:
        return command
    if seeded is not None:
        _assign(seeded)
        return command
    hook = adapter.new_session_args
    if not callable(hook) or specs is None:
        return command
    native_id = str(uuid.uuid4())
    arguments = command[1:]
    before = arguments[: arguments.index("--")] if "--" in arguments else arguments
    try:
        probe = hook(session_id=native_id, name="handle-probe")
        if native_id not in probe or "handle-probe" not in probe:
            return command
        if any(arg.split("=", 1)[0] in _OWN_IDENTITY for arg in before):
            return command
        positional = _positionals(before, specs)
        if positional and positional[0] in _commands(command[0]):
            return command
    except (OSError, ValueError, subprocess.SubprocessError):
        return command
    item = Session(adapter.name, native_id, f"{adapter.label} session", cwd, 0, 0, "", False, "")
    # The harness writes the name itself from --name; nothing to publish yet.
    _assign(item, publish=False)
    if not getattr(item, "handle", ""):
        return command
    _prenamed[native_id] = item.handle
    return [command[0], *hook(session_id=native_id, name=item.handle), *arguments]


def _closed(pid):
    from .detached import mark_closed

    return mark_closed(pid)


def _latest_registered(adapter, pid, started, cwd):
    from .detached import TERMINALS_FILE, _read

    for entry in _read(TERMINALS_FILE).values():
        if (
            entry.get("pid") != pid
            or entry.get("tool") != adapter.name
            or entry.get("started") != started
            or not entry.get("new_launcher")
        ):
            continue
        ref = adapter.resolve(str(entry.get("session_id", "")))
        if ref is not None:
            return Session(
                adapter.name,
                ref.session_id,
                str(entry.get("title") or adapter.label),
                str(entry.get("cwd") or cwd),
                0,
                0,
                "",
                False,
                ref.storage,
            )
    return None


def _identify(adapter, pid, started, cwd, known=None):
    ref = adapter.current_session(pid, started)
    if ref is None:
        return None
    if known is not None and known.session_id == ref.session_id and known.storage == ref.storage:
        return known
    return _from_ref(adapter, ref, cwd)


def _from_ref(adapter, ref, cwd):
    item = Session(
        adapter.name, ref.session_id, f"{adapter.label} session", cwd, 0, 0, "", False, ref.storage
    )
    if callable(adapter.rediscover):
        from .app import session_from_native
        from .discovery import HarnessContext

        rows = adapter.rediscover(HarnessContext.create(), [ref])
        exact = [row for row in rows if row.session_id == ref.session_id]
        if len(exact) == 1:
            item = session_from_native(exact[0])
    return item


def _positionals(arguments, specs):
    result = []
    index = 0
    while index < len(arguments):
        token = arguments[index]
        index += 1
        if token == "--":
            result.extend(arguments[index:])
            break
        if not token.startswith("-") or token == "-":
            result.append(token)
            continue
        key = token.split("=", 1)[0]
        attached = "=" in token
        if key not in specs and key[:2] in specs and specs[key[:2]][0]:
            key, attached = key[:2], True
        if key not in specs:
            raise ValueError("Native options are unavailable.")
        takes, variadic, optional = specs[key]
        if takes and not attached:
            while index < len(arguments):
                if arguments[index].startswith("-") and (optional or variadic):
                    break
                index += 1
                if not variadic:
                    break
    return result


def _prepare_initial(adapter, executable, arguments, specs, cwd, resume, *, model=None):
    """Assign the conversation before launching when the provider supports it."""
    before_separator = arguments[: arguments.index("--")] if "--" in arguments else arguments
    native_client = native_clients.for_tool(getattr(adapter, "name", None))
    if native_client is not None:
        return native_client.prepare_initial(
            adapter, executable, arguments, before_separator, specs, cwd, model=model
        )
    for index, arg in enumerate(before_separator):
        remote = (
            arg.split("=", 1)[1]
            if arg.startswith("--remote=")
            else before_separator[index + 1]
            if arg == "--remote" and index + 1 < len(before_separator)
            else None
        )
        if remote is not None and remote != "unix://":
            raise ValueError(
                "Managed new sessions require local native storage; use the native CLI for a nonlocal --remote endpoint."
            )
    if not callable(getattr(adapter, "create_session", None)) or any(
        arg in ("--help", "-h", "--version", "-V") for arg in before_separator
    ):
        return [executable, *arguments], None
    effective_cwd = cwd
    for index, arg in enumerate(before_separator):
        if arg in ("--cd", "-C") and index + 1 < len(before_separator):
            effective_cwd = str((Path(cwd) / before_separator[index + 1]).resolve())
        elif arg.startswith("--cd=") or (arg.startswith("-C") and len(arg) > 2):
            value = arg.split("=", 1)[1] if arg.startswith("--") else arg[2:]
            effective_cwd = str((Path(cwd) / value).resolve())
    positional = _positionals(arguments, specs)
    command_positions = _positionals(before_separator, specs)
    help_text = subprocess.run(
        [executable, "--help"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10,
    ).stdout
    commands = set(re.findall(r"^\s{2}([a-z][a-z-]+)\s{2,}", help_text, re.MULTILINE))
    if command_positions and command_positions[0] in commands:
        reference = command_positions[1] if len(command_positions) > 1 else None
        ref = (
            adapter.resolve(reference) if command_positions[0] == resume[0] and reference else None
        )
        if command_positions[0] == resume[0] and ref is None:
            ref = _choose_resume(
                adapter,
                reference,
                effective_cwd,
                last="--last" in arguments,
                all_dirs="--all" in arguments,
                include_non_interactive="--include-non-interactive" in arguments,
            )
            if ref is None:
                ref = adapter.create_session(cwd=effective_cwd, name="")
            item = _from_ref(adapter, ref, effective_cwd)
            resume_args = adapter.resume_args(
                session_id=ref.session_id,
                source=item.source,
                resume_id=item.resume_id,
                parent_id=item.parent_id,
                native=True,
            )
            options = restart_options(
                arguments, specs, {"--last", "--all", "--include-non-interactive"}
            )
            prompt = positional[2:] if reference else []
            return [executable, *resume_args, *options, *(["--", *prompt] if prompt else [])], item
        return [executable, *arguments], _from_ref(adapter, ref, effective_cwd) if ref else None
    # Native arguments stay native. An empty provider-owned conversation gives
    # the launcher a stable identity before the shared server sees this client.
    ref = adapter.create_session(cwd=effective_cwd, name="")
    options = restart_options(arguments, specs, set())
    resume_args = adapter.resume_args(
        session_id=ref.session_id,
        source=SourceKind.INTERACTIVE,
        resume_id=ref.session_id,
        parent_id="",
        native=True,
    )
    return [
        executable,
        *resume_args,
        *options,
        *(["--", *positional] if positional else []),
    ], _from_ref(adapter, ref, effective_cwd)


def _choose_resume(
    adapter, reference, cwd, *, last=False, all_dirs=False, include_non_interactive=False
):
    """Resolve selection before launch when native UI ownership is not exposed."""
    from .app import UserState, session_from_native
    from .discovery import HarnessContext
    from .model import NativeRef
    from .references import resolve_session
    from .workspaces.setup import choose_session

    rows = adapter.discover(HarnessContext.create(), use_cache=True)
    items = [
        session_from_native(row)
        for row in rows
        if not row.archived and (include_non_interactive or row.source is SourceKind.INTERACTIVE)
    ]
    if not all_dirs and not reference:
        expected = os.path.normcase(os.path.abspath(cwd))
        items = [
            item for item in items if os.path.normcase(os.path.abspath(item.cwd or cwd)) == expected
        ]
    if reference:
        state = UserState()
        try:
            item = resolve_session(reference, items, store=state.slugs)
        except ValueError:
            named = [item for item in items if item.title == reference]
            if len(named) != 1:
                raise ValueError(
                    "Session reference is missing or ambiguous; use its ID or unique slug."
                ) from None
            item = named[0]
    elif last:
        if not items:
            raise ValueError("No saved session matches this directory.")
        item = max(items, key=lambda item: item.updated)
    else:
        print("Choose the conversation to resume, or type empty for a new conversation.")
        item = choose_session(items)
    return NativeRef(item.session_id, item.storage) if item is not None else None


def _abort_owned(process, job, tool, started):
    """Exceptional cleanup owns this client only, never a shared server."""
    if job is not None:
        job.close()
        return
    from .detached import stop_for_restart

    adapter = REGISTRY.get(tool)
    note = stop_for_restart(process.pid, started, adapter.liveness_executables)
    if note:
        print(
            "sessions: could not clean up the newly started client; close its pane manually.",
            file=sys.stderr,
        )


@contextmanager
def _workspace_context(item, tool):
    from .workspaces.launch import launch_slot

    context = launch_slot(item, tool)
    try:
        context.__enter__()
    except (ValueError, OSError):
        # The native child already exists. Keep waiting for it rather than
        # orphaning it when an optional workspace registration is refused.
        print(
            "sessions: workspace assignment unavailable; native session remains running.",
            file=sys.stderr,
        )
        yield
        return
    try:
        yield
    finally:
        context.__exit__(None, None, None)


def _interactive_executable(adapter):
    executable = adapter.native_executable()
    override = getattr(adapter, "interactive_command", None)
    if callable(override):
        return override([executable])[0]
    return executable


# Native options that already choose permissions; when present, the configured launch
# mode is not added on top of them.
PERMISSION_OPTIONS = (
    "--sandbox",
    "-s",
    "--ask-for-approval",
    "-a",
    "--permission-mode",
    "--full-auto",
    "--approve-for-me",
    "--profile",
)


def with_launch_mode(adapter, arguments, config=None):
    """The user's native arguments plus the configured launch mode's flags.

    ``ses new`` launches with the same permissions as every other ses launch
    (``LaunchConfig.mode_args``) unless the user chose permissions explicitly.
    """
    from .capabilities import launches_dangerous

    if not isinstance(getattr(adapter, "dangerous_args", None), tuple):
        return list(arguments)
    before = arguments[: arguments.index("--")] if "--" in arguments else list(arguments)
    prefixes = tuple(f"{option}=" for option in PERMISSION_OPTIONS)
    if launches_dangerous(adapter, arguments) or any(
        arg in PERMISSION_OPTIONS or arg.startswith(prefixes) for arg in before
    ):
        return list(arguments)
    config = config or LaunchConfig.load()
    return [*config.mode_args(adapter.name, adapter=adapter), *arguments]


def run(
    tool,
    arguments,
    *,
    config=None,
    seeded=None,
    model=None,
    supervisor_directory=None,
    backend=None,
):
    adapter = REGISTRY.get(tool)
    from . import launch_backends

    if backend is None and seeded is not None:
        backend = launch_backends.recorded(tool, seeded.session_id)
    attach = launch_backends.attach_spec(tool, backend)
    backend_env = launch_backends.environment(tool, backend) if backend and not attach else {}
    native_client = native_clients.for_tool(tool)
    if isinstance(adapter.native_executable, Unsupported) or isinstance(
        adapter.current_session, Unsupported
    ):
        raise ValueError("This harness does not support managed new sessions yet.")
    if attach and (arguments or seeded is not None or model is not None):
        raise ValueError("Qwen4 attach accepts no native arguments or existing session in phase 1.")
    arguments = list(arguments) if attach else with_launch_mode(adapter, list(arguments), config)
    executable = _interactive_executable(adapter)
    resume = adapter.resume_args(
        session_id="identity",
        source=SourceKind.INTERACTIVE,
        resume_id="identity",
        parent_id="",
        native=True,
    )
    try:
        specs = _specs(executable, resume[0])
        if model is not None and native_client is None:
            if "--model" not in specs:
                raise ValueError(f"{tool} does not support --model in this launcher.")
            before = arguments[: arguments.index("--")] if "--" in arguments else arguments
            if any(key in {"--model", "-m"} for key, _ in _option_groups(before, specs)):
                raise ValueError("Choose one --model option.")
            arguments = [f"--model={model}", *arguments]
        reusable = restart_options(arguments, specs, set(adapter.restart_discard_options))
        restart_error = ""
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        if model is not None:
            raise ValueError(f"Could not apply --model: {error}") from error
        reusable = []
        restart_error = (
            "Native options could not be verified for restart; exit and resume manually."
        )
    command = [executable, *arguments]
    cwd = os.getcwd()
    if attach:
        from .qwen4_attach import approved_root

        cwd = str(approved_root(cwd))
        sid = str(uuid.uuid4())
        seeded = Session(tool, sid, "Qwen4 pilot", cwd, 0, 0, "", False, "")
        command += ["--session-id", sid]
    if not restart_error and seeded is None:
        model_option = {"model": model} if model is not None and native_client else {}
        command, seeded = _prepare_initial(
            adapter, executable, arguments, specs, cwd, resume, **model_option
        )
    if native_client is not None and seeded is not None:
        command[1:1] = [option for option in native_client.LOCAL_ARGS if option not in command]
        if not restart_error:
            reusable = restart_options(command[1:], specs, set(adapter.restart_discard_options))
    if not attach:
        command = _name_before_launch(
            adapter, command, seeded, None if restart_error else specs, cwd
        )
    launch_key = f"launch-{uuid.uuid4().hex}"
    while True:
        # Re-resolve after a restart so installing/disabling a renderer affects
        # the next client without ever changing the shared daemon executable.
        command[0] = _interactive_executable(adapter)
        with ExitStack() as rule_resources, ExitStack() as resources:
            lease = None
            if attach:
                from .qwen4_attach import acquire, approved_root

                # Restart stays in the original root and creates a new lease.
                if str(approved_root(cwd)) != cwd:
                    raise ValueError("Qwen4 attach: the original root has changed.")
                restrictions, isolated_env = attach["attach"](seeded.session_id)
                if restart_error or not {*restrictions, "--session-id", resume[0]} <= specs.keys():
                    raise ValueError(
                        "Qwen4 attach requires a client with all file-only isolation flags."
                    )
                argv = [command[0]]
                for flag, value in restrictions.items():
                    argv.append(flag)
                    if value is not None:
                        argv.append(value)
                argv.extend(command[1:])
                lease = rule_resources.enter_context(acquire(cwd))
                env = dict(isolated_env)
                env.update(
                    adapter.backend_environment(
                        {"base_url": lease.url}, lease.token, attach["model"]
                    )
                )
                launch_backends.remember(tool, seeded.session_id, backend)
                print(f"sessions: Qwen4 pilot session {tool}:{seeded.session_id}", file=sys.stderr)
            else:
                launch_config = config or LaunchConfig.load()
                try:
                    argv = apply_rules(launch_config, adapter, command, cwd=cwd)
                except (OSError, ValueError) as error:
                    print(f"sessions: {error}", file=sys.stderr)
                    return 2
                rules_env = launch_config.rules_environment(adapter)
                env = dict(os.environ if rules_env is None else rules_env)
                env.update(backend_env)
                attach_rules(adapter, argv, seeded, rule_resources)
                from .folder_trust import trust_launch

                trust_launch(adapter.name, cwd, argv)
            env["AI_SESSIONS_LAUNCH_KEY"] = launch_key
            register = None
            if native_client is not None and seeded is not None:
                argv, env, register = native_client.attach(
                    executable,
                    seeded,
                    cwd,
                    argv,
                    env,
                    rule_resources,
                    supervisor_directory=supervisor_directory,
                )
            kwargs = {"env": env}
            if adapter.contain_launch and os.name == "nt":
                from .platforms.windows import KillOnCloseJob

                process, job = KillOnCloseJob.start(argv, cwd=cwd, **kwargs)
            else:
                process, job = subprocess.Popen(argv, cwd=cwd, **kwargs), None
            started = _started(process.pid)
            current = seeded
            remembered_at = time.monotonic()
            next_identify = remembered_at
            identify_delay = 0.25
            completed = False
            try:
                if current is not None:
                    resources.enter_context(_workspace_context(current, tool))
                    _remember(current, tool, process.pid, started, restart_error, launch_key)
                    if register is not None:
                        register(process, started, resources)
                while True:
                    if lease is not None:
                        lease.refresh()
                    try:
                        now = time.monotonic()
                        item = None
                        if seeded is None and (
                            (current is None and now >= next_identify)
                            or (current is not None and now - remembered_at >= 60)
                        ):
                            if current is None:
                                next_identify = now + identify_delay
                                identify_delay = min(identify_delay * 2, 30)
                            item = _identify(adapter, process.pid, started, cwd, current)
                        if item is not None and (
                            current is None or current.session_id != item.session_id
                        ):
                            resources.close()
                            resources.enter_context(_workspace_context(item, tool))
                            current = item
                            _remember(item, tool, process.pid, started, restart_error, launch_key)
                            remembered_at = time.monotonic()
                        elif (
                            not attach
                            and current is not None
                            and time.monotonic() - remembered_at >= 60
                        ):
                            ref = adapter.resolve(current.session_id)
                            if ref is not None:
                                current = _from_ref(adapter, ref, cwd)
                            _remember(
                                current, tool, process.pid, started, restart_error, launch_key
                            )
                            remembered_at = time.monotonic()
                    except KeyboardInterrupt:
                        continue
                    except (OSError, ValueError):
                        pass  # Native startup/identity files may not exist yet.
                    try:
                        code = process.wait(timeout=0.25)
                        completed = True
                        break
                    except subprocess.TimeoutExpired:
                        continue
                    except KeyboardInterrupt:
                        continue  # The native CLI receives the same console event.
            finally:
                if not completed:
                    _abort_owned(process, job, tool, started)
                elif job is not None:
                    job.release()
        wanted = _closed(process.pid)
        if wanted is None:
            return code
        if seeded is None:
            try:
                current = _identify(adapter, process.pid, started, cwd, current) or current
            except (OSError, ValueError):
                pass
        registered = None if attach else _latest_registered(adapter, process.pid, started, cwd)
        if registered is not None:
            current = registered
        if current is None or restart_error:
            print(
                "sessions: native identity or restart options unavailable; nothing was resumed.",
                file=sys.stderr,
            )
            return 2
        if wanted and wanted != tool:
            if attach:
                raise ValueError("Qwen4 pilot sessions cannot switch harness or backend in place.")
            from .app import main as sessions_main
            from .capabilities import launches_dangerous

            mode = "dangerous" if launches_dangerous(adapter, arguments) else "safe"
            return sessions_main(
                ["--resume", current.key, "--launch-tool", wanted, "--launch-mode", mode]
            )
        print(f"sessions: restarting {current.title!r}…", file=sys.stderr)
        resume = adapter.resume_args(
            session_id=current.session_id,
            source=current.source,
            resume_id=current.resume_id,
            parent_id=current.parent_id,
            native=True,
        )
        command = [executable, *reusable, *resume]
        from .app import strip_extended_prefix

        if not attach:
            cwd = strip_extended_prefix(current.cwd) or cwd
        seeded = current


NEW_EXAMPLES = """\
examples:
  ses project list                         see project handles and their folders
  ses new project inference                register the current folder as a project
  ses new claude --project lego            new Claude session in lego's folder (lego-ses-N)
  ses new claude-deepseek -p lego --role wrk   Claude Code worker on DeepSeek via OpenRouter
  ses new claude-glm -p lego --role wrk        Claude Code worker on the Z.ai GLM Coding Plan
  ses new codex -p lego --role wrk         new Codex worker (lego-wrk-N)
  ses new claude -p lego -d "pricing research"   with a description shown in lists
  ses new opencode -p inference --role wrk --model openrouter/qwen/qwen4-35b-a3b
  ses new grok -p lego -- --permission-mode bypassPermissions
  ses project add lego --directory C:\\projects\\lego   register a folder first

Without --project the session starts in the current folder and joins the one
project that owns it (a new Git repository gets its own); otherwise it is
Unfiled. A project with several folders starts in the one holding the current
folder, else its first. Native options go after --.
"""


def _variant_names():
    try:
        from .launch_backends import variants

        return list(variants())
    except Exception:
        return []


def main(argv=None):
    raw = list(sys.argv[1:] if argv is None else argv)
    native = []
    if "--" in raw:
        split = raw.index("--")
        raw, native = raw[:split], raw[split + 1 :]
    parser = argparse.ArgumentParser(
        prog="sessions new",
        description=(
            "Start a native session with sesres support, optionally in a project. "
            "Native CLI arguments follow --."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=NEW_EXAMPLES,
    )
    parser.add_argument(
        "tool",
        choices=[
            *(adapter.name for adapter in REGISTRY.adapters() if callable(adapter.current_session)),
            *_variant_names(),
        ],
        help="harness to start; HARNESS-BACKEND (such as claude-deepseek) runs it on another "
        "model provider with that provider's key from DevSecrets",
    )
    parser.add_argument(
        "--project",
        "-p",
        metavar="HANDLE",
        help="start in this project's folder and file the session under it (see ses project list)",
    )
    parser.add_argument(
        "--role",
        choices=("sup", "mgr", "wrk", "rch", "researcher", "ses"),
        help="team role in the session handle, such as rch for lego-rch-2 (default: ses)",
    )
    parser.add_argument(
        "--number",
        type=int,
        metavar="N",
        help="handle number to claim, such as 5 for lego-wrk-5 (default: the next free one)",
    )
    parser.add_argument(
        "--description",
        "-d",
        metavar="TEXT",
        help="what the session is for; shown beside its handle in session lists",
    )
    parser.add_argument(
        "--model",
        metavar="MODEL",
        help="select the model for the new session (OpenCode uses PROVIDER/MODEL[#VARIANT])",
    )
    parser.add_argument(
        "--allow-client-repo",
        action="store_true",
        help="allow a backend in a client repository (contracting); only with Andrew's approval",
    )
    parser.add_argument(
        "--supervisor",
        metavar="HANDLE",
        help="select the live project supervisor for a sandboxed Qwen4 worker",
    )
    parser.add_argument(
        "--ensure",
        action="store_true",
        help="allow the sandboxed Qwen4 relay to start capacity with approval",
    )
    parser.add_argument(
        "--base-ref", metavar="REF", help="Qwen4 worker Git base (default: origin/main)"
    )
    parser.add_argument(
        "--sandbox-env", metavar="NAME", help="Qwen4 worker sandbox tools environment"
    )
    args = parser.parse_args(raw)
    global _assignment, _number, _description, _backend
    try:
        if args.role and not args.project:
            raise ValueError("--role needs --project.")
        if args.number is not None and (not args.project or args.number < 1):
            raise ValueError("--number needs --project and a number of 1 or more.")
        if args.model is not None and (not args.model or any(c.isspace() for c in args.model)):
            raise ValueError("--model needs a model identifier without spaces.")
        _number = args.number
        if args.description is not None and not args.description.strip():
            raise ValueError("--description needs some text.")
        _description = args.description.strip() if args.description else None
        from .launch_backends import split

        args.tool, backend_name = split(args.tool)
        sandbox_worker = backend_name == "qwen4" and args.project and args.role == "wrk"
        worker_options = (args.ensure, args.supervisor, args.base_ref, args.sandbox_env)
        if (
            any(option is not None and option is not False for option in worker_options)
            and not sandbox_worker
        ):
            raise ValueError(
                "--ensure, --supervisor, --base-ref, and --sandbox-env require a sandboxed Qwen4 project worker."
            )
        if args.project:
            from .handles import HandleStore
            from .handles_cli import find_project, project_folder_for

            project = find_project(HandleStore(), args.project)
            if sandbox_worker:
                from . import qwen4_worker

                if native or args.model not in (None, "qwen4") or args.allow_client_repo:
                    raise ValueError(
                        "Sandboxed Qwen4 workers use the relay's fixed launch settings."
                    )
                _assignment = (str(project["handle"]), args.role, set())
                _backend = None
                return qwen4_worker.run(
                    args.tool,
                    project,
                    _interactive_executable(REGISTRY.get(args.tool)),
                    supervisor=args.supervisor,
                    ensure=args.ensure,
                    base_ref=args.base_ref,
                    sandbox_env=args.sandbox_env,
                )
            directory = project_folder_for(project, os.getcwd())
            if not directory:
                raise ValueError(
                    f"Project {project['handle']} has no folder to start in; choose another "
                    f"project or add one: ses project add {project['handle']} --directory PATH"
                )
            _assignment = (str(project["handle"]), args.role, set())
            if directory.startswith("\\\\"):
                # WSL and network folders are not reliable Windows working
                # directories; start here and file the session explicitly.
                print(
                    f"sessions: starting in this folder for {project['handle']} "
                    f"(its folder {directory} is a WSL or network path)",
                    file=sys.stderr,
                )
            else:
                if not directory or not os.path.isdir(directory):
                    raise ValueError(
                        f"Project {project['handle']}'s folder {directory!r} does not exist."
                    )
                os.chdir(directory)
                print(f"sessions: starting in {project['handle']} ({directory})", file=sys.stderr)
        options = {"model": args.model} if args.model is not None else {}
        if backend_name:
            from . import launch_backends

            if args.model is None and any(
                arg in ("--model", "-m") or arg.startswith("--model=") for arg in native
            ):
                raise ValueError(
                    f"With {args.tool}-{backend_name}, choose the model with --model before --."
                )
            _backend = launch_backends.prepare(
                args.tool,
                backend_name,
                model=args.model,
                cwd=os.getcwd(),
                allow_client=args.allow_client_repo,
            )
            title = launch_backends.spec_for(args.tool, backend_name)["title"]
            _description = f"[{launch_backends.tag(_backend)}] {_description or title}"
            options = {"backend": _backend}
            print(f"sessions: running on {title} ({_backend['model']})", file=sys.stderr)
        return run(args.tool, native, **options)
    except (OSError, ValueError) as error:
        print(f"sessions: {error}", file=sys.stderr)
        return 2
