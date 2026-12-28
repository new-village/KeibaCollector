import json
import logging
from datetime import date, time
from typing import get_args

import keibascraper as ks
import pyarrow.dataset as ds
import pyarrow.parquet as pq
import pytest
from fastapi.testclient import TestClient

from keiba_collector import jobs as batch
from keiba_collector.__main__ import CloudFormatter
from keiba_collector.api import create_app
from keiba_collector.storage import partition, summary


class Fake:
    def __init__(self):
        self.calls = []
        self.events = []
        self.failure = None

    def race_list(self, year, month):
        prefix = f"{year}{month:02}01050101"
        return [prefix + "01", prefix + "02", prefix + "01"]

    def load(self, kind, rid):
        self.events.append((kind, rid))
        if kind == "horse":
            return {"horse_id": rid}, []
        if kind == "votes":
            vote = {
                "race_id": rid,
                "numbers": (1,),
                "votes": 2,
                "total_votes": 2,
                "amount_yen": 200,
                "refunded": False,
            }
            return dict(race_id=rid, **{m: [vote] for m in get_args(ks.BetType)})
        if kind == "odds":
            if getattr(self, "no_odds", False):
                raise ks.DataNotFoundError("odds", rid, "unavailable")
            odds = {
                bet: [
                    {
                        "race_id": rid,
                        "numbers": (1, 2, 3),
                        "odds": 123.4,
                        "source_time": time(12, 5),
                    }
                ]
                for bet in get_args(ks.BetType)
            }
            return dict(odds, race_id=rid, source_time=time(12, 5))
        assert kind == "result"
        self.calls.append(rid)
        if rid.endswith("02") and self.failure:
            raise self.failure
        return {
            "race_id": rid,
            "race_date": date.fromisoformat(rid[:8]),
            "race_time": time(12, 5),
            "payouts": [{"bet_type": "win", "numbers": (1,), "payout_yen": 230}],
        }, [{"race_id": rid, "horse_id": "0000000001", "rank": 1}]

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass


@pytest.fixture
def client(monkeypatch):
    fake = Fake()
    monkeypatch.setattr(batch.ks, "Client", lambda: fake)
    monkeypatch.setattr(batch, "today", lambda: date(2026, 3, 1))
    return fake


def test_years_and_api(tmp_path, client):
    for year in (2024, 2025, 2024, 2025):
        client.events.clear()
        batch.history(tmp_path, year)
        assert [kind for kind, _ in client.events] in (
            ["result", "odds"] * 24 + ["horse"],
            ["horse"],
        )
        assert client.events[-1] == ("horse", "0000000001")
    assert len(client.calls) == 48
    table = ds.dataset(
        tmp_path / "results", format="parquet", partitioning="hive"
    ).to_table()
    assert table.num_rows == 48
    row = table.to_pylist()[0]
    assert row["race_date"] == date(row["year"], row["month"], 1)
    assert row["race_time"] == time(12, 5)
    assert row["runners"][0]["horse_id"] == "0000000001"
    assert row["odds"]["trifecta"][0]["numbers"] == [1, 2, 3]
    assert row["payouts"][0]["numbers"] == [1]
    with TestClient(create_app(tmp_path)) as api:
        assert api.get("/health").status_code == 200
        assert api.get("/results/2023").status_code == 404
        assert api.get("/stats?year=2024").json()["races"] == 24


def test_cutoff(tmp_path, client):
    batch.history(tmp_path, 2026)
    assert len(client.calls) == 4
    assert not partition(tmp_path, 2026, 3).exists()
    with pytest.raises(ValueError):
        batch.history(tmp_path, 2027)


def test_partial_retry(tmp_path, client):
    client.failure = ks.DataNotFoundError("result", "id", "unpublished")
    batch.history(tmp_path, 2025, 2)
    path = partition(tmp_path, 2025, 2)
    assert summary(path)["missing"] == [client.calls[-1]]
    client.failure = None
    batch.history(tmp_path, 2025, 2)
    assert len(client.calls) == 3
    assert summary(path)["races"] == 2
    assert not summary(path)["missing"]


@pytest.mark.parametrize("error", [ks.FetchError("offline"), ks.ParseError("invalid")])
def test_failed_retry(tmp_path, client, error, caplog):
    client.failure = ks.DataNotFoundError("result", "id", "unpublished")
    batch.history(tmp_path, 2025, 1)
    path = partition(tmp_path, 2025, 1)
    before = path.read_bytes()
    client.failure = error
    caplog.clear()
    batch.history(tmp_path, 2025, 1)
    assert path.read_bytes() == before
    assert caplog.messages == [
        "history failures=1",
        f"history api=result target={client.calls[-1]} {type(error).__name__}: {error}",
    ]


