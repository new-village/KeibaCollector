import json
import logging
from datetime import date, datetime, time, timedelta
from threading import Event
from unittest.mock import Mock

import keibascraper as ks
import pytest
import requests
from keibascraper import jra
from test_live import Day

from keiba_collector import feed, jobs, live, race_calendar
from keiba_collector.odds import JST

OPENING = date(2027, 1, 4)
IDS = ["2027010406010101", "2027010408010101"]


def missing(day):
    return ks.ParseError(f"Missing meeting links for {day} (d)")


def row(day, weekday, *venues):
    return {
        "date": str(day),
        "day": weekday,
        "info": [{"race": [{"name": name} for name in venues]}],
    }


@pytest.fixture
def programme(monkeypatch):
    get = Mock()
    get.return_value.json.return_value = [
        {
            "month": "1",
            "data": [
                row(4, "月曜", "1回中山", "1回京都"),
                row(1, "金"),
                row(2, "土"),
                row(5, "火曜", "1回中山", "1回京都"),
            ],
        }
    ]
    monkeypatch.setattr(race_calendar.requests, "get", get)
    race_calendar.meeting_days.cache_clear()
    yield get
    race_calendar.meeting_days.cache_clear()


def daily(day, *responses):
    client = Day({rid: time(10) for rid in IDS})
    client.current = datetime.combine(day, time(8, 30), JST)
    client.race_list.side_effect = responses
    return client


def calendars(root):
    return [json.loads(p.read_bytes()) for p in (root / feed.CALENDAR).rglob("*.json")]


@pytest.mark.parametrize(
    "day", [date(2026, 12, 31), *(date(2027, 1, n) for n in (1, 2, 3))]
)
def test_confirmed_holiday(tmp_path, programme, day):
    if day.month == 12:
        programme.return_value.json.return_value = [
            {"month": "12", "data": [row(27, "日曜", "5回中山")]}
        ]
    client = daily(day, missing(day))
    client.run(tmp_path)
    assert not client.calls
    assert calendars(tmp_path) == [
        {
            "version": 1,
            "day": day.isoformat(),
            "started_at": client.current.isoformat(),
            "race_ids": [],
        }
    ]
    programme.assert_called_once_with(
        f"https://www.jra.go.jp/keiba/common/calendar/json/{day:%Y%m}.json", timeout=8
    )


def test_pinned_scraper_publication_page(monkeypatch, programme):
    html = """<title>出馬表 開催選択　JRA</title>
    <div id="contentsBody"><div id="main">
    <div class="contents_header"><h2>今週の出馬表</h2></div>
    <div id="schedule_list"><div class="block_header"><h2>出馬表掲載スケジュール</h2></div>
    <ul class="schedule"><li><span class="cap">木曜日</span>
    <span class="txt">土曜日開催の出馬表</span></li></ul></div></div></div>"""
    first = date(2027, 1, 1)
    monkeypatch.setattr(jra, "today", lambda: first)
    with ks.Client() as client:
        monkeypatch.setattr(client, "_request", lambda *_: html)
        assert race_calendar.published_races(client, first) == []
        with pytest.raises(ks.ParseError, match="Scheduled JRA meeting"):
            race_calendar.published_races(client, OPENING)


def test_two_tracks_after_delayed_publication(tmp_path, programme):
    client = daily(OPENING, missing(OPENING), [], IDS[::-1] + IDS)
    client.run(tmp_path)
    assert client.race_list.call_count == 3
    assert programme.call_count == 1
    (calendar,) = calendars(tmp_path)
    assert calendar["race_ids"] == IDS
    assert {rid for kind, rid, _ in client.calls if kind == "entry"} == set(IDS)


def test_missing_scheduled_day_never_publishes_empty(tmp_path, programme):
    client = daily(OPENING)
    client.race_list.side_effect = None
    client.race_list.return_value = []
    with pytest.raises(ks.ParseError, match="Scheduled JRA meeting"):
        client.run(tmp_path)
    assert client.current.time() == time(8, 40)
    assert client.race_list.call_count == 11
    assert not calendars(tmp_path)
    assert not client.calls


def test_do_not_supersede_an_actual_meeting(tmp_path, programme):
    client = daily(OPENING, ks.FetchError("timeout"), IDS)
    client.run(tmp_path)
    assert calendars(tmp_path)[0]["race_ids"] == IDS
    programme.assert_not_called()


def test_stop_during_retry(tmp_path, programme):
    client = daily(OPENING, missing(OPENING))
    stop = Event()
    live.collect_day(
        tmp_path,
        client,
        live.Settings.read(),
        now=lambda: client.current,
        sleep=lambda _: stop.set(),
        stopping=stop,
    )
    client.race_list.assert_called_once()
    assert not calendars(tmp_path)


@pytest.mark.parametrize(
    "cause",
    [
        "Invalid meeting link",
        "Missing meeting links for 2027-01-01 (s)",
        "Unexpected entry calendar",
    ],
)
def test_other_errors_remain_errors(cause, programme):
    client = Mock()
    client.race_list.side_effect = ks.ParseError(cause)
    with pytest.raises(ks.ParseError):
        race_calendar.published_races(client, date(2027, 1, 1))
    programme.assert_not_called()


@pytest.mark.parametrize(
    "data",
    [
        [],
        [{"month": "1", "data": []}],
        [{"month": "2", "data": [row(4, "月曜", "中山")]}],
        [{"month": "1", "data": [row(4, "木曜", "中山")]}],
        [{"month": "1", "data": [row(5, "火曜", "京都"), {"date": "4", "info": [{}]}]}],
    ],
)
def test_unverified_programme_fails_closed(programme, data):
    programme.return_value.json.return_value = data
    with pytest.raises(ks.ParseError, match="Invalid JRA programme"):
        race_calendar.published_races(daily(OPENING, []), OPENING)


def test_programme_fetch_failure_is_not_cached(tmp_path, programme):
    programme.side_effect = [requests.Timeout(), programme.return_value]
    day = date(2027, 1, 1)
    client = daily(day, missing(day), missing(day))
    client.run(tmp_path)
    assert programme.call_count == 2
    assert client.current.time() == time(8, 31)
    assert calendars(tmp_path)[0]["race_ids"] == []


def test_weekly_unpublished_does_not_hide_outage(programme, caplog):
    caplog.set_level(logging.INFO, logger=race_calendar.__name__)
    start = date(2027, 1, 1)
    client = Mock()
    client.race_list.side_effect = [
        missing(start + timedelta(days=n)) for n in range(8)
    ]
    failures = jobs.CollectionFailures()
    assert jobs.upcoming_ids(client, start, failures) == []
    assert not failures.items
    assert programme.call_count == 1
    assert "scheduled meeting on 2027-01-04" in caplog.text
    client.race_list.side_effect = [
        ks.FetchError("offline"),
        [],
        [],
        IDS,
        [],
        [],
        [],
        [],
    ]
    assert jobs.upcoming_ids(client, start, failures) == IDS
    assert failures.items == [("race_list", "2027-01-01", "FetchError", "offline")]
