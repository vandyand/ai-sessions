from pathlib import Path
from types import SimpleNamespace

import pytest

from ai_sessions.harnesses import messaging_rpc


def test_explicit_rpc_executable_is_used_when_path_is_missing(tmp_path, monkeypatch):
    executable = tmp_path / "codex.exe"
    executable.write_bytes(b"fixture")
    monkeypatch.setenv("AI_SESSIONS_CODEX_RPC_EXECUTABLE", str(executable))
    monkeypatch.setattr(messaging_rpc.shutil, "which", lambda name: None)
    assert messaging_rpc.native_executable() == str(executable)


def test_invalid_explicit_rpc_executable_fails_closed(monkeypatch):
    monkeypatch.setenv("AI_SESSIONS_CODEX_RPC_EXECUTABLE", "relative-codex")
    monkeypatch.setattr(messaging_rpc.shutil, "which", lambda name: "/another/codex")
    with pytest.raises(OSError):
        messaging_rpc.native_executable()


def test_posix_user_local_bin_fallback(tmp_path, monkeypatch):
    monkeypatch.delenv("AI_SESSIONS_CODEX_RPC_EXECUTABLE", raising=False)
    monkeypatch.setattr(messaging_rpc, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(messaging_rpc.shutil, "which", lambda name: None)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    binary = tmp_path / ".local" / "bin" / "codex"
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"fixture")
    monkeypatch.setattr(messaging_rpc.os, "access", lambda path, mode: True)
    assert messaging_rpc.native_executable() == str(binary)


def test_discovers_latest_compatible_managed_codex_release(tmp_path, monkeypatch):
    monkeypatch.delenv("AI_SESSIONS_CODEX_RPC_EXECUTABLE", raising=False)
    monkeypatch.delenv("APPDATA", raising=False)
    monkeypatch.setattr(messaging_rpc, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(messaging_rpc.shutil, "which", lambda name: None)
    monkeypatch.setattr(messaging_rpc, "codex_home", lambda: tmp_path)
    monkeypatch.setattr(messaging_rpc.platform, "machine", lambda: "AMD64")
    releases = tmp_path / "packages" / "app-server-daemon" / "releases"
    for name in ("0.9.0-x86_64-pc-windows-msvc", "0.172.0-x86_64-pc-windows-msvc"):
        binary = releases / name / "bin" / "codex.exe"
        binary.parent.mkdir(parents=True)
        binary.write_bytes(b"fixture")
    other_arch = releases / "99.0.0-aarch64-pc-windows-msvc" / "bin" / "codex.exe"
    other_arch.parent.mkdir(parents=True)
    other_arch.write_bytes(b"fixture")
    assert messaging_rpc.native_executable() == str(binary)
