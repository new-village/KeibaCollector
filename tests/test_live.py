from collections import Counter
from dataclasses import replace
from datetime import datetime, time, timedelta
from pathlib import Path
from unittest.mock import Mock, call

import keibascraper as ks
import pytest

from keiba_collector import live
from keiba_collector.__main__ import main
from keiba_collector.odds import JST, history_path, read_history
from keiba_collector.storage import MARKETS, partition, read_rows, summary

CONFIG = Path(live.__file__).with_name("live.toml")
SETTINGS = live.Settings.read(CONFIG)
RID = "2026121306050401"
OTHER = "2026121307050401"


def at(value):
    return datetime.combine(
        datetime(2026, 12, 13).date(), time.fromisoformat(value), JST
    )


def last_five_minutes(post):
    return [
        (at(post) - m * live.MINUTE).strftime("%H:%M")
        for m in range(5, 0, -1)
        for _ in range(2)
    ]


class Day:
    def __init__(self, posts, start="08:30"):
        self.current = at(start)
        self.posts = posts
        self.calls = []
        self.odds_at = []
        self.step = 0
        self.race_list = Mock(return_value=list(posts))
        self.exceptions = {}
        self.status = {}
        self.post_quote_times = {}

    def sleep(self, seconds):
        assert seconds >= 0
        self.current += timedelta(seconds=seconds)

    def load(self, kind, rid):
        stamp = self.current
        key = (kind, rid, stamp.strftime("%H:%M"))
        self.calls.append(key)
        self.sleep(self.step)
        if key in self.exceptions:
            raise self.exceptions[key]
        post = self.posts[rid]
        if callable(post):
            post = post(stamp)
        if kind in ("entry", "result"):
            if kind == "result":
                return {
                    "race_id": rid,
                    "race_time": post,
                    "payouts": [
                        {"bet_type": "win", "numbers": (1,), "payout_yen": 340}
                    ],
                    "refunds": [],
                }, [{"race_id": rid, "horse_id": "2022100001", "rank": 1}]
            return {"race_id": rid, "race_time": post}, [
                {
                    "race_id": rid,
                    "horse_id": "2022100001",
                    "status": self.status.get(rid),
                }
            ]
        assert kind == "odds"
        self.odds_at.append((rid, stamp))
        markets = {m: [] for m in MARKETS}
        markets["win"] = [{"race_id": rid, "numbers": (1,), "odds": 3.4}]
        # Final prices are keyed by post time, not the time we fetched them.
        source_time = (
            self.post_quote_times.get(rid, post)
            if stamp.time() >= post
            else stamp.time()
        )
        return dict(markets, race_id=rid, source_time=source_time)

    def run(self, root, settings=SETTINGS):
        live.collect_day(
            root, self, settings, now=lambda: self.current, sleep=self.sleep
        )

    def quotes(self, rid=RID):
        return [t for k, r, t in self.calls if k == "odds" and r == rid]


def test_full_day_three_tracks_36_races(tmp_path):
    # All three venues deliberately start together. Allow for the shared
    # client's normal request spacing instead of assuming simultaneous I/O.
    posts = {
        f"20261213{track:02}0504{n + 1:02}": (
            at("09:30") + timedelta(minutes=38 * n)
        ).time()
        for track in (6, 7, 9)
        for n in range(12)
    }
    day = Day(posts, "08:30:18")
    day.step = 2.5
    day.race_list.return_value += list(posts)
    day.run(tmp_path)
    day.race_list.assert_called_once_with(2026, 12, 13)
    assert [rid for kind, rid, _ in day.calls if kind == "entry"][:3] == sorted(
        rid for rid in posts if rid.endswith("01")
    )
    entries = read_rows(partition(tmp_path, 2026, 12))
    quotes = read_history(history_path(tmp_path, RID))
    # Two fetches in the same minute share the simulated source_time.
    assert len(day.odds_at) == 504
    assert len(entries) == 36 and len(quotes) == 324
    assert summary(partition(tmp_path, 2026, 12))["pending_results"] == []
    assert len([k for k, r, t in day.calls if k == "result"]) == 36
    for rid, post in posts.items():
        assert entries[rid]["race_time"][0].as_py() == post
        stamp = datetime.combine(day.current.date(), post, JST)
        assert (
            "result",
            rid,
            (stamp + 20 * live.MINUTE).strftime("%H:%M"),
        ) in day.calls
        assert entries[rid]["runners"][0].as_py()[0]["rank"] == 1
        assert entries[rid]["payouts"][0].as_py()[0]["payout_yen"] == 340
        # One discovery, then exactly three checks, including the 50-minute update.
        cards = [t for k, r, t in day.calls if k == "entry" and r == rid]
        assert cards[1:] == [
            (stamp - m * live.MINUTE).strftime("%H:%M") for m in (50, 30, 10)
        ]
        expected = [
            (stamp - m * live.MINUTE).strftime("%H:%M")
            for m in (60, 30, 10, 5, 5, 4, 4, 3, 3, 2, 2, 1, 1)
        ]
        assert day.quotes(rid) == expected + [
            (stamp + 20 * live.MINUTE).strftime("%H:%M")
        ]
        assert (rid, post.strftime("%H%M")) in quotes
        assert entries[rid]["odds"][0]["win"].as_py()[0]["odds"] == 3.4
        assert all((rid, t.replace(":", "")) in quotes for t in expected)
    assert day.current < at("17:00")


