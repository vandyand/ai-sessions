"""Pure scheduling: which waiting jobs start now, and when the blocked ones expect to start.

Integer priorities 1-10 (10 highest), first come first served among equals,
with EASY backfill. The first job that cannot start gets a reservation on one
machine at the earliest time enough budget frees up (from the running jobs'
start plus estimated minutes). A later job may start now only if it fits in the
free budget and under the machine's ceiling, and either finishes (by its
estimate) before that reservation or leaves the resources the reservation needs
untouched. Each machine holds at most one reservation.

Two limits per machine. The *budget* caps what queue jobs hold together (the
sum of their reservations, at most budget x capacity). The *ceiling* caps the
machine's total use after a start: load outside the queue + every queue
reservation + the new job <= ceiling x capacity. Other people's work therefore
counts against the ceiling, not the budget, so a machine busy with its owner's
work still takes queue jobs while it has idle cores under the ceiling.

A job past its estimate is not stopped; it is expected to finish "soon": 25%
past its estimate, or a minute from now if that has passed too. A waiting job
gains one priority point for every ``aging_minutes`` it waits, up to 10.

Paid machines (``Machine.paid``: Colab, Modal) take a job only when it opts in
(``--where NAME`` or ``--allow-paid``) or needs a GPU no free machine has (more
VRAM, or a ``--gpu-type`` none of them lists). A busy free GPU never sends work to
a paid one. They come last in ``auto``'s preference (Colab's prepaid units before
Modal's dollars, by ``paid_rank``; among pools of one rank, the one with the most
spend room), hold at most ``max_jobs`` at once, and start a job only while its
worst-case cost fits the spend room the dispatcher passes in (``Gate``) and, when
its project has a monthly cap for that provider, the project's room (``caps``).
``--where colab`` names a provider (``Machine.group``): any of its pools. A pool named
like its provider is pinned alone by its ``alias`` (``--where colab-a``).

Nothing here does I/O: the dispatcher passes in the machines, the jobs and the
measured load, and applies the plan.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, replace

MIN_PRIORITY, MAX_PRIORITY, DEFAULT_PRIORITY = 1, 10, 5
DEFAULT_AGING_MINUTES = 30.0
# Controllers: jobs reserving this little CPU (they mostly wait on a remote machine) may
# start past the measured CPU load and other jobs' reservations, up to LIGHT_SLOTS of them
# per machine. Budget and memory still apply.
LIGHT_CPU = 0.5
LIGHT_SLOTS = 4
# A controller reserving at most this much memory is checked against memory actually free
# under the ceiling (``free_now``), not against other jobs' reservations.
LIGHT_MEM_MB = 1024
OVERDUE_GRACE = 60.0  # seconds
OVERDUE_STRETCH = 1.25
OVERDUE_ALERT = 1.5  # the owner gets one message when a job runs this many times its estimate


@dataclass(frozen=True)
class Res:
    cpu: float = 0.0
    mem: float = 0.0  # MB
    gpu: float = 0.0
    vram: float = 0.0  # MB

    def __add__(self, other: Res) -> Res:
        return Res(
            self.cpu + other.cpu, self.mem + other.mem, self.gpu + other.gpu, self.vram + other.vram
        )

    def __sub__(self, other: Res) -> Res:
        return Res(
            self.cpu - other.cpu, self.mem - other.mem, self.gpu - other.gpu, self.vram - other.vram
        )

    def fits_in(self, room: Res, slack: float = 1e-9) -> bool:
        return (
            self.cpu <= room.cpu + slack
            and self.mem <= room.mem + slack
            and self.gpu <= room.gpu + slack
            and self.vram <= room.vram + slack
        )


@dataclass(frozen=True)
class Machine:
    name: str
    os: str  # "windows" or "linux"
    cpus: float
    mem: float  # MB
    gpus: int = 0
    vram: float = 0.0  # MB
    budget: float = 1.0  # share queue jobs may hold together (their reservations)
    ceiling: float = 1.0  # share the whole machine may use after a start (everyone's load)
    paid: bool = False  # a paid provider: opt-in only, behind a spend gate
    gpu_types: tuple = ()  # GPU types it offers (paid) or has; --gpu-type must be one
    max_jobs: int = 0  # most jobs running at once; 0 = no limit
    max_rate: float = 0.0  # most spend per hour across its running jobs (paid); 0 = no limit
    max_minutes: float = 0.0  # longest --minutes it takes; 0 = no limit
    paid_rank: int = 0  # among paid machines, lower is preferred (prepaid Colab units first)
    currency: str = "usd"  # what its costs and gate are counted in: "usd" or "units"
    group: str = ""  # paid provider kind ("colab", "modal"): --where GROUP means any pool
    alias: str = ""  # another name that pins this machine alone (colab-a: the pool named colab)

    @property
    def usable(self) -> Res:
        # The budget protects CPU and memory; a GPU is either free or not.
        return Res(self.cpus * self.budget, self.mem * self.budget, self.gpus, self.vram)


@dataclass(frozen=True)
class Job:
    id: str
    need: Res
    minutes: float
    priority: int = DEFAULT_PRIORITY
    submitted: float = 0.0
    where: str = "auto"
    os: str = ""
    machine: str = ""  # set for running jobs
    started: float = 0.0  # set for running jobs
    needs: tuple = ()  # capability names: claude, git-push, gpu, ... (jobqueue/capabilities.py)
    gpu_type: str = ""  # a specific GPU type (paid providers name them: T4, A100-40GB, ...)
    allow_paid: bool = False  # --allow-paid: auto may use a paid provider
    max_usd: float = 0.0  # --max-usd: refuse a paid start whose worst case costs more; 0 = none
    project: str = ""  # the owner's project, for per-project caps on paid providers
    avoid: tuple = ()  # paid pools that just failed to allocate this job's GPU


@dataclass(frozen=True)
class Gate:
    """A paid machine's spend room this pass: what may still be spent (USD) and how that
    was worked out, for the waiting reason."""

    room: float
    text: str  # "month-to-date $3.10 (billing ...) + running $1.20, stop at $25"
    currency: str = "usd"  # "usd" or "units" (Colab compute units)
    observed_rate: float | None = None  # account-wide usage, when the provider reports it


def where_matches(where: str, machine: Machine) -> bool:
    """Whether --where WHERE allows the machine: auto, its name, or its provider group."""
    return (
        where in ("", "auto")
        or where == machine.name
        or bool(machine.alias and where == machine.alias)
        or bool(machine.group and where == machine.group)
    )


def pinned_to(where: str, machine: Machine) -> bool:
    """Whether --where names this machine (or its provider group) rather than auto."""
    return where not in ("", "auto") and where_matches(where, machine)


def cap_key(machine: Machine, project: str) -> str:
    return f"{machine.group}:{project}"


def amount(value: float, currency: str = "usd") -> str:
    return f"${value:.2f}" if currency == "usd" else f"{value:.2f} CU"


# Needs a paid provider can meet: its containers get git (the code is cloned on this PC),
# uv and the GPU type asked for; never a signed-in agent harness.
PAID_NEEDS = frozenset({"git", "gpu", "uv"})


@dataclass
class Plan:
    starts: list[tuple[str, str]] = field(default_factory=list)  # (job id, machine)
    reservations: dict[str, tuple[str, float]] = field(default_factory=dict)  # id -> (m, eta)
    waiting: dict[str, str] = field(default_factory=dict)  # id -> why it did not start
    priority: dict[str, int] = field(default_factory=dict)  # id -> effective priority
    skipped: dict[str, str] = field(default_factory=dict)  # id -> machines skipped for needs
    busy: dict[str, str] = field(default_factory=dict)  # id -> machine whose ceiling blocks it
    hints: dict[str, str] = field(default_factory=dict)  # id -> what would let it start sooner


def effective_priority(job: Job, now: float, aging_minutes: float) -> int:
    base = int(job.priority)
    if aging_minutes and aging_minutes > 0:
        base += int(max(0.0, now - job.submitted) // (aging_minutes * 60))
    return max(MIN_PRIORITY, min(base, MAX_PRIORITY))


def expected_end(job: Job, now: float) -> float:
    """When a running job should free its resources; overdue jobs finish "soon"."""
    end = job.started + job.minutes * 60
    if end > now:
        return end
    return max(job.started + job.minutes * 60 * OVERDUE_STRETCH, now + OVERDUE_GRACE)


def overdue(started: float, minutes: float, now: float, factor: float = 1.0) -> bool:
    """Whether a job started at ``started`` has run past ``factor`` times its estimate."""
    return bool(started) and now - started > minutes * 60 * factor


def _gpu_short(job: Job, machine: Machine) -> bool:
    """Whether the machine lacks the GPU the job needs (none, too little VRAM, wrong type)."""
    if not job.need.gpu:
        return False
    if not machine.gpus or job.need.vram > machine.vram + 1e-9:
        return True
    return bool(job.gpu_type) and job.gpu_type not in machine.gpu_types


def needs_paid(job: Job, machines: list[Machine]) -> bool:
    """A GPU job that no free machine can ever take: more VRAM than any has, or a
    --gpu-type none lists. Only then may auto use a paid machine unasked."""
    free = [m for m in machines if not m.paid]
    return bool(job.need.gpu) and all(_gpu_short(job, m) for m in free)


def eligible(
    job: Job,
    machine: Machine,
    capabilities: dict | None = None,
    machines: list[Machine] | None = None,
) -> str:
    """Empty when the job may ever run on the machine, else why not.

    ``capabilities`` maps a machine to the set of capability names it had at its last
    check, or None when unknown; an unknown machine is not held back. ``machines`` (all
    of them) decides whether a GPU job needs a paid machine."""
    if not where_matches(job.where, machine):
        return f"--where {job.where}"
    if machine.name in job.avoid:
        return f"{machine.name} could not allocate {job.gpu_type or 'it'}"
    if machine.paid:
        if not pinned_to(job.where, machine) and not job.allow_paid:
            if not needs_paid(job, machines or []):
                return "paid: opt in with --allow-paid or --where " + machine.name
        missing = [need for need in job.needs if need not in PAID_NEEDS]
        if missing:
            return "missing " + ", ".join(missing)
        if machine.max_minutes and job.minutes > machine.max_minutes + 1e-9:
            return f"--minutes over its max_minutes {machine.max_minutes:g}"
    have = (capabilities or {}).get(machine.name)
    if job.needs and have is not None:
        missing = [need for need in job.needs if need not in have]
        if missing:
            return "missing " + ", ".join(missing)
    if job.os and job.os != machine.os:
        return f"--os {job.os}"
    if job.need.gpu and not machine.gpus:
        return "no GPU"
    if job.gpu_type and job.gpu_type not in machine.gpu_types:
        return f"no {job.gpu_type}"
    if not job.need.fits_in(machine.usable):
        return "larger than the machine's budget"
    return ""


def is_light(job: Job) -> bool:
    """A controller: little CPU, no GPU (see LIGHT_CPU)."""
    return 0 < job.need.cpu <= LIGHT_CPU + 1e-9 and not job.need.gpu


def _free_by(releases: list[tuple[float, Res]], start: Res, when: float) -> Res:
    room = start
    for end, need in releases:
        if end <= when:
            room = room + need
    return room


def _earliest(need: Res, free: Res, releases: list[tuple[float, Res]], now: float) -> float | None:
    if need.fits_in(free):
        return now
    room = free
    for end, released in sorted(releases, key=lambda item: item[0]):
        room = room + released
        if need.fits_in(room):
            return max(end, now)
    return None


def plan(
    waiting: list[Job],
    running: list[Job],
    machines: list[Machine],
    measured: dict[str, Res | None],
    now: float,
    aging_minutes: float = DEFAULT_AGING_MINUTES,
    capabilities: dict | None = None,
    hint_measured: dict[str, Res] | None = None,
    gates: dict[str, Gate] | None = None,
    costs: dict[str, dict[str, float]] | None = None,
    caps: dict[str, Gate] | None = None,
    rates: dict[str, dict[str, float]] | None = None,
    free_now: dict[str, float] | None = None,
) -> Plan:
    """Decide starts and reservations for one dispatcher pass.

    ``measured`` is each machine's room under its ceiling for queue work: ceiling x
    capacity minus the measured load outside the queue (None when it could not be
    read; a machine starts nothing it cannot measure). Running queue jobs' reservations
    come off it here, so a job is counted once, at its reservation.
    ``capabilities`` (machine -> capability names, or None when unknown) keeps jobs
    off machines that lack one of their ``needs``; ``Plan.skipped`` says which.
    ``hint_measured`` (same form as ``measured``, possibly a few minutes old) is used only
    to tell a pinned job which other machines could start it now (``Plan.hints``).
    ``gates`` (paid machine -> Gate) and ``costs`` (paid machine -> job id -> worst-case
    USD) hold paid starts to the spend room; a paid machine without a gate starts nothing.
    ``caps`` (``cap_key(machine, project)`` -> Gate) holds a project's paid starts to its
    monthly cap on that provider; a project without one is not capped.
    ``rates`` (paid machine -> job id -> spend per hour) holds a machine with ``max_rate``
    to that much spend per hour across its running jobs.
    ``free_now`` (machine -> MB of memory actually free under its ceiling) lets a small
    controller (LIGHT_MEM_MB) start while reservations, not real use, fill the memory.
    """
    free_now = dict(free_now or {})
    result = Plan()
    by_name = {m.name: m for m in machines}
    gates = dict(gates or {})
    caps = dict(caps or {})
    costs = costs or {}
    count = {m.name: sum(1 for job in running if job.machine == m.name) for m in machines}
    light = {
        m.name: sum(1 for job in running if job.machine == m.name and is_light(job))
        for m in machines
    }
    rates = rates or {}
    burn = {
        m.name: sum(
            (rates.get(m.name) or {}).get(job.id, 0.0) for job in running if job.machine == m.name
        )
        for m in machines
    }

    def valid_rate(value):
        return isinstance(value, (int, float)) and math.isfinite(value) and value >= 0

    inference_burn = dict(burn)
    for m in machines:
        observed = getattr(gates.get(m.name), "observed_rate", None)
        if m.group == "colab" and valid_rate(observed):
            # Count observed account use and queued reservations separately: the
            # provider's rate can lag newly launched jobs and include outsiders.
            inference_burn[m.name] += observed

    colab_machines = [m for m in machines if m.group == "colab"]
    inference_active = any(
        j.project.casefold() == "inference" and j.machine in {m.name for m in colab_machines}
        for j in running
    ) or any(
        j.project.casefold() == "inference"
        and any(not eligible(j, m, capabilities, machines) for m in colab_machines)
        for j in waiting
    )

    def rate(job: Job, machine: Machine) -> float:
        return (rates.get(machine.name) or {}).get(job.id, 0.0)

    free = {m.name: m.usable for m in machines}
    releases: dict[str, list[tuple[float, Res]]] = {m.name: [] for m in machines}
    for job in running:
        if job.machine in free:
            free[job.machine] = free[job.machine] - job.need
            releases[job.machine].append((expected_end(job, now), job.need))
    actual: dict[str, Res | None] = {}
    for name in free:
        room = measured.get(name)
        if room is not None:
            held = by_name[name].usable - free[name]  # running queue jobs' reservations
            room = Res(room.cpu - held.cpu, room.mem - held.mem, room.gpu, room.vram)
        actual[name] = room
    reserved: dict[str, tuple[float, Res]] = {}  # machine -> (time, resources left at that time)

    def cost(job: Job, machine: Machine) -> float | None:
        return (costs.get(machine.name) or {}).get(job.id)

    def startable(job: Job, machine: Machine) -> str:
        inference = machine.group == "colab" and job.project.casefold() == "inference"
        if machine.group == "colab" and job.project.casefold() == "sc2" and inference_active:
            return "inference-priority"
        if machine.paid:
            if not inference and machine.max_jobs and count[machine.name] >= machine.max_jobs:
                return "concurrency"
            if inference:
                observed = getattr(gates.get(machine.name), "observed_rate", None)
                if not valid_rate(observed):
                    return "rate-unknown"
                if any(
                    not valid_rate(rates.get(machine.name, {}).get(j.id))
                    for j in running
                    if j.machine == machine.name
                ):
                    return "rate-unknown"
                if not valid_rate(rates.get(machine.name, {}).get(job.id)):
                    return "rate-unknown"
                if inference_burn[machine.name] + rate(job, machine) > 30.0 + 1e-9:
                    return "inference-rate"
            # The first job on an idle machine may exceed max_rate (one A100); the spend gate
            # still bounds it. Later jobs must fit under the per-hour limit.
            if (
                not inference
                and machine.max_rate
                and count[machine.name]
                and burn[machine.name] + rate(job, machine) > machine.max_rate + 1e-9
            ):
                return "rate"
            gate, usd = gates.get(machine.name), cost(job, machine)
            if gate is None or usd is None or usd > gate.room + 1e-9:
                return "cost"
            cap = caps.get(cap_key(machine, job.project)) if job.project else None
            if cap is not None and usd > cap.room + 1e-9:
                return "cap"
        if inference:
            return "" if actual[machine.name] is not None else "unreachable"
        if not job.need.fits_in(free[machine.name]):
            return "budget"
        real = actual.get(machine.name)
        if real is None:
            return "unreachable"
        slot = is_light(job) and not machine.paid and light[machine.name] < LIGHT_SLOTS
        small = slot and job.need.mem <= LIGHT_MEM_MB
        mem_ok = job.need.mem <= real.mem + 1e-9 or (
            small and job.need.mem <= free_now.get(machine.name, 0.0) + 1e-9
        )
        if not mem_ok or (job.need.cpu > real.cpu + 1e-9 and not slot):
            return "load"
        if machine.name in reserved and not slot:
            at, spare = reserved[machine.name]
            if now + job.minutes * 60 > at and not job.need.fits_in(spare):
                return "reservation"
        return ""

    def could_start(job: Job, machine: Machine) -> bool:
        if actual.get(machine.name) is not None:
            return not startable(job, machine)
        room = (hint_measured or {}).get(machine.name)
        if room is None or not job.need.fits_in(free[machine.name]):
            return False
        held = machine.usable - free[machine.name]
        return job.need.cpu <= room.cpu - held.cpu + 1e-9 and job.need.mem <= room.mem - held.mem

    def preference(job: Job, machine: Machine) -> tuple:
        room = free[machine.name] - job.need
        usable = machine.usable
        headroom = min(
            room.cpu / usable.cpu if usable.cpu else 0.0,
            room.mem / usable.mem if usable.mem else 0.0,
        )
        # Paid machines last (among pools of one rank, the most spend room first); CPU-only
        # work goes to machines without a GPU first, then to the most headroom.
        gate = gates.get(machine.name) if machine.paid else None
        return (
            machine.paid,
            machine.paid_rank,
            -(gate.room if gate is not None else 0.0),
            bool(machine.gpus) and not job.need.gpu,
            -headroom,
            machine.name,
        )

    order = sorted(
        waiting,
        key=lambda job: (-effective_priority(job, now, aging_minutes), job.submitted, job.id),
    )
    for job in order:
        result.priority[job.id] = effective_priority(job, now, aging_minutes)
        reasons = {m.name: eligible(job, m, capabilities, machines) for m in machines}
        for m in machines:
            usd = cost(job, m)
            if (
                m.paid
                and m.currency == "usd"
                and not reasons[m.name]
                and job.max_usd
                and usd
                and usd > job.max_usd
            ):
                reasons[m.name] = f"worst case ${usd:.2f} is over --max-usd {job.max_usd:g}"
        skipped = [
            f"{n} lacks {why.removeprefix('missing ')}"
            for n, why in reasons.items()
            if why.startswith("missing ")
        ]
        if skipped:
            result.skipped[job.id] = "; ".join(skipped)
        candidates = [by_name[name] for name, why in reasons.items() if not why]
        if not candidates:
            detail = "; ".join(f"{name}: {why}" for name, why in reasons.items())
            result.waiting[job.id] = f"fits no machine ({detail})" if detail else "no machines"
            continue
        blocks = {m.name: startable(job, m) for m in candidates}
        ready = [m for m in candidates if not blocks[m.name]]
        if not ready and job.where not in ("", "auto"):
            unpinned = replace(job, where="auto")
            others = [
                m.name
                for m in machines
                if m.name != job.where
                and not m.paid
                and not eligible(unpinned, m, capabilities, machines)
                and could_start(job, m)
            ]
            if others:
                result.hints[job.id] = (
                    f"pinned to {job.where}; {', '.join(others)} could start it now "
                    "(resubmit with --where auto)"
                )
        if ready:
            machine = min(ready, key=lambda m: preference(job, m))
            name = machine.name
            free[name] = free[name] - job.need
            real = actual[name]
            actual[name] = Res(
                real.cpu - job.need.cpu, real.mem - job.need.mem, real.gpu, real.vram
            )
            end = now + job.minutes * 60
            releases[name].append((end, job.need))
            if name in reserved and end > reserved[name][0]:
                at, spare = reserved[name]
                reserved[name] = (at, spare - job.need)
            if is_light(job):
                light[name] += 1
            if name in free_now:
                free_now[name] -= job.need.mem
            if machine.paid:
                count[name] += 1
                burn[name] += rate(job, machine)
                inference_burn[name] += rate(job, machine)
                gate = gates[name]
                gates[name] = replace(gate, room=gate.room - (cost(job, machine) or 0.0))
                key = cap_key(machine, job.project)
                if job.project and key in caps:
                    caps[key] = replace(
                        caps[key], room=caps[key].room - (cost(job, machine) or 0.0)
                    )
            result.starts.append((job.id, name))
            continue
        if blocks and all(
            reason in ("inference-priority", "inference-rate", "rate-unknown")
            for reason in blocks.values()
        ):
            reasons = {
                "inference-priority": "waiting for inference Colab work",
                "inference-rate": "Colab account would exceed 30 CU/hour",
                "rate-unknown": "Colab account usage rate is unknown",
            }
            result.waiting[job.id] = "; ".join(
                f"{name}: {reasons[reason]}" for name, reason in blocks.items()
            )
            continue
        options = []
        for machine in candidates:
            if machine.name in reserved or blocks[machine.name] in ("unreachable", "cost", "cap"):
                continue
            at = _earliest(job.need, free[machine.name], releases[machine.name], now)
            if at is not None:
                options.append((at, preference(job, machine), machine))
        if not options:
            kinds = set(blocks.values())
            held = [m for m in candidates if blocks[m.name] == "cost"]
            capped = [m for m in candidates if blocks[m.name] == "cap"]
            if capped and not held:
                m = capped[0]
                cap, usd = caps[cap_key(m, job.project)], cost(job, m) or 0.0
                result.waiting[job.id] = (
                    f"project cap: {cap.text}; this job up to {amount(usd, m.currency)}"
                )
            elif held:
                m = held[0]
                gate, usd = gates.get(m.name), cost(job, m)
                result.waiting[job.id] = (
                    f"{m.name} spend gate: {gate.text}; this job up to {amount(usd, m.currency)}"
                    if gate is not None and usd is not None
                    else f"{m.name} spend gate: {gate.text if gate else 'spend unknown'}"
                )
            else:
                result.waiting[job.id] = (
                    "machines unreachable"
                    if kinds == {"unreachable"}
                    else "waiting behind another job's reservation"
                )
            continue
        at, _, machine = min(options, key=lambda item: (item[0], item[1]))
        name = machine.name
        spare = _free_by(releases[name], free[name], at) - job.need
        reserved[name] = (at, spare)
        result.reservations[job.id] = (name, at)
        why = blocks[name]
        if why == "load":
            result.busy[job.id] = name
        result.waiting[job.id] = {
            "budget": "waiting for budget to free up",
            "load": "machine busy (measured load)",
            "reservation": "waiting behind another job's reservation",
            "concurrency": f"{name} runs its max_concurrent {machine.max_jobs} jobs already",
            "rate": (
                f"{name} is at its limit of {machine.max_rate:g} {machine.currency}/hour "
                f"({burn[name]:.2f}/hour running)"
            ),
        }.get(why, "waiting")
    return result
