"""Paid providers: which module answers the runner operations for a paid machine.

Each provider module offers ``call(host, op, payload, timeout)`` (probe, launch,
status, cancel, log), ``follow(host, payload)``, ``job_estimate(entry, job)``,
``quote(...)``, ``gate(entry, running_worst, now, log)``, ``sweep(entry, jobs, now,
log)``, ``settle(entry, now)``, ``summary(name, entry, jobs, fresh)`` and
``machine(name, entry)``.
"""

from __future__ import annotations

KINDS = ("modal", "colab")


def module(kind_or_host):
    kind = getattr(kind_or_host, "kind", kind_or_host)
    if kind == "modal":
        from . import modal_provider

        return modal_provider
    if kind == "colab":
        from . import colab_provider

        return colab_provider
    raise ValueError(f"not a paid provider: {kind}")
