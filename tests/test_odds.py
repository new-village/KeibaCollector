from datetime import date, datetime, time
from unittest.mock import MagicMock

import keibascraper as ks
import pyarrow.parquet as pq
import pytest

from keiba_collector.__main__ import main
from keiba_collector.jobs import CollectionFailures, collect_month, odds, today
from keiba_collector.odds import JST, history_path, read_history
from keiba_collector.storage import MARKETS, partition, read_rows

RID = "2025060105021201"
OTHER = "2025060105021202"


@pytest.fixture
def client(monkeypatch):
    fake = MagicMock()
    monkeypatch.setattr(ks, "Client", lambda: fake)
    return fake.__enter__.return_value


def prices(stamp, value=2.5, rid=RID):
    data = {kind: [] for kind in MARKETS}
    data.update(race_id=rid, source_time=stamp)
    data["win"] = [
        {"race_id": rid, "numbers": (1,), "odds": value, "source_time": stamp}
    ]
    return data


def clock(monkeypatch, *times):
    moments = iter(datetime.fromisoformat(t).replace(tzinfo=JST) for t in times)
    monkeypatch.setattr("keiba_collector.odds.now_jst", lambda: next(moments))


def test_whole_snapshot_uses_collection_minute(tmp_path, client, monkeypatch):
    clock(monkeypatch, "2025-06-01 09:06:31.123456")
    data = prices(time(9, 5))
    data["win"][0]["source_time"] = time(9, 4)
    data["trifecta"] = [
        {"race_id": RID, "numbers": (3, 1, 2), "odds": 12.0, "source_time": time(9, 5)}
    ]
    client.load.return_value = data
    monkeypatch.setattr(
        "sys.argv",
        ["keiba_collector", "odds", RID, "--data-dir", str(tmp_path)],
    )
    main()
    client.load.assert_called_once_with("odds", RID)
    rows = read_history(history_path(tmp_path, RID))
    assert list(rows) == [(RID, "0906")]
    row = rows[RID, "0906"].to_pylist()[0]
    assert row["collected_at"].microsecond == 123456
    assert row["win"][0]["source_time"] == time(9, 4)
    assert row["trifecta"][0]["numbers"] == [3, 1, 2]
    assert row["place"] == []
    assert row["collected_at"].utcoffset().total_seconds() == 9 * 3600
    assert not partition(tmp_path, 2025, 6).exists()


def test_upsert_by_race_and_minute(tmp_path, client, monkeypatch):
    clock(
        monkeypatch,
        "2025-06-01 09:05:10",
        "2025-06-01 09:05:20",
        "2025-06-01 09:05:40",
        "2025-06-01 09:08:30",
    )
    first = prices(time(9, 5))
    first["place"] = [
        {"race_id": RID, "numbers": (1,), "odds_min": 1.1, "odds_max": 1.3}
    ]
    client.load.side_effect = [
        first,
        prices(time(9, 5), rid=OTHER),
        prices(time(9, 4), 3.0),
        prices(time(9, 4)),
    ]
    odds(tmp_path, RID)
    odds(tmp_path, OTHER)
    odds(tmp_path, RID)
    odds(tmp_path, RID)
    rows = read_history(history_path(tmp_path, RID))
    assert list(rows) == [(RID, "0905"), (RID, "0908"), (OTHER, "0905")]
    assert rows[RID, "0905"]["win"][0].as_py()[0]["odds"] == 3.0
    assert rows[RID, "0905"]["place"][0].as_py() == []
    assert rows[RID, "0908"]["win"][0].as_py()[0]["odds"] == 2.5


def test_collect_final_after_live_preserves_quotes_and_month(
    tmp_path, client, monkeypatch
):
    clock(monkeypatch, "2025-06-01 09:35:31", "2025-06-02 10:00", "2025-06-03 11:00")
    client.load.return_value = prices(time(9, 35))
    odds(tmp_path, RID)
    final = prices(time(9, 40), 3.8)
    client.race_list.return_value = [RID]
    client.load.side_effect = [
        (
            {"race_id": RID, "race_time": time(9, 40)},
            [{"race_id": RID, "horse_id": "2022100001"}],
        ),
        final,
    ]
    collect_month(client, tmp_path, 2025, 6, today(), CollectionFailures())
    rows = read_history(history_path(tmp_path, RID))
    assert list(rows) == [(RID, "0935"), (RID, "9999")]
    assert rows[RID, "9999"]["win"][0].as_py()[0]["source_time"] == time(9, 40)
    month = partition(tmp_path, 2025, 6)
    assert read_rows(month)[RID]["odds"][0]["win"].equals(rows[RID, "9999"]["win"][0])
    before = month.read_bytes()
    client.load.side_effect = None
    client.load.return_value = prices(time(9, 40))
    odds(tmp_path, RID)
    assert month.read_bytes() == before
    assert list(read_history(history_path(tmp_path, RID))) == [
        (RID, "0935"),
        (RID, "9999"),
    ]


def test_missing_time_or_empty_does_not_overwrite(tmp_path, client):
    empty = prices(time(0, 0))
    empty["win"] = []
    client.load.side_effect = [prices(time(0, 0)), prices(None), empty]
    odds(tmp_path, RID)
    path = history_path(tmp_path, RID)
    before = path.read_bytes()
    odds(tmp_path, RID)
    odds(tmp_path, RID)
    assert path.read_bytes() == before
    assert list(read_history(path)) == [(RID, "0000")]


