import subprocess
import sys
from datetime import datetime, time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pyarrow as pa
import pytest
from google.api_core.exceptions import PreconditionFailed

from keiba_collector import live_writer as lw
from keiba_collector.__main__ import main
from keiba_collector.jobs import save_races
from keiba_collector.odds import HISTORY, JST, history_path, read_history, save_history
from keiba_collector.storage import partition, read_rows, summary

RID = "2026121306050401"
RACE = {"race_id": RID, "race_time": time(10)}
RUNNERS = [{"horse_id": "2022100001", "race_id": RID, "rank": 1}]


def quote(hour=10, minute=20):
    return pa.Table.from_pylist(
        [
            {
                "race_id": RID,
                "source_time": "1000",
                "collected_at": datetime(2026, 12, 13, hour, minute, tzinfo=JST),
                "win": [
                    {
                        "race_id": RID,
                        "numbers": [1],
                        "odds": 3.5,
                        "source_time": time(10),
                    }
                ],
            }
        ],
        schema=HISTORY,
    )


def test_killed_before_flush_then_recover_only(tmp_path, monkeypatch):
    # Simulate SIGKILL before the scheduler can hand even a single slot to the worker.
    script = """
import os,sys
from pathlib import Path
from datetime import time
from keiba_collector.live_writer import live_writer
with live_writer(Path(sys.argv[1])) as writer:
    rid = "2026121306050401"
    writer.race("entry", {"race_id":rid,"race_time":time(10)}, [{"horse_id":"2022100001","race_id":rid}])
    os._exit(91)
"""
    killed = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path)], check=False, timeout=20
    )
    assert killed.returncode == 91
    assert len(lw.Store(tmp_path).pending()) == 1
    assert not partition(tmp_path, 2026, 12).exists()
    monkeypatch.setattr(
        "keibascraper.Client", Mock(side_effect=AssertionError("no JRA access"))
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["keiba_collector", "live", "--recover-only", "--data-dir", str(tmp_path)],
    )
    main()
    main()
    assert summary(partition(tmp_path, 2026, 12))["pending_results"] == [RID]
    assert not lw.Store(tmp_path).pending()


@pytest.mark.parametrize("failure", ["after_odds", "before_cleanup", "during_cleanup"])
def test_restart_between_files_or_cleanup(tmp_path, monkeypatch, failure):
    with monkeypatch.context() as m:
        ack = lw.Store.acknowledge

        def crash(store, name):
            if failure == "during_cleanup":
                ack(store, name)
            raise RuntimeError("crash")

        if failure == "after_odds":
            m.setattr(lw, "save_races", Mock(side_effect=RuntimeError("crash")))
        else:
            m.setattr(lw.Store, "acknowledge", crash)
        with pytest.raises(RuntimeError, match="crash"), lw.live_writer(tmp_path) as w:
            w.race("result", RACE, RUNNERS)
            w.stage("post_odds", quote())
    assert lw.Store(tmp_path).pending()
    assert list(read_history(history_path(tmp_path, RID))) == [(RID, "9999")]
    with lw.live_writer(tmp_path):
        pass
    assert not lw.Store(tmp_path).pending()
    assert list(read_history(history_path(tmp_path, RID))) == [(RID, "9999")]
    path = partition(tmp_path, 2026, 12)
    assert summary(path)["missing_odds"] == []
    rows = read_rows(path)
    assert len(rows) == 1
    result = rows[RID].to_pylist()[0]
    assert len(result["runners"]) == 1
    assert result["odds"]["win"][0]["odds"] == 3.5


def test_replay_keeps_newer_odds_and_completed_result(tmp_path):
    store = lw.Store(tmp_path)
    w = lw.Writer(store, None)
    w.race("entry", RACE, RUNNERS)
    w.stage("odds", quote())
    save_races(tmp_path, {"202612": [("result", RACE, RUNNERS)]})
    latest = quote(10, 20).set_column(
        2,
        "collected_at",
        pa.array(
            [datetime(2026, 12, 13, 10, 20, 40, tzinfo=JST)],
            type=HISTORY.field("collected_at").type,
        ),
    )
    save_history(tmp_path, [latest.set_column(1, "source_time", pa.array(["1020"]))])
    with lw.live_writer(tmp_path):
        pass
    assert not store.pending()
    assert summary(partition(tmp_path, 2026, 12))["pending_results"] == []
    saved = read_history(history_path(tmp_path, RID))[RID, "1020"]
    assert saved["collected_at"][0].as_py().second == 40


def test_bad_journal_does_not_disappear(tmp_path):
    store = lw.Store(tmp_path)
    store.put("1-abc-0000-entry.arrow", b"broken")
    with pytest.raises(pa.ArrowInvalid), lw.live_writer(tmp_path):
        pass
    assert store.pending() == ["1-abc-0000-entry.arrow"]


def test_generation_conflict_reloads_before_retry(tmp_path, monkeypatch):
    # Another writer creates the day's file between read and conditional upload.
    other = quote().set_column(1, "source_time", pa.array(["0959"]))
    save_history(tmp_path, [other])
    path = history_path(tmp_path, RID)
    key = path.relative_to(tmp_path).as_posix()
    older = path.read_bytes()
    path.unlink()
    bucket = Mock()
    blob = bucket.blob.return_value
    bucket.list_blobs.return_value = [
        SimpleNamespace(name=lw.PREFIX + "old-uuid-0000-odds.arrow")
    ]
    blob.download_as_bytes.return_value = lw.encode(quote())
    current = Mock(generation=7)
    current.download_to_filename.side_effect = lambda name, **kw: Path(
        name
    ).write_bytes(older)
    bucket.get_blob.side_effect = [None, current]

    def upload(name, if_generation_match, **kw):
        if if_generation_match == 0:
            raise PreconditionFailed("created elsewhere")
        assert if_generation_match == 7
        assert set(read_history(Path(name))) == {(RID, "0959"), (RID, "1020")}

    blob.upload_from_filename.side_effect = upload
    monkeypatch.setenv("LIVE_BUCKET", "test-bucket")
    client = Mock()
    client.bucket.return_value = bucket
    monkeypatch.setattr(lw.storage, "Client", lambda: client)
    with lw.live_writer(tmp_path):
        pass
    assert bucket.get_blob.call_count == blob.upload_from_filename.call_count == 2
    assert bucket.get_blob.call_args.args[0] == key
    blob.delete.assert_called_once()
    assert not path.exists()


@pytest.mark.parametrize(("offset", "warn"), [(-3, True), (5, False), (13, True)])
def test_journal_clock_check_allows_for_request_duration(
    monkeypatch, caplog, offset, warn
):
    bucket = Mock()
    start = 1800000000
    bucket.blob.return_value.time_created = datetime.fromtimestamp(start + offset, JST)
    monkeypatch.setattr(
        lw, "time", SimpleNamespace(time=Mock(side_effect=[start, start + 10]))
    )
    lw.Store(Path("/data"), bucket).put("example.arrow", b"bytes")
    assert ("Live clock skew" in caplog.text) == warn
    bucket.blob.return_value.upload_from_string.assert_called_once()