def test_non_meeting_day_and_outside_window(tmp_path):
    for t in ("08:29", "08:30", "17:00", "18:00"):
        day = Day({}, t)
        day.run(tmp_path)
        assert day.race_list.call_count == int(t == "08:30")
        assert not day.calls
    assert not list(tmp_path.rglob("*.parquet"))


def test_restart_skips_elapsed_slots(tmp_path):
    day = Day({RID: time(10), OTHER: time(9, 30)}, "09:55:15")
    day.run(tmp_path)
    assert [t.strftime("%H:%M:%S") for _, t in day.odds_at] == [
        "09:55:40",
        "09:56:10",
        "09:56:40",
        "09:57:10",
        "09:57:40",
        "09:58:10",
        "09:58:40",
        "09:59:10",
        "09:59:40",
        "10:20:00",
    ]
    assert day.quotes(OTHER) == []
    assert [c for c in day.calls if c[0] == "result"] == [("result", RID, "10:20")]
    assert set(read_rows(partition(tmp_path, 2026, 12))) == {RID}


def test_same_minute_prefers_odds_and_closer_post(tmp_path):
    late = "2026121309050401"
    day = Day({RID: time(10, 30), OTHER: time(10, 1), late: time(10, 50)})
    day.run(tmp_path, replace(SETTINGS, odds_seconds_last_5_minutes=[0]))
    assert [(k, r) for k, r, t in day.calls if t == "10:00"] == [
        ("odds", OTHER),
        ("entry", RID),
        ("odds", RID),
        ("entry", late),
    ]


def test_reschedule_only_affected_race(tmp_path):
    day = Day(
        {
            RID: lambda now: time(10) if now < at("09:45") else time(10, 5),
            OTHER: time(10),
        }
    )
    day.run(tmp_path)
    assert day.quotes() == [
        "09:00",
        "09:30",
        "09:55",
        *last_five_minutes("10:05"),
        "10:25",
    ]
    assert day.quotes(OTHER) == [
        "09:00",
        "09:30",
        "09:50",
        *last_five_minutes("10:00"),
        "10:20",
    ]
    assert [c for c in day.calls if c[0] == "result"] == [
        ("result", OTHER, "10:20"),
        ("result", RID, "10:25"),
    ]
    assert read_rows(partition(tmp_path, 2026, 12))[RID]["race_time"][
        0
    ].as_py() == time(10, 5)


def test_cancelled_postponed_and_missing(tmp_path):
    day = Day(
        {
            RID: time(10),
            OTHER: time(10, 30),
            "2026121306050402": time(11),
            "2026121306050403": None,
        }
    )
    day.status["2026121306050402"] = "取消"
    day.exceptions["entry", RID, "09:50"] = ks.DataNotFoundError(
        "entry", RID, "not listed"
    )
    day.posts[OTHER] = lambda now: time(10, 30) if now < at("09:40") else time(17, 5)
    day.run(tmp_path)
    assert day.quotes() == ["09:00", "09:30"]
    assert day.quotes(OTHER) == ["09:30"]
    assert Counter(r for kind, r, _ in day.calls if kind == "odds") == {
        RID: 2,
        OTHER: 1,
    }
    assert day.current < at("10:00")


