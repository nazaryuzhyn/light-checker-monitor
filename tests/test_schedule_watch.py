from dataclasses import replace
from datetime import date, datetime, timedelta

from conftest import MAYBE, OFF, ON, at, schedule

from app.core.timeutil import KYIV_TZ

from app.services.schedule_watch import due_reminders, schedule_notices

# Group 5.2 on 20.11.2026: possible 13:00–13:30, outage 13:30–17:30, possible 17:30–18:00.
DAY = schedule((ON, 13), (MAYBE, 0.5), (OFF, 4), (MAYBE, 0.5), (ON, 6))


def test_a_new_day_is_announced_once():
    seen = {}

    assert schedule_notices(seen, [DAY]) == [
        "📅 *Зʼявився графік на сьогодні*\n\nБез світла:\n• 13:30 – 17:30 · можливо з 13:00 до 18:00"
    ]
    assert schedule_notices(seen, [DAY]) == []


def test_a_changed_day_is_announced():
    seen = {DAY.day: ("feed", schedule((ON, 24)).levels)}

    assert schedule_notices(seen, [DAY]) == [
        "🔄 *Графік на сьогодні змінився*\n\nБез світла:\n• 13:30 – 17:30 · можливо з 13:00 до 18:00"
    ]


def test_a_day_without_outages_says_so():
    assert schedule_notices({}, [schedule((ON, 24), is_today=False)]) == [
        "📅 *Зʼявився графік на завтра*\n\nВідключень не заплановано"
    ]


def test_the_reminder_is_due_half_an_hour_before_the_earliest_possible_start():
    assert due_reminders([DAY], at(12, 0), at(12, 29)) == []
    assert [o.start for o in due_reminders([DAY], at(12, 29), at(12, 30))] == [26]
    assert due_reminders([DAY], at(12, 30), at(12, 31)) == []


def test_a_late_check_still_sends_the_reminder():
    # A slow round of notices can push the next check well past the reminder time.
    assert [o.start for o in due_reminders([DAY], at(12, 29), at(12, 34))] == [26]


def test_the_hour_repeated_when_clocks_go_back_reminds_once():
    # 25.10.2026: 03:00–03:59 happens twice. An outage at 04:00 is reminded 30 real
    # minutes before it, which is the second 03:30 — and only then.
    day = replace(schedule((ON, 4), (OFF, 2), (ON, 18)), day=date(2026, 10, 25))
    def kyiv(minute: int, fold: int) -> datetime:
        return datetime(2026, 10, 25, 3, minute, tzinfo=KYIV_TZ, fold=fold)

    assert due_reminders([day], kyiv(29, fold=0), kyiv(31, fold=0)) == []
    assert len(due_reminders([day], kyiv(29, fold=1), kyiv(31, fold=1))) == 1


def test_no_reminder_once_the_outage_has_begun():
    # A check delayed past 13:00 (the earliest possible start) would warn too late.
    assert due_reminders([DAY], at(12, 29), at(13, 1)) == []


def test_a_switch_of_source_is_not_announced_as_a_change(monkeypatch):
    """After a start on the feed, the oblenergo's first answer is a new baseline, not news."""
    import asyncio
    from unittest.mock import AsyncMock

    from app.services import schedule_watch
    from app.services.schedule.source import Days

    from app.core.timeutil import now_kyiv

    today = replace(DAY, day=now_kyiv().date())
    # The feed's guess at 13:30 came out as light; the oblenergo has it off.
    feed_day = replace(today, levels=today.levels[:27] + (ON,) + today.levels[28:])
    mine = replace(today, source="oblenergo")
    tomorrow = replace(mine, day=today.day + timedelta(days=1), is_today=False)
    changed = replace(mine, levels=schedule((ON, 20), (OFF, 2), (ON, 2)).levels)
    answers = [
        Days(feed_day, None),
        Days(mine, tomorrow),  # today moved source: old news; tomorrow is new
        Days(changed, tomorrow),  # a real change from the same source
    ]
    monkeypatch.setattr(schedule_watch, "load_days", AsyncMock(side_effect=answers))
    monkeypatch.setattr(schedule_watch.asyncio, "sleep", AsyncMock(side_effect=[None, None, None, asyncio.CancelledError]))
    notify = AsyncMock()
    monkeypatch.setattr(schedule_watch, "notify_all", notify)

    try:
        asyncio.run(schedule_watch.watch_schedule(AsyncMock()))
    except asyncio.CancelledError:
        pass

    sent = [call.args[1] for call in notify.await_args_list]
    assert len(sent) == 2
    assert sent[0].startswith("📅 *Зʼявився графік на завтра*")
    assert sent[1].startswith("🔄 *Графік на сьогодні змінився*")


