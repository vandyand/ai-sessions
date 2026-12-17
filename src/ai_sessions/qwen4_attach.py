"""Attach to a ready endpoint-v2 generation. This client owns only its lease."""

import hashlib
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType, SimpleNamespace

from .launch_backends import BackendError, is_client_folder

# endpoint-v2/endpoint2.py from the relay's ba967e3 commit (LF-normalized).
API_SHA256 = "b57e33e26777923a847479460e62cf03860fba2c1169861cab58020cc16cbead"
TTL = 600
REFUSALS = frozenset(
    "not_ready gateway_down generation_mismatch root_not_allowed root_has_links "
    "root_in_use no_free_slot ledger_write_failed lease_expired lease_revoked "
    "lease_lifetime_cap unknown_lease".split()
)


def _error(code):
    return BackendError(f"Qwen4 attach: {code}")


def _call(api, method, *args, **kwargs):
    try:
        return getattr(api, method)(*args, **kwargs)
    except api.Refused as error:
        reason = getattr(error, "error", None)
        raise _error(
            reason if isinstance(reason, str) and reason in REFUSALS else "relay_refused"
        ) from None
    except Exception:
        raise _error("relay_unavailable") from None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


def _load():
    folder = Path(os.environ.get("AI_SESSIONS_QWEN4_RELAY", ""))
    if not folder.is_absolute():
        raise _error("configure AI_SESSIONS_QWEN4_RELAY with the absolute endpoint-v2 directory")
    try:
        file = folder.resolve(strict=True) / "endpoint2.py"
        source = file.read_bytes().replace(b"\r\n", b"\n")
        if hashlib.sha256(source).hexdigest() != API_SHA256:
            raise _error("relay_revision_mismatch")
        # Load the checked bytes directly. No sys.path changes or relay pycache writes.
        api = ModuleType("_ais_qwen4_endpoint")
        api.__file__ = str(file)
        exec(compile(source, str(file), "exec"), api.__dict__)
        # Use the pinned API's own protocol, but never proxy or redirect its
        # loopback control requests. This override is local to this module instance.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
        api.urllib = SimpleNamespace(
            error=urllib.error,
            request=SimpleNamespace(Request=urllib.request.Request, urlopen=opener.open),
        )
        return api
    except BackendError:
        raise
    except Exception:
        raise _error("relay_unavailable") from None


def approved_root(cwd):
    approved = Path(os.environ.get("AI_SESSIONS_QWEN4_ROOT", ""))
    if not approved.is_absolute():
        raise _error("configure AI_SESSIONS_QWEN4_ROOT with the absolute approved parent directory")
    try:
        root = Path(cwd).resolve(strict=True)
        if (
            not root.is_dir()
            or is_client_folder(root)
            or approved.resolve(strict=True) not in root.parents
        ):
            raise _error("root_not_allowed")
    except OSError:
        raise _error("root_not_allowed") from None
    return root


def _expiry(value):
    if type(value) not in (float, int) or not math.isfinite(value) or value <= time.time():
        raise _error("lease_expired")
    return value


class Lease:
    def __init__(self, api, generation, lease_id, url, token, expires):
        self.api = api
        self.generation = generation
        self.id = lease_id
        self.url = url
        self.token = token
        self.expires = expires
        self.next_renewal = min(time.time() + TTL / 2, expires - 10)

    def refresh(self):
        now = time.time()
        _expiry(self.expires)
        if now < self.next_renewal:
            return
        try:
            result = _call(self.api, "renew", self.id, TTL, generation=self.generation)
        except BackendError as error:
            if str(error) == str(_error("gateway_down")) and now + 5 < self.expires:
                self.next_renewal = now + 5
                return
            raise
        if (
            not isinstance(result, dict)
            or result.get("schema") != 1
            or result.get("generation") != self.generation
            or result.get("lease_id") != self.id
        ):
            raise _error("invalid_renewal")
        if result.get("capped"):
            raise _error("lease_lifetime_cap; restart for a fresh lease")
        self.expires = _expiry(result.get("expires"))
        self.next_renewal = min(time.time() + TTL / 2, self.expires - 10)


@contextmanager
def acquire(cwd):
    root = approved_root(cwd)
    api = _load()
    status = _call(api, "public_status")
    if not isinstance(status, dict) or status.get("schema") != 1:
        raise _error("invalid_status")
    if status.get("state") != "ready" or status.get("health") != "ok":
        raise _error("gateway_down" if status.get("health") == "gateway_down" else "not_ready")
    model = status.get("model")
    if not isinstance(model, dict) or model.get("id") != "qwen4":
        raise _error("unexpected_model")
    generation = status.get("generation")
    if not isinstance(generation, str) or not generation:
        raise _error("invalid_status")
    grant = _call(api, "acquire", str(root), ttl=TTL, label="ai-sessions", generation=generation)
    if not isinstance(grant, tuple) or len(grant) != 2 or not isinstance(grant[0], dict):
        raise _error("invalid_lease")
    meta, token = grant
    lease_id = meta.get("lease_id")
    owned = meta.get("generation") == generation and isinstance(lease_id, str) and lease_id
    try:
        url = meta.get("base_url")
        port = (
            re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})", url or "")
            if isinstance(url, str)
            else None
        )
        if (
            not owned
            or meta.get("schema") != 1
            or meta.get("root") != str(root)
            or meta.get("sandboxed") is not False
            or not port
            or int(port[1]) > 65535
            or not isinstance(token, str)
            or not token
            or not token.isascii()
            or not token.isprintable()
            or any(c.isspace() for c in token)
        ):
            raise _error("invalid_lease")
        yield Lease(api, generation, lease_id, url, token, _expiry(meta.get("expires")))
    finally:
        if owned:
            try:
                _call(api, "release", lease_id, generation=generation)
            except BackendError as error:
                print(
                    f"sessions: could not release the Qwen4 lease ({error}); it expires by TTL.",
                    file=sys.stderr,
                )