def test_odds_error_does_not_stop_other_slots(tmp_path):
    day = Day({RID: time(10), OTHER: time(10)})
    day.exceptions["odds", RID, "09:30"] = ks.FetchError("offline")
    day.exceptions["odds", OTHER, "09:50"] = ks.DataNotFoundError(
        "odds", OTHER, "unavailable"
    )
    with pytest.raises(RuntimeError, match="1 failed"):
        day.run(tmp_path)
    rows = read_history(history_path(tmp_path, RID))
    assert len(rows) == 16 and all((r, "0959") in rows for r in (RID, OTHER))


def test_skip_late_response_at_shutdown(tmp_path):
    day = Day({RID: time(17), OTHER: time(17, 1)}, "16:59:30")
    load = day.load

    def slow_quote(kind, rid):
        if kind == "odds":
            day.step = 25
        return load(kind, rid)

    day.load = slow_quote
    with pytest.raises(RuntimeError, match="1 failed"):
        day.run(tmp_path)
    assert not list(tmp_path.rglob("*.parquet"))
    assert day.quotes(OTHER) == []


def test_custom_settings_and_invalid_offsets(tmp_path):
    day = Day({RID: time(10)})
    day.run(
        tmp_path, replace(SETTINGS, entry_minutes_before=[40], odds_minutes_before=[15])
    )
    assert ("entry", RID, "09:20") in day.calls
    assert day.quotes() == ["09:45", "10:20"]
    for bad in ("[0]", "[false]", "[5,5]"):
        path = tmp_path / "live.toml"
        path.write_text(CONFIG.read_text().replace("[50]", bad))
        with pytest.raises(ValueError):
            live.Settings.read(path)


def test_live_command(monkeypatch, tmp_path):
    run = Mock()
    monkeypatch.setattr(live, "run", run)
    monkeypatch.setattr(
        "sys.argv", ["keiba_collector", "live", "--data-dir", str(tmp_path)]
    )
    main()
    assert run.call_args == call(tmp_path, CONFIG)


def test_start_after_opening_minute_does_not_backfill(tmp_path):
    day = Day({RID: time(9, 30)}, "08:31")
    day.run(tmp_path)
    assert day.quotes() == [
        "09:00",
        "09:20",
        *last_five_minutes("09:30"),
        "09:50",
    ]


@pytest.mark.parametrize(
    ("check", "quotes"),
    [
        ("09:10", ["09:00"]),
        ("09:30", ["09:00"]),
        ("09:50", ["09:00", "09:30"]),
    ],
)
def test_cancellation_drops_even_same_slot_odds(tmp_path, check, quotes):
    day = Day({RID: time(10)})
    day.exceptions["entry", RID, check] = ks.DataNotFoundError(
        "entry", RID, "cancelled"
    )
    day.run(tmp_path)
    assert day.quotes() == quotes
    assert day.calls[-1] == ("entry", RID, check)


def test_result_unpublished_does_not_discard_entry_or_block_other_results(tmp_path):
    day = Day({RID: time(10), OTHER: time(10)})
    day.exceptions["result", RID, "10:20"] = ks.DataNotFoundError(
        "result", RID, "not published"
    )
    day.run(tmp_path)
    path = partition(tmp_path, 2026, 12)
    assert summary(path)["pending_results"] == [RID]
    rows = read_rows(path)
    assert rows[RID]["runners"][0].as_py()[0]["rank"] is None
    assert rows[OTHER]["runners"][0].as_py()[0]["rank"] == 1
    quotes = read_history(history_path(tmp_path, RID))
    assert len(quotes) == 18 and (RID, "1000") in quotes


def test_result_cutoff_and_restart_after_post(tmp_path):
    day = Day({RID: time(16, 30), OTHER: time(16, 40)}, "16:42")
    day.run(tmp_path)
    assert [c for c in day.calls if c[0] == "result"] == [("result", RID, "16:50")]
    assert day.current == at("16:50")
    assert day.quotes() == ["16:50"] and day.quotes(OTHER) == []


