"""Slack timestamps ("1734300000.123456") and cursor parsing.

Every cursor the tools take is a Slack message ts, an ISO-8601 time, or an
age like "6h". Internally everything is a ts string with six decimals, and
comparisons go through ts_key (Decimal), never float.
"""

from __future__ import annotations

import datetime as dt
import re
import time
from decimal import Decimal, InvalidOperation

_TS = re.compile(r"^\d{9,11}(\.\d{1,6})?$")
_RELATIVE = re.compile(r"^(\d+)\s*([smhdw])$")
_UNITS = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days", "w": "weeks"}
ZERO = "0.000000"


def ts_key(ts: str | None) -> Decimal:
    if not ts:
        return Decimal(0)
    try:
        return Decimal(str(ts))
    except InvalidOperation:
        return Decimal(0)


def norm(ts: str | float | Decimal) -> str:
    return f"{Decimal(str(ts)):.6f}"


def now_ts() -> str:
    return f"{time.time():.6f}"


def newer(a: str | None, b: str | None) -> bool:
    """a is strictly newer than b."""
    return ts_key(a) > ts_key(b)


def max_ts(*values: str | None) -> str | None:
    vals = [v for v in values if v]
    return max(vals, key=ts_key) if vals else None


def iso(ts: str | None) -> str | None:
    if not ts or ts_key(ts) == 0:
        return None
    t = dt.datetime.fromtimestamp(float(ts_key(ts)), tz=dt.timezone.utc)
    return t.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_cursor(value: object, field: str = "after", now: float | None = None) -> str | None:
    """Slack ts, ISO-8601 time, or age ('30m', '6h', '2d', '1w') -> ts string. None for empty."""
    if value is None or value == "":
        return None
    s = str(value).strip()
    if _TS.match(s):
        return norm(s)
    m = _RELATIVE.match(s.lower())
    if m:
        delta = dt.timedelta(**{_UNITS[m.group(2)]: int(m.group(1))})
        base = time.time() if now is None else now
        return norm(base - delta.total_seconds())
    try:
        t = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(f"{field}: expected a Slack ts, ISO-8601 time or age like '6h', got {s!r}") from None
    if t.tzinfo is None:
        t = t.replace(tzinfo=dt.timezone.utc)
    return norm(t.timestamp())
