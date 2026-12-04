"""Enqueue one prompt on a pinned stock Grok 1.0.92 process's own queue.

Acceptance is a write into that process's prompt queue. This module does not
type keystrokes and does not write session files.
"""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes

from .pin import is_pinned_file

_QUEUE_EXPORT_MARKERS = ("queue_input", "enqueue_prompt")


def image_path(pid: int) -> str | None:
    if sys.platform != "win32" or pid <= 0:
        return None
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        return None
    try:
        size = wintypes.DWORD(32768)
        buf = ctypes.create_unicode_buffer(size.value)
        kernel.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        kernel.QueryFullProcessImageNameW.restype = wintypes.BOOL
        if not kernel.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return None
        return buf.value
    finally:
        ctypes.WinDLL("kernel32").CloseHandle(handle)


def pinned_process(pid: int) -> bool:
    path = image_path(pid)
    return bool(path) and is_pinned_file(path)


def _export_names(path: str) -> list[str]:
    """Names in the PE export table. Empty when the image has no exports."""
    try:
        data = open(path, "rb").read()
    except OSError:
        return []
    if data[:2] != b"MZ" or len(data) < 0x40:
        return []
    pe = int.from_bytes(data[0x3C:0x40], "little")
    if data[pe : pe + 4] != b"PE\0\0":
        return []
    section_count = int.from_bytes(data[pe + 6 : pe + 8], "little")
    optional_size = int.from_bytes(data[pe + 20 : pe + 22], "little")
    optional = pe + 24
    magic = int.from_bytes(data[optional : optional + 2], "little")
    directory = optional + (112 if magic == 0x20B else 96)
    export_rva = int.from_bytes(data[directory : directory + 4], "little")
    if export_rva == 0:
        return []
    section = optional + optional_size

    def rva_to_off(rva: int) -> int | None:
        for index in range(section_count):
            off = section + index * 40
            virtual = int.from_bytes(data[off + 12 : off + 16], "little")
            raw_size = int.from_bytes(data[off + 16 : off + 20], "little")
            raw = int.from_bytes(data[off + 20 : off + 24], "little")
            span = max(raw_size, int.from_bytes(data[off + 8 : off + 12], "little"))
            if virtual <= rva < virtual + span:
                return raw + (rva - virtual)
        return None

    export_off = rva_to_off(export_rva)
    if export_off is None:
        return []
    name_count = int.from_bytes(data[export_off + 24 : export_off + 28], "little")
    names_rva = int.from_bytes(data[export_off + 32 : export_off + 36], "little")
    names_off = rva_to_off(names_rva)
    if names_off is None:
        return []
    names: list[str] = []
    for index in range(name_count):
        name_rva = int.from_bytes(data[names_off + index * 4 : names_off + index * 4 + 4], "little")
        name_off = rva_to_off(name_rva)
        if name_off is None:
            continue
        end = data.find(b"\0", name_off)
        names.append(data[name_off:end].decode("ascii", "replace"))
    return names


def queue_export(path: str) -> str | None:
    """An exported prompt-queue entry, if this image publishes one."""
    for name in _export_names(path):
        lowered = name.lower()
        if any(marker in lowered for marker in _QUEUE_EXPORT_MARKERS):
            return name
    return None


# queue_input poll in grok 1.0.92 (b06756fd6256). Async state machine, not a callable export.
_QUEUE_INPUT_RVA = 0x2AFF4C0


def enqueue_via_prompt_queue(pid: int, text: str) -> str:
    """Push ``text`` onto ``pid``'s in-process prompt queue.

    Returns ``accepted`` only after that process's own ``pending_inputs`` queue
    has taken the text. Keystrokes are not acceptance. ``queue_input`` at
    ``_QUEUE_INPUT_RVA`` is an async poll whose prompt command owns tokio
    oneshot senders, so there is no layout this function can write. Until that
    call exists, a pinned process is unavailable and nothing is written.
    """
    if _QUEUE_INPUT_RVA == 0 or not text.strip():
        return "unavailable"
    if not pinned_process(pid):
        return "unavailable"
    return "unavailable"
