from itertools import product

from conftest import MAYBE, OFF, ON, midnight_today_ts

from app.services.schedule.models import PowerLevel
from app.services.schedule.source import SECONDS_PER_DAY, group_label, parse_day

HOURS_ALL_ON = {str(h): "yes" for h in range(1, 25)}


def feed(*, today_ts: int | None = None, groups: dict | None = None, extra: dict | None = None):
    key = str(today_ts if today_ts is not None else midnight_today_ts())
    data = {key: groups if groups is not None else {"GPV5.2": dict(HOURS_ALL_ON)}}
    data.update(extra or {})
    return {"fact": {"today": key, "update": "14.08.2026 07:40", "data": data}}


def levels_of(changes: dict[str, str]) -> tuple[PowerLevel, ...]:
    day = parse_day(feed(groups={"GPV5.2": dict(HOURS_ALL_ON) | changes}), "today")
    assert day is not None
    return day.levels


def test_hourly_statuses_expand_into_half_hour_slots():
    # Feed key N covers the hour ending at N:00 — key "10" is 09:00–10:00.
    levels = levels_of({"10": "no", "12": "maybe"})
    assert levels[16:24] == (ON, ON, OFF, OFF, ON, ON, MAYBE, MAYBE)


def test_a_half_hour_code_next_to_an_outage_extends_it():
    # Group 5.2 on 20.11.2026, checked against the oblenergo's own schedule:
    # possible 13:00–13:30, outage 13:30–17:30, possible 17:30–18:00.
    levels = levels_of({"14": "mfirst", "15": "no", "16": "no", "17": "no", "18": "msecond"})
    assert levels[25:37] == (ON, MAYBE) + (OFF,) * 8 + (MAYBE, ON)


def test_a_half_hour_code_next_to_light_leaves_the_other_half_on():
    levels = levels_of({"10": "no", "11": "mfirst", "13": "msecond", "14": "no"})
    assert levels[20:22] == (MAYBE, ON)
    assert levels[24:26] == (ON, MAYBE)


def test_half_hour_outages():
    levels = levels_of({"12": "first", "14": "second"})
    assert levels[22:24] == (OFF, ON)
    assert levels[26:28] == (ON, OFF)


def test_a_stale_feed_is_refused_rather_than_shown_as_today():
    assert parse_day(feed(today_ts=midnight_today_ts() - SECONDS_PER_DAY), "today") is None


def test_today_is_found_even_when_the_feed_still_calls_yesterday_today():
    yesterday = midnight_today_ts() - SECONDS_PER_DAY
    today_key = str(midnight_today_ts())
    raw = feed(today_ts=yesterday, extra={today_key: {"GPV5.2": dict(HOURS_ALL_ON)}})

    day = parse_day(raw, "today")

    assert day is not None
    assert day.is_today


def test_tomorrow_is_found_when_today_is_missing():
    tomorrow_key = str(midnight_today_ts() + SECONDS_PER_DAY)
    raw = feed(extra={tomorrow_key: {"GPV5.2": dict(HOURS_ALL_ON)}})
    del raw["fact"]["data"][str(midnight_today_ts())]

    assert parse_day(raw, "today") is None
    assert parse_day(raw, "tomorrow") is not None


def test_missing_group_yields_nothing():
    assert parse_day(feed(groups={"GPV1.1": dict(HOURS_ALL_ON)}), "today") is None


def test_tomorrow_only_when_the_feed_actually_publishes_it():
    assert parse_day(feed(), "tomorrow") is None

    tomorrow_key = str(midnight_today_ts() + SECONDS_PER_DAY)
    raw = feed(extra={tomorrow_key: {"GPV5.2": dict(HOURS_ALL_ON)}})
    day = parse_day(raw, "tomorrow")

    assert day is not None
    assert not day.is_today


def test_group_label_drops_the_feed_prefix():
    assert group_label("GPV5.2") == "5.2"
    assert group_label("5.2") == "5.2"


def test_a_feed_of_an_unexpected_shape_yields_nothing():
    assert parse_day({"fact": {"data": {"not-a-timestamp": {}}}}, "today") is None
    assert parse_day({"fact": {"data": []}}, "today") is None


def test_a_half_hour_outage_between_two_margins():
    # Group 5.2 on 02.12.2026, checked against the oblenergo's own schedule:
    # possible 21:00–21:30, outage 21:30–22:00, possible 22:00–22:30.
    levels = levels_of({"22": "mfirst", "23": "mfirst"})
    assert levels[41:46] == (ON, MAYBE, OFF, MAYBE, ON)


