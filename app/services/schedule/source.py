"""Where the bot gets its schedule: the oblenergo first, the community feed as a fallback."""

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from itertools import product
from typing import Literal

import httpx

from app.config import settings
from app.core.timeutil import KYIV_TZ, now_kyiv
from app.services.schedule import toe
from app.services.schedule.models import (
    SLOTS_PER_DAY,
    DaySchedule,
    PowerLevel,
)

log = logging.getLogger(__name__)

REQUEST_TIMEOUT = 5
CACHE_TTL = 300  # the feed is refreshed a few times a day; polling it harder is waste
RETRY_AFTER_FAILURE = 60  # a feed that is down would otherwise cost every request the timeout
TOE_TRUSTED_FOR = 2 * 3600  # how long the oblenergo's last answer outranks the feed
TOE_CACHE_TTL = 600  # at most one request to the oblenergo per 10 minutes
# After a failure the next try waits 10, 20, 40 minutes, then an hour, or as long as
# the service asks: never sooner than when all is well, since retrying faster is how
# a short limit becomes a ban.
TOE_FIRST_PAUSE = TOE_CACHE_TTL
TOE_MAX_PAUSE = 3600
TOE_MAX_RETRY_AFTER = 24 * 3600  # a service asking for longer is waited out by a restart anyway

Day = Literal["today", "tomorrow"]
SECONDS_PER_DAY = 86400

# One hourly status from the feed expands into two half-hour slots. The half-hour
# codes name one half only; None marks the other one, worked out in _expand_hours.
_HOURLY_MAP: dict[str, tuple[PowerLevel | None, PowerLevel | None]] = {
    "yes": (PowerLevel.ON, PowerLevel.ON),
    "no": (PowerLevel.OFF, PowerLevel.OFF),
    "maybe": (PowerLevel.MAYBE, PowerLevel.MAYBE),
    "first": (PowerLevel.OFF, None),
    "second": (None, PowerLevel.OFF),
    "mfirst": (PowerLevel.MAYBE, None),
    "msecond": (None, PowerLevel.MAYBE),
}

_cached: dict | None = None
_cached_at: float = 0.0
_failed_at: float = float("-inf")
_lock = asyncio.Lock()

# By date: the levels (None for a withdrawn day) and the publication time.
ToeDays = dict[date, tuple[tuple[PowerLevel, ...] | None, str]]
_toe_days: ToeDays | None = None
_toe_at: float = 0.0
_toe_failures: int = 0
_toe_paused_until: float = float("-inf")
_toe_lock = asyncio.Lock()


async def fetch_raw(*, force: bool = False) -> dict | None:
    """Return the raw feed, reusing a recent response when possible."""
    global _cached, _cached_at, _failed_at

    async with _lock:
        now = time.monotonic()
        fresh = _cached is not None and now - _cached_at < CACHE_TTL
        if not force and (fresh or now - _failed_at < RETRY_AFTER_FAILURE):
            return _cached

        try:
            async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
                response = await client.get(settings.SCHEDULE_URL)
                response.raise_for_status()
                _cached = response.json()
                _cached_at = time.monotonic()
        except Exception:
            _failed_at = time.monotonic()
            log.exception("Failed to fetch outage schedule")
            return _cached  # stale beats nothing

        return _cached


def primary_group() -> str | None:
    return settings.outage_group


def group_label(group: str) -> str:
    """'GPV5.2' → '5.2' — the number is what people actually know."""
    return group.removeprefix("GPV") or group


def _day_key(raw: dict, day: Day) -> str | None:
    """Feed key (a unix timestamp) for the requested day, if it is published.

    Looked up by the real date: the feed's own `today` sometimes still points at
    yesterday after its data already holds today.
    """
    wanted = now_kyiv().date() + timedelta(days=1 if day == "tomorrow" else 0)
    data = (raw.get("fact") or {}).get("data") or {}
    for key in data:
        if datetime.fromtimestamp(int(key), tz=KYIV_TZ).date() == wanted:
            return key
    return None


# Unsaid halves this close together are searched as one; longer runs have never
# appeared and would make the search slow, so they keep the plain reading.
MAX_UNSAID_RUN = 8


