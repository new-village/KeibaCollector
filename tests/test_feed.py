"""The optional version feed cannot make daily data unavailable."""

from datetime import time
from unittest.mock import Mock

import keibascraper as ks
import pytest
from fastapi.testclient import TestClient
from google.api_core.exceptions import PreconditionFailed
from test_live import OTHER, RID, Day, at
from test_live_writer import quote

from keiba_collector import feed, live, live_view, live_writer
from keiba_collector.api import create_app
from keiba_collector.odds import history_path, read_history
from keiba_collector.storage import partition, summary


def test_mixed_final_and_immutable_version_api(tmp_path):
    day = Day({RID: time(10)})
    load = day.load

    def mixed(kind, rid):
        value = load(kind, rid)
        if kind == "odds":
            value["trifecta"] = [
                {
                    "race_id": rid,
                    "source_time": time(9, 30),
                    "numbers": [1, 2, 3],
                    "odds": 14.2,
                }
            ]
        else:
            value[0].update(head_count=2)
        return value

    day.load = mixed
    day.run(tmp_path)
    daily = read_history(history_path(tmp_path, RID))
    assert (RID, "9999") not in daily and (RID, "1020") in daily
    assert summary(partition(tmp_path, 2026, 12))["missing_odds"] == [RID]

    with TestClient(create_app(tmp_path)) as api:
        path = "/live/" + RID
        result = api.get(path).json()
        assert len(result["slots"]) == 15
        by_kind = {e["kind"]: e for e in result["events"]}
        final = by_kind["post_odds"]
        assert final["status"] == "unconfirmed" and final["stored_key"] == "1020"
        assert set(final["flags"]) == {"mixed_times", "stale:trifecta"}
        assert final["market_times"] == {"win": "10:00", "trifecta": "09:30"}
        assert "bracket" in final["empty_markets"]
        assert final["saved_at"] <= final["available_at"]
        assert by_kind["observation"]["stored_key"] == "1001"
        entry = by_kind["entry"]
        assert set(entry["flags"]) == {"head_count", "unnumbered"}
        # Result publication must not rewrite the input version.
        card = api.get(path, params={"event_id": entry["event_id"]}).json()["card"]
        assert card["runners"][0]["rank"] is None and card["payouts"] is None
        event_id = final["event_id"]
        odds = api.get(
            path, params={"event_id": event_id, "bet_type": "trifecta"}
        ).json()
        assert odds["total"] == 1 and odds["items"][0]["odds"] == 14.2
        assert api.get(path, params={"event_id": event_id}).status_code == 422
        assert api.get(path, params={"event_id": "../hidden"}).status_code == 422
        assert api.get(path, params={"event_id": "0" * 32}).status_code == 404
        assert api.get(path, params={"limit": 501}).status_code == 422
        assert api.get("/live/" + OTHER).status_code == 404


@pytest.mark.parametrize("adaptive", [True, False])
def test_timeout_budget_preserves_other_venue(tmp_path, monkeypatch, adaptive):
    # Same relative schedule as the Dec 27 15:55 checks. Previously 17+34+19
    # seconds of retries pushed the other venue's odds beyond its deadline.
    day = Day({RID: time(16, 5), OTHER: time(16, 25)}, start="15:54")
    if not adaptive:
        monkeypatch.setattr(live, "budget", lambda *_: (8, 1))
    day.timeout, day.retries = 8, 1
    load = day.load
    attempts = []

    def slow(kind, rid):
        if day.current >= at("15:55") and len(attempts) < 3:
            attempts.append((kind, rid, day.retries))
            # Simulate two request waves for odds, one for each card.
            before = [17, 34, 19][len(attempts) - 1]
            day.sleep(
                before if day.retries else day.timeout * (2 if kind == "odds" else 1)
            )
            raise ks.FetchError("offline")
        return load(kind, rid)

    day.load = slow
    with pytest.raises(RuntimeError, match="3 failed" if adaptive else "4 failed"):
        day.run(tmp_path)
    assert (day.timeout, day.retries) == (8, 1)
    if not adaptive:
        assert "15:55" not in day.quotes(OTHER)
        return
    assert attempts == [("entry", RID, 0), ("odds", RID, 0), ("entry", OTHER, 0)]
    assert "15:55" in day.quotes(OTHER)
    receipts = live_view.timeline(tmp_path, RID, now=at("17:00"))["slots"]
    assert any(s["kind"] == "odds" and s["status"] == "failed" for s in receipts)
    assert any(s["kind"] == "odds" and s["status"] == "unrecorded" for s in receipts)
    assert live.budget(
        live.Event(at("15:55"), at("16:05"), RID, "odds", at("15:56")), [], at("15:55")
    ) == (8, 1)


def test_restart_no_false_backfill_or_slot_duplication(tmp_path):
    day = Day({RID: time(10)}, start="09:31")
    day.run(tmp_path)
    Day({RID: time(10)}, start="10:30").run(tmp_path)
    slots = live_view.timeline(tmp_path, RID, now=at("17:00"))["slots"]
    assert len(slots) == 15
    missing = [s for s in slots if s["kind"] == "odds" and s["status"] == "unrecorded"]
    assert len(missing) == 2
    assert all(
        s["status"] == "ok" for s in slots if s["due_at"] >= at("09:31").isoformat()
    )


