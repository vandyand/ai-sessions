"""Separate, bounded nonsecret receiver and delivery records."""

from __future__ import annotations

import hashlib
import os
import time
from contextlib import contextmanager
from pathlib import Path

from .. import fastjson
from ..paths import APP_CONFIG_DIR, env_path

ROOT = env_path("AI_SESSIONS_MESSAGING_DIR", APP_CONFIG_DIR / "messaging")
RECEIVER_FIELDS = frozenset(
    "tool session_id name cwd pid started home storage address vault_name generation registered owner_pid owner_started".split()
)
RECEIPT_FIELDS = frozenset(
    "message_id status reason sender recipient created transport turn_id reply_to acknowledged_by".split()
)
MAX_RECEIPTS = 1000
MAX_AGE = 7 * 86400


class ReceiverNotFound(ValueError):
    """No receiver or durable reference matched; fresh discovery may be attempted."""


def unregistered_reason(reference: str) -> str:
    return (
        f"Known session {reference!r} is unavailable: no verified messaging receiver is registered "
        "in that native home. Run `ses messaging register --json` inside that session, then retry."
    )


def _path(kind: str, identity: str) -> Path:
    return ROOT / kind / (hashlib.sha256(identity.encode()).hexdigest() + ".json")


@contextmanager
def locked():
    ROOT.mkdir(parents=True, exist_ok=True)
    with (ROOT / ".lock").open("a+b") as handle:
        # Region locks work beyond EOF. Initializing a byte before locking can
        # write into another owner's mandatory Windows lock during first use.
        handle.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle, fcntl.LOCK_UN)


def identity(row: dict) -> str:
    return f"{row['tool']}:{row['session_id']}"


def endpoint_id(row: dict) -> str:
    home = row.get("home")
    if not home:
        return identity(row)
    suffix = hashlib.sha256(os.path.normcase(str(Path(home).resolve())).encode()).hexdigest()[:10]
    return identity(row) + "@" + suffix


def _read(path: Path) -> dict:
    try:
        data = fastjson.read(path)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_receiver(row: dict) -> None:
    data = {k: v for k, v in row.items() if k in RECEIVER_FIELDS}
    data["registered"] = time.time()
    with locked():
        path = _path("receivers", identity(data))
        old = _read(path)
        if old and old.get("generation") != data.get("generation") and is_live(old):
            raise ValueError("another live receiver already owns this session ID")
        fastjson.write_atomic(path, data)


def remove_receiver(row: dict) -> bool:
    with locked():
        path = _path("receivers", identity(row))
        if _read(path).get("generation") != row.get("generation"):
            return False
        path.unlink(missing_ok=True)
        return True


def is_live(row: dict) -> bool:
    try:
        import psutil

        process = psutil.Process(int(row["pid"]))
        if not (process.is_running() and abs(process.create_time() - float(row["started"])) < 0.01):
            return False
        if "owner_pid" not in row and "owner_started" not in row:
            return True
        owner = psutil.Process(int(row["owner_pid"]))
        return (
            owner.is_running()
            and abs(owner.create_time() - float(row["owner_started"])) < 0.01
            and owner.status() != psutil.STATUS_ZOMBIE
        )
    except (KeyError, ValueError, TypeError, psutil.Error):
        return False


def receivers() -> list[dict]:
    return [r for p in (ROOT / "receivers").glob("*.json") if (r := _read(p)) and is_live(r)]


def stale_receivers() -> list[dict]:
    return [r for p in (ROOT / "receivers").glob("*.json") if (r := _read(p)) and not is_live(r)]


def resolve(target: str, rows: list[dict], *, slugs=None) -> dict:
    def slug_matches(row: dict) -> bool:
        slug = row.get("slug")
        if not slug:
            return False
        slug_row = {**row, "session_id": slug}
        return target.casefold() in (
            slug.casefold(),
            identity(slug_row).casefold(),
            endpoint_id(slug_row).casefold(),
        )

    exact = [
        r
        for r in rows
        if target in (endpoint_id(r), identity(r), str(r.get("session_id", ""))) or slug_matches(r)
    ]
    if slugs is not None:
        from ..references import guard_reference, native_key

        owner = guard_reference(
            target,
            [native_key(row["tool"], row["session_id"], row.get("home")) for row in exact],
            slugs,
        )
        if owner is not None:
            matches = [
                row
                for row in rows
                if native_key(row["tool"], row["session_id"], row.get("home")) == owner
            ]
            if len(matches) != 1:
                if not matches:
                    raise ValueError(unregistered_reason(target))
                raise ValueError(f"receiver {target!r} is unavailable or ambiguous in this home")
            return matches[0]
    if not exact:
        from ..handles import HandleStore
        from ..references import native_key

        handles = HandleStore(slugs.path if slugs is not None else None)
        if handles.claimed(target):
            key = handles.current_key(target)
            matches = [
                row
                for row in rows
                if native_key(row["tool"], row["session_id"], row.get("home")) == key
            ]
            if len(matches) != 1:
                if not matches:
                    raise ValueError(unregistered_reason(target))
                raise ValueError(
                    f"session handle {target!r} is unavailable or ambiguous; use messaging status"
                )
            return matches[0]
    matches = exact or [r for r in rows if target == r.get("name")]
    if len(matches) > 1:
        raise ValueError(
            f"ambiguous receiver {target!r}; use the qualified address from messaging status"
        )
    if not matches:
        raise ReceiverNotFound(f"receiver {target!r} is unavailable; no receiver reference matched")
    return matches[0]