def test_a_day_the_new_source_publishes_later_is_not_a_change(monkeypatch):
    """oblenergo(today, tomorrow) -> feed(today) -> feed(today, tomorrow): nothing to tell."""
    import asyncio
    from unittest.mock import AsyncMock

    from app.core.timeutil import now_kyiv
    from app.services import schedule_watch
    from app.services.schedule.source import Days

    mine = replace(DAY, day=now_kyiv().date(), source="oblenergo")
    tomorrow = replace(mine, day=mine.day + timedelta(days=1), is_today=False)
    # Each differs from the oblenergo's only in a half the feed has to guess.
    feed_today = replace(mine, source="feed", levels=mine.levels[:34] + (ON,) + mine.levels[35:])
    feed_tomorrow = replace(tomorrow, source="feed", levels=tomorrow.levels[:27] + (ON,) + tomorrow.levels[28:])
    answers = [Days(mine, tomorrow), Days(feed_today, None), Days(feed_today, feed_tomorrow)]
    monkeypatch.setattr(schedule_watch, "load_days", AsyncMock(side_effect=answers))
    monkeypatch.setattr(schedule_watch.asyncio, "sleep", AsyncMock(side_effect=[None, None, None, asyncio.CancelledError]))
    notify = AsyncMock()
    monkeypatch.setattr(schedule_watch, "notify_all", notify)

    try:
        asyncio.run(schedule_watch.watch_schedule(AsyncMock()))
    except asyncio.CancelledError:
        pass

    notify.assert_not_awaited()


def test_a_real_change_made_while_on_the_other_source_is_announced():
    # 04.12: the feed still had 18:00–21:00 when the oblenergo came back with no outage.
    feed = replace(DAY, levels=schedule((ON, 17.5), (MAYBE, 0.5), (OFF, 3), (MAYBE, 0.5), (ON, 2.5)).levels)
    seen = {DAY.day: ("feed", feed.levels)}
    cancelled = replace(DAY, levels=(ON,) * 48, source="oblenergo")

    assert schedule_notices(seen, [cancelled]) == ["🔄 *Графік на сьогодні змінився*\n\nВідключень не заплановано"]


def test_only_the_guessed_halves_are_forgiven():
    from app.services.schedule_watch import differs_beyond_guesses

    guessed = DAY.levels[:27] + (ON,) + DAY.levels[28:]  # 13:30 shares its hour with "maybe" 13:00
    shifted = DAY.levels[:30] + (ON,) + DAY.levels[31:]  # 15:00 does not
    assert not differs_beyond_guesses(feed=guessed, other=DAY.levels)
    assert differs_beyond_guesses(feed=shifted, other=DAY.levels)


def test_a_whole_maybe_hour_in_the_feed_is_not_a_guess():
    from app.services.schedule_watch import differs_beyond_guesses

    # Two outages merged: the feed's "maybe" hour 14:00–15:00 is now off in the oblenergo's.
    feed = schedule((ON, 12), (OFF, 2), (MAYBE, 1), (OFF, 2), (ON, 7)).levels
    merged = schedule((ON, 12), (OFF, 5), (ON, 7)).levels
    assert differs_beyond_guesses(feed=feed, other=merged)
