"""Identity of the stock Grok binary this sidecar is allowed to attach to."""

from __future__ import annotations

import hashlib
from pathlib import Path

# grok 1.0.92 (b06756fd6256). PATH grok.exe is this build too.
# A file named grok.exe with any other hash is the retired pipe fork.
PIN_SHA256 = "060E51F93743B540E59C5CF9C81C0CE7B48B61C263F09235D981A6ABABB1C9D7"
PIN_NAMES = ("grok.exe", "grok-1.0.92.exe", "grok-stable-1.0.92.exe")


def file_sha256(path: str | Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().upper()


def is_pinned_file(path: str | Path) -> bool:
    file = Path(path)
    if not file.is_file():
        return False
    if file.name.lower() not in {name.lower() for name in PIN_NAMES}:
        return False
    try:
        return file_sha256(file) == PIN_SHA256
    except OSError:
        return False
