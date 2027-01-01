from collections import Counter
from datetime import datetime, time, timedelta
from pathlib import Path
from unittest.mock import Mock, call

import keibascraper as ks
import pytest

from keiba_collector import live, live_view
from keiba_collector.__main__ import main
from keiba_collector.live import Settings, Update
from keiba_collector.odds import JST, history_path, read_history
from keiba_collector.storage import MARKETS, partition, read_rows, summary

CONFIG = Path(__file__).parent / "fixtures" / "schedule.toml"
SETTINGS = live.Settings.read(CONFIG)
RID = "2026121306050401"
OTHER = "2026121307050401"


def at(value):
    return datetime.combine(
        datetime(2026, 12, 13).date(), time.fromisoformat(value), JST
    )


def window(post):
    return [(at(post) - m * live.MINUTE).strftime("%H:%M") for m in (7, 2, 1, 0, -1)]


class Day:
    def __init__(self, posts, start="08:15"):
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
        markets["win"][0]["source_time"] = source_time
        return dict(markets, race_id=rid, source_time=source_time)

    def run(self, root, settings=SETTINGS):
        live.collect_day(
            root, self, settings, now=lambda: self.current, sleep=self.sleep
        )

    def quotes(self, rid=RID):
        return [t for k, r, t in self.calls if k == "odds" and r == rid]


def test_full_day_three_tracks_36_races(tmp_path, caplog):
    caplog.set_level("INFO", logger=live.__name__)
    # All three venues deliberately start together. Allow for the shared
    # client's normal request spacing instead of assuming simultaneous I/O.
    posts = {
        f"20261213{track:02}0504{n + 1:02}": (
            at("09:30") + timedelta(minutes=38 * n)
        ).time()
        for track in (6, 7, 9)
        for n in range(12)
    }
    day = Day(posts, "08:15:18")
    day.step = 2.5
    day.race_list.return_value += list(posts)
    day.run(tmp_path)
    day.race_list.assert_called_once_with(2026, 12, 13)
    assert [rid for kind, rid, _ in day.calls if kind == "entry"][:3] == sorted(
        rid for rid in posts if rid.endswith("01")
    )
    entries = read_rows(partition(tmp_path, 2026, 12))
    quotes = read_history(history_path(tmp_path, RID))
    # Two post observations and the final price share the same JRA stamp.
    assert len(day.odds_at) == 288
    assert (
        "odds_due=288 odds_received=288 distinct_keys=288 missed=0 late=0 collisions=0"
        in caplog.text
    )
    assert len(entries) == 36 and len(quotes) == 288
    assert summary(partition(tmp_path, 2026, 12))["pending_results"] == []
    assert len([k for k, r, t in day.calls if k == "result"]) == 36
    for rid, post in posts.items():
        history = live_view.timeline(tmp_path, rid)
        assert len(history["events"]) == 13
        assert len(history["slots"]) == 12
        assert all(s["status"] == "ok" for s in history["slots"])
        assert entries[rid]["race_time"][0].as_py() == post
        stamp = datetime.combine(day.current.date(), post, JST)
        assert (
            "result",
            rid,
            (stamp + 20 * live.MINUTE).strftime("%H:%M"),
        ) in day.calls
        assert entries[rid]["runners"][0].as_py()[0]["rank"] == 1
        assert entries[rid]["payouts"][0].as_py()[0]["payout_yen"] == 340
        # One discovery, then one entry refresh at each requested time.
        cards = [t for k, r, t in day.calls if k == "entry" and r == rid]
        assert cards[1:] == [
            (stamp - m * live.MINUTE).strftime("%H:%M") for m in (47, 21, 7)
        ]
        expected = [(stamp - m * live.MINUTE).strftime("%H:%M") for m in (75, 21)]
        expected.extend(window(post.strftime("%H:%M")))
        assert day.quotes(rid) == expected + [
            (stamp + 20 * live.MINUTE).strftime("%H:%M")
        ]
        assert (rid, "9999") in quotes
        assert entries[rid]["odds"][0]["win"].as_py()[0]["odds"] == 3.4
        assert all((rid, t.replace(":", "")) in quotes for t in expected)
    assert day.current < at("17:00")


def test_non_meeting_day_at_any_start_time(tmp_path, quiet_day):
    for t in ("08:14", "08:15", "17:00", "18:00"):
        day = Day({}, t)
        day.run(tmp_path)
        day.race_list.assert_called_once_with(2026, 12, 13)
        assert not day.calls
    assert not list(tmp_path.rglob("*.parquet"))


