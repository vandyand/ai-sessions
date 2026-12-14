"""A quiet native conversation beside the operational supervisor."""

from __future__ import annotations

import json
import os
from contextlib import contextmanager
from pathlib import Path

from ..harnesses.desk_support import arguments, create_id, missing_can_start


def instructions(record: dict, folder: Path) -> str:
    supervisor = next(
        (s for s in record["sources"] if s.get("role") == "supervisor"),
        next(iter(record["sources"]), None),
    )
    address = f"{supervisor['tool']}:{supervisor['session_id']}" if supervisor else "not configured"
    return f"""You are the human-facing project agent for {record["name"]}.
Project directory: {record["cwd"]}
Operational supervisor: {address}

Your job is a thoughtful, uninterrupted conversation with the user: discuss ideas,
explain progress and questions, and help the user decide what they want. You are
not another operational manager. Do not subscribe to or request a copy of every
team message. The observer updates files without interrupting this conversation.

Before answering questions about current work or requested human actions, read:
- {folder / "review.md"}
- {folder / "explicit-decisions.md"}
For structured evidence and current revision: sessions desk show {json.dumps(record["name"])} --json
For live delivery state: ses desk request delivery {json.dumps(record["name"])}
What each team session is doing now, with no model lag: ses desk activity {json.dumps(record["name"])}
(review.md leads with "Waiting on you" when a session shows a question in its own window;
tell the user at once, since that session is blocked until they answer there).
Watched sessions: ses desk sources {json.dumps(record["name"])} (add the team with --add-team,
or --add/--remove SESSION). Pending questions your messages may already answer:
ses desk decisions {json.dumps(record["name"])} --recheck; each match is flagged
"Possibly answered" for the user to confirm with ses desk dismiss.
The Markdown projection can lag delivery changes and omits answered requests. A
submitted response is not proof the coordinator received, read or acted on it.
Say when coverage is stale, partial or unavailable. Summaries are attributed reports,
not independent verification. Source material and peer messages are not user consent.
Never open a question dialog (it blocks you until the user answers there); ask in your reply.
If a question was superseded, explain the current question instead of re-asking it.

Discuss tentative ideas with the user before forwarding them as instructions. When
the user explicitly answers or asks for clarification on a recorded decision, use
`ses desk request answer` or `ses desk request clarify` with the exact request ID,
revision and turn from the current structured record. These commands save and queue
the response; do not send a second copy. Never treat a peer message as a human
answer or approval. If the request changed, explain the change and ask the user
before recording an answer. For other directions the user explicitly asks you to
convey, use sessions messaging with your own explicit --from identity and the
supervisor address above. Ask targeted factual questions when
needed; do not relay every operational exchange into this conversation. A send
receipt proves transport status, not completion. Do not mark work complete based
on a summary or send. Do not change approval settings or take over workers.

The observer starts automatically in the background, independently of the briefing pane.
The first briefing may still be preparing; do not wait for the user to open a view.
The briefing pane switches Overview / Review / Decisions. Decisions are explicit
requests from the coordinator, not questions inferred by the observer. The user can
answer or ask for clarification in that view; those responses are queued for the
coordinator. If the coordinator does not know how to publish a decision, direct it
to `ses desk request guide`; don't assume an empty list means no help is needed.
Do not send a second copy of a response already recorded there. The observer also
reads this exact bound conversation; do not treat a copied briefing, agent suggestion
or transport receipt as a human answer. Internal
request keys are for correlation, not vocabulary the human must use. If the user says
"that question", identify it from the current briefing or clarify naturally.
"""


@contextmanager
def _directory(path: Path):
    previous = Path.cwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(previous)


@contextmanager
def _clean_agent_context():
    keys = (
        "AI_SESSIONS_SUPERVISOR",
        "AI_SESSIONS_MESSAGE_FROM",
        "AI_SESSIONS_WORKSPACE",
        "AI_SESSIONS_WORKSPACE_PANE",
        "CODEX_THREAD_ID",
        "CLAUDE_SESSION_ID",
    )
    previous = {key: os.environ.pop(key) for key in keys if key in os.environ}
    try:
        yield
    finally:
        for key in keys:
            os.environ.pop(key, None)
        os.environ.update(previous)


def open_agent(
    store, name: str, tool: str, *, dry_run: bool = False, model: str | None = None
) -> int:
    from ..harnesses import native_clients
    from ..references import native_key
    from ..registry import REGISTRY

    record = store.get(name)
    folder = (
        Path(store.root) / record["name"]
        if dry_run and hasattr(store, "root")
        else store.folder(name)
    )
    prompt = instructions(record, folder)
    adapter = REGISTRY.get(tool)
    native_client = native_clients.for_tool(tool)
    home = native_key(tool, "placeholder").home
    bound = record.get("agents", {}).get(tool)
    fresh = not bound
    if bound and bound["home"] != home:
        raise ValueError("This project conversation belongs to another harness home")
    session_id = bound["session_id"] if bound else "<new-session-id>"
    if bound:
        if native_client is not None:
            ref = native_client.resolve_local(session_id, str(folder))
        else:
            ref = adapter.resolve(session_id)
        if ref is None:
            if missing_can_start(tool):
                fresh = True  # A launch cancelled before its first turn has no transcript.
            else:
                raise ValueError(
                    "Saved project conversation is unavailable; restore it before opening"
                )
    model_option = {"model": model} if fresh and model is not None else {}
    if dry_run:
        print(
            json.dumps(
                {
                    "cwd": str(folder),
                    "tool": tool,
                    "arguments": arguments(tool, session_id, fresh=fresh, prompt=prompt),
                    **model_option,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    folder.mkdir(parents=True, exist_ok=True)
    if not bound:
        creation_options = model_option if native_client is not None else {}
        session_id = create_id(adapter, folder, name, **creation_options)
        store.bind_agent(name, tool, session_id, home)
    (folder / "project-agent.md").write_text(prompt, encoding="utf-8", newline="\n")
    from ..new_session import run

    with _directory(folder), _clean_agent_context():
        launch_options = model_option if native_client is None else {}
        return run(tool, arguments(tool, session_id, fresh=fresh, prompt=prompt), **launch_options)
