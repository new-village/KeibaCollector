import pytest

from keiba_collector import race_calendar


@pytest.fixture(autouse=True)
def prevent_bucket_access(monkeypatch):
    monkeypatch.delenv("LIVE_BUCKET", raising=False)
    monkeypatch.delenv("BATCH_BUCKET", raising=False)


@pytest.fixture
def quiet_day(monkeypatch):
    monkeypatch.setattr(race_calendar, "meeting_days", lambda *_: frozenset())
