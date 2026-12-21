from contextlib import nullcontext
from datetime import date, timedelta
from unittest.mock import Mock

import keibascraper as ks
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from fastapi.testclient import TestClient

from keiba_collector import jobs, live_writer, votes
from keiba_collector.__main__ import main
from keiba_collector.api import create_app
from keiba_collector.storage import MARKETS, SCHEMA, partition, publish, read_rows

RID = "2026122007040601"
OTHER = RID[:-1] + "2"
DAY = date(2026, 12, 21)


def sample(rid):
    rows = []
    for n, value in enumerate((10, 0, 2, None), 1):
        rows.append(
            {
                "race_id": rid,
                "numbers": (n,),
                "votes": value,
                "total_votes": 10,
                "amount_yen": None if value is None else value * 100,
                "popularity": 1 if n == 1 else None,
                "is_winner": n == 1,
                "refunded": n == 3,
                "vote_share": 1.0 if n == 1 else 0.0 if n == 2 else None,
            }
        )
    return {"race_id": rid, **{m: [] if m == "bracket" else rows for m in MARKETS}}


def records(root, ids, closed=False, pending=()):
    day = date.fromisoformat(ids[0][:8])
    path = partition(root, day.year, day.month)
    publish(
        path,
        [
            pa.Table.from_pylist(
                [
                    {"race_id": rid, "runners": [{"race_id": rid, "horse_id": "101"}]}
                    for rid in ids
                ],
                schema=SCHEMA,
            )
        ],
        {
            "closed": closed,
            "missing": [],
            "missing_odds": [],
            "pending_results": list(pending),
        },
    )
    return path


def test_votes_only_retry_preserves_previous_and_does_not_touch_results(
    tmp_path, monkeypatch, caplog
):
    source = records(
        tmp_path,
        [RID, OTHER, "2026122007040603", "20261220X1234567"],
        pending=["2026122007040603"],
    )
    original = source.read_bytes()
    client = Mock()
    client.load.side_effect = [ks.ParseError("unreadable"), sample(OTHER), sample(RID)]
    monkeypatch.setattr(jobs, "today", lambda: DAY)
    monkeypatch.setattr(ks, "Client", lambda: nullcontext(client))
    monkeypatch.setattr(
        "sys.argv",
        ["collector", "history", "2026", "--votes-only", "--data-dir", str(tmp_path)],
    )
    main()
    assert f"api=votes target={RID}" in caplog.text
    path = votes.vote_path(tmp_path, RID)
    assert votes.read_votes(path).num_rows == 7
    main()
    before = path.read_bytes()
    main()
    assert path.read_bytes() == before
    assert source.read_bytes() == original
    assert [c.args for c in client.load.call_args_list] == [
        ("votes", RID),
        ("votes", OTHER),
        ("votes", RID),
    ]
    assert votes.read_votes(path).num_rows == 14
    assert not (tmp_path / "horses").exists()


def test_monthly_on_closed_month_and_year_boundary(tmp_path, monkeypatch):
    records(tmp_path, [RID], closed=True)
    monkeypatch.setattr(jobs, "today", lambda: date(2027, 1, 2))
    client = Mock()
    client.load.side_effect = [sample(RID), ({"horse_id": "101"}, [])]
    monkeypatch.setattr(ks, "Client", lambda: nullcontext(client))
    monkeypatch.setattr(
        "sys.argv",
        ["collector", "history", "--previous-month", "--data-dir", str(tmp_path)],
    )
    main()
    assert [c.args for c in client.load.call_args_list] == [
        ("votes", RID),
        ("horse", "101"),
    ]
    client.race_list.assert_not_called()


def test_cutoff_exactly_sixty_days_and_today(tmp_path):
    keys = [(DAY - timedelta(days=i)).strftime("%Y%m%d") + RID[8:] for i in (61, 60, 0)]
    records(tmp_path, keys[:2])
    records(tmp_path, keys[2:])
    client = Mock()
    client.load.side_effect = lambda _, rid: sample(rid)
    for month in (10, 12):
        votes.collect_votes(
            client, tmp_path, 2026, month, DAY, jobs.CollectionFailures()
        )
    client.load.assert_called_once_with("votes", keys[1])


