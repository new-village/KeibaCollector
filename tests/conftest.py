import pytest


@pytest.fixture(autouse=True)
def prevent_live_bucket_access(monkeypatch):
    monkeypatch.delenv("LIVE_BUCKET", raising=False)
