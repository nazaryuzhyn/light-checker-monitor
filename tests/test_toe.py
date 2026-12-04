import asyncio
import base64
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from conftest import MAYBE, OFF, ON

from app.config import settings
from app.core.timeutil import KYIV_TZ, now_kyiv
from app.services.schedule import source, toe

SLOTS = [f"{h:02d}:{m:02d}" for h in range(24) for m in (0, 30)]


def times(**changes: str) -> dict[str, str]:
    """All light, with changes given as h1730="1" for 17:30."""
    values = dict.fromkeys(SLOTS, "0")
    for key, value in changes.items():
        values[f"{key[1:3]}:{key[3:5]}"] = value
    return values


def graph(day: str, created: str, data) -> dict:
    # As the service sends them: Kyiv wall time with a "Z".
    return {"dateGraph": f"{day}T00:00:00Z", "dateCreate": f"{created}Z", "dataJson": data}


def test_an_answer_becomes_levels_by_date():
    answer = {
        "hydra:member": [
            graph("2026-12-05", "2026-12-04T21:15:01", {"5.2": {"times": times()}}),
            graph(
                "2026-12-04",
                "2026-12-04T18:42:09",
                {"3.2": {"times": times()}, "5.2": {"times": times(h1730="10", h1800="1", h1830="1")}},
            ),
        ]
    }

    days = toe.parse(answer, "5.2")

    levels, published = days[datetime(2026, 12, 4).date()]
    assert levels[34:38] == (ON, MAYBE, OFF, OFF)
    assert published == "04.12.2026 18:42"
    assert days[datetime(2026, 12, 5).date()][1] == "04.12.2026 21:15"


def test_a_day_without_our_group_is_left_out_and_an_empty_one_is_withdrawn():
    answer = {
        "hydra:member": [
            graph("2026-12-04", "2026-12-04T18:42:09", {"5.2": {"times": times()}}),
            graph("2026-12-05", "2026-12-04T21:15:01", []),
            graph("2026-12-06", "2026-12-04T21:15:01", {"3.2": {"times": times()}}),
        ]
    }
    days = toe.parse(answer, "5.2")
    assert sorted(days) == [datetime(2026, 12, 4).date(), datetime(2026, 12, 5).date()]
    assert days[datetime(2026, 12, 5).date()] == (None, "04.12.2026 21:15")


@pytest.mark.parametrize(
    "members",
    [[], [graph("2026-12-04", "2026-12-04T18:42:09", {"3.2": {"times": times()}})]],
    ids=["no days", "other groups only"],
)
def test_an_answer_with_nothing_for_our_group_is_refused(members):
    # A wrong address or group, not a schedule; taking it would shut the feed out.
    with pytest.raises(toe.UnexpectedAnswer):
        toe.parse({"hydra:member": members}, "5.2")


def test_the_latest_version_of_a_day_wins():
    answer = {
        "hydra:member": [
            graph("2026-12-04", "2026-12-04T18:42:09", {"5.2": {"times": times()}}),
            graph("2026-12-04", "2026-12-04T09:00:00", {"5.2": {"times": times(h1800="1")}}),
        ]
    }
    levels, published = toe.parse(answer, "5.2")[datetime(2026, 12, 4).date()]
    assert published == "04.12.2026 18:42"
    assert OFF not in levels


@pytest.mark.parametrize(
    "bad_times",
    [times(h1200="7"), {slot: "0" for slot in SLOTS[:-1]}],
    ids=["unknown state", "missing half hour"],
)
def test_an_answer_this_parser_does_not_know_is_refused(bad_times):
    answer = {"hydra:member": [graph("2026-12-04", "2026-12-04T18:42:09", {"5.2": {"times": bad_times}})]}
    with pytest.raises(toe.UnexpectedAnswer):
        toe.parse(answer, "5.2")


def test_the_request_asks_for_the_address_as_the_site_does(monkeypatch):
    sent = {}

    class Client:
        def __init__(self, **_):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        async def get(self, url, params, headers):
            sent.update(url=url, params=params, headers=headers)
            answer = {"hydra:member": [graph("2026-12-04", "2026-12-04T18:42:09", {"5.2": {"times": times()}})]}
            return type("R", (), {"raise_for_status": lambda self: None, "json": lambda self: answer})()

    monkeypatch.setattr(toe.httpx, "AsyncClient", Client)
    monkeypatch.setattr(toe, "now_kyiv", lambda: datetime(2026, 12, 4, 21, 57, 3, tzinfo=KYIV_TZ))

    asyncio.run(toe.fetch("1000/2000/12-Б", "5.2", timeout=5))

    assert sent["params"] == {
        "after": "2026-12-03T12:00:00+00:00",
        "before": "2026-12-05T21:57:03+00:00",
        "group": "5.2",
        "time": "1000200012-Б",
    }
    assert base64.b64decode(sent["headers"]["X-debug-key"]).decode() == "1000/2000/12-Б"