def test_restart_skips_elapsed_slots(tmp_path):
    day = Day({RID: time(10), OTHER: time(9, 30)}, "09:55:15")
    day.run(tmp_path)
    assert [t.strftime("%H:%M:%S") for _, t in day.odds_at] == [
        "09:58:00",
        "09:59:00",
        "10:00:00",
        "10:01:00",
        "10:20:00",
    ]
    assert day.quotes(OTHER) == []
    assert [c for c in day.calls if c[0] == "result"] == [("result", RID, "10:20")]
    assert set(read_rows(partition(tmp_path, 2026, 12))) == {RID}


def test_same_minute_prefers_odds_and_closer_post(tmp_path):
    late = "2026121309050401"
    day = Day({RID: time(10, 21), OTHER: time(10, 1), late: time(10, 47)})
    day.run(tmp_path)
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
        "08:45",
        "09:39",
        *window("10:05"),
        "10:25",
    ]
    assert day.quotes(OTHER) == [
        "08:45",
        "09:39",
        *window("10:00"),
        "10:20",
    ]
    assert [c for c in day.calls if c[0] == "result"] == [
        ("result", OTHER, "10:20"),
        ("result", RID, "10:25"),
    ]
    assert read_rows(partition(tmp_path, 2026, 12))[RID]["race_time"][
        0
    ].as_py() == time(10, 5)


def test_cancelled_postponed_and_missing(tmp_path, caplog):
    day = Day(
        {
            RID: time(10),
            OTHER: time(10, 30),
            "2026121306050402": time(11),
            "2026121306050403": None,
        }
    )
    day.status["2026121306050402"] = "取消"
    day.exceptions["entry", RID, "09:53"] = ks.DataNotFoundError(
        "entry", RID, "not listed"
    )
    day.posts[OTHER] = lambda now: time(10, 30) if now < at("09:40") else time(17, 5)
    day.run(tmp_path)
    assert "skipped=['" + RID + "'" in caplog.text
    assert (
        live_view.timeline(tmp_path, "2026121306050402")["events"][0]["status"]
        == "cancelled"
    )
    assert (
        live_view.timeline(tmp_path, "2026121306050403")["events"][0]["status"]
        == "stopped"
    )
    assert day.quotes() == ["08:45", "09:39"]
    assert day.quotes(OTHER) == ["09:15", "15:50", "16:44", *window("17:05"), "17:25"]
    assert Counter(r for kind, r, _ in day.calls if kind == "odds") == {
        RID: 2,
        OTHER: 9,
    }
    assert day.current == at("17:25")


def test_odds_error_does_not_stop_other_slots(tmp_path):
    day = Day({RID: time(10), OTHER: time(10)})
    day.exceptions["odds", RID, "09:39"] = ks.FetchError("offline")
    day.exceptions["odds", OTHER, "09:58"] = ks.DataNotFoundError(
        "odds", OTHER, "unavailable"
    )
    with pytest.raises(RuntimeError, match="1 failed"):
        day.run(tmp_path)
    rows = read_history(history_path(tmp_path, RID))
    assert len(rows) == 14 and all((r, "0959") in rows for r in (RID, OTHER))


def test_late_pre_race_response_is_discarded(tmp_path):
    day = Day({RID: time(17)}, "16:59:00")
    load = day.load

    def slow_quote(kind, rid):
        if kind == "odds":
            day.step = 61
        return load(kind, rid)

    day.load = slow_quote
    with pytest.raises(RuntimeError, match="1 failed"):
        day.run(tmp_path, Settings((Update(-1, ("odds",), False),)))
    assert not list(tmp_path.rglob("*.parquet"))


def test_public_defaults_and_end_after_last_update(tmp_path):
    day = Day({RID: time(17, 5)}, "16:35:18")
    day.run(tmp_path, Settings.read())
    assert day.calls == [
        ("entry", RID, "16:35"),  # discovery also satisfies the due refresh
        ("odds", RID, "16:35"),
        ("result", RID, "17:25"),
        ("odds", RID, "17:25"),
    ]
    assert day.current == at("17:25:00")
    assert not (tmp_path / "live/updates").exists()


def test_custom_settings_replace_defaults(tmp_path):
    day = Day({RID: time(10)})
    path = tmp_path / "custom.toml"
    path.write_text(
        '[[updates]]\noffset_minutes = -40\nfetch = ["entry"]\npublish = false\n'
        '[[updates]]\noffset_minutes = -15\nfetch = ["odds"]\npublish = false\n'
    )
    day.run(tmp_path, Settings.read(path))
    assert ("entry", RID, "09:20") in day.calls
    assert day.quotes() == ["09:45"]
    assert day.current == at("09:45")


