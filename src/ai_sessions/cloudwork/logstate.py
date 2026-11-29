"""Parse the condensed Claude cloud session log and classify the worker's state.

Log text comes from the remote worker and is untrusted: only the structured
`result:` lines and the CLOUDWORK marker decide the state.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

LINE = re.compile(r"^\[(?P<ts>[0-9T:\-\.]+Z?)\]\s+(?P<kind>[a-z_]+)(?:\[[^\]]*\])?:\s?(?P<text>.*)$")
MARKER = re.compile(r"^\s*CLOUDWORK:\s*(DONE|QUESTION|BLOCKED)\b\s*(.*)$", re.MULTILINE)
KINDS = {"user", "assistant", "result", "env", "init"}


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
            kind = match["kind"] if match["kind"] in KINDS else "other"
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
        return "running", ""
    if "is_error=true" in events[last_result].text:
        return "error", events[last_result].text[:300]
    replies = [e.text for e in events[last_user + 1 :] if e.kind == "assistant"]
    reply = replies[-1] if replies else ""
    found = MARKER.findall(reply)
    if found:
        word, detail = found[-1]
        return word.lower(), detail.strip()[:300]
    return "idle", reply.strip()[:300]