def _breaks_shape(levels: list[PowerLevel], run: list[int]) -> bool:
    """Whether the halves of `run` break the shape the oblenergo draws outages in.

    It marks only the 30 minutes on either side of an outage as "maybe" (checked
    against its app on 20.11 and 02.12.2026): light never touches an outage directly,
    and every "maybe" away from the day's edges touches one.
    """
    last = len(levels) - 1
    for i in range(max(run[0] - 1, 0), min(run[-1] + 2, last + 1)):
        if (
            i < last
            and (i in run or i + 1 in run)
            and {levels[i], levels[i + 1]} == {PowerLevel.ON, PowerLevel.OFF}
        ):
            return True
        if (
            levels[i] is PowerLevel.MAYBE
            and 0 < i < last
            and (i - 1 in run or i + 1 in run)
            and PowerLevel.OFF not in (levels[i - 1], levels[i + 1])
        ):
            return True
    return False


def _unsaid_runs(unsaid: list[int]) -> list[list[int]]:
    """Unsaid halves at most one half apart, which constrain each other."""
    runs: list[list[int]] = []
    for i in unsaid:
        if runs and i - runs[-1][-1] <= 2:
            runs[-1].append(i)
        else:
            runs.append([i])
    return runs


def _expand_hours(hours: dict) -> tuple[PowerLevel, ...]:
    halves: list[PowerLevel | None] = []
    for hour in range(1, 25):
        status = hours.get(str(hour), "yes")
        halves.extend(_HOURLY_MAP.get(status, (PowerLevel.ON, PowerLevel.ON)))
    unsaid = [i for i, level in enumerate(halves) if level is None]

    # The plain reading: an unsaid half is light unless the neighbouring hour is off.
    levels = list(halves)
    for i in unsaid:
        hour = i // 2 + 1
        neighbour = hours.get(str(hour - 1 if i % 2 == 0 else hour + 1))
        levels[i] = PowerLevel.OFF if neighbour == "no" else PowerLevel.ON

    # The feed squeezes (maybe, off) and (maybe, on) into one code. Where the plain
    # reading breaks the oblenergo's shape, take the reading that keeps it with the
    # fewest changes; if none does, the plain reading stays. Only the halves next to
    # a "maybe" are in question: "first"/"second" say plainly which half is out.
    beside_maybe = [i for i in unsaid if halves[i ^ 1] is PowerLevel.MAYBE]
    edges = (0, len(levels) - 1)
    for run in _unsaid_runs(beside_maybe):
        if len(run) > MAX_UNSAID_RUN or not _breaks_shape(levels, run):
            continue
        best: tuple[tuple[int, int], list[PowerLevel]] | None = None
        for choice in product((PowerLevel.ON, PowerLevel.OFF), repeat=len(run)):
            trial = levels.copy()
            for i, level in zip(run, choice):
                trial[i] = level
            if _breaks_shape(trial, run):
                continue
            changes = sum(trial[i] is not levels[i] for i in run)
            # On a tie, an outage that spills over midnight is the last resort.
            spills = sum(trial[i] is PowerLevel.OFF for i in run if i in edges)
            if best is None or (changes, spills) < best[0]:
                best = ((changes, spills), trial)
        if best is not None:
            levels = best[1]
    return tuple(levels)


def parse_day(raw: dict, day: Day = "today") -> DaySchedule | None:
    """Build a DaySchedule, or None when this day is not published for our group."""
    try:
        return _parse_day(raw, day)
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, OSError):
        # A third-party feed; a changed shape must not take the power alerts down with it.
        log.exception("Unexpected outage feed shape")
        return None


def _parse_day(raw: dict, day: Day) -> DaySchedule | None:
    group = primary_group()
    if not group:
        log.warning("OUTAGE_GROUPS is empty — cannot resolve a schedule")
        return None

    key = _day_key(raw, day)
    if not key:
        return None

    hours = ((raw.get("fact") or {}).get("data") or {}).get(key, {}).get(group)
    if not hours:
        return None

    levels = _expand_hours(hours)
    if len(levels) != SLOTS_PER_DAY:
        log.warning("Unexpected slot count %d for %s", len(levels), key)
        return None

    return DaySchedule(
        day=datetime.fromtimestamp(int(key), tz=KYIV_TZ).date(),
        group=group,
        levels=levels,
        updated_at=(raw.get("fact") or {}).get("update", ""),
        is_today=day == "today",
    )


