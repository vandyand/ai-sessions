"""Human-facing desk timestamps use US Eastern Time, including daylight saving."""

from datetime import datetime
from zoneinfo import ZoneInfo

EASTERN = ZoneInfo("America/New_York")


def eastern_time(stamp: datetime, *, seconds: bool = False) -> str:
    local = stamp.astimezone(EASTERN)
    clock = local.strftime("%I:%M:%S %p" if seconds else "%I:%M %p").lstrip("0")
    return f"{local:%Y-%m-%d} {clock} {local:%Z}"


def format_deadline(value: str) -> str:
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if stamp.tzinfo is not None and stamp.utcoffset() is not None:
            return eastern_time(stamp)
    except (ValueError, OverflowError, OSError):
        pass
    return value
