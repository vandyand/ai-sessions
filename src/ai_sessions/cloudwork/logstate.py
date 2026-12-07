"""Parse the condensed Claude cloud session log and classify the worker's state.

Log text comes from the remote worker and is untrusted: only the structured
`result:` lines and the CLOUDWORK marker decide the state.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

LINE = re.compile(
    r"^\[(?P<ts>[0-9T:\-\.]+Z?)\]\s+(?P<kind>[a-z_]+(?: prompt)?)(?:\[[^\]]*\])?(?:\s+[\w\-]+)?"
    r"(?:\s*ERROR)?:\s?(?P<text>.*)$"
)
# The condensed log flattens newlines and truncates long lines ("… [+N chars]"), so the
# marker is matched anywhere and its detail stops at the next marker or truncation note.
MARKER = re.compile(
    r"CLOUDWORK:\s*(DONE|QUESTION|BLOCKED)\b\s*(.*?)(?=CLOUDWORK:|…\s*\[\+\d+ chars\]|$)", re.DOTALL
)
KINDS = {"user", "assistant", "result", "env", "init", "tool_use", "tool_result"}
ALIASES = {"permission prompt": "permission"}


@dataclass
class Event:
    ts: str
    kind: str
    text: str


def parse_log(text: str) -> list[Event]:
    events: list[Event] = []
    for raw in text.splitlines():
        match = LINE.match(raw)
        if match:
            kind = ALIASES.get(match["kind"], match["kind"])
            kind = kind if kind in KINDS or kind == "permission" else "other"
            events.append(Event(match["ts"], kind, match["text"]))
        elif events and raw.strip() and events[-1].kind in ("assistant", "user"):
            # Continuation of a multi-line message.
            events[-1].text += "\n" + raw
    return events


def _last_index(events: list[Event], kind: str) -> int:
    for i in range(len(events) - 1, -1, -1):
        if events[i].kind == kind:
            return i
    return -1


def classify(events: list[Event]) -> tuple[str, str]:
    last_user = _last_index(events, "user")
    if last_user < 0:
        return "starting", ""
    last_result = _last_index(events, "result")
    if last_result < last_user:
        # A permission prompt with nothing after it means the worker waits for a human in the web UI.
        tail = events[last_user + 1 :]
        prompts = [i for i, e in enumerate(tail) if e.kind == "permission"]
        if prompts and all(
            e.kind not in ("tool_result", "assistant") for e in tail[prompts[-1] + 1 :]
        ):
            return "permission", tail[prompts[-1]].text[:300]
        return "running", ""
    if "is_error=true" in events[last_result].text:
        return "error", events[last_result].text[:300]
    replies = [e.text for e in events[last_user + 1 :] if e.kind == "assistant"]
    reply = replies[-1] if replies else ""
    for text in (reply, events[last_result].text):
        found = MARKER.findall(text)
        if found:
            word, detail = found[-1]
            return word.lower(), " ".join(detail.split())[:300]
    return "idle", reply.strip()[:300]
