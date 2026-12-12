"""Use OpenCode's tool-free generation endpoint for Desk synthesis."""

from __future__ import annotations

import base64
import http.client
import json
import os
import queue
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from .desk_observer import _check_stop
from .messaging_opencode import launch_server
from .opencode import native_executable

DEFAULT_MODEL = "openrouter/qwen/qwen4-35b-a3b"
OPENROUTER_PACKAGE = "@opencode/ai/providers/openrouter"
OPENROUTER_URL = "https://openrouter.ai/api/v1"
MAX_OUTPUT_TOKENS = 4096
MODEL_LIST_BYTES = 4 * 1024 * 1024
MODEL_START_SECONDS = 15
PROCESS_PASSTHROUGH = (
    "APPDATA",
    "COMSPEC",
    "HOME",
    "HTTPS_PROXY",
    "HTTP_PROXY",
    "LOCALAPPDATA",
    "NO_PROXY",
    "OPENROUTER_API_KEY",
    "PATH",
    "PATHEXT",
    "SSL_CERT_DIR",
    "SSL_CERT_FILE",
    "SYSTEMDRIVE",
    "SYSTEMROOT",
    "TEMP",
    "TMP",
    "TMPDIR",
    "USERPROFILE",
    "WINDIR",
)


def _request(endpoint, password, path, payload, *, deadline, stop, max_bytes):
    """Bound the loopback response and let stopping the observer close the server."""
    result = queue.Queue(maxsize=1)
    port = urlsplit(endpoint).port
    auth = base64.b64encode(f"opencode:{password}".encode()).decode()

    def exchange():
        connection = http.client.HTTPConnection(
            "127.0.0.1", port, timeout=max(0.01, deadline - time.monotonic())
        )
        try:
            connection.request(
                "GET" if payload is None else "POST",
                path,
                body=None if payload is None else json.dumps(payload).encode(),
                headers={"Authorization": f"Basic {auth}", "Content-Type": "application/json"},
            )
            with connection.getresponse() as response:
                if response.status != 200:
                    raise RuntimeError(f"OpenCode generation API returned HTTP {response.status}")
                raw = response.read(max_bytes + 1)
                if len(raw) > max_bytes:
                    raise ValueError("OpenCode generation API response exceeded byte limit")
            value = json.loads(raw)
            if not isinstance(value, dict):
                raise ValueError("OpenCode generation API did not return an object")
            result.put(value)
        except (OSError, http.client.HTTPException, RuntimeError, ValueError) as error:
            result.put(error)
        finally:
            connection.close()

    _check_stop(stop)
    threading.Thread(target=exchange, daemon=True).start()
    while True:
        _check_stop(stop)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError("OpenCode Desk inference timed out")
        try:
            value = result.get(timeout=min(0.1, remaining))
        except queue.Empty:
            continue
        if isinstance(value, Exception):
            raise value
        return value


def _setup(root, model_id, schema):
    global_config = root / "config" / "opencode"
    global_config.mkdir(parents=True)
    overlay = {
        "max_tokens": MAX_OUTPUT_TOKENS,
        "reasoning": {"enabled": False},
        "provider": {"require_parameters": True},
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "desk_response", "strict": True, "schema": schema},
        },
    }
    model = {
        "name": model_id,
        "package": OPENROUTER_PACKAGE,
        "modelID": model_id,
        "settings": {"baseURL": OPENROUTER_URL},
        "body": overlay,
    }
    config = {
        "update": "disable",
        "share": "disabled",
        "automations": False,
        "policies": [
            {"action": action, "resource": "*", "effect": "deny"}
            for action in ("plugin.use", "mcp.use")
        ],
        "providers": {
            "openrouter": {
                "package": OPENROUTER_PACKAGE,
                "env": ["OPENROUTER_API_KEY"],
                "settings": {"baseURL": OPENROUTER_URL},
                "models": {model_id: model},
            },
        },
    }
    (global_config / "opencode.json").write_text(json.dumps(config), encoding="utf-8")
    env = {name: os.environ[name] for name in PROCESS_PASSTHROUGH if name in os.environ}
    env.update(
        {
            f"XDG_{name.upper()}_HOME": str(root / name)
            for name in ("cache", "config", "data", "state")
        }
    )
    env.update(
        OPENCODE_DB=":memory:",
        OPENCODE_CONFIG_PROJECT_DISABLE="1",
        OPENCODE_DISABLE_CLAUDE_CODE="1",
        OPENCODE_DISABLE_MODELS_FETCH="1",
    )
    return global_config, env, model


