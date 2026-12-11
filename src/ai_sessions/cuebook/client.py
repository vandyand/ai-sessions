"""Minimal Cuebook REST client (bare keys; the `<key>.<space>` token is MCP-only)."""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

from . import binding


class CuebookError(RuntimeError):
    def __init__(self, status: int, detail: str, body: dict | None = None):
        super().__init__(f"Cuebook HTTP {status}: {detail}")
        self.status, self.detail, self.body = status, detail, body or {}


def now_iso(at: float | None = None) -> str:
    moment = datetime.fromtimestamp(time.time() if at is None else at, tz=timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def request(key: str, method: str, path: str, body=None, opener=None, timeout=30) -> dict:
    headers = {
        "Authorization": "Bearer " + key,
        "Accept": "application/json",
        "User-Agent": binding.USER_AGENT,
    }
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    req = Request(binding.API.rstrip("/") + path, data=data, headers=headers, method=method)
    try:
        with (opener or urlopen)(req, timeout=timeout) as response:
            text = response.read().decode("utf-8")
    except HTTPError as error:
        try:
            problem = json.loads(error.read().decode("utf-8"))
        except (ValueError, OSError):
            problem = {}
        detail = problem.get("detail") or problem.get("title") or str(error.reason)
        raise CuebookError(error.code, detail, problem) from None
    return json.loads(text) if text.strip() else {}


def space_path(space: str, rest: str = "") -> str:
    return "/v1/spaces/" + quote(space, safe="") + rest


def create_space(tenant_key: str, label: str, **kw) -> dict:
    return request(tenant_key, "POST", "/v1/spaces", {"label": label[:256]}, **kw)


def issue_key(key: str, space: str, principal: dict, permissions, prefixes=None, **kw) -> dict:
    body = {"principal": principal, "permissions": list(permissions)}
    if prefixes:
        body["prefixes"] = prefixes
    return request(key, "POST", space_path(space, "/keys"), body, **kw)


def write_node(key: str, space: str, node: dict, strict: bool = True, **kw) -> dict:
    """Write one version; strict creates refuse an id that exists (CuebookError 409)."""
    node = dict(node)
    node.setdefault("t", now_iso())
    path = space_path(space, "/nodes" + ("?strict=true" if strict else ""))
    return request(key, "POST", path, node, **kw)


def write_batch(key: str, space: str, nodes: list[dict], strict: bool = True, **kw) -> dict:
    operations = [
        {"op": "put", "version": dict(node, t=node.get("t") or now_iso()), "strict": strict}
        for node in nodes
    ]
    return request(key, "POST", space_path(space, "/batch"), {"operations": operations}, **kw)


def get_node(key: str, space: str, node_id: str, **kw) -> dict | None:
    try:
        return request(key, "GET", space_path(space, "/nodes/" + node_id), **kw)
    except CuebookError as error:
        if error.status == 404:
            return None
        raise
