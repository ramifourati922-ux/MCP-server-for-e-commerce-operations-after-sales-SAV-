"""One place that decides what "today" is, so business rules and the seed agree."""

from datetime import UTC, date, datetime, time, timedelta

from sav_mcp.config import get_settings


def today() -> date:
    return get_settings().today or datetime.now(UTC).date()


def now() -> datetime:
    """Current time, on the pinned date when one is set (keeps the time of day)."""
    real = datetime.now(UTC)
    pinned = get_settings().today
    if pinned is None:
        return real
    return datetime.combine(pinned, real.timetz())


def day_start(d: date) -> datetime:
    return datetime.combine(d, time.min, tzinfo=UTC)


def day_end(d: date) -> datetime:
    """Exclusive upper bound: the start of the next day."""
    return day_start(d + timedelta(days=1))
