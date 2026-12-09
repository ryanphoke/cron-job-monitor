"""Parse and format human durations such as "1d", "30m", "1h30m" or "daily"."""

from __future__ import annotations

import re

UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
ALIASES = {"minutely": 60, "hourly": 3600, "daily": 86400, "weekly": 604800}
_TOKEN = re.compile(r"(\d+)\s*([smhdw])")


def parse_duration(value: str | int) -> int:
    """Return seconds. Accepts an int, "90", "90s", "15m", "2h", "1d", "1w", "1h30m", "daily"."""
    if isinstance(value, int):
        seconds = value
    else:
        text = value.strip().lower().replace(" ", "")
        if text in ALIASES:
            return ALIASES[text]
        if text.isdigit():
            seconds = int(text)
        else:
            tokens = _TOKEN.findall(text)
            if not tokens or "".join(n + u for n, u in tokens) != text:
                raise ValueError(f"invalid duration {value!r}; use forms like 30m, 2h, 1d, 1h30m")
            seconds = sum(int(n) * UNITS[u] for n, u in tokens)
    if seconds <= 0:
        raise ValueError("duration must be positive")
    return seconds


def format_duration(seconds: float) -> str:
    """Compact, readable duration: "45 sec", "30 min", "2h 5m", "1d 3h"."""
    seconds = int(abs(seconds))
    if seconds < 60:
        return f"{seconds} sec"
    if seconds < 3600:
        return f"{seconds // 60} min"
    if seconds < 86400:
        h, m = divmod(seconds // 60, 60)
        return f"{h}h {m}m" if m else f"{h}h"
    d, h = divmod(seconds // 3600, 24)
    return f"{d}d {h}h" if h else f"{d}d"


def describe_period(seconds: int) -> str:
    """"every day", "every 6h", "every 15 min"."""
    for name, value in (("week", 604800), ("day", 86400), ("hour", 3600), ("minute", 60)):
        if seconds == value:
            return f"every {name}"
    return f"every {format_duration(seconds)}"
