"""Which Cuebook space belongs to which ses project.

A binding holds vault entry *names* only, never values, keyed by the project's id
(so a project rename keeps it): ``%APPDATA%\\ai-sessions\\cuebook\\bindings.json``::

    {"<project id>": {"project": "sc2", "space_id": "CUEBOOK_SELF_SC2_SPACE_ID",
                      "writer": "CUEBOOK_SELF_SC2_WRITER_KEY", "ses": "CUEBOOK_SELF_SC2_SES_KEY",
                      "admin": "CUEBOOK_SELF_SC2_SPACE_KEY", "plan": "sc2/plan", "at": 1796...}}
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from ..paths import APP_CONFIG_DIR, env_path

API = os.environ.get("AI_SESSIONS_CUEBOOK_API", "https://cue-api.bitwiseartisans.com")
USER_AGENT = "ai-sessions-cuebook/1"  # Cloudflare refuses urllib's default agent
MCP = os.environ.get("AI_SESSIONS_CUEBOOK_MCP", "https://cue-mcp.bitwiseartisans.com/mcp")


def enabled() -> bool:
    """AI_SESSIONS_CUEBOOK=0 turns off creating spaces automatically (tests set it)."""
    return os.environ.get("AI_SESSIONS_CUEBOOK", "1") != "0"


def folder() -> Path:
    return env_path("AI_SESSIONS_CUEBOOK_DIR", APP_CONFIG_DIR / "cuebook")


def _path() -> Path:
    return folder() / "bindings.json"


def load() -> dict:
    try:
        data = json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save(data: dict) -> None:
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(temp, path)


@contextmanager
def editing():
    data = load()
    yield data
    save(data)


def projects() -> list[dict]:
    from ..handles import HandleStore

    try:
        return HandleStore().projects()
    except Exception:
        return []


def project_named(name: str) -> dict | None:
    for project in projects():
        if str(project.get("handle", "")).casefold() == name.casefold():
            return project
    return None


def project_for_folder(cwd: str) -> dict | None:
    """The project whose folder holds ``cwd`` (the deepest folder wins)."""
    here = os.path.normcase(os.path.abspath(cwd))
    from ..desk.store import Store

    desk = Store(readonly=True)
    root = os.path.normcase(os.path.abspath(desk.root))
    if here == root or here.startswith(root.rstrip(os.sep) + os.sep):
        relative = os.path.relpath(here, root)
        name = relative.split(os.sep, 1)[0]
        try:
            record = desk.get(name)
        except (OSError, ValueError, KeyError, sqlite3.Error):
            return None
        project_cwd = record.get("cwd", "")
        if not project_cwd:
            return None
        here = os.path.normcase(os.path.abspath(project_cwd))
        if here == root or here.startswith(root.rstrip(os.sep) + os.sep):
            return None
    best, depth = None, -1
    for project in projects():
        if project.get("unfiled"):
            continue
        for folder_ in project.get("folders") or ():
            if not folder_ or folder_.startswith("<"):
                continue
            root = os.path.normcase(os.path.abspath(folder_))
            if (here == root or here.startswith(root.rstrip(os.sep) + os.sep)) and len(
                root
            ) > depth:
                best, depth = project, len(root)
    return best


def binding_for(project: dict | None) -> dict | None:
    if not project:
        return None
    return load().get(str(project.get("id")))


def bind(project: dict, **names) -> dict:
    record = dict(names, project=project["handle"], at=time.time())
    record.setdefault("plan", f"{project['handle']}/plan")
    with editing() as data:
        data[str(project["id"])] = record
    return record


def unbind(project: dict) -> bool:
    with editing() as data:
        return data.pop(str(project["id"]), None) is not None