@pytest.fixture
def address(monkeypatch):
    monkeypatch.setattr(settings, "TOE_CITY_ID", 1000)
    monkeypatch.setattr(settings, "TOE_STREET_ID", 2000)
    monkeypatch.setattr(settings, "TOE_BUILDING", "12-Б")


def _today_only(levels) -> dict:
    return {now_kyiv().date(): (levels, "04.12.2026 18:42")}


def test_the_oblenergo_is_asked_first_and_the_feed_is_not_needed(monkeypatch, address):
    monkeypatch.setattr(source.toe, "fetch", AsyncMock(return_value=_today_only((ON,) * 48)))
    feed = AsyncMock()
    monkeypatch.setattr(source, "fetch_raw", feed)

    days = asyncio.run(source.load_days())

    assert days["today"].levels == (ON,) * 48
    assert days["today"].updated_at == "04.12.2026 18:42"
    assert days["tomorrow"] is None
    feed.assert_not_awaited()


def test_the_feed_serves_until_the_oblenergo_first_answers(monkeypatch, address):
    monkeypatch.setattr(source.toe, "fetch", AsyncMock(side_effect=OSError("down")))
    monkeypatch.setattr(source, "fetch_raw", AsyncMock(return_value=None))

    assert asyncio.run(source.load_days()) is None
    source.fetch_raw.assert_awaited()


def test_a_failure_after_an_answer_keeps_that_answer(monkeypatch, address):
    """Falling back to a lagging feed would announce changes that never happened."""
    monkeypatch.setattr(source.toe, "fetch", AsyncMock(return_value=_today_only((OFF,) * 48)))
    asyncio.run(source.load_days())

    monkeypatch.setattr(source, "_toe_at", source._toe_at - source.TOE_CACHE_TTL - 1)
    monkeypatch.setattr(source.toe, "fetch", AsyncMock(side_effect=OSError("down")))
    feed = AsyncMock()
    monkeypatch.setattr(source, "fetch_raw", feed)

    days = asyncio.run(source.load_days())

    source.toe.fetch.assert_awaited()
    assert days["today"].levels == (OFF,) * 48
    feed.assert_not_awaited()


def test_without_an_address_only_the_feed_is_used(monkeypatch):
    monkeypatch.setattr(settings, "TOE_CITY_ID", None)
    ask = AsyncMock()
    monkeypatch.setattr(source.toe, "fetch", ask)
    monkeypatch.setattr(source, "fetch_raw", AsyncMock(return_value=None))

    asyncio.run(source.load_days())

    ask.assert_not_awaited()


def test_after_a_failure_the_oblenergo_is_not_asked_again_at_once(monkeypatch, address):
    ask = AsyncMock(side_effect=OSError("down"))
    monkeypatch.setattr(source.toe, "fetch", ask)
    monkeypatch.setattr(source, "fetch_raw", AsyncMock(return_value=None))

    asyncio.run(source.load_days())
    asyncio.run(source.load_days())

    assert ask.await_count == 1


def test_a_failure_is_logged_without_the_address(monkeypatch, address, caplog):
    error = type("HTTPStatusError", (Exception,), {})("for url https://api-poweron.toe.com.ua/api/a_gpv_g?time=1000200012-Б")
    error.response = type("Response", (), {"status_code": 403})()
    monkeypatch.setattr(source.toe, "fetch", AsyncMock(side_effect=error))
    monkeypatch.setattr(source, "fetch_raw", AsyncMock(return_value=None))

    asyncio.run(source.load_days())

    assert "HTTPStatusError 403" in caplog.text
    assert "1000200012" not in caplog.text


def _fail_once(monkeypatch, error) -> float:
    """One failed request now; returns the pause it set, in seconds."""
    import time

    monkeypatch.setattr(source, "_toe_paused_until", float("-inf"))
    monkeypatch.setattr(source.toe, "fetch", AsyncMock(side_effect=error))
    asyncio.run(source.load_days())
    return source._toe_paused_until - time.monotonic()


def test_the_pause_after_failures_doubles_from_ten_minutes_up_to_an_hour(monkeypatch, address):
    # Never shorter than the normal interval: a failing service is not asked more often.
    monkeypatch.setattr(source, "fetch_raw", AsyncMock(return_value=None))
    pauses = [_fail_once(monkeypatch, OSError("down")) for _ in range(5)]
    assert [round(p / 60) for p in pauses] == [10, 20, 40, 60, 60]


def test_a_request_to_wait_longer_is_honoured(monkeypatch, address):
    monkeypatch.setattr(source, "fetch_raw", AsyncMock(return_value=None))
    error = OSError("429")
    error.response = type("Response", (), {"status_code": 429, "headers": {"Retry-After": "900"}})()
    assert round(_fail_once(monkeypatch, error) / 60) == 15