def test_revised_schedule_and_stopped_observations(tmp_path):
    day = Day({RID: lambda t: time(10) if t < at("09:29") else time(10, 5)})
    day.exceptions["entry", RID, "09:55"] = ks.DataNotFoundError(
        "entry", RID, "stopped"
    )
    day.run(tmp_path)
    result = live_view.timeline(tmp_path, RID)
    changed = next(e for e in result["events"] if e["kind"] == "rescheduled")
    assert changed["post"] == at("10:05").isoformat()
    assert result["slots"][-1]["status"] == "stopped"
    assert not any(s["status"] == "unrecorded" for s in result["slots"])
    assert len({s["revision"] for s in result["slots"]}) == 2


def test_failures_in_optional_storage_never_block_primary(
    tmp_path, monkeypatch, caplog
):
    monkeypatch.setattr(feed, "publish", Mock(side_effect=OSError("unavailable")))
    Day({RID: time(10)}).run(tmp_path)
    assert "Live receipt unavailable" in caplog.text
    assert len(read_history(history_path(tmp_path, RID))) == 11
    assert not live_writer.Store(tmp_path).pending()


def test_replay_does_not_move_availability_or_mutate_versions(tmp_path, monkeypatch):
    info = feed.event(RID, "post_odds", at("10:20"), stored_key="9999")
    with monkeypatch.context() as patch:
        patch.setattr(
            live_writer.Store,
            "acknowledge",
            Mock(side_effect=RuntimeError("power loss")),
        )
        with (
            pytest.raises(RuntimeError, match="power loss"),
            live_writer.live_writer(tmp_path) as writer,
        ):
            writer.stage("post_odds", quote(), info)
    first = live_view.timeline(tmp_path, RID)
    assert len(first["events"]) == 1
    with live_writer.live_writer(tmp_path):
        pass
    assert live_view.timeline(tmp_path, RID) == first
    assert not live_writer.Store(tmp_path).pending()


def test_immutable_gcs_receipt_after_snapshot_only(tmp_path):
    bucket = Mock()
    writes = []

    def create(key):
        def upload(data, **kw):
            assert kw["if_generation_match"] == 0
            if key in writes:
                raise PreconditionFailed("exists")
            writes.append(key)

        obj = Mock()
        obj.upload_from_string.side_effect = upload
        obj.download_as_bytes.return_value = raw
        return obj

    bucket.blob.side_effect = create
    raw = feed.encode(quote())
    e = feed.event(RID, "odds", at("10:20"))
    for _ in range(2):
        feed.publish(tmp_path, bucket, e, raw, at("10:21").isoformat())
    assert (
        len(writes) == 2
        and writes[0].endswith(".arrow")
        and writes[1].endswith(".json")
    )
    bucket.blob.side_effect = OSError("permission denied")
    with pytest.raises(OSError):
        feed.publish(tmp_path, bucket, e, raw, None)
    assert len(writes) == 2


def test_unmatched_previous_runner_is_visible_but_the_original_card_is_intact(tmp_path):
    from keiba_collector.jobs import save_races

    old = {"race_id": RID, "horse_id": "2022100002"}
    save_races(tmp_path, {"202612": [("entry", {"race_id": RID}, [old])]})
    day = Day({RID: time(10)})
    load = day.load

    def current(kind, rid):
        value = load(kind, rid)
        if kind == "entry":
            value[0]["head_count"] = 1
            value[1][0]["horse_number"] = 1
        return value

    day.load = current
    day.run(tmp_path)
    events = live_view.timeline(tmp_path, RID)["events"]
    entry = next(e for e in events if e["kind"] == "entry")
    assert entry["head_count"] == entry["runners"] == 1
    assert entry["merged_runners"] == 2 and entry["merged_unnumbered"] == 1
    assert entry["flags"] == ["extra_merged_runners"]
    saved = live_view.detail(tmp_path, RID, entry["event_id"], None, 0, 1)
    assert len(saved["card"]["runners"]) == 1


def test_wrong_response_and_damaged_index_are_local_to_one_observation(tmp_path):
    day = Day({RID: time(10), OTHER: time(10)})
    load = day.load

    def swapped(kind, rid):
        if kind == "odds" and rid == RID and day.current == at("09:56"):
            return load(kind, OTHER)
        return load(kind, rid)

    day.load = swapped
    with pytest.raises(RuntimeError, match="1 failed"):
        day.run(tmp_path)
    daily = read_history(history_path(tmp_path, RID))
    assert (RID, "0956") not in daily
    assert (OTHER, "0956") in daily and (RID, "0957") in daily
    bad = tmp_path / feed.EVENTS / RID[:8] / RID / ("0" * 32 + ".json")
    bad.write_text("{")
    result = live_view.timeline(tmp_path, RID)
    assert result["unreadable_events"] == 1
    assert len(result["slots"]) == 15
    assert [e["reason"] for e in result["events"] if e["status"] == "failed"] == [
        "InvalidOdds"
    ]
    assert live_view.detail(tmp_path, RID, bad.stem, None, 0, 1) is None
