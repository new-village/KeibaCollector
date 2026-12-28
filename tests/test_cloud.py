"""Exercise the Cloud Run argument lists without a network or a cloud account."""

import os
import subprocess
from pathlib import Path

import pytest

CLOUD = Path(__file__).parents[1] / "cloud"


@pytest.fixture
def invoke(tmp_path):
    gcloud = tmp_path / "gcloud"
    gcloud.write_text('#!/bin/sh\nprintf \'%s\\n\' "$*" >> "$RECORD"\n')
    gcloud.chmod(0o700)

    def run(script, *args, code=0, **env):
        log = tmp_path / "calls"
        log.write_text("")
        result = subprocess.run(
            ["bash", str(CLOUD / script), *args],
            env={
                "PATH": f"{tmp_path}:{os.defpath}",
                "PROJECT_ID": "test-project",
                "RECORD": str(log),
                **env,
            },
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == code, result.stderr
        return log.read_text().splitlines()

    return run


def test_setup_creates_one_job_identity(invoke):
    commands = invoke(
        "setup.sh", GITHUB_REPOSITORY="test/collector", REPOSITORY_ID="42"
    )
    accounts = [c for c in commands if "iam service-accounts create" in c]
    assert len(accounts) == 1 and "create keiba-collector-job " in accounts[0]
    grants = [c for c in commands if "storage buckets add-iam-policy-binding" in c]
    assert len(grants) == 1 and "--role=roles/storage.objectUser" in grants[0]
    assert "--member=serviceAccount:keiba-collector-job@" in grants[0]


def test_default_jobs_and_explicit_schedule(invoke):
    commands = invoke("deploy.sh", "test")
    assert len(commands) == 3
    assert "jobs deploy keiba-collector-history " in commands[0]
    assert "--args=--previous-month" in commands[0]
    assert "jobs deploy keiba-collector-weekly " in commands[1]
    assert "--command=python,-m,keiba_collector,weekly" in commands[1]
    assert "jobs deploy keiba-collector-live " in commands[2]
    assert "--command=python,-m,keiba_collector,live" in commands[2]
    assert (
        "--remove-secrets=/etc/keiba/config.toml" in commands[2]
        and "--config" not in commands[2]
    )
    assert "--task-timeout=12h" in commands[2]
    assert all("--update-secrets" not in line for line in commands)
    assert not invoke("schedule.sh", code=2)
    commands = invoke("schedule.sh", WEEKLY_CRON="40 12 * * *")
    updates = [line for line in commands if "update http" in line]
    assert len(updates) == 1
    assert "keiba-collector-weekly " in updates[0]
    assert "--schedule=40 12 * * * --time-zone=Asia/Tokyo" in updates[0]


def test_operator_configuration_is_explicit(invoke):
    for jobs in ("history unknown", " "):
        assert not invoke("deploy.sh", "test", COLLECTOR_JOBS=jobs, code=2)
    assert not invoke(
        "deploy.sh", "test", LIVE_ONLY="1", LIVE_CONFIG_SECRET="x:latest", code=2
    )
    commands = invoke("deploy.sh", "test", LIVE_ONLY="1", LIVE_CONFIG_SECRET="demo:3")
    assert len(commands) == 1
    assert "--update-secrets=/etc/keiba/config.toml=demo:3" in commands[0]
    assert "--args=--config=/etc/keiba/config.toml" in commands[0]
    assert not invoke("schedule.sh", LIVE_ONLY="1", WEEKLY_CRON="0 1 * * *", code=2)