def test_live_command(monkeypatch, tmp_path):
    run = Mock()
    monkeypatch.setattr(live, "run", run)
    monkeypatch.setattr(
        "sys.argv", ["keiba_collector", "live", "--data-dir", str(tmp_path)]
    )
    main()
    run.assert_called_once_with(tmp_path, None)
    monkeypatch.setattr(
        "sys.argv",
        [
            "keiba_collector",
            "live",
            "--config",
            str(CONFIG),
            "--data-dir",
            str(tmp_path),
        ],
    )
    main()
    assert run.call_args == call(tmp_path, CONFIG)


def test_start_after_scheduled_minute_does_not_backfill(tmp_path):
    day = Day({RID: time(9, 30)}, "08:16")
    day.run(tmp_path)
    assert day.quotes() == [
        "09:09",
        *window("09:30"),
        "09:50",
    ]


@pytest.mark.parametrize(
    ("check", "quotes"),
    [
        ("09:13", ["08:45"]),
        ("09:39", ["08:45"]),
        ("09:53", ["08:45", "09:39"]),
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
    assert len(quotes) == 16 and (RID, "9999") in quotes


def test_restart_after_post_still_collects_results_at_1700(tmp_path):
    day = Day({RID: time(16, 30), OTHER: time(16, 40)}, "16:42")
    day.run(tmp_path)
    assert [c for c in day.calls if c[0] == "result"] == [
        ("result", RID, "16:50"),
        ("result", OTHER, "17:00"),
    ]
    assert day.current == at("17:00")
    assert day.quotes() == ["16:50"] and day.quotes(OTHER) == ["17:00"]


def test_result_lower_priority_than_odds_and_entry_same_minute(tmp_path):
    late = "2026121309050401"
    day = Day({RID: time(9, 40), OTHER: time(10, 1), late: time(10, 47)})
    day.run(tmp_path)
    assert [(k, r) for k, r, t in day.calls if t == "10:00"] == [
        ("odds", OTHER),
        ("entry", late),
        ("result", RID),
        ("odds", RID),
    ]
    assert set(read_rows(partition(tmp_path, 2026, 12))) == {RID, OTHER, late}


def test_result_config(tmp_path):
    day = Day({RID: time(10)})
    day.run(tmp_path, Settings((Update(25, ("odds", "result"), False),)))
    assert day.calls[-2:] == [("result", RID, "10:25"), ("odds", RID, "10:25")]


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
    quotes = read_history(history_path(tmp_path, RID))
    assert (RID, "9999") not in quotes
    assert len(quotes) == {"empty": 5, "stale": 8, "unavailable": 7}[issue]


def test_result_parse_error_still_saves_post_odds(tmp_path):
    day = Day({RID: time(15, 40)})
    day.exceptions["result", RID, "16:00"] = ks.ParseError("invalid result")
    with pytest.raises(RuntimeError, match="1 failed"):
        day.run(tmp_path)
    assert (RID, "9999") in read_history(history_path(tmp_path, RID))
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
        if kind == "entry" and day.current == at("09:13"):
            assert entered.wait(5)
            assert not history_path(tmp_path, rid).exists()
            release.set()
        return load(kind, rid)

    monkeypatch.setattr(lw, "save_history", slow_save)
    day.load = fetch
    day.run(tmp_path)
    assert len(read_history(history_path(tmp_path, RID))) == 8
    assert not lw.Store(tmp_path).pending()


def test_pending_replayed_before_discovery_on_a_quiet_day(tmp_path, quiet_day):
    from keiba_collector import live_writer as lw

    store = lw.Store(tmp_path)
    lw.Writer(store, None).race(
        "entry", {"race_id": RID}, [{"horse_id": "2022100001", "race_id": RID}]
    )
    day = Day({}, start="17:01")
    day.run(tmp_path)
    day.race_list.assert_called_once_with(2026, 12, 13)
    assert summary(partition(tmp_path, 2026, 12))["pending_results"] == [RID]
    assert not store.pending()


def test_utc_host_and_clock_adjustment_keep_three_minute_slot(tmp_path):
    # 08:15 JST is still the previous calendar day in UTC.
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
        if not adjusted and day.current == at("09:25:55"):
            day.sleep(10)  # Simulate a forward adjustment during the wait.
            adjusted = True
        day.sleep(seconds)

    live.collect_day(
        tmp_path,
        day,
        Settings(tuple(Update(m, ("odds",), False) for m in (-4, -3))),
        now=lambda: day.current.astimezone(UTC),
        sleep=sleep,
    )
    day.race_list.assert_called_once_with(2026, 12, 13)
    assert adjusted and at("09:26:10") in calls
    assert at("09:27:00") in calls
    assert read_history(history_path(tmp_path, RID))[RID, "0927"]["collected_at"][
        0
    ].as_py() == at("09:27:00")


def test_minute_window_keeps_repeated_jra_stamps_and_post_quotes(tmp_path):
    day = Day({RID: time(15, 40)})
    load = day.load

    def moving(kind, rid):
        data = load(kind, rid)
        if kind == "odds" and day.current < at("15:40"):
            data["source_time"] = time(14, 24)
            data["win"][0]["source_time"] = time(14, 24)
            data["win"][0]["odds"] = day.current.minute
        return data

    day.load = moving
    day.run(tmp_path)
    assert [t.strftime("%H:%M:%S") for _, t in day.odds_at] == [
        "14:25:00",
        "15:19:00",
        "15:33:00",
        *[f"15:{m}:00" for m in range(38, 42)],
        "16:00:00",
    ]
    saved = read_history(history_path(tmp_path, RID))
    assert len(saved) == 8
    for m in (19, 33, 38, 39):
        q = saved[RID, f"15{m}"]["win"][0].as_py()[0]
        assert q["odds"] == m and q["source_time"] == time(14, 24)
    for key in ["1540", "1541", "9999"]:
        assert (RID, key) in saved
    assert saved[RID, "9999"]["collected_at"][0].as_py() == at("16:00")


def test_expired_quote_never_replayed_as_post_observation(tmp_path):
    day = Day({RID: time(10)}, "09:59:00")
    load = day.load

    def slow_discovery(kind, rid):
        data = load(kind, rid)
        if kind == "entry":
            day.sleep(61)
        return data

    day.load = slow_discovery
    with pytest.raises(RuntimeError, match="1 failed"):
        day.run(tmp_path)
    assert day.quotes() == ["10:00", "10:01", "10:20"]


def test_quote_due_during_other_venue_work_precedes_result(tmp_path):
    late = "2026121309050401"
    day = Day({RID: time(9, 40), OTHER: time(10, 1), late: time(10, 46)}, "09:58")
    load = day.load

    def fetch(kind, rid):
        value = load(kind, rid)
        if kind == "entry" and day.current == at("09:59"):
            day.sleep(62)
        return value

    day.load = fetch
    day.run(tmp_path)
    assert [(k, r) for k, r, t in day.calls if t == "10:00"] == [
        ("odds", OTHER),
        ("result", RID),
        ("odds", RID),
    ]
    assert (OTHER, at("10:00:02")) in day.odds_at
    assert summary(partition(tmp_path, 2026, 12))["missing_odds"] == []


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "updates = []",
        "other = true",
        "[[updates]]",
        "updates = [1]",
        '[[updates]]\noffset_minutes = 0\nfetch = ["odds"]',
        *[
            f"[[updates]]\noffset_minutes = {n}\nfetch = {what}\npublish = {send}"
            for n, what, send in [
                ("true", '["entry"]', "false"),
                ("-1440", '["odds"]', "false"),
                ("1440", '["result"]', "false"),
                ("-2.5", '["entry"]', "false"),
                ("0", '["entry"]', "false"),
                ("-1", '["result"]', "false"),
                ("0", '["result"]', "false"),
                ("-1", '["other"]', "false"),
                ("-1", '["odds", "odds"]', "false"),
                ("1", "[]", "false"),
                ("1", '"odds"', "false"),
                ("1", '["odds"]', "1"),
            ]
        ],
        CONFIG.read_text() + CONFIG.read_text(),
        CONFIG.read_text() + "extra = 1\n",
    ],
)
def test_invalid_update_config(tmp_path, bad):
    path = tmp_path / "invalid.toml"
    path.write_text(bad)
    with pytest.raises(ValueError):
        Settings.read(path)


