"""Prepare and attach the private native client for an OpenCode session."""

from __future__ import annotations

import os
from pathlib import Path

from .opencode import is_v2_session as can_resume
from .opencode import local_session as resolve_local

__all__ = ("LOCAL_ARGS", "attach", "can_resume", "prepare_initial", "resolve_local")

LOCAL_ARGS = ("--standalone",)
LOCAL_SERVER_REQUIRED = "Managed OpenCode sessions require the local server and database."


def prepare_initial(adapter, executable, arguments, before_separator, specs, cwd, *, model=None):
    from ..new_session import _commands, _from_ref, _option_groups, _positionals
    from . import opencode

    groups = list(_option_groups(before_separator, specs))
    if any(key in {"-h", "--help", "-v", "--version"} for key, _ in groups):
        return [executable, *arguments], None
    positional = _positionals(arguments, specs)
    if positional and positional[0] in _commands(executable):
        if model is not None:
            raise ValueError("Use --model after the native subcommand if it accepts a model.")
        return [executable, *arguments], None
    if "--standalone" not in specs:
        raise ValueError("Managed OpenCode sessions require OpenCode 2.")
    if len(positional) > 1:
        raise ValueError(
            "OpenCode accepts one starting directory. Use --prompt for an initial message."
        )
    directory = str((Path(cwd) / positional[0]).resolve()) if positional else cwd
    ref = None
    selectors = []
    options = []
    for key, tokens in groups:
        if key == "--server":
            raise ValueError(LOCAL_SERVER_REQUIRED)
        if key in {"--session", "-s"}:
            token = tokens[0]
            value = tokens[1] if len(tokens) == 2 else token[len(key) :].removeprefix("=")
            if not value:
                raise ValueError("OpenCode --session needs a native conversation ID.")
            selectors.append(value)
        elif key in {"--continue", "-c"}:
            selectors.append("")
        elif key in {"--model", "-m"} and model is not None:
            raise ValueError("Choose one --model option.")
        elif key != "--standalone":
            options.extend(tokens)
    if len(selectors) > 1:
        raise ValueError("Choose exactly one OpenCode session selector.")
    if selectors:
        if model is not None:
            raise ValueError("--model is for new OpenCode sessions. Use /models after resuming.")
        ref = opencode.local_session(selectors[0], directory)
        if selectors[0] and ref is None:
            raise ValueError("OpenCode session was not found in the local database.")
    if ref is None:
        ref = opencode.create_session(cwd=directory, name="", model=model)
    return [
        executable,
        "--standalone",
        "--session",
        ref.session_id,
        *options,
        *([directory] if positional else []),
    ], _from_ref(adapter, ref, directory)


def _standalone_index(executable, argv):
    options = argv[1:]
    keys = {token.split("=", 1)[0] for token in options}
    if "--server" not in keys:
        if options[:1] == ["--standalone"]:
            return 1
        if "--standalone" not in keys:
            return None

    from ..new_session import _option_groups, _specs

    standalone = None
    cursor = 1
    for key, tokens in _option_groups(options, _specs(executable, "--session")):
        index = argv.index(tokens[0], cursor)
        if key == "--server":
            raise ValueError(LOCAL_SERVER_REQUIRED)
        if key == "--standalone" and standalone is None:
            standalone = index
        cursor = index + len(tokens)
    return standalone


def attach(executable, session, cwd, argv, env, resources, *, supervisor_directory=None):
    from ..handles import HandleStore
    from ..messaging import install
    from ..references import native_key
    from ..team_policy import team_rule, team_session
    from . import messaging_opencode
    from .rule_arguments import opencode_extension_environment

    standalone = _standalone_index(executable, argv)
    messaging = bool(install.settings().get("enabled"))
    supervisor = bool(os.environ.get("AI_SESSIONS_SUPERVISOR"))
    role = session.session_role
    if not role:
        key = native_key(session.tool, session.session_id)
        role = HandleStore().metadata_for([key]).get(key, {}).get("session_role", "")
    team = team_session(role)
    env = env.copy()
    env.pop("AI_SESSIONS_OPENCODE_TEAM_SESSION", None)
    env.pop("AI_SESSIONS_OPENCODE_TEAM_RULE", None)
    env.pop("AI_SESSIONS_OPENCODE_SUPERVISOR_DIRECTORY", None)
    if supervisor and supervisor_directory is not None:
        env["AI_SESSIONS_OPENCODE_SUPERVISOR_DIRECTORY"] = str(supervisor_directory.resolve())
    if team:
        env["AI_SESSIONS_OPENCODE_TEAM_SESSION"] = session.session_id
        env["AI_SESSIONS_OPENCODE_TEAM_RULE"] = team_rule()
    if messaging or supervisor or team:
        env = opencode_extension_environment(env, session.session_id, supervisor=supervisor)
    if not messaging:
        if standalone is None:
            argv = [argv[0], *LOCAL_ARGS, *argv[1:]]
        return argv, env, None
    owner, env = resources.enter_context(
        messaging_opencode.launch_owner(executable, session.session_id, session.cwd or cwd, env)
    )
    argv = argv.copy()
    if standalone is None:
        argv[1:1] = ["--server", owner.url]
    else:
        argv[standalone : standalone + 1] = ["--server", owner.url]

    def register(process, started, resources):
        row = owner.register(session, session.cwd or cwd, process.pid, started)
        resources.callback(messaging_opencode.store.remove_receiver, row)

    return argv, env, register
