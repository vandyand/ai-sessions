"""Type one peer prompt into a pinned stock Grok 1.0.92 console.

The stock TUI reads that console into its own prompt queue. This module does
not write session files and does not modify the grok executable.
"""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes

from .pin import is_pinned_file

ATTACH_PARENT_PROCESS = 0xFFFFFFFF
KEY_EVENT = 0x0001
VK_RETURN = 0x0D


class _Char(ctypes.Union):
    _fields_ = [("UnicodeChar", wintypes.WCHAR), ("AsciiChar", wintypes.CHAR)]


class _Key(ctypes.Structure):
    _fields_ = [
        ("bKeyDown", wintypes.BOOL),
        ("wRepeatCount", wintypes.WORD),
        ("wVirtualKeyCode", wintypes.WORD),
        ("wVirtualScanCode", wintypes.WORD),
        ("uChar", _Char),
        ("dwControlKeyState", wintypes.DWORD),
    ]


class _Event(ctypes.Union):
    _fields_ = [("KeyEvent", _Key)]


class _Input(ctypes.Structure):
    _fields_ = [("EventType", wintypes.WORD), ("Event", _Event)]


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
        kernel.CloseHandle(handle)


def pinned_process(pid: int) -> bool:
    path = image_path(pid)
    return bool(path) and is_pinned_file(path)


def _typed(text: str) -> str:
    """One composer line. A newline record submits early and drops the rest."""
    return "".join(
        " " if char in "\r\n" else char for char in text if char >= " " or char in "\r\n"
    )


def _records(text: str) -> list[_Input]:
    records: list[_Input] = []

    def add(char: str, vk: int, down: bool) -> None:
        item = _Input()
        item.EventType = KEY_EVENT
        item.Event.KeyEvent.bKeyDown = down
        item.Event.KeyEvent.wRepeatCount = 1
        item.Event.KeyEvent.wVirtualKeyCode = vk
        item.Event.KeyEvent.uChar.UnicodeChar = char
        records.append(item)

    # A console key record holds one UTF-16 unit; send an emoji as its surrogate pair.
    data = text.encode("utf-16-le", "surrogatepass")
    for index in range(0, len(data), 2):
        char = chr(int.from_bytes(data[index : index + 2], "little"))
        add(char, 0, True)
        add(char, 0, False)
    add("\r", VK_RETURN, True)
    add("\r", VK_RETURN, False)
    return records


def _bind(kernel) -> None:
    kernel.FreeConsole.restype = wintypes.BOOL
    kernel.AttachConsole.argtypes = [wintypes.DWORD]
    kernel.AttachConsole.restype = wintypes.BOOL
    kernel.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.WriteConsoleInputW.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_Input),
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel.WriteConsoleInputW.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL


def _reattach_parent(kernel) -> None:
    kernel.FreeConsole()
    kernel.AttachConsole(ATTACH_PARENT_PROCESS)


def enqueue_via_prompt_queue(pid: int, text: str) -> str:
    """Type ``text`` and Enter into ``pid``'s console. Returns a status word.

    ``GetStdHandle(STD_INPUT_HANDLE)`` is not writable on stock 1.0.92.
    ``CONIN$`` after ``AttachConsole`` is the buffer that TUI reads.
    The caller's console is restored on the way out.
    """
    typed = _typed(text)
    if not typed.strip():
        return "unavailable"
    if not pinned_process(pid):
        return "unavailable"
    if sys.platform != "win32":
        return "unavailable"
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    _bind(kernel)
    kernel.FreeConsole()
    if not kernel.AttachConsole(pid):
        _reattach_parent(kernel)
        return "unavailable"
    invalid = wintypes.HANDLE(-1).value
    conin = wintypes.HANDLE(0).value
    try:
        conin = kernel.CreateFileW("CONIN$", 0xC0000000, 3, None, 3, 0, None)
        if not conin or conin == invalid:
            return "unavailable"
        records = _records(typed)
        offset = 0
        step = 32
        while offset < len(records):
            part = records[offset : offset + step]
            array = (_Input * len(part))(*part)
            written = wintypes.DWORD(0)
            ok = kernel.WriteConsoleInputW(conin, array, len(part), ctypes.byref(written))
            if not ok or written.value != len(part):
                return "uncertain" if written.value else "unavailable"
            offset += len(part)
        return "accepted"
    finally:
        if conin and conin != invalid:
            kernel.CloseHandle(conin)
        _reattach_parent(kernel)