def test_failed_write(tmp_path, client, monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("storage full")

    monkeypatch.setattr(pq, "write_table", fail)
    with pytest.raises(OSError):
        batch.history(tmp_path, 2025, 1)
    assert not list(tmp_path.rglob("*.parquet"))
    assert not list(tmp_path.rglob(".upload-*"))


def test_odds_retry(tmp_path, client):
    client.no_odds = True
    batch.history(tmp_path, 2025, 6)
    path = partition(tmp_path, 2025, 6)
    assert summary(path)["missing_odds"] == client.calls
    client.no_odds = False
    batch.history(tmp_path, 2025, 6)
    assert summary(path)["closed"]
    assert summary(path)["missing_odds"] == []
    assert summary(path)["races"] == len(client.calls) == 2


def test_history_reports_all_failures_after_collecting_horses(
    tmp_path, client, monkeypatch, caplog
):
    monkeypatch.setattr(batch, "today", lambda: date(2026, 4, 1))
    race_list, load = client.race_list, client.load
    feb1, feb2, _ = race_list(2026, 2)
    mar1, mar2, _ = race_list(2026, 3)
    horses = ["2018100960", "2018100961", "2018100962"]

    def calendar(year, month):
        if month == 1:
            raise ks.FetchError("offline")
        return race_list(year, month)

    def fetch(api, target):
        assert not caplog.records
        if api == "result":
            if target in (feb1, feb2):
                raise ks.ParseError("broken result")
            race, _ = load(api, target)
            return race, [{"race_id": target, "horse_id": hid} for hid in horses]
        if (api, target) == ("odds", mar1):
            raise ks.FetchError("timeout")
        if (api, target) == ("horse", horses[1]):
            raise ks.ParseError("invalid history")
        return load(api, target)

    caplog.set_level(logging.ERROR)
    monkeypatch.setattr(client, "race_list", calendar)
    monkeypatch.setattr(client, "load", fetch)
    batch.history(tmp_path, 2026)
    assert not partition(tmp_path, 2026, 1).exists()
    assert not partition(tmp_path, 2026, 2).exists()
    path = partition(tmp_path, 2026, 3)
    assert summary(path)["races"] == 2
    assert summary(path)["missing_odds"] == [mar1]
    assert ("odds", mar2) in client.events
    saved = pq.read_table(tmp_path / "horses" / "data.parquet")
    assert saved["horse_id"].to_pylist() == [horses[0], horses[2]]
    assert caplog.messages[0] == "history failures=5"
    logs = [json.loads(CloudFormatter().format(r)) for r in caplog.records]
    assert logs[0]["job"] == "history" and logs[0]["failed_items"] == 5
    assert all(row["severity"] == "ERROR" for row in logs)
    assert [(row["api"], row["target"], row["error_type"]) for row in logs[1:]] == [
        ("race_list", "2026-01", "FetchError"),
        ("result", feb1, "ParseError"),
        ("result", feb2, "ParseError"),
        ("odds", mar1, "FetchError"),
        ("horse", horses[1], "ParseError"),
    ]
    assert "invalid history" in logs[-1]["message"]


@pytest.mark.parametrize("quick_load", [False, True])
def test_history_reuses_complete_month_after_horse_error(
    tmp_path, client, monkeypatch, caplog, quick_load
):
    load = client.load

    def fail_horse(api, target):
        if api == "horse":
            raise ks.ParseError("invalid history")
        return load(api, target)

    monkeypatch.setattr(client, "load", fail_horse)
    batch.history(tmp_path, 2025, 11)
    assert "api=horse" in caplog.text
    client.events.clear()
    caplog.clear()
    monkeypatch.setattr(client, "load", load)
    batch.history(tmp_path, 2025, 11, quick_load=quick_load)
    assert client.events == [("horse", "0000000001")]
    assert not caplog.records


def test_history_still_raises_non_scraper_errors(tmp_path, client, caplog):
    client.no_odds = True
    client.failure = ValueError("inconsistent result")
    with pytest.raises(ValueError, match="inconsistent result"):
        batch.history(tmp_path, 2025, 1)
    assert "api=odds" in caplog.text
    assert not partition(tmp_path, 2025, 1).exists()


def test_other_jobs_still_raise_horse_parse_errors(tmp_path, client):
    def fail(*args):
        raise ks.ParseError("invalid history")

    client.load = fail
    with pytest.raises(ks.ParseError):
        batch.fetch_horses(tmp_path, client, ["2018100961"])


def test_synthetic_history_does_not_reopen_or_expand_a_month(
    tmp_path, client, monkeypatch
):
    rid = "20250601XLW5Q23W"
    other = "20250602XQP3K7JC"
    horse_ids = ["0000000002", "0000000003"]
    load = client.load

    def fetch(kind, key):
        if kind != "horse" or key not in horse_ids:
            return load(kind, key)
        return {"horse_id": key}, [
            (
                {"race_id": r, "place": "園田"},
                {"race_id": r, "horse_id": key, "rank": rank},
            )
            for r in (rid, other)
        ]

    monkeypatch.setattr(client, "load", fetch)
    rank = 1
    batch.store_entities(tmp_path, client, "horse", horse_ids[:1])
    # A calendar contains only JRA races. It must preserve pre-existing synthetic rows.
    batch.history(tmp_path, 2025, 6)
    batch.store_entities(tmp_path, client, "horse", horse_ids[1:])
    rank = 2
    batch.store_entities(tmp_path, client, "horse", horse_ids[1:])
    client.events.clear()
    monkeypatch.setattr(client, "race_list", lambda *args: pytest.fail("reopened"))
    batch.history(tmp_path, 2025, 6)
    assert client.events == [("horse", "0000000001")]
    info = summary(partition(tmp_path, 2025, 6))
    assert info["closed"]
    assert info["pending_results"] == info["missing"] == info["missing_odds"] == []
    with TestClient(create_app(tmp_path)) as api:
        report = api.get("/stats/yearly").json()[0]
        month = api.get("/stats/monthly?year=2025").json()[0]
        assert month["closed"] and month["before"] == "2026-03-01"
        for counts in [
            report,
            info,
            api.get("/stats").json(),
            month,
        ]:
            assert (
                counts["races"],
                counts["jra_races"],
                counts["synthetic_races"],
            ) == (4, 2, 2)
        day = api.get("/stats/daily").json()[1]
        assert day["synthetic_races"] == 1 and day["jra_races"] == 0
        assert day["odds"] == day["results"] == day["odds_races"] == 0
        assert api.get("/stats").json()["runners"] == 6
        quality = api.get("/quality").json()
        for metric in ("results", "odds"):
            assert quality[metric]["expected"] == 2
            assert quality[metric]["coverage_pct"] == 100
        assert not any(quality["duplicates"].values())
        cards = api.get("/races?date=2025-06-02").json()
        assert cards["count"] == 1
        assert not cards["races"][0]["has_result"]
        detail = api.get(f"/races/{other}").json()
        assert not detail["has_result"]
        assert [(r["horse_id"], r["rank"]) for r in detail["runners"]] == list(
            zip(horse_ids, [1, 2])
        )


def test_synthetic_ids_never_requested_from_jra(tmp_path, client, monkeypatch):
    rid = "20250601XLW5Q23W"
    monkeypatch.setattr(client, "race_list", lambda *args: [rid])
    for job, args in [
        (batch.entry, [rid]),
        (batch.odds, [rid]),
        (batch.history, [2025, 6]),
        (batch.entries, []),
        (batch.weekly, []),
    ]:
        with pytest.raises(ValueError):
            job(tmp_path, *args)
    assert not client.events


def test_quick_load_only_skips_saved_profiles(tmp_path, client, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    first, second = "0000000001", "0000000002"
    batch.history(tmp_path, 2025, 1, quick_load=True)
    assert client.events[-1] == ("horse", first)
    assert "horses=1 skipped=0 to_fetch=1" in caplog.text

    load = client.load

    def with_new_horse(kind, key):
        data = load(kind, key)
        if kind == "result":
            data[1].append({"race_id": key, "horse_id": second})
        return data

    monkeypatch.setattr(client, "load", with_new_horse)
    client.events.clear()
    batch.history(tmp_path, 2025, quick_load=True)
    assert [kind for kind, _ in client.events] == ["result", "odds"] * 22 + ["horse"]
    assert client.events[-1] == ("horse", second)
    assert "horses=2 skipped=1 to_fetch=1" in caplog.text

    path = tmp_path / "horses/data.parquet"
    before = path.read_bytes()
    client.events.clear()
    batch.history(tmp_path, 2025, 2, quick_load=True)
    assert client.events == []
    assert "horses=2 skipped=2 to_fetch=0" in caplog.text
    assert path.read_bytes() == before

    batch.history(tmp_path, 2025, 2)
    assert client.events == [("horse", first), ("horse", second)]


def test_confirmed_cancellations_never_requested_or_retried(
    tmp_path, client, monkeypatch
):
    real = "2026020705010307"
    cancelled = [f"20260207050103{n:02}" for n in range(8, 13)] + ["2026020810010604"]
    monkeypatch.setattr(client, "race_list", lambda *args: [real, *cancelled])
    batch.history(tmp_path, 2026, 2)
    assert client.calls == [real]
    path = partition(tmp_path, 2026, 2)
    assert summary(path)["cancelled"] == cancelled
    assert not summary(path)["missing"]
    before = path.read_bytes()
    batch.history(tmp_path, 2026, 2, quick_load=True)
    assert path.read_bytes() == before
    assert client.calls == [real]
    with TestClient(create_app(tmp_path)) as api:
        report = api.get("/quality").json()
        assert report["results"]["missing"] == 0
        assert report["cancelled"]["ids"] == cancelled


def test_history_preserves_today_and_still_detects_lost_past_results(
    tmp_path, client, monkeypatch
):
    today = "2026030205010101"
    monkeypatch.setattr(batch, "today", lambda: date(2026, 3, 2))
    batch.store_entities(tmp_path, client, "result", [today])
    batch.history(tmp_path, 2026, 3)
    assert client.calls == [today, "2026030105010101", "2026030105010102"]
    assert ("odds", today) not in client.events
    path = partition(tmp_path, 2026, 3)
    assert summary(path)["races"] == 3
    assert summary(path)["missing_odds"] == [today]
    monkeypatch.setattr(client, "race_list", lambda *args: [today])
    with pytest.raises(ValueError, match="Calendar lost"):
        batch.history(tmp_path, 2026, 3)