def test_result_lower_priority_than_odds_and_entry_same_minute(tmp_path):
    late = "2026121309050401"
    day = Day({RID: time(9, 40), OTHER: time(10, 1), late: time(10, 50)})
    day.run(tmp_path, replace(SETTINGS, odds_seconds_last_5_minutes=[0]))
    assert [(k, r) for k, r, t in day.calls if t == "10:00"] == [
        ("odds", OTHER),
        ("entry", late),
        ("result", RID),
        ("odds", RID),
    ]
    assert set(read_rows(partition(tmp_path, 2026, 12))) == {RID, OTHER, late}


def test_result_config(tmp_path):
    day = Day({RID: time(10)})
    day.run(tmp_path, replace(SETTINGS, post_race_delay_minutes=25))
    assert day.calls[-2:] == [("result", RID, "10:25"), ("odds", RID, "10:25")]
    path = tmp_path / "live.toml"
    path.write_text(
        CONFIG.read_text().replace(
            "post_race_delay_minutes = 20", "post_race_delay_minutes = 0"
        )
    )
    with pytest.raises(ValueError, match="post-race delay"):
        live.Settings.read(path)


@pytest.mark.parametrize("issue", ["unavailable", "stale", "empty"])
def test_result_survives_missing_final_quote(tmp_path, issue):
    day = Day({RID: time(10)})
    if issue == "unavailable":
        day.exceptions["odds", RID, "10:20"] = ks.DataNotFoundError(
            "odds", RID, "not ready"
        )
    else:
        day.post_quote_times[RID] = time(9, 59) if issue == "stale" else None
    day.run(tmp_path)
    path = partition(tmp_path, 2026, 12)
    row = read_rows(path)[RID]
    assert row["runners"][0].as_py()[0]["rank"] == 1
    assert not row["odds"][0].is_valid
    assert summary(path)["missing_odds"] == [RID]
    assert len(read_history(history_path(tmp_path, RID))) == 8


def test_result_parse_error_still_saves_post_odds(tmp_path):
    day = Day({RID: time(15, 40)})
    day.exceptions["result", RID, "16:00"] = ks.ParseError("invalid result")
    with pytest.raises(RuntimeError, match="1 failed"):
        day.run(tmp_path)
    assert (RID, "1540") in read_history(history_path(tmp_path, RID))
    assert summary(partition(tmp_path, 2026, 12))["pending_results"] == [RID]


def test_blocked_writer_does_not_delay_next_fetch(tmp_path, monkeypatch):
    from threading import Event

    from keiba_collector import live_writer as lw

    day = Day({RID: time(10)})
    entered, release = Event(), Event()
    load, save = day.load, lw.save_history

    def slow_save(*args, **kwargs):
        entered.set()
        assert release.wait(5), "collection blocked by writer"
        save(*args, **kwargs)

    def fetch(kind, rid):
        if kind == "entry" and day.current == at("09:10"):
            assert entered.wait(5)
            assert not history_path(tmp_path, rid).exists()
            release.set()
        return load(kind, rid)

    monkeypatch.setattr(lw, "save_history", slow_save)
    day.load = fetch
    day.run(tmp_path)
    assert len(read_history(history_path(tmp_path, RID))) == 9
    assert not lw.Store(tmp_path).pending()


def test_pending_replayed_outside_window(tmp_path):
    from keiba_collector import live_writer as lw

    store = lw.Store(tmp_path)
    lw.Writer(store, None).race(
        "entry", {"race_id": RID}, [{"horse_id": "2022100001", "race_id": RID}]
    )
    day = Day({}, start="17:01")
    day.run(tmp_path)
    day.race_list.assert_not_called()
    assert summary(partition(tmp_path, 2026, 12))["pending_results"] == [RID]
    assert not store.pending()


def test_utc_host_and_clock_adjustment_keep_three_minute_slot(tmp_path):
    # 08:30 JST is still the previous calendar day in UTC.
    from datetime import UTC

    day = Day({RID: time(9, 30)})
    adjusted = False
    calls = []
    load = day.load

    def record(kind, rid):
        if kind == "odds":
            calls.append(day.current)
        return load(kind, rid)

    day.load = record

    def sleep(seconds):
        nonlocal adjusted
        if not adjusted and day.current == at("09:26"):
            day.sleep(10)  # Simulate a forward adjustment during the wait.
            adjusted = True
        day.sleep(seconds)

    live.collect_day(
        tmp_path, day, SETTINGS, now=lambda: day.current.astimezone(UTC), sleep=sleep
    )
    day.race_list.assert_called_once_with(2026, 12, 13)
    assert adjusted and calls[7:9] == [at("09:27:10"), at("09:27:40")]
    assert calls[5:7] == [at("09:26:15"), at("09:26:40")]