def test_an_answer_resets_the_pause(monkeypatch, address):
    monkeypatch.setattr(source, "fetch_raw", AsyncMock(return_value=None))
    _fail_once(monkeypatch, OSError("down"))
    _fail_once(monkeypatch, OSError("down"))
    monkeypatch.setattr(source, "_toe_paused_until", float("-inf"))
    monkeypatch.setattr(source.toe, "fetch", AsyncMock(return_value=_today_only((ON,) * 48)))
    asyncio.run(source.load_days())
    assert source._toe_failures == 0


def test_the_feed_serves_real_data_before_the_first_answer(monkeypatch, address):
    import time

    from conftest import midnight_today_ts

    feed = {"fact": {"today": str(midnight_today_ts()), "update": "04.12.2026 15:21",
                     "data": {str(midnight_today_ts()): {"GPV5.2": {str(h): "yes" for h in range(1, 25)}}}}}
    monkeypatch.setattr(source.toe, "fetch", AsyncMock(side_effect=OSError("down")))
    monkeypatch.setattr(source, "fetch_raw", AsyncMock(return_value=feed))
    monkeypatch.setattr(source, "_cached_at", time.monotonic())

    days = asyncio.run(source.load_days())

    assert days.today.source == "feed"


def test_a_newer_version_without_our_group_wins_over_an_older_one():
    answer = {
        "hydra:member": [
            graph("2026-12-04", "2026-12-04T09:00:00", {"5.2": {"times": times(h1800="1")}}),
            graph("2026-12-04", "2026-12-04T18:42:09", []),
            graph("2026-12-05", "2026-12-04T21:15:01", {"5.2": {"times": times()}}),
        ]
    }
    days = toe.parse(answer, "5.2")
    assert days[datetime(2026, 12, 4).date()] == (None, "04.12.2026 18:42")


def test_retry_after_as_a_date_and_a_cap():
    from email.utils import format_datetime
    from datetime import timezone

    in_ten_minutes = format_datetime(datetime.now(timezone.utc) + timedelta(minutes=10), usegmt=True)
    response = type("Response", (), {"headers": {"Retry-After": in_ten_minutes}})()
    assert 580 <= source._retry_after(response) <= 600
    response.headers = {"Retry-After": "2592000"}
    assert source._retry_after(response) == source.TOE_MAX_RETRY_AFTER


def test_a_real_http_error_is_logged_without_the_address(monkeypatch, address, caplog):
    import httpx

    request = httpx.Request("GET", "https://api-poweron.toe.com.ua/api/a_gpv_g?time=1000200012-Б")
    response = httpx.Response(403, request=request)
    error = httpx.HTTPStatusError("x", request=request, response=response)
    error.args = (str(error),)
    monkeypatch.setattr(source.toe, "fetch", AsyncMock(side_effect=httpx.HTTPStatusError(
        f"Client error '403 Forbidden' for url '{request.url}'", request=request, response=response)))
    monkeypatch.setattr(source, "fetch_raw", AsyncMock(return_value=None))

    asyncio.run(source.load_days())

    assert "HTTPStatusError 403" in caplog.text
    assert "1000200012" not in caplog.text and "a_gpv_g" not in caplog.text


def _feed_with_today(update: str, levels_off_from: int | None = None) -> dict:
    from conftest import midnight_today_ts

    hours = {str(h): "yes" for h in range(1, 25)}
    if levels_off_from is not None:
        hours |= {str(h): "no" for h in range(levels_off_from, 25)}
    key = str(midnight_today_ts())
    return {"fact": {"today": key, "update": update, "data": {key: {"GPV5.2": hours}}}}


def _oblenergo_down_for(monkeypatch, hours: float, feed_answer):
    """The oblenergo answered (today all light, published 04.12 18:42), then fell silent."""
    monkeypatch.setattr(source.toe, "fetch", AsyncMock(return_value=_today_only((ON,) * 48)))
    asyncio.run(source.load_days())
    monkeypatch.setattr(source, "_toe_at", source._toe_at - hours * 3600)
    monkeypatch.setattr(source.toe, "fetch", AsyncMock(side_effect=OSError("down")))
    monkeypatch.setattr(source, "fetch_raw", AsyncMock(return_value=feed_answer))
    return asyncio.run(source.load_days())


def test_within_two_hours_the_oblenergo_keeps_its_place(monkeypatch, address):
    days = _oblenergo_down_for(monkeypatch, 1.9, _feed_with_today("04.12.2026 23:00", levels_off_from=18))
    assert days.today.source == "oblenergo"


