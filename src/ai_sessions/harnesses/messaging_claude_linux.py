"""Linux Claude transport: user keyring credentials and authenticated Unix socket."""

import ctypes
import errno
import json
import os
import re
import socket
import struct

import psutil

_USER_KEYRING = -4
_NAME = re.compile(r"ai-sessions-claude-[0-9a-f]{64}\Z")


def _library():
    lib = ctypes.CDLL("libkeyutils.so.1", use_errno=True)
    lib.add_key.argtypes = [
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_int32,
    ]
    lib.add_key.restype = ctypes.c_int32
    lib.keyctl_search.argtypes = [ctypes.c_int32, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int32]
    lib.keyctl_search.restype = ctypes.c_int32
    lib.keyctl_read.argtypes = [ctypes.c_int32, ctypes.c_void_p, ctypes.c_size_t]
    lib.keyctl_read.restype = ctypes.c_long
    lib.keyctl_unlink.argtypes = [ctypes.c_int32, ctypes.c_int32]
    lib.keyctl_unlink.restype = ctypes.c_long
    return lib


def _search(lib, name):
    key = lib.keyctl_search(_USER_KEYRING, b"user", name.encode(), 0)
    if key < 0:
        raise OSError(ctypes.get_errno(), "keyring search failed")
    return key


def _read(lib, name):
    key = _search(lib, name)
    size = lib.keyctl_read(key, None, 0)
    if size < 0:
        raise OSError(ctypes.get_errno(), "keyring size query failed")
    if size == 0 or size > 65536:
        raise OSError("invalid key size")
    buf = ctypes.create_string_buffer(size)
    if lib.keyctl_read(key, buf, size) != size:
        raise OSError(ctypes.get_errno(), "keyring payload read failed")
    return buf.raw


def execute(request):
    writing = False
    phase = "validation"
    try:
        name = request.get("vault_name")
        if not isinstance(name, str) or not _NAME.fullmatch(name):
            raise ValueError("invalid key name")
        phase = "keyring setup"
        lib = _library()
        operation = request.get("operation")
        if operation == "store":
            token = request["token"].encode("utf-8")
            if not token or len(token) > 65536:
                raise ValueError("invalid token")
            key = lib.add_key(b"user", name.encode(), token, len(token), _USER_KEYRING)
            if key < 0:
                raise OSError("keyring store failed")
            try:
                phase = "keyring verification"
                if _read(lib, name) != token:
                    raise OSError("keyring verification failed")
            except (OSError, ValueError):
                lib.keyctl_unlink(key, _USER_KEYRING)
                raise
            return {"status": "ok"}
        if operation == "remove":
            try:
                key = _search(lib, name)
            except OSError as exc:
                if exc.errno == errno.ENOKEY:
                    return {"status": "ok"}
                raise
            if lib.keyctl_unlink(key, _USER_KEYRING) < 0:
                raise OSError("keyring unlink failed")
            return {"status": "ok"}
        if operation != "send":
            raise ValueError("invalid operation")
        phase = "receiver verification"
        address = request["address"]
        if not isinstance(address, str) or not address.startswith("/") or "\x00" in address:
            raise ValueError("invalid socket")
        pid = int(request["pid"])
        process = psutil.Process(pid)
        if (
            not process.is_running()
            or abs(process.create_time() - float(request["started"])) >= 0.01
        ):
            raise ValueError("stale receiver")
        phase = "socket connection"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(3)
            sock.connect(address)
            phase = "socket peer verification"
            peer_pid, peer_uid, _ = struct.unpack(
                "3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            )
            if peer_pid != pid or peer_uid != os.getuid():
                raise ValueError("socket owner mismatch")
            if abs(psutil.Process(pid).create_time() - float(request["started"])) >= 0.01:
                raise ValueError("stale receiver")
            phase = "keyring lookup"
            token = _read(lib, name).decode("utf-8")
            sender = request.get("sender") or {}
            label = sender.get("name") or sender.get("session_id") or ""
            frames = [
                {"type": "auth", "token": token},
                {
                    "type": "user",
                    "message": {"role": "user", "content": request["text"]},
                    "from": label,
                    "msg_id": request["message_id"],
                },
            ]
            data = "".join(
                json.dumps(frame, ensure_ascii=False, separators=(",", ":")) + "\n"
                for frame in frames
            ).encode("utf-8")
            phase = "message submission"
            writing = True
            sock.sendall(data)
        return {"status": "submitted"}
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        psutil.Error,
        UnicodeError,
    ) as exc:
        code = f", errno {exc.errno}" if isinstance(getattr(exc, "errno", None), int) else ""
        return {
            "status": "uncertain" if writing else "unavailable",
            "reason": f"Linux Claude {phase} failed ({type(exc).__name__}{code}); no automatic retry.",
        }
