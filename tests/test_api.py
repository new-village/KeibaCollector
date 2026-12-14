from datetime import date, time

import pyarrow as pa
import pytest
from fastapi.testclient import TestClient

from keiba_collector.api import create_app
from keiba_collector.odds import HISTORY, history_path
from keiba_collector.storage import (
    HORSE_SCHEMA,
    SCHEMA,
    partition,
    publish,
    write_table,
)

A = "2025060105010101"
B = "2025060109010101"
C = "2025060105010102"
D = "2025060205010101"
H = "2018100961"


def save(root, records, *, pending=(), missing=(), missing_odds=()):
    day = date.fromisoformat(records[0]["race_id"][:8])
    path = partition(root, day.year, day.month)
    publish(
        path,
        [pa.Table.from_pylist(records, schema=SCHEMA)],
        {
            "pending_results": list(pending),
            "missing": list(missing),
            "missing_odds": list(missing_odds),
        },
    )


def save_odds(root, stamps):
    rows = [{"race_id": A, "source_time": s} for s in stamps]
    write_table(history_path(root, A), pa.Table.from_pylist(rows, schema=HISTORY))


def save_horses(root, ids):
    write_table(
        root / "horses/data.parquet",
        pa.Table.from_pylist([{"horse_id": hid} for hid in ids], schema=HORSE_SCHEMA),
    )


@pytest.fixture
def api(tmp_path):
    save(
        tmp_path,
        [
            {
                "race_id": A,
                "race_date": date(2025, 6, 1),
                "race_time": time(10, 30),
                "runners": [
                    {"horse_id": H, "horse_number": 2},
                    {"horse_id": "0000000001", "horse_number": 1},
                    {"horse_number": None, "horse_id": "0000000002"},
                ],
                "payouts": [{"bet_type": "win", "numbers": [1], "payout_yen": 120}],
            },
            {"race_id": B, "race_time": time(9, 30), "runners": [{"horse_number": 1}]},
            {"race_id": C},
            {"race_id": D, "runners": [{"horse_id": H}]},
        ],
        pending=[B, C],
        missing_odds=[D],
        missing=["2025060205010102"],
    )
    save_odds(tmp_path, ["0000", "0930", "1030"])
    save_horses(tmp_path, [H])
    with TestClient(create_app(tmp_path)) as client:
        yield client


def test_cards_and_details(api):
    cards = api.get("/races?date=2025-06-01").json()
    assert cards["count"] == 3
    assert [
        (r["race_id"], r["race_time"], r["has_result"]) for r in cards["races"]
    ] == [(B, "09:30", False), (A, "10:30", True), (C, None, False)]
    assert all(r["race_date"] == "2025-06-01" for r in cards["races"])
    detail = api.get(f"/races/{A}").json()
    assert detail["has_result"]
    assert detail["race"]["race_id"] == A
    assert detail["race"]["race_time"] == "10:30"
    assert detail["race"]["payouts"][0]["payout_yen"] == 120
    assert "odds" not in detail["race"]
    assert [r["horse_number"] for r in detail["runners"]] == [1, 2, None]
    card = api.get(f"/races/{B}").json()
    assert not card["has_result"]
    assert card["runners"][0]["rank"] is None
    assert api.get("/races?date=2025-06-03").json()["races"] == []
    assert api.get("/races?date=2025-02-01").json()["count"] == 0
    assert api.get("/races/2025060105010199").status_code == 404


@pytest.mark.parametrize(
    "url",
    [
        "/races",
        "/races?date=2025-02-29",
        "/races?date=20250601",
        "/races/2025023005010101",
        "/races/123",
        "/races/202506010501010a",
        "/races/20250601X0000000",
        "/races/20250230XLW5Q23W",
        "/stats?month=6",
        "/stats/daily?year=2025&month=0",
        "/stats/monthly?year=25",
        "/quality?year=2025&month=13",
        "/quality?limit=-1",
    ],
)
def test_invalid(api, url):
    assert api.get(url).status_code == 422


def test_counts_and_periods(api, tmp_path):
    save(tmp_path, [{"race_id": "2024120105010101", "runners": [{"horse_id": H}]}])
    rows = api.get("/stats/monthly").json()
    assert [r["month"] for r in rows] == ["2024-12", "2025-06"]
    assert api.get("/stats").json()["distinct_horses"] == 3
    assert api.get("/stats?year=2025&month=6").json() == {
        "races": 4,
        "jra_races": 4,
        "synthetic_races": 0,
        "results": 2,
        "pending": 2,
        "runners": 5,
        "payouts": 1,
        "distinct_horses": 3,
        "registered_horses": 1,
        "races_with_odds": 1,
        "odds_snapshots": 3,
    }
    days = api.get("/stats/daily?year=2025&month=06").json()
    assert [r["date"] for r in days] == ["2025-06-01", "2025-06-02"]
    assert [r["odds_snapshots"] for r in days] == [3, 0]
    assert api.get("/stats/monthly?year=2023").json() == []
    assert api.get("/quality?year=2023").json()["horses"]["coverage_pct"] is None
    storage = api.get("/stats/storage").json()
    assert storage["files"] == 4
    assert storage["bytes"] == sum(
        p.stat().st_size for p in tmp_path.rglob("*.parquet")
    )
    assert storage["datasets"]["results"]["files"] == 2


def test_quality_and_replacement(api, tmp_path):
    report = api.get("/quality?limit=1").json()
    assert report["results"]["missing"] == 3
    assert report["runners_without_horse_id"] == 1
    assert report["horses"] == {
        "expected": 3,
        "missing": 2,
        "coverage_pct": 33.33,
        "missing_ids": ["0000000001"],
    }
    assert report["odds"]["missing_ids"] == [D]
    assert not any(report["duplicates"].values())
    save(
        tmp_path,
        [{"race_id": A, "runners": [{"horse_id": H}, {"horse_id": H}]}, {"race_id": A}],
    )
    save_odds(tmp_path, ["0000", "0000"])
    save_horses(tmp_path, [H, H])
    report = api.get("/quality").json()
    assert report["duplicates"] == {"horses": 1, "races": 1, "runners": 1, "odds": 1}
    assert report["horses"]["coverage_pct"] == 100


def test_future_and_empty(tmp_path):
    with TestClient(create_app(tmp_path)) as client:
        assert client.get("/stats").json()["races"] == 0
        assert client.get("/stats/storage").json()["bytes"] == 0
        rid = "2999010105010101"
        save(tmp_path, [{"race_id": rid, "runners": [{"horse_id": H}]}], pending=[rid])
        assert client.get("/stats").json()["pending"] == 1
        report = client.get("/quality").json()
        assert report["results"]["missing"] == 0
        assert report["horses"]["missing_ids"] == [H]


def test_schema_and_openapi(api):
    data = api.get("/schema").json()
    assert data["odds"]["key"] == ["race_id", "source_time"]
    assert data["runners"]["key"] == ["race_id", "horse_id"]
    assert "race_name" in data["races"]["fields"]
    paths = api.get("/openapi.json").json()["paths"]
    assert "/races/{race_id}" in paths
    assert all(set(methods) == {"get"} for methods in paths.values())
