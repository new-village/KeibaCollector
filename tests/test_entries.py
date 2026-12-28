"""The regular card refresh makes no extra requests and preserves completed races."""

import logging
from datetime import date, timedelta
from unittest.mock import MagicMock, call

import keibascraper as ks
import pytest

from keiba_collector import jobs
from keiba_collector.__main__ import main
from keiba_collector.storage import partition, read_rows, summary

FIRST = "2025122806050801"
LAST = "2026010406010101"
TODAY = date(2025, 12, 28)


@pytest.fixture
def client(monkeypatch):
    stub = MagicMock()
    monkeypatch.setattr(ks, "Client", lambda: stub)
    monkeypatch.setattr(jobs, "today", lambda: TODAY)
    return stub.__enter__.return_value


def card(rid, name):
    return {"race_id": rid, "race_name": name}, [
        {"race_id": rid, "horse_id": "2022100001"}
    ]


def test_entries_only_once_across_months(client, tmp_path, monkeypatch):
    client.race_list.side_effect = [[FIRST, FIRST]] + [[]] * 6 + [[LAST]]
    client.load.side_effect = [card(FIRST, "First"), card(LAST, "Last")]
    monkeypatch.setattr(
        "sys.argv", ["keiba_collector", "entries", "--data-dir", str(tmp_path)]
    )
    main()
    dates = [TODAY + timedelta(days=i) for i in range(8)]
    assert client.race_list.call_args_list == [
        call(d.year, d.month, d.day) for d in dates
    ]
    assert client.load.call_args_list == [call("entry", FIRST), call("entry", LAST)]
    assert summary(partition(tmp_path, 2025, 12))["pending_results"] == [FIRST]
    assert summary(partition(tmp_path, 2026, 1))["pending_results"] == [LAST]
    assert {p.name for p in tmp_path.iterdir()} == {"results"}


def test_entries_refresh_keeps_results_and_replaces_card(client, tmp_path):
    jobs.save_races(tmp_path, {"202512": [("result", *card(FIRST, "Settled"))]})
    client.race_list.side_effect = ([[FIRST]] + [[]] * 6 + [[LAST]]) * 2
    client.load.side_effect = [
        card(FIRST, "Old"),
        card(LAST, "Draft"),
        card(FIRST, "Old"),
        card(LAST, "Updated"),
    ]
    jobs.entries(tmp_path)
    jobs.entries(tmp_path)
    assert (
        read_rows(partition(tmp_path, 2025, 12))[FIRST]["race_name"][0].as_py()
        == "Settled"
    )
    rows = read_rows(partition(tmp_path, 2026, 1))
    assert list(rows) == [LAST] and rows[LAST]["race_name"][0].as_py() == "Updated"
    assert len(rows[LAST]["runners"][0]) == 1


def test_unpublished_is_normal_and_other_failures_do_not_block(
    client, tmp_path, caplog
):
    caplog.set_level(logging.ERROR)
    client.race_list.side_effect = (
        [[FIRST], ks.FetchError("unavailable")] + [[]] * 5 + [[LAST]]
    )
    client.load.side_effect = [
        ks.DataNotFoundError("entry", FIRST, "not yet"),
        card(LAST, "Last"),
    ]
    jobs.entries(tmp_path)
    assert not partition(tmp_path, 2025, 12).exists()
    assert summary(partition(tmp_path, 2026, 1))["pending_results"] == [LAST]
    assert caplog.messages[0] == "entries failures=1"
    assert "api=race_list" in caplog.messages[1]
