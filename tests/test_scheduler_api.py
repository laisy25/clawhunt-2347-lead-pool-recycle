"""调度配置与 HTTP 入口。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.pool.recycle import RecycleStats
from app.pool.scheduler import (
    CRON_EXPRESSION,
    TIMEZONE,
    next_hour_boundary,
    run_forever,
)

pytestmark = pytest.mark.usefixtures("_reset_db_state")


@pytest.fixture()
def _reset_db_state():
    yield
    from app.core.db import reset_state

    reset_state()


def test_cron_runs_every_hour():
    assert CRON_EXPRESSION == "0 * * * *"
    assert TIMEZONE == "Asia/Shanghai"


def test_next_boundary_is_next_top_of_hour_in_shanghai():
    # 上海 2026-12-06 18:23:45 → 下一次 19:00
    now = datetime(2026, 12, 6, 10, 23, 45, tzinfo=timezone.utc)
    boundary = next_hour_boundary(now)
    assert boundary.astimezone(timezone.utc) == datetime(
        2026, 12, 6, 11, 0, tzinfo=timezone.utc
    )
    assert boundary.utcoffset() == timedelta(hours=8)
    assert boundary.minute == 0 and boundary.second == 0


def test_next_boundary_at_exact_hour_moves_one_hour():
    now = datetime(2026, 12, 6, 11, 0, tzinfo=timezone.utc)
    assert next_hour_boundary(now).astimezone(timezone.utc) == datetime(
        2026, 12, 6, 12, 0, tzinfo=timezone.utc
    )


def test_run_forever_sleeps_to_boundary_and_invokes_job(monkeypatch):
    calls: list[datetime] = []
    sleeps: list[float] = []

    monkeypatch.setattr(
        "app.pool.scheduler.run_once",
        lambda now=None, settings=None: calls.append(now) or RecycleStats(),
    )
    clock_value = datetime(2026, 12, 6, 10, 23, tzinfo=timezone.utc)
    rounds = run_forever(
        sleep=sleeps.append, clock=lambda: clock_value, max_rounds=1
    )
    assert rounds == 1
    assert sleeps == [pytest.approx(37 * 60)]
    assert calls[0].astimezone(timezone.utc) == datetime(
        2026, 12, 6, 11, 0, tzinfo=timezone.utc
    )


def test_health_endpoint(tmp_path, monkeypatch):
    monkeypatch.setenv("LEAD_POOL_DB_URL", f"sqlite+pysqlite:///{tmp_path / 'api.db'}")
    from app.main import app

    response = TestClient(app).get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["timezone"] == "Asia/Shanghai"
    assert body["recycle_days"] == 7
    assert body["batch_size"] == 500


def test_internal_job_requires_token(tmp_path, monkeypatch):
    monkeypatch.setenv("LEAD_POOL_DB_URL", f"sqlite+pysqlite:///{tmp_path / 'api.db'}")
    monkeypatch.setenv("LEAD_POOL_INTERNAL_TOKEN", "test-token")
    from app.main import app

    client = TestClient(app)
    url = "/internal/jobs/recycle-stale-leads:run"
    assert client.post(url).status_code == 401
    assert client.post(url, headers={"X-Internal-Token": "wrong"}).status_code == 401

    response = client.post(url, headers={"X-Internal-Token": "test-token"})
    assert response.status_code == 200
    assert response.json()["stats"]["recycled"] == 0


def test_internal_job_disabled_without_token_config(tmp_path, monkeypatch):
    monkeypatch.setenv("LEAD_POOL_DB_URL", f"sqlite+pysqlite:///{tmp_path / 'api.db'}")
    monkeypatch.delenv("LEAD_POOL_INTERNAL_TOKEN", raising=False)
    from app.main import app

    response = TestClient(app).post(
        "/internal/jobs/recycle-stale-leads:run", headers={"X-Internal-Token": "x"}
    )
    assert response.status_code == 503


def test_settings_defaults_are_the_ticket_defaults():
    settings = Settings()
    assert (settings.recycle_days, settings.reminder_days, settings.reclaim_block_days) == (
        7,
        5,
        15,
    )
    assert settings.batch_size == 500