def test_after_two_hours_a_day_the_feed_published_later_comes_from_the_feed(monkeypatch, address):
    days = _oblenergo_down_for(monkeypatch, 2.1, _feed_with_today("04.12.2026 23:00", levels_off_from=18))
    assert days.today.source == "feed"


def test_a_stalled_feed_cannot_bring_back_a_withdrawn_outage(monkeypatch, address):
    # 04.12: the feed stalled at 15:21 with an evening outage the oblenergo withdrew at 18:42.
    days = _oblenergo_down_for(monkeypatch, 2.1, _feed_with_today("04.12.2026 15:21", levels_off_from=18))
    assert days.today.source == "oblenergo"
    assert OFF not in days.today.levels


def test_an_old_answer_still_beats_nothing(monkeypatch, address):
    days = _oblenergo_down_for(monkeypatch, 2.1, None)
    assert days.today.source == "oblenergo"


def test_once_the_address_proved_itself_a_withdrawn_day_is_not_a_failure(monkeypatch, address):
    answer = {"hydra:member": [graph("2026-12-04", "2026-12-04T18:42:09", [])]}
    assert toe.parse(answer, "5.2", require_group=False) == {datetime(2026, 12, 4).date(): (None, "04.12.2026 18:42")}
    with pytest.raises(toe.UnexpectedAnswer):
        toe.parse(answer, "5.2")  # the first answer must show our group
    with pytest.raises(toe.UnexpectedAnswer):
        toe.parse({"hydra:member": []}, "5.2", require_group=False)  # nothing at all


def test_a_refusal_is_logged_with_its_reason(monkeypatch, address, caplog):
    monkeypatch.setattr(source.toe, "fetch", AsyncMock(side_effect=toe.UnexpectedAnswer("no day for group 5.2")))
    monkeypatch.setattr(source, "fetch_raw", AsyncMock(return_value=None))
    asyncio.run(source.load_days())
    assert "UnexpectedAnswer no day for group 5.2" in caplog.text


def test_retry_after_with_odd_digits_is_ignored():
    response = type("Response", (), {"headers": {"Retry-After": "²"}})()
    assert source._retry_after(response) == 0


def test_empty_address_settings_mean_not_set():
    from app.config import Settings

    loaded = Settings(BOT_TOKEN="x", DATABASE_URL="x", ESP_API_KEY="x", TOE_CITY_ID="", TOE_BUILDING=" ")
    assert loaded.TOE_CITY_ID is None and loaded.TOE_BUILDING is None


@pytest.mark.parametrize(
    "members",
    [
        [graph("2026-12-04", "2026-12-04T18:42:09", ["5.2"])],  # a list that is not empty
        [graph("2026-12-04", "2026-12-04T18:42:09", {"GPV5.2": {"times": times()}})],  # a renamed group
    ],
    ids=["unknown shape", "other groups only"],
)
def test_after_the_address_proved_itself_a_changed_shape_is_still_refused(members):
    with pytest.raises(toe.UnexpectedAnswer):
        toe.parse({"hydra:member": members}, "5.2", require_group=False)


def _withdrawn_today_then_down(monkeypatch, feed_update: str):
    from conftest import midnight_today_ts

    today = now_kyiv().date()
    monkeypatch.setattr(source.toe, "fetch", AsyncMock(return_value={today: (None, "04.12.2026 18:42")}))
    asyncio.run(source.load_days())
    monkeypatch.setattr(source, "_toe_at", source._toe_at - 2.1 * 3600)
    monkeypatch.setattr(source.toe, "fetch", AsyncMock(side_effect=OSError("down")))
    monkeypatch.setattr(source, "fetch_raw", AsyncMock(return_value=_feed_with_today(feed_update, levels_off_from=18)))
    return asyncio.run(source.load_days())


def test_an_older_feed_cannot_bring_back_a_day_the_oblenergo_withdrew(monkeypatch, address):
    assert _withdrawn_today_then_down(monkeypatch, "04.12.2026 15:21").today is None


def test_a_feed_published_after_the_withdrawal_serves_the_day(monkeypatch, address):
    assert _withdrawn_today_then_down(monkeypatch, "04.12.2026 23:00").today.source == "feed"


def test_an_old_answer_with_no_days_and_no_feed_is_unavailable(monkeypatch, address):
    monkeypatch.setattr(source.toe, "fetch", AsyncMock(return_value={now_kyiv().date() - timedelta(days=3): ((ON,) * 48, "01.12.2026 10:00")}))
    asyncio.run(source.load_days())
    monkeypatch.setattr(source, "_toe_at", source._toe_at - 2.1 * 3600)
    monkeypatch.setattr(source.toe, "fetch", AsyncMock(side_effect=OSError("down")))
    monkeypatch.setattr(source, "fetch_raw", AsyncMock(return_value=None))

    assert asyncio.run(source.load_days()) is None
