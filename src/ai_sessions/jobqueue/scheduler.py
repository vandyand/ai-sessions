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

Nothing here does I/O: the dispatcher passes in the machines, the jobs and the
measured load, and applies the plan.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace

MIN_PRIORITY, MAX_PRIORITY, DEFAULT_PRIORITY = 1, 10, 5
DEFAULT_AGING_MINUTES = 30.0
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


def eligible(job: Job, machine: Machine, capabilities: dict | None = None) -> str:
    """Empty when the job may ever run on the machine, else why not.

    ``capabilities`` maps a machine to the set of capability names it had at its last
    check, or None when unknown; an unknown machine is not held back."""
    if job.where not in ("", "auto") and job.where != machine.name:
        return f"--where {job.where}"
    have = (capabilities or {}).get(machine.name)
    if job.needs and have is not None:
        missing = [need for need in job.needs if need not in have]
        if missing:
            return "missing " + ", ".join(missing)
    if job.os and job.os != machine.os:
        return f"--os {job.os}"
    if job.need.gpu and not machine.gpus:
        return "no GPU"
    if not job.need.fits_in(machine.usable):
        return "larger than the machine's budget"
    return ""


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
    """
    result = Plan()
    by_name = {m.name: m for m in machines}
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

    def startable(job: Job, machine: Machine) -> str:
        if not job.need.fits_in(free[machine.name]):
            return "budget"
        real = actual.get(machine.name)
        if real is None:
            return "unreachable"
        if job.need.cpu > real.cpu + 1e-9 or job.need.mem > real.mem + 1e-9:
            return "load"
        if machine.name in reserved:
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
        # CPU-only work goes to machines without a GPU first, then to the most headroom.
        return (bool(machine.gpus) and not job.need.gpu, -headroom, machine.name)

    order = sorted(
        waiting,
        key=lambda job: (-effective_priority(job, now, aging_minutes), job.submitted, job.id),
    )
    for job in order:
        result.priority[job.id] = effective_priority(job, now, aging_minutes)
        reasons = {m.name: eligible(job, m, capabilities) for m in machines}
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
                and not eligible(unpinned, m, capabilities)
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
            result.starts.append((job.id, name))
            continue
        options = []
        for machine in candidates:
            if machine.name in reserved or blocks[machine.name] == "unreachable":
                continue
            at = _earliest(job.need, free[machine.name], releases[machine.name], now)
            if at is not None:
                options.append((at, preference(job, machine), machine))
        if not options:
            kinds = set(blocks.values())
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
        }.get(why, "waiting")
    return result
