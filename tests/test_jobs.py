import json
import logging
from datetime import date, datetime, time, timedelta
from unittest.mock import MagicMock, call

import keibascraper as ks
import pyarrow.parquet as pq
import pytest

from keiba_collector import jobs
from keiba_collector.__main__ import CloudFormatter, main
from keiba_collector.odds import JST, history_path, read_history
from keiba_collector.storage import MARKETS, partition, read_rows, summary

HID = "2022100001"
RID = "2025060105021201"


@pytest.fixture
def client(monkeypatch, tmp_path):
    fake = MagicMock()
    monkeypatch.setattr(ks, "Client", lambda: fake)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setattr(jobs, "today", lambda: date(2025, 12, 28))
    return fake.__enter__.return_value


def card(rid):
    return {"race_id": rid}, [{"horse_id": HID, "race_id": rid}]


def test_weekly_jst_cross_year(monkeypatch, client, tmp_path):
    start = date(2025, 12, 28)
    first = "2025122806050801"
    last = "2026010406010101"
    client.race_list.side_effect = [[first, first]] + [[]] * 6 + [[last]]
    client.load.side_effect = [card(first), card(last), ({"horse_id": HID}, [])]
    monkeypatch.setattr("sys.argv", ["keiba_collector", "weekly"])
    main()
    days = [start + timedelta(days=n) for n in range(8)]
    assert client.race_list.call_args_list == [
        call(d.year, d.month, d.day) for d in days
    ]
    assert client.load.call_args_list == [
        call("entry", first),
        call("entry", last),
        call("horse", HID),
    ]
    assert summary(partition(tmp_path, 2025, 12))["pending_results"] == [first]
    assert summary(partition(tmp_path, 2026, 1))["pending_results"] == [last]


def test_weekly_empty_or_unpublished(client, tmp_path, caplog):
    client.race_list.return_value = []
    jobs.weekly(tmp_path)
    client.load.assert_not_called()
    rid = "2025122806050801"
    client.race_list.side_effect = [[rid]] + [[]] * 7
    client.load.side_effect = ks.DataNotFoundError("entry", rid, "unavailable")
    jobs.weekly(tmp_path)
    client.load.assert_called_once_with("entry", rid)
    assert "weekly failures" not in caplog.text
    assert not list(tmp_path.rglob("*.parquet"))


def test_history_preserves_complete_and_adds_other_starts(
    monkeypatch, client, tmp_path
):
    other = "2025060805030201"
    past = "2024120105010101"
    client.race_list.return_value = [RID]
    odds = {market: [] for market in MARKETS}
    odds.update(
        race_id=RID,
        source_time=time(10),
        win=[{"race_id": RID, "odds": 4.5, "numbers": (1,), "source_time": time(10)}],
    )
    result = (
        {"race_id": RID, "weather": "晴"},
        [{"horse_id": HID, "race_id": RID, "horse_number": 1, "rank": 1}],
    )
    profile = (
        {"horse_id": HID, "owner": "A"},
        [(card(r)[0], card(r)[1][0]) for r in (RID, other, past)],
    )
    client.load.side_effect = [result, odds, profile]
    monkeypatch.setattr("sys.argv", ["keiba_collector", "history", "2025", "06"])
    main()
    client.race_list.assert_called_once_with(2025, 6)
    assert client.load.call_args_list == [
        call("result", RID),
        call("odds", RID),
        call("horse", HID),
    ]
    path = partition(tmp_path, 2025, 6)
    rows = read_rows(path)
    assert rows[RID]["weather"][0].as_py() == "晴"
    assert rows[RID]["runners"][0].as_py()[0]["horse_number"] == 1
    assert rows[other]["runners"][0].as_py()[0]["horse_id"] == HID
    assert summary(path)["pending_results"] == [other]
    assert summary(partition(tmp_path, 2024, 12))["pending_results"] == [past]
    assert pq.read_table(tmp_path / "horses" / "data.parquet")["owner"].to_pylist() == [
        "A"
    ]


