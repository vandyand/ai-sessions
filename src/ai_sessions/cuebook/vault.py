"""Read and store Cuebook keys in the DevSecrets vault without exposing them.

Values travel only through a hidden pwsh child's stdin/stdout, never argv, files or
this process's environment. ``AI_SESSIONS_CUEBOOK_FAKE_VAULT=PATH`` (tests) keeps
them in a JSON file instead.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

NAME = re.compile(r"[A-Z][A-Z0-9_]{1,127}")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_PROFILE = '$ErrorActionPreference="Stop"; . "$HOME\\.config\\powershell\\profile.ps1"; Unlock-DevSecrets *> $null; '
_GET = _PROFILE + (
    "$v = Get-Secret -Name $env:AISQ_VAULT_NAME -Vault DevSecrets -AsPlainText; [Console]::Out.Write($v)"
)
_SET = _PROFILE + (
    'if (Get-SecretInfo -Vault DevSecrets -Name $env:AISQ_VAULT_NAME) { [Console]::Out.Write("exists"); exit 0 }; '
    "$v = [Console]::In.ReadToEnd(); "
    "Set-Secret -Name $env:AISQ_VAULT_NAME -Secret $v -Vault DevSecrets; "
    "$check = Get-Secret -Name $env:AISQ_VAULT_NAME -Vault DevSecrets -AsPlainText; "
    'if ($check -ne $v) { exit 3 }; [Console]::Out.Write("ok")'
)
_HAS = _PROFILE + (
    "if (Get-SecretInfo -Vault DevSecrets -Name $env:AISQ_VAULT_NAME) "
    '{ [Console]::Out.Write("yes") } else { [Console]::Out.Write("no") }'
)


class VaultError(RuntimeError):
    pass


def secret_name(project: str, part: str) -> str:
    """CUEBOOK_SELF_<PROJECT>_<PART>, e.g. CUEBOOK_SELF_SC2_SPACE_ID."""
    stem = re.sub(r"[^A-Z0-9]+", "_", project.upper()).strip("_")
    name = f"CUEBOOK_SELF_{stem}_{part}"
    if not NAME.fullmatch(name):
        raise VaultError(f"cannot name a vault entry for project {project!r}")
    return name


def _fake() -> Path | None:
    value = os.environ.get("AI_SESSIONS_CUEBOOK_FAKE_VAULT")
    return Path(value) if value else None


def _fake_read(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _pwsh(script: str, name: str, stdin: str = "") -> str:
    if not all(NAME.fullmatch(part) for part in name.split(",")):
        raise VaultError("bad vault name")
    if sys.platform != "win32":
        raise VaultError("the DevSecrets vault is only on the Windows PC")
    env = dict(os.environ, AISQ_VAULT_NAME=name)
    try:
        result = subprocess.run(
            ["pwsh", "-NoProfile", "-NonInteractive", "-Command", script],
            input=stdin.encode("utf-8"),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=30,
            creationflags=NO_WINDOW,
            check=True,
        )
        return result.stdout.decode("utf-8")
    except (OSError, subprocess.SubprocessError, UnicodeError):
        raise VaultError(f"vault entry {name} is unavailable") from None


def get(name: str) -> str:
    fake = _fake()
    if fake is not None:
        value = _fake_read(fake).get(name, "")
    else:
        value = _pwsh(_GET, name)
    if not value:
        raise VaultError(f"vault entry {name} is missing")
    return value


_MANY = _PROFILE + (
    "$out = @{}; foreach ($n in ($env:AISQ_VAULT_NAME -split ',')) { "
    "if (Get-SecretInfo -Vault DevSecrets -Name $n) "
    "{ $out[$n] = Get-Secret -Name $n -Vault DevSecrets -AsPlainText } }; "
    "[Console]::Out.Write(($out | ConvertTo-Json -Compress))"
)


def get_many(names: list[str]) -> dict:
    """The entries that exist among ``names``, in one vault unlock."""
    fake = _fake()
    if fake is not None:
        data = _fake_read(fake)
        return {name: data[name] for name in names if name in data}
    for name in names:
        if not NAME.fullmatch(name):
            raise VaultError("bad vault name")
    text = _pwsh(_MANY, ",".join(names)) if names else ""
    try:
        values = json.loads(text) if text.strip() else {}
    except ValueError:
        raise VaultError("the vault answer was not readable") from None
    return {k: v for k, v in (values or {}).items() if isinstance(v, str) and v}


def has(name: str) -> bool:
    fake = _fake()
    if fake is not None:
        return name in _fake_read(fake)
    try:
        return _pwsh(_HAS, name) == "yes"
    except VaultError:
        return False


def put(name: str, value: str) -> None:
    """Store a new entry; refuses to overwrite one that exists."""
    if not value or "\n" in value or "\r" in value:
        raise VaultError("refusing to store an empty or multi-line value")
    fake = _fake()
    if fake is not None:
        data = _fake_read(fake)
        if name in data:
            raise VaultError(f"vault entry {name} already exists; not overwriting it")
        data[name] = value
        fake.write_text(json.dumps(data), encoding="utf-8")
        return
    answer = _pwsh(_SET, name, stdin=value)
    if answer == "exists":
        raise VaultError(f"vault entry {name} already exists; not overwriting it")
    if answer != "ok":
        raise VaultError(f"vault entry {name} did not verify after writing")
