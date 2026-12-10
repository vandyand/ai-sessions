import json
import tomllib
from types import SimpleNamespace
from unittest.mock import patch

from ai_sessions import folder_trust
from ai_sessions.harnesses import claude, codex, grok


def test_folders_include_cwd_and_added_dirs(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    found = folder_trust.folders(a, ["claude", f"--add-dir={b}", "--add-dir", str(a), "--x"])
    assert found == [str(a.resolve()), str(b.resolve())]


def test_each_harness_records_trust_once(tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    path = str(work.resolve())

    config = tmp_path / ".claude.json"
    config.write_text(json.dumps({"projects": {"/kept": {"hasTrustDialogAccepted": False}}}))
    with patch.object(claude, "HOME", tmp_path):
        claude.trust_folders([path])
        claude.trust_folders([path])
    projects = json.loads(config.read_text())["projects"]
    assert projects[path.replace("\\", "/")]["hasTrustDialogAccepted"] is True
    assert projects["/kept"]["hasTrustDialogAccepted"] is False

    codex_config = tmp_path / "config.toml"
    codex_config.write_text('model = "x"\n')
    fake = SimpleNamespace(get=lambda name: SimpleNamespace(home=tmp_path))
    with patch.object(codex, "REGISTRY", fake):
        codex.trust_folders([path])
        codex.trust_folders([path.upper()])
    data = tomllib.loads(codex_config.read_text())
    assert data["model"] == "x"
    assert data["projects"] == {path.casefold(): {"trust_level": "trusted"}}

    monkeypatch.setenv("GROK_HOME", str(tmp_path / "grok"))
    grok.trust_folders([path])
    grok.trust_folders([path])
    folders = tomllib.loads((tmp_path / "grok" / "trusted_folders.toml").read_text())["folders"]
    assert list(folders) == [path] and folders[path]["trusted"] is True


def test_disabled_by_env(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_SESSIONS_AUTO_TRUST", "0")
    called = []
    monkeypatch.setattr(folder_trust, "folders", lambda *a: called.append(a) or [])
    folder_trust.trust_launch("claude", tmp_path, [])
    assert called == []
