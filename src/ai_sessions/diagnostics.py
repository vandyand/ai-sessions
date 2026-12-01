"""Load failures that are worth telling the user about.

A provider store that cannot be read is not the same thing as a provider
with no sessions, but both used to render as an empty list: a locked or
unreadable database silently became "you have no Codex sessions", and the
one detail that would have explained it was discarded.

Loaders record what went wrong here and each interface decides how to show
it -- stderr for the command line, the status line for the browser.
"""

from __future__ import annotations

import os
import sys
import time
from contextlib import contextmanager

_TRACE_START = time.monotonic()
_WARNINGS: list[str] = []


def trace_event(message: str) -> None:
    if os.environ.get("AI_SESSIONS_TRACE") != "1":
        return
    print(
        f"sessions trace +{time.monotonic() - _TRACE_START:.3f}s {message}",
        file=sys.stderr,
        flush=True,
    )


def _windows_token_flags() -> str:
    if os.name != "nt":
        return "token=not-windows"
    try:
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        security = ctypes.WinDLL("advapi32", use_last_error=True)
        kernel.GetCurrentProcess.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        security.OpenProcessToken.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.HANDLE),
        ]
        security.GetTokenInformation.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        security.IsTokenRestricted.argtypes = [wintypes.HANDLE]
        token = wintypes.HANDLE()
        if not security.OpenProcessToken(kernel.GetCurrentProcess(), 8, ctypes.byref(token)):
            return f"token_error={ctypes.get_last_error()}"
        try:
            flags = [f"restricted={int(bool(security.IsTokenRestricted(token)))}"]
            for name, kind in (("appcontainer", 29), ("elevated", 20)):
                value, size = wintypes.DWORD(), wintypes.DWORD()
                if security.GetTokenInformation(
                    token, kind, ctypes.byref(value), 4, ctypes.byref(size)
                ):
                    flags.append(f"{name}={value.value}")
                else:
                    flags.append(f"{name}_error={ctypes.get_last_error()}")
            return " ".join(flags)
        finally:
            kernel.CloseHandle(token)
    except (AttributeError, OSError, ValueError):
        return "token=unavailable"


def trace_context(package_path: str) -> None:
    if os.environ.get("AI_SESSIONS_TRACE") != "1":
        return
    import hashlib

    from .registry import REGISTRY

    override_names = (
        "AI_SESSIONS_CACHE_DIR",
        "AI_SESSIONS_STATE_FILE",
        "AI_SESSIONS_CONFIG_FILE",
        "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
    ) + tuple(
        f"{name.upper()}_{suffix}" for name in REGISTRY.names() for suffix in ("HOME", "CONFIG_DIR")
    )
    overrides = (
        ",".join(
            f"{name}:{hashlib.sha256(os.path.normcase(os.path.abspath(os.environ[name])).encode('utf-8', errors='replace')).hexdigest()[:12]}"
            for name in override_names
            if os.environ.get(name)
        )
        or "none"
    )
    trace_event(
        f"context pid={os.getpid()} launcher={sys.argv[0]!r} python={sys.executable!r} "
        f"package={package_path!r} cwd={os.getcwd()!r} "
        f"stdin_tty={sys.stdin.isatty()} stdout_tty={sys.stdout.isatty()} "
        f"stderr_tty={sys.stderr.isatty()} wt_session={'present' if os.environ.get('WT_SESSION') else 'absent'} "
        f"overrides={overrides} {_windows_token_flags()}"
    )


@contextmanager
def trace_stage(name: str):
    if os.environ.get("AI_SESSIONS_TRACE") != "1":
        yield
        return
    started = time.monotonic()
    trace_event(f"start {name}")
    try:
        yield
    except BaseException as error:
        code = (
            f" errno={error.errno}"
            if isinstance(error, OSError) and error.errno is not None
            else ""
        )
        if isinstance(error, OSError) and getattr(error, "winerror", None) is not None:
            code += f" winerror={error.winerror}"
        if isinstance(getattr(error, "sqlite_errorcode", None), int):
            code += f" sqlite_errorcode={error.sqlite_errorcode}"
        trace_event(
            f"end {name} error={type(error).__name__}{code} duration={time.monotonic() - started:.3f}s"
        )
        raise
    else:
        trace_event(f"end {name} ok duration={time.monotonic() - started:.3f}s")


def clear_warnings() -> None:
    """Start a fresh load; called before sessions are gathered."""
    _WARNINGS.clear()


def record_warning(message: str) -> None:
    """Note a failure, keeping the first of each distinct kind."""
    if message not in _WARNINGS:
        _WARNINGS.append(message)


def warnings() -> list[str]:
    return list(_WARNINGS)
