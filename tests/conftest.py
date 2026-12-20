import pytest


@pytest.fixture(autouse=True)
def prevent_bucket_access(monkeypatch):
    monkeypatch.delenv("LIVE_BUCKET", raising=False)
    monkeypatch.delenv("BATCH_BUCKET", raising=False)
