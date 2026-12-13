from datetime import time
from typing import get_args
from unittest.mock import MagicMock

import keibascraper as ks
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from keiba_analyzer.collect import collect, ingest
from keiba_analyzer.merge import merge_runners
from keiba_analyzer.storage import SCHEMA, partition, read_rows, summary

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
def test_first_insert_wins_per_key(tmp_path, client, first):
    path = partition(tmp_path, 2025, 6)

    def fetch(source, entity):
        if source == "horse":
            return {"horse_id": entity, "owner": "first"}, [
                (race("horse"), runner(rank=2))
            ]
        return race("entry"), [runner(pre_rating=90), runner(OTHER)]

    client.load.side_effect = fetch
    order = [first, "horse" if first == "entry" else "entry"]
    for source in order:
        ingest(tmp_path, source, [HID if source == "horse" else RID])
    row = load(path)
    assert row["race_name"] == first
    assert len(row["runners"]) == 2
    assert row["runners"][0]["rank"] == (2 if first == "horse" else None)
    assert row["runners"][0]["pre_rating"] == (90 if first == "entry" else None)
    assert summary(path)["pending_results"] == [RID]
    before = path.read_bytes()
    client.load.side_effect = None
    client.load.return_value = (
        {"horse_id": HID, "owner": "later"},
        [(race("later"), runner(rank=1))],
    )
    ingest(tmp_path, "horse", [HID])
    client.load.return_value = (race("later"), [runner(weight=500)])
    ingest(tmp_path, "entry", [RID])
    assert path.read_bytes() == before
    horses = pq.read_table(tmp_path / "horses" / "data.parquet").to_pylist()
    assert len(horses) == 1 and horses[0]["owner"] == "first"


def test_result_replaces_whole_records_and_preserves_odds(tmp_path, client):
    path = partition(tmp_path, 2025, 6)
    client.load.return_value = (
        {"race_id": RID, "weather": "晴"},
        [runner(pre_rating=98)],
    )
    ingest(tmp_path, "entry", [RID])
    client.race_list.return_value = [RID]
    odds = {kind: [] for kind in get_args(ks.BetType)}
    odds.update(race_id=RID, source_time=time(10, 5))
    odds["win"] = [{"race_id": RID, "numbers": (1,), "odds": 2.2}]
    client.load.side_effect = [
        (race("result"), [runner(rank=1), runner(OTHER, rank=2)]),
        odds,
    ]
    collect(tmp_path, [2025], [6], False)
    row = load(path)
    assert row["weather"] is None and row["race_name"] == "result"
    assert row["runners"][0]["pre_rating"] is None
    assert summary(path)["pending_results"] == []
    client.load.side_effect = None
    client.load.return_value = (race("corrected"), [runner(status="失格")])
    for _ in range(2):
        ingest(tmp_path, "result", [RID])
    updated = load(path)
    assert updated["race_name"] == "corrected"
    assert updated["runners"][0]["rank"] is None
    assert updated["runners"][0]["status"] == "失格"
    assert updated["runners"][1] == row["runners"][1]
    assert updated["odds"] == row["odds"]
    client.load.return_value = (race("entry"), [runner(rank=1)])
    before = path.read_bytes()
    ingest(tmp_path, "entry", [RID])
    assert path.read_bytes() == before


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
    ingest(tmp_path, "horse", [HID])
    assert summary(partition(tmp_path, 2024, 12))["pending_results"] == [other]
    assert summary(partition(tmp_path, 2025, 6))["pending_results"] == [RID]
    assert "without race_id" in caplog.text


def test_identity_fallback_and_conflict():
    before = [runner(None, horse_number=1)]
    after = [runner(horse_number=1)]
    assert merge_runners(before, after, replace=False) == (before, False)
    assert merge_runners(before, after, replace=True) == (after, True)
    with pytest.raises(ValueError):
        merge_runners(after, [runner(OTHER, horse_number=1)], replace=True)
    with pytest.raises(ValueError):
        merge_runners([], [runner(None)], replace=False)


def test_legacy_parquet(tmp_path, client):
    path = partition(tmp_path, 2025, 6)
    client.load.return_value = (race("original"), [runner(rank=1)])
    ingest(tmp_path, "result", [RID])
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
    ingest(tmp_path, "result", [RID])
    assert pq.read_schema(path).equals(SCHEMA)
    assert load(path)["runners"][0]["rank"] == 3


def test_duplicate_insert_in_same_response():
    first = runner(rank=1)
    assert merge_runners([], [first, runner(rank=2)], replace=False) == ([first], True)


def test_ingest_cli(tmp_path, client, monkeypatch):
    from keiba_analyzer.__main__ import main

    client.load.return_value = (race("entry"), [runner()])
    monkeypatch.setattr(
        "sys.argv",
        ["keiba_analyzer", "ingest", "entry", RID, RID, "--data-dir", str(tmp_path)],
    )
    main()
    client.load.assert_called_once_with("entry", RID)
    assert load(partition(tmp_path, 2025, 6))["race_name"] == "entry"
