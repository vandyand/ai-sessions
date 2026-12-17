"""Run a harness on another model provider: cheap worker sessions.

A harness adapter lists its backends (``launch_backends``: name -> spec) and builds
the environment for one (``backend_environment``). This module loads the backend's
API key from the DevSecrets vault into the launched process's environment only,
never into files, logs, arguments or this process's environment, and remembers
which backend each session runs on so a resume or restart reopens it on the same
backend instead of the user's own subscription.

The remembered record holds the backend name and model, never a secret.
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.request
from pathlib import Path

from .paths import APP_CACHE_DIR, APP_CONFIG_DIR, env_path

RECORDS = env_path("AI_SESSIONS_BACKENDS_FILE", APP_CONFIG_DIR / "launch-backends.json")
MODELS_CACHE = APP_CACHE_DIR / "backend-models.json"
MODELS_MAX_AGE = 24 * 3600
LOW_BALANCE_USD = 5.0
# Client repositories stay on providers Andrew has approved for them.
CLIENT_FOLDERS = ("contracting",)
CHEAP = "deepseek"


class BackendError(ValueError):
    pass


def _adapter(tool):
    from .registry import REGISTRY

    return REGISTRY.get(tool)


def backends(tool) -> dict:
    found = getattr(_adapter(tool), "launch_backends", None)
    return dict(found) if isinstance(found, dict) else {}


def variants() -> dict[str, tuple[str, str]]:
    """Harness names that pick a backend, such as claude-deepseek: name -> (tool, backend)."""
    from .registry import REGISTRY

    found = {}
    for adapter in REGISTRY.adapters():
        for backend in backends(adapter.name):
            found[f"{adapter.name}-{backend}"] = (adapter.name, backend)
    return found


def split(name) -> tuple[str, str | None]:
    """``claude-deepseek`` -> (``claude``, ``deepseek``); a plain harness -> (name, None)."""
    return variants().get(name, (name, None))


def spec_for(tool, name) -> dict:
    found = backends(tool)
    if name not in found:
        names = ", ".join(sorted(found)) or "none"
        raise BackendError(f"{tool} has no backend {name!r} (available: {names}).")
    return found[name]


def tag(record) -> str:
    """A short label for lists: [deepseek-1017], [glm-5.3-flash]."""
    model = record.get("model", "")
    tail = model.rsplit("/", 1)[-1]
    name = record.get("backend", "")
    version = tail.rsplit("-", 1)[-1]
    if tail.startswith(name + "-") and version.isdigit():
        return f"{name}-{version}"
    return tail or name


def is_client_folder(cwd) -> bool:
    parts = {part.lower() for part in Path(cwd).resolve().parts}
    return any(folder in parts for folder in CLIENT_FOLDERS)


def _get_json(url, token=""):
    request = urllib.request.Request(url, headers={"User-Agent": "ai-sessions"})
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(request, timeout=15) as response:
        return json.loads(response.read().decode("utf-8"))


def _listed_models(url) -> set[str] | None:
    """Model IDs the provider lists (cached for a day); None when it cannot be read."""
    try:
        cache = json.loads(MODELS_CACHE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cache = {}
    entry = cache.get(url) or {}
    if entry and time.time() - entry.get("at", 0) < MODELS_MAX_AGE:
        return set(entry.get("ids", []))
    try:
        ids = [model["id"] for model in _get_json(url).get("data", [])]
    except (OSError, ValueError, KeyError, TypeError):
        return set(entry["ids"]) if entry.get("ids") else None
    cache[url] = {"at": time.time(), "ids": ids}
    try:
        MODELS_CACHE.parent.mkdir(parents=True, exist_ok=True)
        MODELS_CACHE.write_text(json.dumps(cache), encoding="utf-8")
    except OSError:
        pass
    return set(ids)


def _balance(url, token) -> float | None:
    try:
        data = _get_json(url, token).get("data", {})
        return float(data["total_credits"]) - float(data["total_usage"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _secret(name) -> str:
    from .cuebook import vault

    try:
        value = vault.get(name)
    except vault.VaultError as error:
        raise BackendError(f"could not read {name} from the DevSecrets vault: {error}") from None
    if not value:
        raise BackendError(f"the DevSecrets vault has no {name}; import it securely first.")
    return value


def environment(tool, record, *, check=True) -> dict[str, str]:
    """The environment additions that run ``tool`` on ``record``'s backend."""
    spec = spec_for(tool, record["backend"])
    if spec.get("attach"):
        raise BackendError(
            "This backend requires the managed launcher; ordinary resume is unavailable."
        )
    model = record.get("model") or spec["model"]
    if check and spec.get("models_url"):
        listed = _listed_models(spec["models_url"])
        if listed is not None and model not in listed:
            raise BackendError(
                f"{spec['title']} no longer lists {model}. Choose another backend "
                "(such as claude-glm) or name a model with --model; nothing was started."
            )
    token = _secret(spec["secret"])
    if check and spec.get("credits_url"):
        left = _balance(spec["credits_url"], token)
        if left is not None and left < LOW_BALANCE_USD:
            print(f"sessions: warning: {spec['title']} balance is ${left:.2f}.", file=sys.stderr)
    build = getattr(_adapter(tool), "backend_environment", None)
    if not callable(build):
        raise BackendError(f"{tool} cannot run on another backend.")
    return build(spec, token, model)


def prepare(tool, name, *, model=None, cwd=None, allow_client=False) -> dict:
    """Validate a new launch on backend ``name``; returns the record to remember."""
    spec = spec_for(tool, name)
    if not spec.get("attach") and not allow_client and is_client_folder(cwd or os.getcwd()):
        raise BackendError(
            "This folder is a client repository; cheap backends send code to third-party "
            "providers. Pass --allow-client-repo only if Andrew approved it for this client."
        )
    if spec.get("attach"):
        if model not in (None, spec["model"]):
            raise BackendError("Qwen4 attach uses the relay's pinned model.")
        from .qwen4_attach import approved_root

        approved_root(cwd or os.getcwd())
    return {"backend": name, "model": model or spec["model"]}


def attach_spec(tool, record):
    if record:
        spec = spec_for(tool, record["backend"])
        if spec.get("attach"):
            return spec
    return None


def _load() -> dict:
    try:
        data = json.loads(RECORDS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def remember(tool, session_id, record) -> None:
    from .fastjson import write_atomic

    data = _load()
    data[f"{tool}:{session_id}"] = {
        "backend": record["backend"],
        "model": record["model"],
        "at": time.time(),
    }
    RECORDS.parent.mkdir(parents=True, exist_ok=True)
    write_atomic(RECORDS, data, indent=True)


def recorded(tool, session_id) -> dict | None:
    if not session_id:
        return None
    return _load().get(f"{tool}:{session_id}")


def resume_environment(tool, session_id, env):
    """``env`` (None means this process's) plus the session's backend, if it has one."""
    record = recorded(tool, session_id)
    if record is None:
        return env
    base = dict(os.environ if env is None else env)
    base.update(environment(tool, record))
    print(
        f"sessions: resuming on {spec_for(tool, record['backend'])['title']} ({record['model']}).",
        file=sys.stderr,
    )
    return base