def test_a_half_hour_outage_between_two_margins_in_second_halves():
    # Possible 20:30–21:00, outage 21:00–21:30, possible 21:30–22:00.
    levels = levels_of({"21": "msecond", "22": "msecond"})
    assert levels[40:45] == (ON, MAYBE, OFF, MAYBE, ON)


def test_the_whole_day_of_02_12_2026():
    levels = levels_of({"12": "mfirst", "13": "no", "14": "mfirst", "22": "mfirst", "23": "mfirst"})
    off = [i for i, level in enumerate(levels) if level is OFF]
    maybe = [i for i, level in enumerate(levels) if level is MAYBE]
    assert off == [23, 24, 25, 43]  # 11:30–13:00 and 21:30–22:00
    assert maybe == [22, 26, 42, 44]  # 11:00, 13:00, 21:00, 22:00


def test_a_one_hour_outage_between_two_margins():
    # Possible 15:00–15:30, outage 15:30–16:30, possible 16:30–17:00 (25.11.2026, group 5.1).
    # Expected values come from the margin shape, not from the oblenergo's app.
    levels = levels_of({"16": "mfirst", "17": "msecond"})
    assert levels[29:35] == (ON, MAYBE, OFF, OFF, MAYBE, ON)


def test_a_margin_pair_right_after_an_outage_is_part_of_it():
    # Expected values come from the margin shape; the oblenergo's app has not shown it.
    levels = levels_of({"10": "no", "11": "mfirst", "12": "msecond"})
    assert levels[18:24] == (OFF, OFF, MAYBE, OFF, OFF, MAYBE)


def test_a_margin_at_midnight_closes_an_outage_from_the_day_before():
    # 21.11.2026, groups 4.2 and 6.1: the outage ran over midnight until 00:30.
    levels = levels_of({"1": "msecond"})
    assert levels[:3] == (OFF, MAYBE, ON)


def test_the_whole_day_of_20_11_2026():
    levels = levels_of(
        {"14": "mfirst", "15": "no", "16": "no", "17": "no", "18": "msecond",
         "22": "mfirst", "23": "no", "24": "no"}
    )
    assert levels == (ON,) * 26 + (MAYBE,) + (OFF,) * 8 + (MAYBE,) + (ON,) * 6 + (MAYBE,) + (OFF,) * 5


def test_a_margin_at_the_end_of_the_day_opens_an_outage_past_midnight():
    levels = levels_of({"24": "mfirst"})
    assert levels[45:] == (ON, MAYBE, OFF)


def test_at_the_day_edges_the_outage_stays_inside_the_day():
    # Both readings fit the margin shape; the one that does not spill over midnight wins.
    assert levels_of({"22": "no", "23": "mfirst", "24": "mfirst"})[42:] == (OFF, OFF, MAYBE, OFF, MAYBE, ON)
    assert levels_of({"1": "msecond", "2": "msecond", "3": "no"})[:6] == (ON, MAYBE, OFF, MAYBE, OFF, OFF)


def test_a_lone_margin_with_light_on_both_sides_keeps_the_plain_reading():
    # Key "12" is 11:00–12:00, slots 22 and 23.
    assert levels_of({"12": "mfirst"})[21:25] == (ON, MAYBE, ON, ON)
    assert levels_of({"12": "msecond"})[21:25] == (ON, ON, MAYBE, ON)


def _plain(changes: dict[str, str]) -> tuple:
    """The reading before the margin shape: an unsaid half is light unless the neighbouring hour is off."""
    hours = dict(HOURS_ALL_ON) | changes
    codes = {"yes": (ON, ON), "no": (OFF, OFF), "mfirst": (MAYBE, None), "msecond": (None, MAYBE)}
    out = []
    for hour in range(1, 25):
        first, second = codes[hours[str(hour)]]
        out.append(first or (OFF if hours.get(str(hour - 1)) == "no" else ON))
        out.append(second or (OFF if hours.get(str(hour + 1)) == "no" else ON))
    return tuple(out)


def _fits_shape(levels: tuple) -> bool:
    if any({a, b} == {ON, OFF} for a, b in zip(levels, levels[1:])):
        return False
    return all(OFF in (levels[i - 1], levels[i + 1]) for i in range(1, 47) if levels[i] is MAYBE)


def test_a_reading_that_already_fits_the_shape_never_changes():
    for combo in product(["yes", "no", "mfirst", "msecond"], repeat=4):
        changes = {str(10 + k): code for k, code in enumerate(combo)}
        plain = _plain(changes)
        if _fits_shape(plain):
            assert levels_of(changes) == plain, changes
