"""Machine definitions: capacity, usable budget and how to reach each machine.

They live in ``machines.json`` under the cloudwork folder. The file is written
with the defaults below the first time it is needed and is the only source
after that, so adding, removing or retuning a machine is a file edit, not a
code change. Each entry::

    "elite": {
      "os": "linux",            # linux or windows
      "cpus": 6,                # logical CPUs
      "mem": "15G",             # RAM (SIZE: 512M, 15G, or a number of MB)
      "gpus": 0, "vram": "0",   # GPU count and memory per machine
      "budget": 0.75,           # share of CPU and RAM queue jobs may hold together
      "ceiling": 0.75,          # most of the machine in use (by anyone) after a job
                                # starts; unset = CEILINGS below, else 0.85
      "hops": ["elite"],        # ssh aliases to chain through; [] = this PC
      "python": "python3",      # interpreter on that machine
      "base": "",               # job folder; "" = the machine's default
      "watchdog": true          # heavy work outside the queue: see jobqueue/watchdog.py.
                                # Unset = on for this PC only. An object sets thresholds:
                                # {"enabled": true, "cap": false, "cpu": 4, "minutes": 5,
                                #  "mem": "8G", "exempt": ["pattern"], "exempt_user": true}
    }

A paid provider has ``"kind": "modal"`` (jobqueue/modal_provider.py: GPU rates in
USD, ``stop_at_usd``, vault ``secrets``) or ``"kind": "colab"``
(jobqueue/colab_provider.py: GPU rates in compute units, ``floor_units``); both take
``max_concurrent`` and ``max_minutes`` and are scheduled only for jobs that opt in or
need a GPU no free machine has. An entry with ``"mode": "manual"`` is listed by
``cloudwork machines`` and never scheduled. Several colab entries are several pools
(one per Google account, chosen by ``"profile"``); ``--where colab`` means any of them.

The top-level key ``"project_caps"`` is not a machine: it caps each project's monthly
spend on paid providers, ``{"sc2": {"colab_units": 200, "usd": 10}}`` (see
``jobqueue/providers.py``).

``hops`` of ``["elite", "hetzner-1"]`` runs ``ssh elite ssh hetzner-1 ...``,
for a host reachable only through another one. ``"ssh": [...]`` instead gives
the whole command prefix verbatim.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from ..cloudwork import store as cloud_store
from .scheduler import Machine

# The ceiling when machines.json sets none: this PC and the VPSs may run nearly full;
# the EliteDesk and ProDesk are a subcontractor's desktops, so they keep a quarter free.
CEILINGS = {"local": 0.9, "elite": 0.75, "pro": 0.75, "hetzner-1": 0.85, "hetzner-2": 0.85}
DEFAULT_CEILING = 0.85

SIZE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([kmgt]?)i?b?\s*$", re.I)

DEFAULTS: dict[str, dict] = {
    "local": {
        "os": "windows" if os.name == "nt" else "linux",
        "cpus": 32,
        "mem": "64G",
        "gpus": 1,
        "vram": "11G",
        "budget": 0.5,
        "hops": [],
        "python": "",
        "watchdog": {"enabled": True, "cap": False},
        "note": "this PC (RTX 2080 Ti); half budget because interactive sessions run here",
    },
    "elite": {
        "os": "linux",
        "cpus": 6,
        "mem": "15G",
        "budget": 0.75,
        "hops": ["elite"],
        "python": "python3",
        "note": "EliteDesk, Ubuntu 24.04; a subcontractor uses it, so jobs run headless",
    },
    "pro": {
        "os": "windows",
        "cpus": 6,
        "mem": "32G",
        "budget": 0.75,
        "hops": ["pro"],
        "python": "python",
        "note": "ProDesk, Windows; a subcontractor uses it, so jobs run with no window",
    },
    "hetzner-2": {
        "os": "linux",
        "cpus": 8,
        "mem": "15G",
        "budget": 0.75,
        "hops": ["hetzner-2"],
        "python": "python3",
        "note": "Hetzner VPS running production services; jobs only as aisq-* units",
    },
    "hetzner-1": {
        "os": "linux",
        "cpus": 2,
        "mem": "3.7G",
        "budget": 0.75,
        "hops": ["elite", "hetzner-1"],
        "python": "python3",
        "note": "small Hetzner VPS, reached through the EliteDesk; usually nearly full",
    },
}

for _name, _entry in DEFAULTS.items():
    _entry["ceiling"] = CEILINGS[_name]


def parse_size(value) -> float:
    """MB from 512M / 4G / 1.5GB / 2048 (a bare number is MB)."""
    if isinstance(value, (int, float)):
        return float(value)
    match = SIZE.match(str(value or "0"))
    if not match:
        raise ValueError(f"not a size: {value!r} (use 512M or 4G)")
    number, unit = float(match[1]), match[2].lower()
    return number * {"": 1, "k": 1 / 1024, "m": 1, "g": 1024, "t": 1024 * 1024}[unit]


def format_mb(mb: float | None) -> str:
    if mb is None:
        return "-"
    return f"{mb / 1024:.1f}G" if mb >= 1024 else f"{mb:.0f}M"


@dataclass
class Host:
    spec: Machine
    hops: list[str] = field(default_factory=list)
    ssh: list[str] = field(default_factory=list)
    python: str = ""
    base: str = ""
    note: str = ""
    watchdog: object = None  # machines.json "watchdog": true/false or an object; None = unset
    kind: str = "ssh"  # "ssh" (this PC or over SSH), or a paid provider: "modal", "colab"
    entry: dict = field(default_factory=dict)  # the raw machines.json entry

    @property
    def name(self) -> str:
        return self.spec.name

    @property
    def paid(self) -> bool:
        return self.kind in ("modal", "colab")

    @property
    def local(self) -> bool:
        return not self.paid and not self.hops and not self.ssh


def path() -> Path:
    return cloud_store.store_dir() / "machines.json"


def raw() -> dict[str, dict]:
    target = path()
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(DEFAULTS, indent=2) + "\n", encoding="utf-8")
        return json.loads(json.dumps(DEFAULTS))
    return json.loads(target.read_text(encoding="utf-8") or "{}")


# Top-level keys of machines.json that are settings, not machines.
SETTINGS = frozenset({"project_caps"})


def machine_entries() -> dict[str, dict]:
    return {name: entry for name, entry in raw().items() if name not in SETTINGS}


def project_caps() -> dict[str, dict]:
    """{project: {"colab_units": N, "usd": N}} from machines.json; {} when unset."""
    caps = raw().get("project_caps") or {}
    return {str(k): dict(v) for k, v in caps.items() if isinstance(v, dict)}


def manual(entry: dict) -> bool:
    """Listed by `cloudwork machines`, never scheduled ("mode": "manual")."""
    return str(entry.get("mode", "")).lower() == "manual"


def build(name: str, entry: dict) -> Host:
    kind = str(entry.get("kind") or "ssh").lower()
    if kind in ("modal", "colab"):
        from . import providers

        return Host(
            spec=providers.module(kind).machine(name, entry),
            kind=kind,
            note=str(entry.get("note") or ""),
            entry=dict(entry),
        )
    spec = Machine(
        name=name,
        os=str(entry.get("os", "linux")).lower(),
        cpus=float(entry.get("cpus", 1)),
        mem=parse_size(entry.get("mem", 1024)),
        gpus=int(entry.get("gpus", 0) or 0),
        vram=parse_size(entry.get("vram", 0) or 0),
        budget=float(entry.get("budget", 0.75)),
        ceiling=float(entry.get("ceiling") or CEILINGS.get(name, DEFAULT_CEILING)),
    )
    return Host(
        spec=spec,
        hops=list(entry.get("hops") or []),
        ssh=list(entry.get("ssh") or []),
        python=str(entry.get("python") or ""),
        base=str(entry.get("base") or ""),
        note=str(entry.get("note") or ""),
        watchdog=entry.get("watchdog"),
        entry=dict(entry),
    )


def load() -> dict[str, Host]:
    """The schedulable machines (manual entries such as Colab are left out)."""
    return {name: build(name, e) for name, e in machine_entries().items() if not manual(e)}


def manual_entries() -> dict[str, dict]:
    return {name: entry for name, entry in machine_entries().items() if manual(entry)}
