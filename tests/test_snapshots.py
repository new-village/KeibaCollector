from datetime import date, datetime, time
from pathlib import Path
from unittest.mock import Mock

import pyarrow as pa
import pytest
from google.api_core.exceptions import PreconditionFailed

from keiba_collector import jobs, snapshots
from keiba_collector.odds import HISTORY, JST, save_history
from keiba_collector.storage import MARKETS, partition, read_rows, replace_horses

RID = "2025060105021201"
HID = "2021100001"
RACE = {"race_id": RID, "race_time": time(10)}
RUNNERS = [{"race_id": RID, "horse_id": HID}]
KEY = "results/year=2025/month=06/results.parquet"


@pytest.fixture
def remote(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("BATCH_BUCKET", "test")
    bucket = Mock()
    objects = {}

    def current(key, **kwargs):
        if key not in objects:
            return None
        gen, data = objects[key]
        obj = Mock(generation=gen)

        def download(path, if_generation_match, **kw):
            assert if_generation_match == gen
            Path(path).write_bytes(data)

        obj.download_to_filename.side_effect = download
        return obj

    def blob(key):
        def upload(path, if_generation_match, **kw):
            gen = objects.get(key, (0, None))[0]
            if gen != if_generation_match:
                raise PreconditionFailed("changed")
            objects[key] = gen + 1, Path(path).read_bytes()

        obj = Mock()
        obj.upload_from_filename.side_effect = upload
        return obj

    bucket.get_blob.side_effect = current
    bucket.blob.side_effect = blob
    monkeypatch.setattr(snapshots, "_bucket", lambda name: bucket)
    return objects


def test_history_conflict_does_not_overwrite_newer_race_card(tmp_path, remote):
    jobs.save_races(tmp_path, {"202506": [("entry", RACE, RUNNERS)]})
    client = Mock()
    client.race_list.return_value = [RID]

    def fetch(kind, rid):
        if kind == "result":
            jobs.save_races(
                tmp_path, {"202506": [("entry", {**RACE, "weather": "晴"}, RUNNERS)]}
            )
            return RACE, RUNNERS
        return {
            **{m: [] for m in MARKETS},
            "win": [{"race_id": rid, "odds": 2.2, "source_time": time(10)}],
            "source_time": time(10),
            "race_id": rid,
        }

    client.load.side_effect = fetch
    args = (client, tmp_path, 2025, 6, date(2025, 7, 1), jobs.CollectionFailures())
    with pytest.raises(PreconditionFailed):
        jobs.collect_month(*args)
    assert remote[KEY][0] == 2
    assert not partition(tmp_path, 2025, 6).exists()
    check = tmp_path / "verify.parquet"
    check.write_bytes(remote[KEY][1])
    assert read_rows(check)[RID]["weather"][0].as_py() == "晴"
    client.load.side_effect = lambda kind, rid: (
        (RACE, RUNNERS) if kind == "result" else fetch(kind, rid)
    )
    assert jobs.collect_month(*args) == {HID}
    assert remote[KEY][0] == 3
    # The early return for closed months must not trigger an upload.
    assert jobs.collect_month(*args) == {HID}
    assert remote[KEY][0] == 3


def test_batch_profiles_and_odds_use_generations_without_mount_writes(tmp_path, remote):
    for _ in range(2):
        replace_horses(tmp_path, [{"horse_id": HID}])
        save_history(
            tmp_path,
            [
                pa.Table.from_pylist(
                    [
                        {
                            "race_id": RID,
                            "source_time": "1000",
                            "collected_at": datetime(2025, 6, 1, 10, tzinfo=JST),
                        }
                    ],
                    schema=HISTORY,
                )
            ],
        )
    assert {k: v[0] for k, v in remote.items()} == {
        "horses/data.parquet": 2,
        "odds/year=2025/month=06/day=01/odds.parquet": 2,
    }
    assert not list(tmp_path.rglob("*.parquet"))
    with pytest.raises(ValueError, match="configured"):
        replace_horses(tmp_path / "other", [{"horse_id": HID}])