def test_two_quotes_per_minute_replace_same_key_with_later_value(tmp_path):
    day = Day({RID: time(15, 40)})
    load = day.load

    def moving(kind, rid):
        data = load(kind, rid)
        if kind == "odds" and day.current < at("15:40"):
            data["win"][0]["odds"] = 2.4 if day.current.second == 40 else 2.1
        return data

    day.load = moving
    day.run(tmp_path)
    assert [t.strftime("%H:%M:%S") for _, t in day.odds_at] == [
        "14:40:00",
        "15:10:00",
        "15:30:00",
        "15:35:10",
        "15:35:40",
        "15:36:10",
        "15:36:40",
        "15:37:10",
        "15:37:40",
        "15:38:10",
        "15:38:40",
        "15:39:10",
        "15:39:40",
        "16:00:00",
    ]
    saved = read_history(history_path(tmp_path, RID))
    assert len(saved) == 9
    for m in range(35, 40):
        assert saved[RID, f"15{m}"]["win"][0].as_py()[0]["odds"] == 2.4


def test_overdue_first_quote_does_not_run_in_second_slot(tmp_path):
    day = Day({RID: time(10)}, "09:59:00")
    load = day.load

    def slow_discovery(kind, rid):
        data = load(kind, rid)
        if kind == "entry":
            day.sleep(41)
        return data

    day.load = slow_discovery
    with pytest.raises(RuntimeError, match="1 failed"):
        day.run(tmp_path)
    assert day.odds_at == [(RID, at("09:59:41")), (RID, at("10:20"))]


def test_quote_due_during_other_venue_work_precedes_result(tmp_path):
    late = "2026121309050401"
    day = Day({RID: time(9, 40), OTHER: time(10, 1), late: time(10, 30)}, "09:58")
    day.step = 5
    day.run(tmp_path)
    assert [(k, r) for k, r, t in day.calls if t == "10:00"] == [
        ("entry", late),
        ("odds", late),
        ("odds", OTHER),
        ("result", RID),
        ("odds", RID),
        ("odds", OTHER),
    ]
    assert [
        t for r, t in day.odds_at if r == OTHER and t.hour == 10 and t.minute == 0
    ] == [
        at("10:00:10"),
        at("10:00:40"),
    ]
    assert summary(partition(tmp_path, 2026, 12))["missing_odds"] == []


def test_seconds_config_validation_and_legacy_default(tmp_path):
    path = tmp_path / "live.toml"
    text = CONFIG.read_text()
    key = "odds_seconds_last_5_minutes = [10, 40]"
    path.write_text(text.replace(key, ""))
    assert live.Settings.read(path).odds_seconds_last_5_minutes == [0]
    for bad in ("[]", "[true]", "[-1]", "[60]", "[10, 10]", "[40, 10]", "5"):
        path.write_text(text.replace("[10, 40]", bad))
        with pytest.raises(ValueError, match="odds seconds"):
            live.Settings.read(path)


def test_new_source_time_survives_and_failed_first_poll_does_not_block_second(tmp_path):
    day = Day({RID: time(10)}, "09:58:00")
    load = day.load

    def quote(kind, rid):
        data = load(kind, rid)
        if kind == "odds" and day.current == at("09:58:10"):
            raise ks.FetchError("offline")
        if kind == "odds" and day.current < at("10:00"):
            data["source_time"] = {
                at("09:58:40"): time(9, 57),
                at("09:59:10"): time(9, 58),
                at("09:59:40"): time(9, 59),
            }[day.current]
        return data

    day.load = quote
    with pytest.raises(RuntimeError, match="1 failed"):
        day.run(tmp_path)
    assert set(read_history(history_path(tmp_path, RID))) == {
        (RID, stamp) for stamp in ("0957", "0958", "0959", "1000")
    }
