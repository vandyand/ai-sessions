"""`ses cuebook mcp`: a stdio MCP server that forwards to the project's Cuebook space.

Claude Code, Codex, and OpenCode start it from their user config (``ses cuebook install``). It
finds the project from ``--project`` or its working folder, reads the project's space
token itself (DevSecrets on this PC; ``CUEBOOK_TOKEN`` in its environment on other
machines), and forwards each JSON-RPC message to Cuebook's streamable-HTTP endpoint.
The agent never sees the key. Outside a bound project it serves no tools.
"""

from __future__ import annotations

import json
import os
import sys
import threading
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from . import binding

PROTOCOL = "2025-06-18"
TIMEOUT = 120


class Upstream:
    def __init__(self, url: str, token: str, opener=urlopen):
        self.url, self.token, self.opener = url, token, opener
        self.session = ""
        self.version = ""
        self.init_message = None
        self.lock = threading.Lock()

    def _post(self, message: dict) -> list[dict]:
        headers = {
            "Authorization": "Bearer " + self.token,
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "User-Agent": binding.USER_AGENT,
        }
        if self.session:
            headers["Mcp-Session-Id"] = self.session
        if self.version:
            headers["MCP-Protocol-Version"] = self.version
        request = Request(self.url, data=json.dumps(message).encode(), headers=headers)
        with self.opener(request, timeout=TIMEOUT) as response:
            session = response.headers.get("Mcp-Session-Id")
            if session:
                self.session = session
            kind = (response.headers.get("Content-Type") or "").split(";")[0].strip()
            body = response.read().decode("utf-8", "replace")
        if not body.strip():
            return []
        if kind == "text/event-stream":
            out, data = [], []
            for line in body.splitlines() + [""]:
                if line.startswith("data:"):
                    data.append(line[5:].lstrip())
                elif not line and data:
                    out.append(json.loads("\n".join(data)))
                    data = []
            return out
        parsed = json.loads(body)
        return parsed if isinstance(parsed, list) else [parsed]

    def send(self, message: dict) -> list[dict]:
        if message.get("method") == "initialize":
            self.init_message = message
            self.session = ""
            replies = self._post(message)
            for reply in replies:
                version = (reply.get("result") or {}).get("protocolVersion")
                if version:
                    self.version = version
            return replies
        try:
            return self._post(message)
        except HTTPError as error:
            if error.code != 404 or not self.session or self.init_message is None:
                raise
        # The server forgot our session (a deploy, an idle timeout): start a new one.
        with self.lock:
            self.session = ""
            self._post(self.init_message)
            self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return self._post(message)


def _error(message_id, text: str, code: int = -32000) -> dict:
    return {"jsonrpc": "2.0", "id": message_id, "error": {"code": code, "message": text}}


class Offline:
    """Answers for a folder with no Cuebook space: a valid server with no tools."""

    def __init__(self, why: str):
        self.why = why

    def send(self, message: dict) -> list[dict]:
        method, message_id = message.get("method"), message.get("id")
        if message_id is None:
            return []
        if method == "initialize":
            requested = (message.get("params") or {}).get("protocolVersion") or PROTOCOL
            return [
                {
                    "jsonrpc": "2.0",
                    "id": message_id,
                    "result": {
                        "protocolVersion": requested,
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "cuebook (not connected)", "version": "0"},
                        "instructions": self.why,
                    },
                }
            ]
        if method in ("tools/list", "prompts/list", "resources/list"):
            key = method.split("/")[0]
            return [{"jsonrpc": "2.0", "id": message_id, "result": {key: []}}]
        if method == "ping":
            return [{"jsonrpc": "2.0", "id": message_id, "result": {}}]
        return [_error(message_id, self.why, -32601)]


def connect(project_name: str = "", cwd: str = "") -> Upstream | Offline:
    """The upstream for this project, provisioning its space first when it has none."""
    from . import provision, vault

    token = os.environ.get("CUEBOOK_TOKEN", "")
    if token:  # a remote machine: the dispatcher passed this job's token
        return Upstream(binding.MCP, token)
    project = (
        binding.project_named(project_name)
        if project_name
        else binding.project_for_folder(cwd or os.getcwd())
    )
    if project is None:
        return Offline("This folder is in no ses project, so it has no Cuebook space.")
    record = binding.binding_for(project)
    if record is None:
        try:
            record = provision.ensure(project, create=binding.enabled())
        except Exception as exc:  # noqa: BLE001 - say why, serve no tools
            return Offline(f"Cuebook space for {project['handle']} unavailable: {exc}")
        if record is None:
            return Offline(f"Project {project['handle']} has no Cuebook space.")
    try:
        values = vault.get_many([record["writer"], record["space_id"]])
        token = values[record["writer"]] + "." + values[record["space_id"]]
    except (vault.VaultError, KeyError) as exc:
        return Offline(f"Cuebook key for {project['handle']} unavailable: {exc}")
    return Upstream(binding.MCP, token)


def serve(upstream, stdin=None, stdout=None) -> int:
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    write_lock = threading.Lock()
    threads = []

    def emit(messages):
        with write_lock:
            for message in messages:
                stdout.write(json.dumps(message) + "\n")
            stdout.flush()

    def handle(message):
        message_id = message.get("id")
        try:
            emit(upstream.send(message))
        except HTTPError as error:
            if message_id is not None:
                emit([_error(message_id, f"Cuebook answered HTTP {error.code}")])
        except (URLError, OSError, ValueError) as error:
            if message_id is not None:
                emit([_error(message_id, f"Cuebook is unreachable: {error}")])

    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if not isinstance(message, dict):
            continue
        if message.get("method") == "initialize":
            handle(message)  # everything after needs its session id
            continue
        thread = threading.Thread(target=handle, args=(message,), daemon=True)
        thread.start()
        threads.append(thread)
        threads = [t for t in threads if t.is_alive()]
    for thread in threads:
        thread.join(timeout=TIMEOUT)
    return 0


def main(project: str = "") -> int:
    return serve(connect(project))