def test_failed_first_poll_does_not_block_second(tmp_path):
    day = Day({RID: time(10)}, "09:58:00")
    day.exceptions["odds", RID, "09:58"] = ks.FetchError("offline")
    with pytest.raises(RuntimeError, match="1 failed"):
        day.run(tmp_path)
    assert set(read_history(history_path(tmp_path, RID))) == {
        (RID, stamp) for stamp in ("0959", "1000", "1001", "9999")
    }


def test_observations_never_substitute_for_final_after_change(tmp_path):
    day = Day({RID: time(10)}, "09:59")
    load = day.load

    def changed(kind, rid):
        data = load(kind, rid)
        if kind == "result":
            data[0]["race_time"] = time(10, 2)
        return data

    day.load = changed
    day.run(tmp_path)
    saved = read_history(history_path(tmp_path, RID))
    assert set(saved) == {(RID, s) for s in ("0959", "1000", "1001", "1020")}
    assert summary(partition(tmp_path, 2026, 12))["missing_odds"] == [RID]


def test_start_inside_minute_and_continue_past_1700(tmp_path):
    day = Day({RID: time(16, 59)}, "16:58:31")
    day.run(tmp_path)
    assert day.quotes() == ["16:58", "16:59", "17:00", "17:19"]
    assert day.current == at("17:19")