@pytest.mark.parametrize(
    "bad", ["duplicate", "wrong_id", "inconsistent_total", "missing_market"]
)
def test_reject_corrupt_market(bad):
    data = sample(RID)
    if bad == "duplicate":
        data["win"].append(data["win"][1])
    if bad == "wrong_id":
        data["win"][0]["race_id"] = OTHER
    if bad == "inconsistent_total":
        data["win"][0]["total_votes"] = 12
    if bad == "missing_market":
        data["trio"] = []
    with pytest.raises(ks.ParseError):
        votes.market_rows(RID, data)


def test_votes_api_and_refunds(tmp_path):
    records(tmp_path, [RID, OTHER])
    client = Mock()
    client.load.side_effect = [sample(RID), sample(OTHER)]
    votes.collect_votes(client, tmp_path, 2026, 12, DAY, jobs.CollectionFailures())
    with TestClient(create_app(tmp_path)) as api:
        for d in (
            api.get("/stats").json(),
            *[api.get("/stats/" + x).json()[0] for x in ("yearly", "monthly", "daily")],
        ):
            assert d["vote_races"] == 2 and d["vote_selections"] == 56
            assert d["total_votes"] == 140 and d["refunded_votes"] == 28
            assert d["vote_amount_yen"] == 14000
        assert api.get("/stats/votes?month=12").status_code == 422
        assert api.get("/stats/votes?year=2026").json()["win"]["total_votes"] == 20
        assert api.get("/stats/storage").json()["datasets"]["votes"]["files"] == 1
        assert api.get("/schema").json()["votes"]["key"] == ["race_id", "bet_type"]
        path = "/votes/" + RID
        d = api.get(path + "?bet_type=win&limit=2").json()
        assert d["total"] == 4 and d["next_offset"] == 2 and len(d["markets"]) == 7
        assert [r["votes"] for r in d["tickets"]] == [10, 0]
        d = api.get(path + "?bet_type=win&limit=2&offset=2").json()
        assert d["next_offset"] is None and d["tickets"][0]["refunded"]
        assert d["tickets"][1]["votes"] is None
        assert api.get(path + "?winners_only=true").json()["total"] == 7
        assert not api.get(path + "?limit=0").json()["tickets"]
        assert api.get(path + "?bet_type=bracket").json()["total"] == 0
        assert api.get(path + "?bet_type=invalid").status_code == 422
        assert api.get(path + "?limit=501").status_code == 422
        assert api.get("/votes/2026023007040601").status_code == 422
        assert api.get("/votes/2026122007040611").status_code == 404


def test_v40_read_replay_and_write_without_data_loss(tmp_path):
    fields = [
        f
        for f in SCHEMA.field("runners").type.value_type
        if f.name not in ("training_center", "blinkers")
    ]
    schema = SCHEMA.remove(SCHEMA.get_field_index("incidents"))
    schema = schema.set(
        schema.get_field_index("runners"),
        pa.field("runners", pa.list_(pa.struct(fields))),
    )
    old = pa.Table.from_pylist(
        [
            {
                "race_id": RID,
                "runners": [{"race_id": RID, "horse_id": "101", "rank": 2}],
                "payouts": [{"bet_type": "win", "numbers": [1], "payout_yen": 500}],
            }
        ],
        schema=schema,
    )
    path = partition(tmp_path, 2026, 12)
    publish(path, [old], {"closed": False, "missing": [], "missing_odds": []})
    with TestClient(create_app(tmp_path)) as api:
        d = api.get("/races/" + RID).json()
        assert d["race"]["incidents"] is None
        assert d["runners"][0]["blinkers"] is d["runners"][0]["training_center"] is None
    jobs.save_races(
        tmp_path,
        {
            "202612": [
                (
                    "result",
                    {"race_id": OTHER, "incidents": ["変更"]},
                    [
                        {
                            "race_id": OTHER,
                            "horse_id": "102",
                            "training_center": "栗東",
                            "blinkers": False,
                        }
                    ],
                )
            ]
        },
    )
    rows = read_rows(path)
    assert rows[RID].drop(["incidents"]).cast(schema).equals(old)
    assert rows[OTHER]["incidents"][0].as_py() == ["変更"]
    assert rows[OTHER]["runners"][0].as_py()[0]["blinkers"] is False
    assert pq.read_schema(path).equals(SCHEMA)
    recovery = tmp_path / "recovery"
    live_writer.Store(recovery).put("1-abc-0000-result.arrow", live_writer.encode(old))
    with live_writer.live_writer(recovery):
        pass
    assert (
        read_rows(partition(recovery, 2026, 12))[RID]
        .drop(["incidents"])
        .cast(schema)
        .equals(old)
    )