def save_receipt(row: dict) -> None:
    data = {k: v for k, v in row.items() if k in RECEIPT_FIELDS}
    data.setdefault("created", time.time())
    with locked():
        target = _path("receipts", str(data["message_id"]))
        previous = _read(target)
        if previous.get("status") == "acknowledged":
            data.update(
                status="acknowledged",
                acknowledged_by=previous.get("acknowledged_by"),
                reason=previous.get("reason", "Correlated reply submitted"),
            )
        fastjson.write_atomic(target, data)
        paths = sorted(
            (ROOT / "receipts").glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True
        )
        cutoff = time.time() - MAX_AGE
        for i, path in enumerate(paths):
            if i >= MAX_RECEIPTS or path.stat().st_mtime < cutoff:
                path.unlink(missing_ok=True)


def receipt(message_id: str) -> dict:
    return _read(_path("receipts", message_id))


def acknowledge(message_id: str, sender: dict, reply_id: str) -> None:
    with locked():
        path = _path("receipts", message_id)
        row = _read(path)
        if row and row.get("recipient") == sender:
            row.update(
                status="acknowledged", acknowledged_by=reply_id, reason="Correlated reply submitted"
            )
            fastjson.write_atomic(path, row)


def queue_cleanup(row: dict) -> None:
    data = {k: v for k, v in row.items() if k in RECEIVER_FIELDS}
    with locked():
        path = _path("cleanup", identity(data) + ":" + data["generation"])
        if not path.exists():
            fastjson.write_atomic(path, data)


def secure_register(row: dict, put) -> bool:
    """Serialize intent, vault creation, and publication against cleanup."""
    data = {k: v for k, v in row.items() if k in RECEIVER_FIELDS}
    data["registered"] = time.time()
    with locked():
        target = _path("receivers", identity(data))
        old = _read(target)
        if old and old.get("generation") != data.get("generation") and is_live(old):
            raise ValueError("another live receiver already owns this session ID")
        intent = _path("cleanup", identity(data) + ":" + data["generation"])
        fastjson.write_atomic(intent, data)
        if put().get("status") != "ok":
            return False
        fastjson.write_atomic(target, data)
        intent.unlink(missing_ok=True)
        return True


def clear_cleanup(row: dict) -> None:
    with locked():
        _path("cleanup", identity(row) + ":" + row["generation"]).unlink(missing_ok=True)


def cleanup_pending(tool: str, forget) -> None:
    if forget is None:
        return
    for row in stale_receivers():
        if row.get("tool") == tool:
            queue_cleanup(row)
    with locked():
        candidates = sorted((ROOT / "cleanup").glob("*.json"), key=lambda p: p.stat().st_mtime)
        # Explicit stamps past the newest entry: "now" can equal untouched entries'
        # stamps on coarse clocks, which would stop the rotation.
        newest = max((p.stat().st_mtime for p in candidates), default=0.0)
        attempts = 0
        for path in candidates:
            row = _read(path)
            if not row or row.get("tool") != tool:
                continue
            target = _path("receivers", identity(row))
            current = _read(target)
            if current.get("generation") == row.get("generation") and is_live(current):
                path.unlink(missing_ok=True)
                continue
            if attempts >= 4:
                break
            attempts += 1
            if forget(row).get("status") == "ok":
                if current.get("generation") == row.get("generation"):
                    target.unlink(missing_ok=True)
                path.unlink(missing_ok=True)
            else:
                # Oldest-first rotation prevents one locked/missing entry from
                # starving later cleanup records forever.
                stamp = max(newest, time.time()) + attempts
                os.utime(path, (stamp, stamp))
