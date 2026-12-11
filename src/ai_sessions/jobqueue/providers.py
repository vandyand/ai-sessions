"""Paid providers: which module answers the runner operations for a paid machine.

Each provider module offers ``call(host, op, payload, timeout)`` (probe, launch,
status, cancel, log), ``follow(host, payload)``, ``job_estimate(entry, job)``,
``quote(...)``, ``gate(entry, running_worst, now, log)``, ``sweep(entry, jobs, now,
log)``, ``settle(entry, now)``, ``summary(name, entry, jobs, fresh)`` and
``machine(name, entry)``.
"""

from __future__ import annotations

import os

KINDS = ("modal", "colab")

# Variables that point a Python at another environment's packages. A caller running
# `cloudwork run` from a project venv, uv run or conda would otherwise hand them to the
# provider CLI's own Python (the colab tool's 3.14), which then imports mismatched
# compiled packages (an rpds ImportError from `colab usage`).
PYTHON_ENV_VARS = frozenset(
    {
        "PYTHONPATH",
        "PYTHONHOME",
        "PYTHONSTARTUP",
        "PYTHONUSERBASE",
        "PYTHONEXECUTABLE",
        "PYTHONSAFEPATH",
        "PYTHONNOUSERSITE",
        "PYTHONPLATLIBDIR",
        "VIRTUAL_ENV",
        "VIRTUAL_ENV_PROMPT",
        "__PYVENV_LAUNCHER__",
    }
)
PYTHON_ENV_PREFIXES = ("UV_", "CONDA_", "PIP_", "PIXI_", "POETRY_")


def tool_env(base: dict | None = None, **extra: str) -> dict:
    """The environment for a provider CLI: ``base`` (os.environ) without the caller's
    Python environment variables, and without PATH entries inside that venv or conda
    prefix, plus ``extra``."""
    base = dict(os.environ if base is None else base)
    prefixes = [
        os.path.normcase(os.path.abspath(base[k]))
        for k in ("VIRTUAL_ENV", "CONDA_PREFIX")
        if base.get(k)
    ]
    env = {
        k: v
        for k, v in base.items()
        if k.upper() not in PYTHON_ENV_VARS and not k.upper().startswith(PYTHON_ENV_PREFIXES)
    }
    path_key = next((k for k in env if k.upper() == "PATH"), None)
    if path_key and prefixes:
        kept = [
            part
            for part in env[path_key].split(os.pathsep)
            if not any(
                os.path.normcase(os.path.abspath(part)).startswith(prefix) for prefix in prefixes
            )
        ]
        env[path_key] = os.pathsep.join(kept)
    env.update(extra)
    return env


def module(kind_or_host):
    kind = getattr(kind_or_host, "kind", kind_or_host)
    if kind == "modal":
        from . import modal_provider

        return modal_provider
    if kind == "colab":
        from . import colab_provider

        return colab_provider
    raise ValueError(f"not a paid provider: {kind}")


# ---------------------------------------------------------------- per-project monthly caps

# machines.json "project_caps": {"sc2": {"colab_units": 200, "usd": 10}}: the key that
# caps each provider kind, in that provider's currency.
CAP_FIELDS = {"colab": "colab_units", "modal": "usd"}


def cap_project(owner_handle: str = "", project: str = "") -> str:
    """The project a job's spend counts against: its owner session's project handle (the
    handle's first part, "sc2" for "sc2-wrk-1"), else the folder it was submitted from."""
    handle = (owner_handle or "").strip()
    if "-" in handle:
        return handle.split("-", 1)[0].lower()
    return (project or handle).strip().lower()


def project_spent(kind: str, project: str, month: str) -> float:
    """This month's spend on a provider kind for a project: ledger actuals, or the
    estimate when the actual is not known yet (running jobs count 0 here)."""
    provider = module(kind)
    return round(
        sum(
            provider.cost_of(row)
            for row in provider.ledger().values()
            if row.get("month") == month
            and cap_project("", str(row.get("project") or "")) == project
        ),
        4,
    )


def cap_gates(hosts, jobs, caps: dict, month: str):
    """{"KIND:PROJECT": Gate} for every capped project with a waiting or running job on a
    provider kind: cap - this month's spend - running jobs' worst cases."""
    from .scheduler import Gate, amount

    out = {}
    kinds = {h.kind: h.spec.currency for h in hosts.values() if getattr(h, "paid", False)}
    projects = {cap_project(j.owner_handle, j.project) for j in jobs}
    for kind, currency in kinds.items():
        field = CAP_FIELDS[kind]
        for project in projects:
            limit = (caps.get(project) or {}).get(field)
            if limit is None:
                continue
            spent = project_spent(kind, project, month)
            running = sum(
                float(j.cost_estimate or 0)
                for j in jobs
                if j.state in ("starting", "running")
                and getattr(hosts.get(j.machine), "kind", "") == kind
                and cap_project(j.owner_handle, j.project) == project
            )
            room = float(limit) - spent - running
            text = (
                f"{project} {kind} cap {amount(float(limit), currency)}/month: used "
                f"{amount(spent, currency)} this month + running up to "
                f"{amount(running, currency)}"
            )
            out[f"{kind}:{project}"] = Gate(round(room, 4), text, currency)
    return out
