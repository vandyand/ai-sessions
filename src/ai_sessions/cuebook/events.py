"""Turn ses choke-point records into ledger events (one plain sentence + ``ext``).

Every function here swallows its own errors; callers wrap the import too.
"""

from __future__ import annotations

import logging

from . import ledger

log = logging.getLogger(__name__)


def _guard(fn):
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception:
            log.debug("cuebook event %s failed", fn.__name__, exc_info=True)
            return None

    wrapper.__name__ = fn.__name__
    return wrapper


def _short(text, limit=160) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


_VERBS = {
    "open": "opened",
    "revise": "revised",
    "clarify": "got a clarification on",
    "respond": "replied on",
    "answer": "answered",
    "close": "closed",
}


@_guard
def desk_request(desk: str, cwd: str, action: str, current: dict):
    request = current.get("request") or {}
    rid = current.get("id", "")
    sentence = f"Desk {desk}: request {rid} {_VERBS.get(action, action)}"
    if action == "answer":
        sentence += f" with {_short(current.get('answer'), 80)!r}"
    elif action == "close":
        sentence += f" as {current.get('state')}"
    elif action in {"open", "revise"}:
        sentence += f": {_short(request.get('question'))}"
    ext = dict(
        desk=desk,
        request_id=rid,
        action=action,
        actor=current.get("actor"),
        revision=current.get("revision"),
        turn=current.get("turn"),
        state=current.get("state"),
        request_kind=request.get("kind"),
        question=_short(request.get("question"), 2000),
        options=[o.get("label") for o in request.get("options") or () if isinstance(o, dict)],
        recommendation=_short(request.get("recommendation"), 1000),
        deadline=request.get("deadline"),
        answer=current.get("answer"),
    )
    source = f"desk-request/{desk}/{rid}/r{current.get('revision')}.t{current.get('turn')}"
    return ledger.emit((cwd, desk), "desk", source, ext, current.get("updated_at"), sentence)


@_guard
def decision(desk: str, cwd: str, decision_: dict, version: str, note, at: float):
    key = decision_.get("key", "")
    status = decision_.get("status", "")
    sentence = f"Desk {desk}: decision {key} is {status}: {_short(decision_.get('question'))}"
    ext = dict(
        desk=desk,
        key=key,
        version=version,
        status=status,
        question=_short(decision_.get("question"), 2000),
        recommendation=_short(decision_.get("recommendation"), 1000),
        note=note,
    )
    return ledger.emit((cwd, desk), "decision", f"{desk}/{key}/{version[:20]}", ext, at, sentence)


def _minutes(seconds) -> str:
    if not seconds:
        return "0 min"
    return f"{seconds / 60:.0f} min" if seconds >= 60 else f"{seconds:.0f} s"


@_guard
def job_result(job, at: float):
    cost = ""
    if job.cost_actual is not None or job.cost_estimate is not None:
        value = job.cost_actual if job.cost_actual is not None else job.cost_estimate
        unit = "CU" if job.cost_unit == "units" else "USD"
        cost = f", {value:.2f} {unit}" + ("" if job.cost_actual is not None else " (est.)")
    exit_ = f" (exit {job.exit_code})" if job.exit_code is not None else ""
    where = f" on {job.machine}" if job.machine else ""
    sentence = f"Job {job.id} {job.state}{where} in {_minutes(job.elapsed)}{exit_}{cost}"
    if job.reason:
        sentence += f": {_short(job.reason, 120)}"
    ext = dict(
        job=job.id,
        job_kind=job.kind,
        machine=job.machine,
        owner_handle=job.owner_handle,
        state=job.state,
        reason=job.reason,
        exit_code=job.exit_code,
        cpu_est=job.cpu,
        mem_mb_est=job.mem_mb,
        minutes_est=job.minutes,
        cpu_seconds=job.cpu_seconds,
        peak_mem_mb=job.peak_mem_mb,
        minutes_actual=round(job.elapsed / 60, 2) if job.elapsed else None,
        gpu_type=job.gpu_type or None,
        cost_estimate=job.cost_estimate,
        cost_actual=job.cost_actual,
        cost_unit=job.cost_unit or None,
        branch=job.branch or None,
    )
    ref = (job.cwd, job.owner_handle)
    return ledger.emit(ref, "job", f"{job.id}/{job.state}", ext, at, sentence)


@_guard
def job_alert(job, kind: str, text: str, at: float):
    sentence = f"Job {job.id} on {job.machine or 'its machine'}: {_short(text, 200)}"
    ext = dict(job=job.id, alert=kind, machine=job.machine, owner_handle=job.owner_handle)
    ref = (job.cwd, job.owner_handle)
    return ledger.emit(ref, "job-alert", f"{job.id}/{kind}/{int(at)}", ext, at, sentence)


@_guard
def role(item, project_handle: str, role_: str, handle: str):
    sentence = f"Session {item.tool}:{item.session_id[:8]} is now {handle} ({role_})"
    ext = dict(tool=item.tool, session_id=item.session_id, handle=handle, role=role_)
    source = f"{item.tool}/{item.session_id}/{handle}"
    return ledger.emit(project_handle, "role", source, ext, None, sentence)


@_guard
def launch(session, tool: str, cwd: str, at: float):
    handle = getattr(session, "handle", "") or ""
    resumed = bool(getattr(session, "resume_target", "") or session.session_id)
    sentence = f"{handle or 'A session'} {'resumed' if resumed else 'started'} in {tool}"
    ext = dict(tool=tool, handle=handle, session_id=session.session_id, cwd=cwd)
    ref = (getattr(session, "project_handle", ""), cwd)
    source = f"{tool}/{session.session_id or 'new'}/{int(at * 1000)}"
    return ledger.emit(ref, "launch", source, ext, at, sentence)


@_guard
def observer_digest(snapshot: dict):
    """One Desk observer reading, under ses/inferred/digest/<desk>/r<revision>. It is the
    observer's interpretation; a supervisor or Andrew promotes a proposal by writing the
    real node and citing this one."""
    desk = snapshot.get("name", "")
    revision = snapshot.get("revision")
    overview = snapshot.get("overview") or {}
    headline = next(
        (str(v) for v in overview.values() if isinstance(v, str) and v.strip()), ""
    ) or _short(snapshot.get("review"), 200)
    decisions = [
        dict(
            key=d.get("key"),
            status=d.get("status"),
            question=_short(d.get("question"), 500),
            recommendation=_short(d.get("recommendation"), 500),
        )
        for d in (snapshot.get("decisions") or [])[:50]
        if isinstance(d, dict)
    ]
    ext = dict(
        desk=desk,
        revision=revision,
        overview={k: _short(v, 2000) for k, v in overview.items() if isinstance(v, str)},
        review=_short(snapshot.get("review"), 8000),
        decisions=decisions,
        sources=(snapshot.get("observation") or {}).get("sources"),
    )
    sentence = f"Desk {desk} observer (inferred): {_short(headline, 300)}"
    return ledger.emit(
        (snapshot.get("cwd", ""), desk),
        "digest",
        f"{desk}/r{revision}",
        ext,
        snapshot.get("observed_at"),
        sentence,
        prefix="inferred",
    )
