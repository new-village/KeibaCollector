from datetime import time
from typing import get_args
from unittest.mock import MagicMock

import keibascraper as ks
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from keiba_collector.jobs import (
    CollectionFailures,
    collect_month,
    store_entities,
    today,
)
from keiba_collector.merge import merge_runners
from keiba_collector.storage import SCHEMA, partition, read_rows, summary

RID = "2025060105021201"
HID = "2022100001"
OTHER = "2022100002"


def race(name, rid=RID):
    return {"race_id": rid, "race_name": name}


def runner(hid=HID, rid=RID, **fields):
    return {"race_id": rid, "horse_id": hid, **fields}


@pytest.fixture
def client(monkeypatch):
    fake = MagicMock()
    monkeypatch.setattr(ks, "Client", lambda: fake)
    return fake.__enter__.return_value


def load(path):
    return read_rows(path)[RID].to_pylist()[0]


@pytest.mark.parametrize("first", ["entry", "horse"])
def test_last_write_wins_per_key(tmp_path, client, first):
    path = partition(tmp_path, 2025, 6)

    def fetch(source, entity):
        if source == "horse":
            return {"horse_id": entity, "owner": "first", "breeder": "original"}, [
                (race("horse"), runner(rank=2))
            ]
        return race("entry"), [runner(pre_rating=90), runner(OTHER)]

    client.load.side_effect = fetch
    order = [first, "horse" if first == "entry" else "entry"]
    for source in order:
        store_entities(tmp_path, client, source, [HID if source == "horse" else RID])
    row = load(path)
    assert row["race_name"] == order[-1]
    assert len(row["runners"]) == 2
    assert row["runners"][0]["rank"] == (2 if order[-1] == "horse" else None)
    assert row["runners"][0]["pre_rating"] == (90 if order[-1] == "entry" else None)
    assert summary(path)["pending_results"] == [RID]
    client.load.side_effect = None
    client.load.return_value = (
        {"horse_id": HID, "owner": "later"},
        [(race("later"), runner(rank=1))],
    )
    store_entities(tmp_path, client, "horse", [HID])
    assert load(path)["runners"][0]["rank"] == 1
    client.load.return_value = (race("entry again"), [runner(weight=500)])
    store_entities(tmp_path, client, "entry", [RID])
    row = load(path)
    assert row["race_name"] == "entry again"
    assert row["runners"][0]["weight"] == 500
    assert row["runners"][0]["rank"] is None
    assert row["runners"][1]["horse_id"] == OTHER
    assert "source" not in row and "source" not in row["runners"][0]
    horses = pq.read_table(tmp_path / "horses" / "data.parquet").to_pylist()
    assert len(horses) == 1 and horses[0]["owner"] == "later"
    assert horses[0]["breeder"] is None


def test_result_replaces_whole_records_and_preserves_odds(tmp_path, client):
    path = partition(tmp_path, 2025, 6)
    client.load.return_value = (
        {"race_id": RID, "weather": "晴"},
        [runner(pre_rating=98)],
    )
    store_entities(tmp_path, client, "entry", [RID])
    client.race_list.return_value = [RID]
    odds = {kind: [] for kind in get_args(ks.BetType)}
    odds.update(race_id=RID, source_time=time(10, 5))
    odds["win"] = [
        {"race_id": RID, "numbers": (1,), "odds": 2.2, "source_time": time(10, 5)}
    ]
    client.load.side_effect = [
        (race("result"), [runner(rank=1), runner(OTHER, rank=2)]),
        odds,
    ]
    collect_month(client, tmp_path, 2025, 6, today(), CollectionFailures())
    row = load(path)
    assert row["weather"] is None and row["race_name"] == "result"
    assert row["runners"][0]["pre_rating"] is None
    assert summary(path)["pending_results"] == []
    client.load.side_effect = None
    client.load.return_value = (race("corrected"), [runner(status="失格")])
    for _ in range(2):
        store_entities(tmp_path, client, "result", [RID])
    updated = load(path)
    assert updated["race_name"] == "corrected"
    assert updated["runners"][0]["rank"] is None
    assert updated["runners"][0]["status"] == "失格"
    assert updated["runners"][1] == row["runners"][1]
    assert updated["odds"] == row["odds"]
    client.load.return_value = (race("entry"), [runner(rank=1)])
    store_entities(tmp_path, client, "entry", [RID])
    assert load(path)["race_name"] == "entry"
    assert load(path)["runners"][0]["status"] is None
    assert summary(path)["pending_results"] == [RID]


def test_history_each_month_and_unkeyed_start(tmp_path, client, caplog):
    other = "2024120105010101"
    client.load.return_value = (
        {"horse_id": HID},
        [
            (race("June"), runner()),
            (race("December", other), runner(rid=other)),
            (race("unknown", None), runner(rid=None)),
        ],
    )
    store_entities(tmp_path, client, "horse", [HID])
    assert summary(partition(tmp_path, 2024, 12))["pending_results"] == [other]
    assert summary(partition(tmp_path, 2025, 6))["pending_results"] == [RID]
    assert "without race_id" in caplog.text