@pytest.mark.parametrize("mismatch", ["race_id", "quote"])
def test_reject_mismatched_race(tmp_path, client, mismatch):
    data = prices(time(9, 5))
    if mismatch == "race_id":
        data["race_id"] = OTHER
    else:
        data["win"][0]["race_id"] = OTHER
    client.load.return_value = data
    with pytest.raises(ValueError, match="Inconsistent odds"):
        odds(tmp_path, RID)
    assert not history_path(tmp_path, RID).exists()


def test_failed_history_write_keeps_previous_day(tmp_path, client, monkeypatch):
    client.load.side_effect = [prices(time(9, 5)), prices(time(9, 8))]
    odds(tmp_path, RID)
    path = history_path(tmp_path, RID)
    before = path.read_bytes()
    monkeypatch.setattr(pq, "write_table", MagicMock(side_effect=OSError("full")))
    with pytest.raises(OSError):
        odds(tmp_path, RID)
    assert path.read_bytes() == before
    assert not list(path.parent.glob(".upload-*"))


def test_advance_live_and_final_via_scraper(tmp_path, monkeypatch):
    # Exercise the pinned library's parsing and our Parquet keys without network I/O.
    def screen(self, screen, token, lane):
        body = "発売対象外"
        if lane == "1":
            body = f"""<table class="tanpuku"><tbody><tr>
                <td class="num">1</td><td class="odds_tan">{price}</td>
                <td class="odds_fuku">1.1-1.3</td>
                </tr></tbody></table>"""
        return f"""<title>オッズ</title>
            <div class="race_header"><div class="date_line">
            <div class="date">2025年6月1日 2回東京12日</div>
            <div class="time">発走時刻 9時40分</div></div>
            <div class="race_number"><img alt="1レース"></div></div>
            <div class="refresh_line"><div class="time">{label}</div></div>
            <div id="odds_list">{body}</div>"""

    monkeypatch.setattr("keibascraper.jra.today", lambda: date(2025, 6, 1))
    monkeypatch.setattr(ks.Client, "_request", screen)
    clock(
        monkeypatch,
        "2025-05-31 09:05",
        "2025-05-31 18:00",
        "2025-06-01 09:06:31",
        "2025-06-02 12:00",
    )
    for label, price in [
        ("5月31日 09時05分現在オッズ", 4.0),
        ("前日18時00分現在オッズ", 3.8),
        ("6月1日 09時05分現在オッズ", 3.5),
        ("最終オッズ", 3.2),
    ]:
        odds(tmp_path, RID)
    rows = read_history(history_path(tmp_path, RID))
    assert list(rows) == [(RID, "0000"), (RID, "0906"), (RID, "9999")]
    quotes = [row["win"][0].as_py()[0] for row in rows.values()]
    assert [q["odds"] for q in quotes] == [3.8, 3.5, 3.2]
    assert [q["source_time"] for q in quotes] == [time.min, time(9, 5), time(9, 40)]


def test_manual_final_replaces_only_9999(tmp_path, client, monkeypatch):
    from keiba_collector.jobs import save_races

    save_races(
        tmp_path,
        {
            "202506": [
                (
                    "result",
                    {"race_id": RID, "race_time": time(9, 40)},
                    [{"race_id": RID, "horse_id": "2022100001"}],
                )
            ]
        },
    )
    clock(
        monkeypatch, "2025-06-01 09:39:33", "2025-06-01 10:00:03", "2025-06-01 10:01:14"
    )
    for stamp, price in [(time(9, 38), 2.4), (time(9, 40), 2.5), (time(9, 40), 2.6)]:
        client.load.return_value = prices(stamp, price)
        odds(tmp_path, RID)
    saved = read_history(history_path(tmp_path, RID))
    assert list(saved) == [(RID, "0939"), (RID, "9999")]
    assert saved[RID, "9999"]["win"][0].as_py()[0]["odds"] == 2.6


def test_history_unconfirmed_quote_keeps_retry_open(tmp_path, client):
    from keiba_collector.storage import summary

    client.race_list.return_value = [RID]
    client.load.side_effect = [
        (
            {"race_id": RID, "race_time": time(9, 40)},
            [{"race_id": RID, "horse_id": "2022100001"}],
        ),
        prices(time(9, 39)),
    ]
    failures = CollectionFailures()
    collect_month(client, tmp_path, 2025, 6, date(2025, 7, 1), failures)
    assert failures.items[0][:3] == ("odds", RID, "DataNotFoundError")
    assert summary(partition(tmp_path, 2025, 6))["missing_odds"] == [RID]
    assert not history_path(tmp_path, RID).exists()


def test_cannot_override_past_final_with_mixed_or_early_prices(
    tmp_path, client, monkeypatch
):
    from keiba_collector.jobs import save_races

    save_races(
        tmp_path,
        {
            "202506": [
                (
                    "result",
                    {"race_id": RID, "race_time": time(9, 40)},
                    [{"race_id": RID, "horse_id": "2022100001"}],
                )
            ]
        },
    )
    clock(monkeypatch, *["2025-07-03 11:00"] * 4)
    mixed = prices(time(9, 40), 3.2)
    mixed["trifecta"] = [
        {"race_id": RID, "numbers": (3, 1, 2), "odds": 12.0, "source_time": time(9, 29)}
    ]
    missing = prices(time(9, 40), 4.2)
    missing["win"][0]["source_time"] = None
    for row in [prices(time(9, 40), 2.2), mixed, missing, prices(time(9, 30), 5.2)]:
        client.load.return_value = row
        odds(tmp_path, RID)
    rows = read_history(history_path(tmp_path, RID))
    assert list(rows) == [(RID, "9999")]
    assert rows[RID, "9999"]["win"][0].as_py()[0]["odds"] == 2.2
