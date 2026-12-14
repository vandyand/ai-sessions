"""Deliver to the private v2 server owned by a managed OpenCode launcher."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import queue
import re
import secrets
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from multiprocessing.connection import Client, Listener
from pathlib import Path
from urllib.parse import urlsplit

from ..messaging import store
from ..opencode_loop import PromptLoop

PAYLOAD_LIMIT = 128 * 1024
WAKE_REQUEST_SECONDS = 18


def prompt_id(message_id):
    return "msg_" + hashlib.sha256(message_id.encode()).hexdigest()[:26]


class Owner:
    def __init__(self, url, password, session_id, listener, process):
        self.url = url
        self.password = password
        self.session_id = session_id
        self.listener = listener
        self.process = process
        self.loop = PromptLoop(self.submit, self.busy)

    def _request(self, suffix, data=None):
        import http.client

        url = urlsplit(self.url)
        auth = base64.b64encode(f"opencode:{self.password}".encode()).decode()
        connection = http.client.HTTPConnection(url.hostname, url.port, timeout=5)
        try:
            connection.request(
                "POST" if data is not None else "GET",
                f"/api/session/{urllib.parse.quote(self.session_id, safe='')}{suffix}",
                body=json.dumps(data, ensure_ascii=False).encode() if data is not None else None,
                headers={"Authorization": f"Basic {auth}", "Content-Type": "application/json"},
            )
            with connection.getresponse() as response:
                return response.status, response.read(65536)
        finally:
            connection.close()

    def busy(self):
        status, body = self._request("")
        if status != 200:
            raise ValueError("OpenCode turn state is unavailable")
        times = json.loads(body)["data"]["time"]
        return (times.get("busy") or 0) > (times.get("idle") or 0)

    def submit(self, text, message_id):
        if not isinstance(text, str) or not text.strip() or not isinstance(message_id, str):
            return {"status": "rejected", "reason": "Invalid OpenCode prompt"}
        native_id = prompt_id(message_id)
        try:
            status, _ = self._request(
                "/prompt", {"id": native_id, "text": text, "delivery": "queue"}
            )
        except OSError:
            return {"status": "uncertain", "reason": "OpenCode did not confirm prompt admission"}
        if not 200 <= status < 300:
            return {"status": "rejected", "reason": f"OpenCode rejected the prompt ({status})"}
        return {"status": "accepted", "transport": "opencode-v2", "turn_id": native_id}

    def wake_request(self, action, text, message_id, deadline=None):
        if action not in {"observe", "start"}:
            return {"status": "unavailable"}
        try:
            status, body = self._request("")
            if status != 200:
                return {"status": "unavailable"}
            session = json.loads(body)["data"]
            times = session["time"]
            if session.get("revert") or (times.get("busy") or 0) > (times.get("idle") or 0):
                return {"status": "busy"}
            status, body = self._request("/inbox")
            if status != 200:
                return {"status": "unavailable"}
            if json.loads(body)["data"] != []:
                return {"status": "busy"}
        except (AttributeError, KeyError, OSError, TypeError, ValueError):
            return {"status": "unavailable"}
        if action == "observe":
            return {"status": "idle"}
        if type(deadline) not in (float, int) or not time.monotonic() < deadline:
            return {"status": "unavailable"}
        return self.submit(text, message_id)

    def serve(self):
        while True:
            try:
                connection = self.listener.accept()
            except (OSError, ValueError):
                return
            with connection:
                try:
                    if connection.poll(3):
                        data = json.loads(connection.recv_bytes(PAYLOAD_LIMIT))
                        if data.get("session_id") == self.session_id:
                            if "loop" in data:
                                try:
                                    result = self.loop.command(
                                        data["loop"], data.get("interval"), data.get("text")
                                    )
                                except ValueError as error:
                                    result = {"reason": str(error)}
                            elif "wake" in data:
                                result = self.wake_request(
                                    data["wake"],
                                    data.get("text"),
                                    data.get("message_id"),
                                    data.get("deadline"),
                                )
                            else:
                                result = self.submit(data.get("text"), data.get("message_id"))
                            connection.send_bytes(json.dumps(result).encode())
                except (AttributeError, EOFError, OSError, ValueError):
                    continue

    def register(self, ref, cwd, pid, started):
        from ..platforms.windows import process_started
        from ..references import native_key

        row = {
            "tool": "opencode",
            "session_id": ref.session_id,
            "cwd": cwd,
            "pid": pid,
            "started": started,
            "home": native_key("opencode", ref.session_id).home,
            "storage": ref.storage,
            "generation": f"{pid}:{started}",
            "address": self.listener.address,
            "owner_pid": self.process.pid,
            "owner_started": process_started(self.process.pid),
        }
        store.save_receiver(row)
        return row


def send(receiver, text, message_id, sender):
    del sender
    return _exchange(receiver, {"message_id": message_id, "text": text})


def loop_command(receiver, action, interval=None, message=None):
    return _exchange(receiver, {"loop": action, "interval": interval, "text": message})


def wake_request(receiver, action, text=None, message_id=None):
    deadline = time.monotonic() + WAKE_REQUEST_SECONDS
    return _exchange(
        receiver,
        {"wake": action, "text": text, "message_id": message_id, "deadline": deadline},
        deadline=deadline,
    )


def supports_loop(receiver):
    return receiver.get("tool") == "opencode"


def _exchange(receiver, content, *, deadline=None):
    address = receiver.get("address", "")
    if os.name == "nt":
        valid = isinstance(address, str) and re.fullmatch(
            r"\\\\\.\\pipe\\ais-opencode-[0-9a-f]{32}", address
        )
    else:
        valid = isinstance(address, str) and Path(address).name == "ais-opencode.sock"
    if not valid or not store.is_live(receiver):
        return {"status": "unavailable", "reason": "Managed OpenCode receiver is unavailable"}
    payload = json.dumps(
        {"session_id": receiver["session_id"], **content},
        ensure_ascii=False,
    ).encode()
    if len(payload) > PAYLOAD_LIMIT:
        return {"status": "rejected", "reason": "OpenCode prompt exceeds the message limit"}
    try:
        with Client(address) as connection:
            connection.send_bytes(payload)
            wait = 8 if deadline is None else max(0, deadline - time.monotonic())
            if connection.poll(wait):
                return json.loads(connection.recv_bytes(4096))
    except (EOFError, OSError, ValueError):
        pass
    return {"status": "uncertain", "reason": "Managed OpenCode receiver did not confirm admission"}


def _read_ready(process, ready):
    with process.stdout:
        ready.put(process.stdout.readline(4096))
        for _ in process.stdout:
            pass


@contextmanager
def launch_server(executable, cwd, environment):
    """Yield the endpoint, password, process, and environment for a private server."""
    password = secrets.token_urlsafe(32)
    env = dict(environment if environment is not None else os.environ, OPENCODE_PASSWORD=password)
    with subprocess.Popen(
        [executable, "serve", "--stdio", "--hostname", "127.0.0.1", "--port", "0"],
        cwd=cwd,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ) as process:
        ready = queue.Queue()
        threading.Thread(target=_read_ready, args=(process, ready), daemon=True).start()
        try:
            try:
                endpoint = json.loads(ready.get(timeout=15))["url"]
            except (KeyError, queue.Empty, json.JSONDecodeError) as error:
                raise ValueError("OpenCode private server did not report readiness") from error
            url = urlsplit(endpoint)
            if url.scheme != "http" or url.hostname != "127.0.0.1" or not url.port:
                raise ValueError("OpenCode did not bind its private IPv4 loopback server")
            yield endpoint.rstrip("/"), password, process, env
        finally:
            process.stdin.close()  # Native --stdio lease ends on EOF.
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=3)


@contextmanager
def launch_owner(executable, session_id, cwd, environment):
    owner_env = dict(
        environment if environment is not None else os.environ, OPENCODE_SESSION_ID=session_id
    )
    with launch_server(executable, cwd, owner_env) as (endpoint, password, process, env):
        with tempfile.TemporaryDirectory(prefix="ais-opencode-") as temp:
            address = (
                rf"\\.\pipe\ais-opencode-{secrets.token_hex(16)}"
                if os.name == "nt"
                else str(Path(temp) / "ais-opencode.sock")
            )
            with Listener(address) as listener:
                owner = Owner(endpoint, password, session_id, listener, process)
                threading.Thread(target=owner.serve, daemon=True).start()
                try:
                    yield owner, env
                finally:
                    owner.loop.stop()
