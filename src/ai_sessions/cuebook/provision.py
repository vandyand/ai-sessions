"""Create (or adopt) a project's Cuebook space, its keys and its plan root.

Every step can be rerun: the space id and admin key are stored in the vault the moment
the space exists, and a later run reuses whatever entries are already there, so a
failure part-way never creates a second space.
"""

from __future__ import annotations

import os
import time
from contextlib import contextmanager

from . import binding, client, vault

TENANT_KEY = "CUEBOOK_SELF_TENANT_KEY"
WRITER = {"kind": "worker", "name": "ai-sessions-agents"}
SES = {"kind": "app", "name": "ai-sessions"}
SES_PREFIX = "ses/"


@contextmanager
def _lock(name: str, wait: float = 90.0):
    folder = binding.folder()
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"provision-{name}.lock"
    deadline = time.time() + wait
    while True:
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            try:
                if time.time() - path.stat().st_mtime > 300:  # a crashed run's lock
                    path.unlink()
                    continue
            except OSError:
                continue
            if time.time() > deadline:
                raise TimeoutError(f"another process is setting up {name}'s Cuebook space")
            time.sleep(0.5)
    try:
        yield
    finally:
        os.close(fd)
        try:
            path.unlink()
        except OSError:
            pass


def _seed_plan(key: str, space: str, plan: str, title: str) -> None:
    node = {
        "type": "Action",
        "id": plan,
        "schema": "cue.plan@1",
        "data": {
            "title": title,
            "note": "The project's plan. Steps are cue.task@1 nodes under it (partOf); "
            "take one with <step>/take, record it with <step>/done. Session and queue "
            "events are under ses/.",
        },
    }
    try:
        client.write_node(key, space, node, strict=True)
    except client.CuebookError as error:
        if error.status != 409:  # 409: it is there already
            raise


def _finish(project: dict, stem: str) -> dict:
    space_id = vault.secret_name(stem, "SPACE_ID")
    admin = vault.secret_name(stem, "SPACE_KEY")
    writer = vault.secret_name(stem, "WRITER_KEY")
    ses = vault.secret_name(stem, "SES_KEY")
    have = vault.get_many([space_id, TENANT_KEY, writer, ses])
    space, tenant = have[space_id], have[TENANT_KEY]
    if writer not in have:
        issued = client.issue_key(tenant, space, WRITER, ["read", "write"])
        vault.put(writer, issued["key"])
    if ses not in have:
        issued = client.issue_key(tenant, space, SES, ["read", "write"], {"write": [SES_PREFIX]})
        vault.put(ses, issued["key"])
    plan = f"{project['handle']}/plan"
    _seed_plan(tenant, space, plan, f"{project['handle']} plan")
    return binding.bind(project, space_id=space_id, admin=admin, writer=writer, ses=ses, plan=plan)


def ensure(project: dict, create: bool = True) -> dict | None:
    """The project's binding, creating its space when it has none (and ``create``)."""
    from ..handles_cli import is_scratch_project

    record = binding.binding_for(project)
    if record is not None:
        return record
    if project.get("unfiled") or is_scratch_project(project):
        return None
    handle = project["handle"]
    with _lock(handle):
        record = binding.binding_for(project)
        if record is not None:
            return record
        space_id = vault.secret_name(handle, "SPACE_ID")
        if not vault.has(space_id):
            if not create:
                return None
            made = client.create_space(vault.get(TENANT_KEY), f"ses project {handle}")
            vault.put(space_id, made["space"])
            vault.put(vault.secret_name(handle, "SPACE_KEY"), made["key"])
        return _finish(project, handle)


def bind_existing(project: dict, stem: str) -> dict:
    """Bind the project to a space whose id is already in the vault (LAB, LEGO)."""
    if not vault.has(vault.secret_name(stem, "SPACE_ID")):
        raise SystemExit(f"no vault entry {vault.secret_name(stem, 'SPACE_ID')}")
    with _lock(project["handle"]):
        return _finish(project, stem)


def provision_quietly(handle: str) -> str:
    """One line for `ses project add`: the space it got, or why not (never raises)."""
    if not binding.enabled():
        return "Cuebook space: automatic creation is off (AI_SESSIONS_CUEBOOK=0)."
    try:
        project = binding.project_named(handle)
        record = ensure(project) if project else None
    except Exception as exc:  # noqa: BLE001 - the project exists either way
        return f"Cuebook space not created yet ({exc}); it is retried when a session starts there."
    if record is None:
        return "No Cuebook space (temporary folder)."
    return f"Cuebook space ready: plan {record['plan']} (ses cuebook status)."
