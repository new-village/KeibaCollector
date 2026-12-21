from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from io import BytesIO
from threading import Barrier
from unittest.mock import Mock

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from fastapi.testclient import TestClient
from google.api_core.exceptions import NotFound, PreconditionFailed

from keiba_collector.api import create_app
from keiba_collector.inventory import Inventory
from keiba_collector.odds import HISTORY, JST
from keiba_collector.storage import HORSE_SCHEMA

RID = "2025121306050401"
KEY = "odds/year=2025/month=12/day=13/odds.parquet"


class Blob:
    def __init__(self, name, data, generation=1):
        self.name = name
        self.data = data
        self.size = len(data)
        self.updated = datetime(2025, 12, 13, 10, tzinfo=JST)
        self.generation = generation
        self.calls = 0

    def open(self, mode, *, if_generation_match, **kwargs):
        assert mode == "rb"
        assert if_generation_match == self.generation
        self.calls += 1
        return BytesIO(self.data)


def parquet(rows, schema=HISTORY):
    stream = BytesIO()
    pq.write_table(pa.Table.from_pylist(rows, schema=schema), stream)
    return stream.getvalue()


def test_storage_listing_and_shared_cache(tmp_path):
    bucket = Mock()
    old = Blob(KEY, parquet([{"race_id": RID, "source_time": "1010"}]))
    profiles = Blob(
        "horses/data.parquet", parquet([{"horse_id": "2018100001"}], HORSE_SCHEMA)
    )
    ignored = Blob("_live/pending/v1/ignore.parquet", b"ignore")
    bucket.list_blobs.return_value = [old, profiles, ignored]
    with TestClient(create_app(tmp_path, bucket=bucket)) as client:
        storage = client.get("/stats/storage").json()
        assert storage["files"] == 2 and storage["bytes"] == old.size + profiles.size
        assert not (old.calls or profiles.calls or ignored.calls)
        assert client.get("/stats?year=2024").json()["odds"] == 0
        assert client.get("/stats/votes").json() == {}
        assert old.calls == 0
        assert client.get("/stats").json()["horses"] == 1
        assert client.get("/stats/yearly").json()[0]["odds"] == 1
        assert client.get("/stats/monthly").json()[0]["odds"] == 1
        assert client.get("/stats/daily").json()[0]["odds"] == 1
        assert client.get("/quality").json()["duplicates"]["odds"] == 0
        assert old.calls == profiles.calls == 1 and ignored.calls == 0
        # Same size and timestamp, new generation. The response must change.
        new = Blob(
            KEY, parquet([{"race_id": "2025121406050401", "source_time": "1010"}]), 2
        )
        assert new.size == old.size
        bucket.list_blobs.return_value = [new, profiles]
        assert client.get("/stats/daily").json()[0]["date"] == "2025-12-14"
        assert new.calls == profiles.calls == 1
        bucket.list_blobs.return_value = [profiles]
        assert client.get("/stats").json()["odds"] == 0


@pytest.mark.parametrize("error", [NotFound, PreconditionFailed])
def test_replaced_during_read_retries_only_changed_file(tmp_path, error):
    old = Blob(KEY, b"")
    old.open = Mock(side_effect=error("replaced"))
    new = Blob(KEY, parquet([{"race_id": RID, "source_time": "1000"}]), 2)
    profiles = Blob("horses/data.parquet", parquet([], HORSE_SCHEMA))
    bucket = Mock()
    bucket.list_blobs.side_effect = [[old, profiles], [new, profiles]]
    with TestClient(create_app(tmp_path, bucket=bucket)) as client:
        assert client.get("/stats").json()["odds"] == 1
    assert bucket.list_blobs.call_count == 2
    assert new.calls == profiles.calls == 1


def test_concurrent_cold_load_reuses_more_than_512_files(tmp_path):
    files = []
    for i in range(644):
        d = date(2024, 1, 1) + timedelta(days=i)
        files.append(
            Blob(d.strftime("odds/year=%Y/month=%m/day=%d/odds.parquet"), b"xyz")
        )
    bucket = Mock()
    bucket.list_blobs.return_value = files
    index = Inventory(tmp_path, bucket)
    readers = {"odds": lambda stream: stream.read()}
    barrier = Barrier(3)

    def scan():
        barrier.wait()
        return index.projections(readers, None, None)

    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [pool.submit(scan) for _ in range(3)]
        for f in futures:
            assert f.result() == [("odds", b"xyz")] * 644
    assert all(item.calls == 1 for item in files)