def test_identity_fallback_and_conflict():
    before = [runner(None, horse_number=1)]
    after = [runner(horse_number=1)]
    assert merge_runners(before, after) == after
    with pytest.raises(ValueError):
        merge_runners(after, [runner(OTHER, horse_number=1)])
    with pytest.raises(ValueError):
        merge_runners([], [runner(None)])


def test_legacy_parquet(tmp_path, client):
    path = partition(tmp_path, 2025, 6)
    client.load.return_value = (race("original"), [runner(rank=1)])
    store_entities(tmp_path, client, "result", [RID])
    with pq.ParquetFile(path) as f:
        table = f.read()
    fields = list(SCHEMA.field("runners").type.value_type)
    fields.extend(
        pa.field(k, pa.string()) for k in ("owner", "breeder", "opponent_name")
    )
    legacy = table.schema.set(
        SCHEMA.get_field_index("runners"),
        pa.field("runners", pa.list_(pa.struct(fields))),
    )
    pq.write_table(pa.Table.from_pylist(table.to_pylist(), schema=legacy), path)
    assert summary(path)["races"] == 1
    assert load(path)["runners"][0]["rank"] == 1
    client.load.return_value = (race("updated"), [runner(rank=3)])
    store_entities(tmp_path, client, "result", [RID])
    assert pq.read_schema(path).equals(SCHEMA)
    assert load(path)["runners"][0]["rank"] == 3


def test_duplicate_keys_in_one_response_fail_before_publish(tmp_path, client):
    client.load.return_value = (race("entry"), [runner(rank=1), runner(rank=2)])
    with pytest.raises(ValueError, match="Duplicate"):
        store_entities(tmp_path, client, "entry", [RID])
    assert not partition(tmp_path, 2025, 6).exists()


def test_entry_cli(tmp_path, client, monkeypatch):
    from keiba_collector.__main__ import main

    client.load.return_value = (race("entry"), [runner()])
    monkeypatch.setattr(
        "sys.argv",
        ["keiba_collector", "entry", RID, "--data-dir", str(tmp_path)],
    )
    main()
    client.load.assert_called_once_with("entry", RID)
    assert load(partition(tmp_path, 2025, 6))["race_name"] == "entry"


@pytest.mark.parametrize("source", ["entry", "horse"])
def test_overwrite_completed_result_and_restore_with_collect(tmp_path, client, source):
    path = partition(tmp_path, 2025, 6)
    result = (
        {
            **race("result"),
            "weather": "晴",
            "payouts": [{"bet_type": "win", "numbers": (1,), "payout_yen": 240}],
            "refunds": [],
        },
        [runner(rank=1, horse_number=1), runner(OTHER, rank=2, horse_number=2)],
    )
    odds = {m: [] for m in get_args(ks.BetType)}
    odds.update(race_id=RID, source_time=time(9, 40))
    odds["win"] = [
        {"race_id": RID, "numbers": (1,), "odds": 2.4, "source_time": time(9, 40)}
    ]
    client.race_list.return_value = [RID]
    client.load.side_effect = [result, odds]
    collect_month(client, tmp_path, 2025, 6, today(), CollectionFailures())
    original = load(path)
    assert summary(path)["closed"]
    client.load.side_effect = None
    if source == "horse":
        client.load.return_value = ({"horse_id": HID}, [(race("horse"), runner())])
        ids = [HID]
    else:
        client.load.return_value = (race("entry"), [runner()])
        ids = [RID]
    for _ in range(2):
        store_entities(tmp_path, client, source, ids)
    replaced = load(path)
    if source == "horse":
        assert replaced == original
        assert summary(path)["pending_results"] == []
        assert pq.read_table(tmp_path / "horses" / "data.parquet")[
            "horse_id"
        ].to_pylist() == [HID]
        return
    assert replaced["race_name"] == source and replaced["weather"] is None
    assert replaced["runners"][0]["rank"] is None
    assert replaced["runners"][0]["horse_number"] is None
    assert len(replaced["runners"]) == 2
    assert replaced["runners"][1] == original["runners"][1]
    for key in ("payouts", "refunds", "odds"):
        assert replaced[key] == original[key]
    assert summary(path)["pending_results"] == [RID]
    client.load.reset_mock()
    client.load.return_value = result
    collect_month(client, tmp_path, 2025, 6, today(), CollectionFailures())
    client.load.assert_called_once_with("result", RID)
    assert load(path) == original
    assert summary(path)["pending_results"] == []
    client.load.return_value = ({**result[0], "payouts": []}, result[1])
    store_entities(tmp_path, client, "result", [RID])
    assert load(path)["payouts"] == []