def _wait_for_model(endpoint, password, directory, model, deadline, stop):
    # The stateless API resolves models at the global location, not at the
    # process cwd. A cold location may return an empty catalog on its first read.
    deadline = min(deadline, time.monotonic() + MODEL_START_SECONDS)
    path = "/api/model?" + urlencode({"location[directory]": str(directory)})
    while time.monotonic() < deadline:
        models = _request(
            endpoint, password, path, None, deadline=deadline, stop=stop, max_bytes=MODEL_LIST_BYTES
        ).get("data", [])
        if not isinstance(models, list):
            raise ValueError("OpenCode model catalog did not return a list")
        for row in models:
            if (
                isinstance(row, dict)
                and row.get("providerID") == "openrouter"
                and row.get("id") == model["modelID"]
                and row.get("enabled")
            ):
                if all(row.get(key) == expected for key, expected in model.items()):
                    return
                raise ValueError(
                    "OpenCode model configuration did not match the isolated Desk settings"
                )
        time.sleep(0.1)
    raise RuntimeError("OpenCode Desk model was unavailable in the isolated server")


def _generate(executable, prompt, stop, *, model_id, schema, deadline, max_output_bytes):
    with tempfile.TemporaryDirectory(prefix="ais-desk-opencode-") as scratch:
        directory, env, expected = _setup(Path(scratch), model_id, schema)
        _check_stop(stop)
        with launch_server(executable, scratch, env) as (endpoint, password, _, _):
            _wait_for_model(endpoint, password, directory, expected, deadline, stop)
            answer = _request(
                endpoint,
                password,
                "/api/experimental/generate/text",
                {"prompt": prompt, "model": {"providerID": "openrouter", "id": model_id}},
                deadline=deadline,
                stop=stop,
                max_bytes=6 * max_output_bytes + 4096,
            )
    value = answer.get("data")
    text = value.get("text") if isinstance(value, dict) else None
    if not isinstance(text, str) or len(text.encode()) > max_output_bytes:
        raise ValueError("OpenCode Desk output is missing or exceeds the output budget")
    if not isinstance(json.loads(text), dict):
        raise ValueError("OpenCode Desk output must be a JSON object")
    return text


def run(prompt, stop, *, model, schema, system, timeout, max_output_bytes, project_reader=None):
    if not os.environ.get("OPENROUTER_API_KEY"):
        raise ValueError(
            "OpenCode Desk inference requires OPENROUTER_API_KEY in the process environment"
        )
    provider, _, model_id = model.partition("/")
    if provider != "openrouter" or not model_id or "#" in model_id:
        raise ValueError("OpenCode Desk inference requires an openrouter/PROVIDER/MODEL name")
    deadline = time.monotonic() + timeout
    executable = native_executable()
    if project_reader is not None:
        from .opencode_project_context import collect

        payload = json.loads(prompt.removeprefix(system + "\n"))

        def plan(planning_prompt, plan_schema):
            return _generate(
                executable,
                planning_prompt,
                stop,
                model_id=model_id,
                schema=plan_schema,
                deadline=deadline,
                max_output_bytes=8192,
            )

        excerpts = collect(
            project_reader,
            json.dumps(payload, ensure_ascii=False),
            plan,
            lambda: _check_stop(stop),
            explicit_question=payload["question"],
        )
        payload["evidence"].extend(excerpts)
        prompt = (
            system
            + "\nThe supplied code excerpts are the results of the read-only project lookup. "
            "Use their citation IDs when relevant. No further tool calls are available. "
            "Set question_for_agent to null when the supplied excerpts answer the question.\n"
            + json.dumps(payload, ensure_ascii=False)
        )
    elif system and not prompt.startswith(system + "\n"):
        prompt = system + "\n" + prompt
    return _generate(
        executable,
        prompt,
        stop,
        model_id=model_id,
        schema=schema,
        deadline=deadline,
        max_output_bytes=max_output_bytes,
    )
