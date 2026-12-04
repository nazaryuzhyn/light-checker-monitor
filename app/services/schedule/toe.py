"""The oblenergo's own schedule service (poweron.toe.com.ua), asked for one address."""

import base64
from datetime import date, datetime, timedelta

import httpx

from app.config import settings
from app.core.timeutil import now_kyiv
from app.services.schedule.models import PowerLevel

API_URL = "https://api-poweron.toe.com.ua/api/a_gpv_g"
SITE_URL = "https://poweron.toe.com.ua"
USER_AGENT = "Mozilla/5.0 (compatible; LightCheckerMonitor)"

_LEVELS = {"0": PowerLevel.ON, "1": PowerLevel.OFF, "10": PowerLevel.MAYBE}
_SLOTS = [f"{hour:02d}:{minute:02d}" for hour in range(24) for minute in (0, 30)]

Levels = tuple[PowerLevel, ...]


class UnexpectedAnswer(Exception):
    """The service answered with something this parser does not know."""


def address_path() -> str | None:
    """'city/street/building' as the site builds it, or None when not configured."""
    building = (settings.TOE_BUILDING or "").strip() or None
    parts = (settings.TOE_CITY_ID, settings.TOE_STREET_ID, building)
    return None if None in parts else "/".join(str(part) for part in parts)


async def fetch(
    path: str, group: str, timeout: float, *, require_group: bool = True
) -> dict[date, tuple[Levels | None, str]]:
    """The published days for one address: levels and the publication time, by date."""
    now = now_kyiv()
    today = now.date()
    params = {
        "after": f"{today - timedelta(days=1)}T12:00:00+00:00",
        # Answers are cached by URL for hours; a new time of day asks afresh.
        "before": f"{today + timedelta(days=1)}T{now:%H:%M:%S}+00:00",
        "group": group,
        "time": path.replace("/", ""),
    }
    headers = {
        "Accept": "application/json",
        "Origin": SITE_URL,
        "Referer": f"{SITE_URL}/",
        "User-Agent": USER_AGENT,
        "X-debug-key": base64.b64encode(path.encode()).decode(),
    }
    async with httpx.AsyncClient(timeout=timeout) as client:
        response = await client.get(API_URL, params=params, headers=headers)
        response.raise_for_status()
    return parse(response.json(), group, require_group=require_group)


def parse(
    answer: dict, group: str, *, require_group: bool = True
) -> dict[date, tuple[Levels | None, str]]:
    """Days by date, each from its latest version, with its publication time.

    A day whose latest version is empty is withdrawn: kept with levels None, so an
    older copy of it elsewhere cannot outrank the withdrawal. The answer is refused
    when it holds no days, when a day's data has an unknown shape, and when no day has
    data for `group` — unless, after the address has proved itself (`require_group`
    False), the days without it are all withdrawn ones.
    """
    latest: dict[date, tuple[datetime, dict | list]] = {}
    days: dict[date, tuple[Levels | None, str]] = {}
    try:
        for graph in answer["hydra:member"]:
            data = graph["dataJson"]
            if not isinstance(data, (dict, list)) or (isinstance(data, list) and data):
                raise TypeError("unknown dataJson shape")
            # Both timestamps say "Z" but carry Kyiv wall time.
            day = date.fromisoformat(graph["dateGraph"][:10])
            published = datetime.fromisoformat(graph["dateCreate"][:19])
            if day not in latest or published > latest[day][0]:
                latest[day] = (published, data)
        for day, (published, data) in latest.items():
            stamp = f"{published:%d.%m.%Y %H:%M}"
            if not data:
                days[day] = (None, stamp)
            elif group in data:
                times = data[group]["times"]
                days[day] = (tuple(_LEVELS[times[slot]] for slot in _SLOTS), stamp)
    except (KeyError, TypeError, ValueError) as error:
        raise UnexpectedAnswer(f"{type(error).__name__}: {error}") from error
    if not latest:
        raise UnexpectedAnswer("no days at all")
    if not any(levels is not None for levels, _ in days.values()) and (require_group or not days):
        raise UnexpectedAnswer(f"no day for group {group}")
    return days
