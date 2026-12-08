"""Background watcher that tells subscribers about schedule changes and upcoming outages."""

import asyncio
import logging
from datetime import date, datetime, time, timedelta

from telegram import Bot

from app.bot import texts
from app.bot.notifications import notify_all
from app.core.timeutil import KYIV_TZ, now_kyiv
from app.models import Notice
from app.services.schedule import DaySchedule
from app.services.schedule.models import MINUTES_PER_SLOT, Outage, PowerLevel
from app.services.schedule.source import load_days
from app.state import power_state

log = logging.getLogger(__name__)

CHECK_INTERVAL = 60
REMINDER_LEAD = timedelta(minutes=30)

Levels = tuple[PowerLevel, ...]
Seen = tuple[str, Levels]  # the source a day came from, and its levels


def outage_start(schedule: DaySchedule, outage: Outage) -> datetime:
    midnight = datetime.combine(schedule.day, time(), tzinfo=KYIV_TZ)
    return midnight + timedelta(minutes=outage.start * MINUTES_PER_SLOT)


def differs_beyond_guesses(feed: Levels, other: Levels, since: int = 0) -> bool:
    """Whether the oblenergo's reading differs from the feed's in more than its guesses.

    The feed names only one half of an hour that has a "maybe" half; the other half is
    worked out by the reader and may come out otherwise than the oblenergo has it.
    """
    return any(
        feed[i] != other[i] and not (feed[i ^ 1] is PowerLevel.MAYBE and feed[i] is not PowerLevel.MAYBE)
        for i in range(since, len(feed))
    )


def schedule_notices(seen: dict[date, Seen], schedules: list[DaySchedule], now: datetime) -> list[str]:
    """Messages for days that appeared or changed since the last look; updates `seen`.

    A change only in hours already past is not news.
    When a day moves to the other source, a difference only in the guessed halves is
    the two readings, not news; anything more is a real change made meanwhile.
    """
    notices = []
    for schedule in schedules:
        before = seen.get(schedule.day)
        since = schedule.first_slot_ahead(now)
        if before is None:
            notices.append(texts.schedule_published(schedule, now))
        elif before[0] == schedule.source:
            if before[1][since:] != schedule.levels[since:]:
                notices.append(texts.schedule_changed(schedule, now))
        else:
            feed, other = (before[1], schedule.levels) if before[0] == "feed" else (schedule.levels, before[1])
            if differs_beyond_guesses(feed, other, since):
                notices.append(texts.schedule_changed(schedule, now))
        seen[schedule.day] = (schedule.source, schedule.levels)
    return notices


def due_reminders(schedules: list[DaySchedule], since: datetime, now: datetime) -> list[Outage]:
    """Outages whose reminder time fell between the previous check and this one.

    An outage that has already begun is skipped: after a long gap between checks a
    "soon" would come too late.
    """
    # Compared as instants: with one tzinfo Python compares wall clocks, and the
    # hour repeated when clocks go back would remind twice.
    due = []
    for schedule in schedules:
        for outage in schedule.outages:
            starts = outage_start(schedule, outage).timestamp()
            opens = starts - REMINDER_LEAD.total_seconds()
            if since.timestamp() < opens <= now.timestamp() < starts:
                due.append(outage)
    return due


async def watch_schedule(bot: Bot) -> None:
    seen: dict[date, Seen] | None = None
    # Starting from the start time means a restart never repeats a reminder.
    checked_at = now_kyiv()
    while True:
        await asyncio.sleep(CHECK_INTERVAL)
        try:
            days = await load_days()
            if days is None:
                continue  # a failed download says nothing about the schedule
            schedules = [s for s in (days.today, days.tomorrow) if s]

            if seen is None:
                seen = {s.day: (s.source, s.levels) for s in schedules}  # first look after a start
            else:
                for message in schedule_notices(seen, schedules, now_kyiv()):
                    await notify_all(bot, message, Notice.SCHEDULE_CHANGES)

            now = now_kyiv()
            due = due_reminders(schedules, checked_at, now)
            checked_at = now
            # Already dark: "an outage is coming" would only confuse.
            if power_state.power_is_on:
                for outage in due:
                    await notify_all(bot, texts.outage_reminder(outage), Notice.REMINDERS)

            seen = {day: levels for day, levels in seen.items() if day >= now.date()}
        except Exception:
            log.exception("watch_schedule iteration failed")
