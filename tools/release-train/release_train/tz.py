"""UTC/Pacific time helpers that work with or without system tzdata.

zoneinfo is used when America/Los_Angeles is available; otherwise the US DST
rules in force since 2007 are applied (second Sunday in March 02:00 PST to
first Sunday in November 02:00 PDT).
"""
from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta, timezone

UTC = timezone.utc
PST = timezone(timedelta(hours=-8), "PST")
PDT = timezone(timedelta(hours=-7), "PDT")

try:
    from zoneinfo import ZoneInfo

    _LA = ZoneInfo("America/Los_Angeles")
except Exception:  # tzdata missing (e.g. Windows without the tzdata package)
    _LA = None

_ISO_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2})(?:[.,](\d+))?)?)?"
    r"\s*(Z|z|[+-]\d{2}(?::?\d{2})?)?$"
)


def as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def parse_iso(value) -> datetime | None:
    """Parse ISO-8601 (including ADO's 7-digit fractions) into aware UTC."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return as_utc(value)
    m = _ISO_RE.match(str(value).strip())
    if not m:
        raise ValueError(f"not an ISO-8601 timestamp: {value!r}")
    y, mo, d, h, mi, sec, frac, tz = m.groups()
    micro = int((frac or "0")[:6].ljust(6, "0"))
    dt = datetime(int(y), int(mo), int(d), int(h or 0), int(mi or 0), int(sec or 0), micro)
    if tz in (None, "Z", "z"):
        return dt.replace(tzinfo=UTC)
    sign = 1 if tz[0] == "+" else -1
    digits = tz[1:].replace(":", "")
    offset = timedelta(hours=int(digits[:2]), minutes=int(digits[2:4] or 0))
    return dt.replace(tzinfo=timezone(sign * offset)).astimezone(UTC)


def iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return as_utc(dt).strftime("%Y-%m-%dT%H:%M:%SZ")


def _nth_sunday(year: int, month: int, n: int) -> date:
    first = date(year, month, 1)
    first_sunday = first + timedelta(days=(6 - first.weekday()) % 7)
    return first_sunday + timedelta(weeks=n - 1)


def dst_bounds_utc(year: int) -> tuple[datetime, datetime]:
    start = datetime.combine(_nth_sunday(year, 3, 2), time(10, 0), UTC)
    end = datetime.combine(_nth_sunday(year, 11, 1), time(9, 0), UTC)
    return start, end


def _fallback_offset(dt_utc: datetime) -> timezone:
    start, end = dst_bounds_utc(dt_utc.year)
    return PDT if start <= dt_utc < end else PST


def to_pacific(dt: datetime) -> datetime:
    """Aware datetime in a fixed PST/PDT offset for the given instant."""
    dt = as_utc(dt)
    if _LA is not None:
        offset = dt.astimezone(_LA).utcoffset()
        return dt.astimezone(PDT if offset == timedelta(hours=-7) else PST)
    return dt.astimezone(_fallback_offset(dt))


def from_pacific(local: datetime, fold: int = 0) -> datetime:
    """Convert a naive Pacific wall-clock time to aware UTC (zoneinfo fold semantics)."""
    local = local.replace(tzinfo=None)
    if _LA is not None:
        return local.replace(tzinfo=_LA, fold=fold).astimezone(UTC)
    candidates = []
    for tz in (PDT, PST):
        utc_dt = local.replace(tzinfo=tz).astimezone(UTC)
        if to_pacific(utc_dt).replace(tzinfo=None) == local:
            candidates.append(utc_dt)
    if len(candidates) == 2:
        return min(candidates) if fold == 0 else max(candidates)
    if candidates:
        return candidates[0]
    # Spring-forward gap: fold=0 applies the offset in force before the transition.
    return local.replace(tzinfo=PST if fold == 0 else PDT).astimezone(UTC)


def pacific_date(dt: datetime) -> date:
    return to_pacific(dt).date()


def fmt_pt(dt: datetime | None, with_utc: bool = True) -> str:
    """Human-readable time, e.g. 'Fri Jan 8 2027 13:00 PST (21:00 UTC)'."""
    if dt is None:
        return "n/a"
    local = to_pacific(dt)
    text = f"{local:%a %b} {local.day} {local:%Y %H:%M} {local.tzname()}"
    if with_utc:
        text += f" ({as_utc(dt):%H:%M} UTC)"
    return text


def fmt_date(d: date) -> str:
    return f"{d:%a %b} {d.day} {d:%Y}"