@pytest.mark.parametrize(
    "args",
    [
        ["collect"],
        ["api", "--help"],
        ["mcp", "--help"],
        ["ingest", "entry", RID],
        ["history"],
        ["history", "--previous-month", "2025"],
        ["history", "2025", "06", "--previous-month"],
        ["history", "--previous-month", "06"],
        ["history", "25"],
        ["history", "2025", "0"],
        ["history", "2025", "00"],
        ["history", "2025", "009"],
        ["history", "2025", "13"],
        ["weekly", RID],
        ["weekly", "--quick-load"],
        ["history", "--quick-load"],
        ["entry", "bad"],
        ["odds", RID, RID],
    ],
)
def test_invalid_cli(monkeypatch, client, args):
    monkeypatch.setattr("sys.argv", ["keiba_collector", *args])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 2
    client.load.assert_not_called()


@pytest.mark.parametrize(
    "day,args,expected",
    [
        (date(2027, 1, 2), ["--previous-month"], (2026, 12)),
        (date(2024, 3, 2), ["--previous-month"], (2024, 2)),
        (date(2026, 12, 2), ["--previous-month"], (2026, 11)),
        (date(2026, 12, 2), ["2025"], (2025, None)),
        (date(2026, 12, 2), ["2026", "9"], (2026, 9)),
        (date(2026, 12, 2), ["2025", "06"], (2025, 6)),
    ],
)
@pytest.mark.parametrize("quick_load", [False, True])
def test_history_period(monkeypatch, tmp_path, day, args, expected, quick_load):
    run = MagicMock()
    monkeypatch.setattr(jobs, "history", run)
    monkeypatch.setattr(jobs, "today", lambda: day)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    flags = ["--quick-load"] if quick_load else []
    monkeypatch.setattr("sys.argv", ["keiba_collector", "history", *args, *flags])
    main()
    run.assert_called_once_with(
        tmp_path, *expected, quick_load=quick_load, votes_only=False
    )


def prices(rid, stamp=time.min, value=2.5):
    markets = {m: [] for m in MARKETS}
    markets["win"] = [
        {"race_id": rid, "numbers": (1,), "odds": value, "source_time": stamp}
    ]
    return dict(markets, race_id=rid, source_time=stamp)


def test_weekly_only_tomorrow_and_preserves_daytime(tmp_path, client, monkeypatch):
    monkeypatch.setattr(jobs, "today", lambda: date(2026, 12, 31))
    today = "2026123106050801"
    tomorrow = "2027010106010101"
    later = "2027010206010201"
    client.load.return_value = prices(tomorrow, time(8, 30))
    monkeypatch.setattr(
        "keiba_collector.odds.now_jst", lambda: datetime(2027, 1, 1, 8, 30, tzinfo=JST)
    )
    jobs.odds(tmp_path, tomorrow)
    path = history_path(tmp_path, tomorrow)
    for value in (3.1, 4.5):
        client.reset_mock()
        client.race_list.side_effect = [[today], [tomorrow, tomorrow], [later]] + [
            []
        ] * 5
        client.load.side_effect = [
            card(today),
            card(tomorrow),
            card(later),
            prices(tomorrow, value=value),
            ({"horse_id": HID}, []),
        ]
        jobs.weekly(tmp_path)
        assert client.load.call_args_list == [
            call("entry", today),
            call("entry", tomorrow),
            call("entry", later),
            call("odds", tomorrow),
            call("horse", HID),
        ]
        rows = read_history(path)
        assert list(rows) == [(tomorrow, "0000"), (tomorrow, "0830")]
        assert rows[tomorrow, "0000"]["win"][0].as_py()[0]["odds"] == value
        assert rows[tomorrow, "0830"]["win"][0].as_py()[0]["odds"] == 2.5


def test_weekly_unpublished_odds_do_not_block_other_races_or_horse(tmp_path, client):
    ids = [f"20251229060508{n:02}" for n in range(1, 6)]
    client.race_list.side_effect = [[], ids] + [[]] * 6
    empty = prices(ids[1])
    empty["win"] = []
    client.load.side_effect = [
        *(card(rid) for rid in ids),
        ks.DataNotFoundError("odds", ids[0], "not for sale"),
        empty,
        prices(ids[2], None),
        prices(ids[3], time(9, 15)),
        prices(ids[4]),
        ({"horse_id": HID}, []),
    ]
    jobs.weekly(tmp_path)
    assert list(read_history(history_path(tmp_path, ids[0]))) == [(ids[4], "0000")]
    assert client.load.call_args_list[-1] == call("horse", HID)


