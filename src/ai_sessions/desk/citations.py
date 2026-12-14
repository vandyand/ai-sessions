"""Short footnotes for the long source attributions in exported desk files.

The store keeps each full attribution (`[claude:<id> bytes a..b source mtime M
observed O]`) because it is the audit trail. Readers of `review.md` need far less:
one marker per paragraph, and each source listed once at the end.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone

from .time_format import eastern_time

TAG = re.compile(
    r"[ \t]*\\?\[(?P<source>[a-z]+:[^\]\s\\]+) (?P<unit>bytes|messages) (?P<start>\d+)\.\.(?P<end>\d+)"
    r"(?: source mtime (?P<mtime>[\d.]+))?(?: observed (?P<observed>[\d.]+))?[^\]\n]*?\\?\]",
    re.I,
)


def _when(value: str | None) -> str:
    try:
        return eastern_time(datetime.fromtimestamp(float(value), timezone.utc))
    except (TypeError, ValueError, OverflowError, OSError):
        return "unknown time"


def compact(text: str, labels: dict[str, str] | None = None) -> str:
    """Replace every full attribution with one ``[n]`` marker per paragraph, plus a key.

    ``labels`` maps ``tool:session_id`` to a readable name, such as a handle.
    """
    notes: dict[tuple, int] = {}
    details: list[str] = []
    paragraphs = []
    for paragraph in str(text or "").split("\n\n"):
        cited: list[int] = []

        def mark(match: re.Match) -> str:
            key = (match["source"], match["start"], match["end"])
            if key not in notes:
                notes[key] = len(notes) + 1
                name = (labels or {}).get(match["source"], match["source"])
                details.append(
                    f"[{notes[key]}] {name}, transcript {match['unit']} {match['start']}..{match['end']}, "
                    f"written by {_when(match['mtime'])}"
                )
            if notes[key] not in cited:
                cited.append(notes[key])
            return ""

        stripped = TAG.sub(mark, paragraph)
        if cited:
            stripped = stripped.rstrip() + " " + "".join(f"[{n}]" for n in cited)
        paragraphs.append(stripped)
    result = "\n\n".join(paragraphs)
    if details:
        result += "\n\nSources:\n" + "\n".join(details)
    return result