async def _fetch_toe() -> ToeDays | None:
    """The oblenergo's days for the household; its last good answer while it fails."""
    global _toe_days, _toe_at, _toe_failures, _toe_paused_until

    path, group = toe.address_path(), primary_group()
    if path is None or group is None:
        return None

    async with _toe_lock:
        now = time.monotonic()
        fresh = _toe_days is not None and now - _toe_at < TOE_CACHE_TTL
        if fresh or now < _toe_paused_until:
            return _toe_days
        try:
            _toe_days = await toe.fetch(
                path, group_label(group), REQUEST_TIMEOUT, require_group=_toe_days is None
            )
            _toe_at = time.monotonic()
            _toe_failures = 0
        except Exception as error:
            _toe_failures += 1
            response = getattr(error, "response", None)
            pause = max(min(TOE_FIRST_PAUSE * 2 ** (_toe_failures - 1), TOE_MAX_PAUSE), _retry_after(response))
            _toe_paused_until = time.monotonic() + pause
            # Never the message of an HTTP error: it quotes the URL, which holds the address.
            detail = str(error) if isinstance(error, toe.UnexpectedAnswer) else getattr(response, "status_code", "")
            log.warning(
                "Failed to fetch the oblenergo's schedule: %s %s; next try in %d s",
                type(error).__name__, detail, pause,
            )
        return _toe_days


def _retry_after(response) -> int:
    """Seconds a 429 or 503 asks to wait (in seconds or as a date), or 0."""
    try:
        value = str(response.headers.get("Retry-After", "")).strip()
        if value.isascii() and value.isdigit():
            seconds = int(value)
        else:
            seconds = int((parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds())
    except Exception:  # absent, malformed or naive: no wish to honour
        return 0
    return min(max(seconds, 0), TOE_MAX_RETRY_AFTER)


def _wanted(day: Day) -> date:
    return now_kyiv().date() + timedelta(days=1 if day == "tomorrow" else 0)


def _toe_day(days: ToeDays, day: Day) -> DaySchedule | None:
    wanted = _wanted(day)
    levels, published = days.get(wanted, (None, ""))
    if levels is None:
        return None
    return DaySchedule(
        day=wanted,
        group=primary_group() or "",
        levels=levels,
        updated_at=published,
        is_today=day == "today",
        source="oblenergo",
    )


@dataclass(frozen=True)
class Days:
    """Today's and tomorrow's schedules; each says which source it came from."""

    today: DaySchedule | None
    tomorrow: DaySchedule | None

    def __getitem__(self, day: Day) -> DaySchedule | None:
        return self.today if day == "today" else self.tomorrow


async def load_days() -> Days | None:
    """The schedules, or None when no source has answered.

    The oblenergo's last answer is kept through its failures for TOE_TRUSTED_FOR,
    because the feed lags behind. After that each day comes from whichever source
    published it later, so a stalled feed cannot bring back a withdrawn outage.
    """
    toe_days = await _fetch_toe()
    mine = Days(_toe_day(toe_days, "today"), _toe_day(toe_days, "tomorrow")) if toe_days is not None else None
    if mine is not None and time.monotonic() - _toe_at <= TOE_TRUSTED_FOR:
        return mine

    raw = await fetch_raw()
    feed = Days(parse_day(raw, "today"), parse_day(raw, "tomorrow")) if raw is not None else None
    if mine is None:
        return feed
    if feed is None:
        # An old answer that holds no day would read as "not published" — it is not.
        return mine if mine.today or mine.tomorrow else None
    return Days(*(_later(mine[day], feed[day], _withdrawn_at(toe_days, day)) for day in ("today", "tomorrow")))


def _later(mine: DaySchedule | None, feed: DaySchedule | None, withdrawn_at: datetime | None) -> DaySchedule | None:
    """The version published later; the oblenergo's when that cannot be told."""
    if mine is None:
        if feed is not None and withdrawn_at is not None and _published(feed.updated_at) <= withdrawn_at:
            return None  # the oblenergo withdrew the day after the feed's copy was made
        return feed
    if feed is None:
        return mine
    return feed if _published(feed.updated_at) > _published(mine.updated_at) else mine


def _withdrawn_at(days: ToeDays, day: Day) -> datetime | None:
    levels, published = days.get(_wanted(day), (None, ""))
    return _published(published) if published and levels is None else None


def _published(stamp: str) -> datetime:
    try:
        return datetime.strptime(stamp.strip(), "%d.%m.%Y %H:%M")
    except ValueError:
        return datetime.min


async def get_day(day: Day = "today") -> DaySchedule | None:
    days = await load_days()
    return days[day] if days else None


def reset_cache() -> None:
    """Drop the cached answers — used by tests."""
    global _cached, _cached_at, _failed_at, _toe_days, _toe_at, _toe_failures, _toe_paused_until
    _cached, _cached_at, _failed_at = None, 0.0, float("-inf")
    _toe_days, _toe_at, _toe_failures, _toe_paused_until = None, 0.0, 0, float("-inf")


__all__ = [
    "Day",
    "Days",
    "SECONDS_PER_DAY",
    "fetch_raw",
    "get_day",
    "group_label",
    "load_days",
    "parse_day",
    "primary_group",
    "reset_cache",
]
