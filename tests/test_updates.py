"""An optional completion object joins the versions from one configured update."""

import json
from datetime import time

import keibascraper as ks
import pytest
from test_live import OTHER, RID, Day, at

from keiba_collector import feed, live, live_view
from keiba_collector.odds import history_path, read_history
from keiba_collector.storage import partition, summary


def notices(root):
    return sorted((root / feed.UPDATES).rglob("*.json"))


def publishing():
    return live.Settings(
        (
            live.Update(-17, ("odds", "entry"), True),
            live.Update(0, ("odds",), False),
            live.Update(24, ("result", "odds"), False),
        )
    )


def test_publish_one_notice_after_both_versions_are_readable(tmp_path, monkeypatch):
    writes = []
    create = feed.create

    def create_in_order(root, bucket, key, raw, mime):
        if key.startswith(feed.UPDATES):
            data = json.loads(raw)
            rid = data["race_id"]
            assert data["due_at"] == at("09:43").isoformat()
            assert set(data["events"]) == {"entry", "odds"}
            for kind, eid in data["events"].items():
                path = root / feed.EVENTS / rid[:8] / rid / f"{eid}.json"
                version = json.loads(path.read_bytes())
                assert version["kind"] == kind
                assert (
                    version["saved_at"]
                    <= version["available_at"]
                    <= data["available_at"]
                )
                assert (root / version["snapshot"]).exists()
                assert version["race_id"] == rid
                assert version["due_at"] == data["due_at"]
            writes.append(rid)
        return create(root, bucket, key, raw, mime)

    monkeypatch.setattr(feed, "create", create_in_order)
    # Discovery and the price can be committed in separate batches.
    day = Day({RID: time(10), OTHER: time(10)}, start="09:43:08")
    day.run(tmp_path, publishing())
    assert sorted(writes) == [RID, OTHER]
    assert len(notices(tmp_path)) == 2
    assert all(
        sum(k == "entry" and r == rid for k, r, _ in day.calls) == 1
        for rid in day.posts
    )
    for rid in day.posts:
        assert all(
            s["status"] == "ok" for s in live_view.timeline(tmp_path, rid)["slots"]
        )


def test_notify_only_after_full_success_and_skip_unconfirmed(tmp_path):
    day = Day({RID: time(10), OTHER: time(10)})
    day.exceptions["odds", RID, "09:43"] = ks.DataNotFoundError(
        "odds", RID, "unavailable"
    )
    day.post_quote_times[OTHER] = time(9, 59)
    before, _, after = publishing().updates
    day.run(tmp_path, live.Settings((before, live.Update(24, after.fetch, True))))
    sent = [json.loads(p.read_bytes()) for p in notices(tmp_path)]
    assert {(n["race_id"], n["due_at"]) for n in sent} == {
        (OTHER, at("09:43").isoformat()),
        (RID, at("10:24").isoformat()),
    }
    assert summary(partition(tmp_path, 2026, 12))["pending_results"] == []


def test_notification_error_does_not_block_collection(tmp_path, monkeypatch, caplog):
    create = feed.create

    def fail_notification(root, bucket, key, raw, mime):
        if key.startswith(feed.UPDATES):
            raise OSError("cannot publish")
        create(root, bucket, key, raw, mime)

    monkeypatch.setattr(feed, "create", fail_notification)
    Day({RID: time(10)}).run(tmp_path, publishing())
    assert not notices(tmp_path)
    assert len(read_history(history_path(tmp_path, RID))) == 3
    assert summary(partition(tmp_path, 2026, 12))["pending_results"] == []
    assert "Live receipt summary failed=1" in caplog.text


def test_update_does_not_mix_runs_or_publish_twice(tmp_path):
    pending = {}

    def send(kind, revision, post="10:00"):
        info = feed.event(
            RID,
            kind,
            at("09:43"),
            post=at(post),
            due=at("09:43"),
            revision=revision,
            notify_when=["entry", "odds"],
        )
        feed.publish_update(tmp_path, None, pending, info)
        return info["event_id"]

    send("entry", 1)
    odds = send("odds", 2)
    send("entry", 2, "10:03")
    assert not notices(tmp_path)
    card = send("entry", 2)
    (path,) = notices(tmp_path)
    raw = path.read_bytes()
    assert json.loads(raw)["events"] == {"entry": card, "odds": odds}
    send("entry", 3)
    send("odds", 3)
    assert notices(tmp_path) == [path] and path.read_bytes() == raw


@pytest.mark.parametrize("offset", [-11, 0, 2])
def test_standalone_price_update_keeps_regular_data(tmp_path, offset):
    day = Day({RID: time(10)})
    day.run(tmp_path, live.Settings((live.Update(offset, ("odds",), True),)))
    (path,) = notices(tmp_path)
    assert list(json.loads(path.read_bytes())["events"]) == [
        "odds" if offset < 0 else "observation"
    ]
    assert (RID, "9999") not in read_history(history_path(tmp_path, RID))


def test_gcs_completion_is_create_only_and_follows_both_receipts(tmp_path):
    from unittest.mock import Mock

    from google.api_core.exceptions import PreconditionFailed
    from test_live_writer import quote

    objects, created = {}, []
    bucket = Mock()

    def blob(key):
        def upload(data, **kw):
            assert kw["if_generation_match"] == 0
            if key in objects:
                raise PreconditionFailed("already created")
            objects[key] = data
            created.append(key)

        result = Mock()
        result.upload_from_string.side_effect = upload
        result.download_as_bytes.side_effect = lambda **_: objects[key]
        return result

    bucket.blob.side_effect = blob
    card = feed.card_table(
        {"race_id": RID}, [{"race_id": RID, "horse_id": "2022100001"}]
    )
    items = [
        (
            feed.event(
                RID,
                kind,
                at("09:43"),
                post=at("10:00"),
                due=at("09:43"),
                revision=1,
                notify_when=["entry", "odds"],
            ),
            row,
        )
        for kind, row in (("odds", quote()), ("entry", card))
    ]
    for _ in range(2):
        with feed.recording(tmp_path, bucket) as send:
            for event, row in items:
                send(event, row, saved=True)
    assert [name.split("/")[1] for name in created] == [
        "rows",
        "events",
        "rows",
        "events",
        "updates",
    ]
    assert json.loads(objects[created[-1]])["events"] == {
        event["kind"]: event["event_id"] for event, _ in items
    }