def test_summary_distinguishes_missing_unconfirmed_and_colliding_quotes(
    tmp_path, caplog
):
    day = Day({RID: time(10)}, "09:58")
    day.post_quote_times[RID] = time(9, 59)
    day.exceptions["result", RID, "10:20"] = ks.DataNotFoundError(
        "result", RID, "unavailable"
    )
    day.exceptions["odds", RID, "10:01"] = ks.DataNotFoundError(
        "odds", RID, "unavailable"
    )
    load = day.load

    def slow(kind, rid):
        data = load(kind, rid)
        if kind == "odds" and day.current == at("09:58:00"):
            day.sleep(61)
        elif kind == "odds" and day.current == at("09:59:01"):
            day.sleep(1)
        return data

    day.load = slow
    day.run(tmp_path)
    summary_line = next(m for m in caplog.messages if m.startswith("Live summary"))
    assert (
        "odds_due=5 odds_received=4 distinct_keys=3 missed=1 late=1 collisions=1"
        in summary_line
    )
    assert f"missing_results=['{RID}'] missing_finals=['{RID}']" in summary_line
    rows = read_history(history_path(tmp_path, RID))
    assert rows[RID, "0959"]["collected_at"][0].as_py() == at("09:59:02")
    events = live_view.timeline(tmp_path, RID)["events"]
    same_minute = [e for e in events if e.get("stored_key") == "0959"]
    assert [e["collected_at"] for e in same_minute] == [
        at("09:59:01").isoformat(),
        at("09:59:02").isoformat(),
    ]
    assert len({e["snapshot"] for e in same_minute}) == 2
    assert all((tmp_path / e["snapshot"]).is_file() for e in same_minute)


def test_time_limited_observation_precedes_delayed_settlement(tmp_path):
    day = Day({RID: time(9, 40), OTHER: time(10)}, "09:59:50")
    load = day.load

    def staggered(kind, rid):
        # Both calls are due after the second venue's discovery finishes at :30.
        day.step = 5 if not day.calls else 35 if len(day.calls) == 1 else 20
        return load(kind, rid)

    day.load = staggered
    day.run(
        tmp_path, Settings(tuple(u for u in SETTINGS.updates if u.offset_minutes >= 0))
    )
    assert day.calls[2:6] == [
        ("odds", OTHER, "10:00"),
        ("result", RID, "10:00"),
        ("odds", OTHER, "10:01"),
        ("odds", RID, "10:01"),
    ]
    saved = read_history(history_path(tmp_path, OTHER))
    assert {(OTHER, "1000"), (OTHER, "1001"), (RID, "9999")} <= saved.keys()


def test_bundled_schedule_exercises_the_whole_public_config_schema():
    import tomllib
    from dataclasses import fields

    with (Path(live.__file__).parent / "defaults.toml").open("rb") as f:
        example = tomllib.load(f)
    assert set(example) == {field.name for field in fields(Settings)} == {"updates"}
    names = {field.name for field in fields(Update)}
    assert names == {"offset_minutes", "fetch", "publish"}
    assert all(set(update) == names for update in example["updates"])


def test_explicit_configuration_error_never_falls_back_to_default(
    tmp_path, monkeypatch
):
    create = Mock()
    monkeypatch.setattr(ks, "Client", create)
    path = tmp_path / "missing.toml"
    with pytest.raises(FileNotFoundError):
        live.run(tmp_path, path)
    path.write_text("undocumented = true")
    with pytest.raises(ValueError):
        live.run(tmp_path, path)
    create.assert_not_called()
    assert list(tmp_path.iterdir()) == [path]