def test_weekly_partial_odds_failure_is_reported_after_horses(tmp_path, client, caplog):
    a, b = "2025122906050801", "2025122906050802"
    client.race_list.side_effect = [[], [a, b]] + [[]] * 6
    client.load.side_effect = [
        card(a),
        card(b),
        ks.FetchError("offline"),
        prices(b),
        ({"horse_id": HID}, []),
    ]
    caplog.set_level(logging.ERROR)
    jobs.weekly(tmp_path)
    assert caplog.messages == [
        "weekly failures=1",
        f"weekly api=odds target={a} FetchError: offline",
    ]
    assert list(read_history(history_path(tmp_path, b))) == [(b, "0000")]
    assert client.load.call_args_list[-1] == call("horse", HID)


def test_weekly_preserves_completed_race_and_updates_remaining_entries(
    tmp_path, client
):
    finished, upcoming = "2025122806050801", "2025122806050802"
    client.load.return_value = (
        {"race_id": finished},
        [{"race_id": finished, "horse_id": HID, "rank": 1}],
    )
    jobs.store_entities(tmp_path, client, "result", [finished])
    client.race_list.side_effect = [[finished, upcoming]] + [[]] * 7
    client.load.side_effect = [card(finished), card(upcoming), ({"horse_id": HID}, [])]
    jobs.weekly(tmp_path)
    path = partition(tmp_path, 2025, 12)
    assert read_rows(path)[finished]["runners"][0].as_py()[0]["rank"] == 1
    assert summary(path)["pending_results"] == [upcoming]


def test_weekly_all_stages_continue_and_report_at_end(tmp_path, client, caplog):
    caplog.set_level(logging.ERROR)
    a, b = "2025122906050801", "2025122906050802"
    client.race_list.side_effect = [ks.FetchError("offline"), [a, b]] + [[]] * 6
    horses = ["2024100055", "2024100056", "2024100057"]

    def fetch(api, target):
        assert not caplog.records
        if api == "entry":
            if target == a:
                raise ks.ParseError("broken card")
            return {"race_id": b}, [{"race_id": b, "horse_id": h} for h in horses]
        if api == "odds":
            if target == b:
                raise ks.DataNotFoundError("odds", b, "unavailable")
            return prices(target)
        assert api == "horse"
        if target == horses[1]:
            raise ks.ParseError("invalid history")
        return {"horse_id": target}, []

    client.load.side_effect = fetch
    jobs.weekly(tmp_path)
    assert client.race_list.call_count == 8
    assert client.load.call_args_list[-1] == call("horse", horses[2])
    assert set(read_rows(partition(tmp_path, 2025, 12))) == {b}
    assert list(read_history(history_path(tmp_path, a))) == [(a, "0000")]
    profiles = pq.read_table(tmp_path / "horses/data.parquet")
    assert profiles["horse_id"].to_pylist() == [horses[0], horses[2]]
    assert caplog.messages[0] == "weekly failures=4"
    logs = [json.loads(CloudFormatter().format(r)) for r in caplog.records]
    assert logs[0]["job"] == "weekly" and logs[0]["failed_items"] == 4
    assert all(log["severity"] == "ERROR" for log in logs)
    assert [(log["api"], log["target"], log["error_type"]) for log in logs[1:]] == [
        ("race_list", "2025-12-28", "FetchError"),
        ("entry", a, "ParseError"),
        ("odds", b, "DataNotFoundError"),
        ("horse", horses[1], "ParseError"),
    ]
    assert "invalid history" in logs[-1]["message"]


def test_weekly_reports_earlier_failures_even_if_write_fails(
    tmp_path, client, monkeypatch, caplog
):
    a, b = "2025122906050801", "2025122906050802"
    client.race_list.side_effect = [[], [a, b]] + [[]] * 6
    client.load.side_effect = [ks.FetchError("offline"), card(b)]
    monkeypatch.setattr(jobs, "publish", MagicMock(side_effect=OSError("write failed")))
    with pytest.raises(OSError, match="write failed"):
        jobs.weekly(tmp_path)
    assert caplog.messages == [
        "weekly failures=1",
        f"weekly api=entry target={a} FetchError: offline",
    ]
