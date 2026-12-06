"""分批提交、公海参数覆盖、环境变量默认值、dry-run。"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import func, select

from app.core.config import Settings
from app.core.models import Lead, LeadReminder, PoolConfig
from app.core.timeutil import ensure_utc
from app.pool.config import PoolParams, get_pool_params, params_from_settings
from app.pool.notify import RecordingNotifier
from app.pool.recycle import run_recycle_stale_leads
from tests.helpers import T0, bulk_leads, make_lead, reload

BASE = Settings(recycle_days=7, reminder_days=5, reclaim_block_days=15, batch_size=500)


def test_batches_of_500_cover_every_lead(session_factory, session):
    bulk_leads(session, 1203)
    session.commit()

    stats = run_recycle_stale_leads(
        session_factory,
        now=T0 + timedelta(days=8),
        settings=BASE,
        batch_size=500,
        notifier=RecordingNotifier(),
    )
    assert stats.scanned == 1203
    assert stats.recycled == 1203
    assert stats.batches == 3
    assert [item["scanned"] for item in stats.per_batch] == [500, 500, 203]
    assert session.scalar(
        select(func.count()).select_from(Lead).where(Lead.pool_status == "public")
    ) == 1203


def test_site_config_overrides_org_config_and_env(session_factory, session):
    session.add(
        PoolConfig(
            org_id="org-a",
            site_id="site-1",
            recycle_days=10,
            reminder_days=8,
            reclaim_block_days=30,
        )
    )
    lead = make_lead(session)
    session.commit()

    # 第 7 天：环境默认值会回收，但站点参数是 10 天，不回收
    stats = run_recycle_stale_leads(
        session_factory, now=T0 + timedelta(days=7), settings=BASE
    )
    assert stats.recycled == 0
    assert reload(session, lead).pool_status == "owned"

    # 第 8 天：按站点参数提醒
    stats = run_recycle_stale_leads(
        session_factory, now=T0 + timedelta(days=8), settings=BASE
    )
    assert stats.reminded == 1
    reminder = session.scalars(select(LeadReminder)).one()
    assert ensure_utc(reminder.cycle_started_at) == T0

    # 第 10 天：回收，冷却期按站点 30 天
    now = T0 + timedelta(days=10)
    stats = run_recycle_stale_leads(session_factory, now=now, settings=BASE)
    assert stats.recycled == 1
    fresh = reload(session, lead)
    assert ensure_utc(fresh.reclaim_blocked_until) == now + timedelta(days=30)


def test_org_level_config_applies_to_site(session):
    session.add(PoolConfig(org_id="org-a", site_id="", recycle_days=9, reminder_days=7))
    lead = make_lead(session)
    params = get_pool_params(session, lead.org_id, lead.site_id, BASE)
    assert params.recycle_days == 9
    assert params.reminder_days == 7
    assert params.reclaim_block_days == 15
    assert params.source == "org"


def test_site_level_config_beats_org_level(session):
    session.add(PoolConfig(org_id="org-a", site_id="", recycle_days=9, reminder_days=7))
    session.add(
        PoolConfig(org_id="org-a", site_id="site-1", recycle_days=12, reminder_days=10)
    )
    lead = make_lead(session)
    params = get_pool_params(session, lead.org_id, lead.site_id, BASE)
    assert (params.recycle_days, params.reminder_days, params.source) == (12, 10, "site")


def test_inverted_config_is_clamped_to_recycle_minus_one():
    params = PoolParams(recycle_days=7, reminder_days=10, reclaim_block_days=15)
    assert params.reminder_days == 6


def test_params_from_settings_uses_env_defaults():
    params = params_from_settings(Settings())
    assert (params.recycle_days, params.reminder_days, params.reclaim_block_days) == (
        7,
        5,
        15,
    )


def test_settings_from_env(monkeypatch):
    monkeypatch.setenv("LEAD_POOL_RECYCLE_DAYS", "12")
    monkeypatch.setenv("LEAD_POOL_REMINDER_DAYS", "9")
    monkeypatch.setenv("LEAD_POOL_RECLAIM_BLOCK_DAYS", "20")
    monkeypatch.setenv("LEAD_POOL_BATCH_SIZE", "100")
    monkeypatch.setenv("LEAD_POOL_INTERNAL_TOKEN", "token-123")
    settings = Settings.from_env()
    assert (
        settings.recycle_days,
        settings.reminder_days,
        settings.reclaim_block_days,
        settings.batch_size,
        settings.internal_token,
    ) == (12, 9, 20, 100, "token-123")


@pytest.mark.parametrize("raw", ["abc", "0", "-3", ""])
def test_invalid_env_values(monkeypatch, raw):
    monkeypatch.setenv("LEAD_POOL_RECYCLE_DAYS", raw)
    if raw in {"", " "}:
        assert Settings.from_env().recycle_days == 7
    else:
        with pytest.raises(ValueError):
            Settings.from_env()


def test_dry_run_writes_nothing(session_factory, session):
    lead = make_lead(session)
    session.commit()
    notifier = RecordingNotifier()
    stats = run_recycle_stale_leads(
        session_factory,
        now=T0 + timedelta(days=7),
        settings=BASE,
        notifier=notifier,
        dry_run=True,
    )
    assert stats.recycled == 1  # 计划回收数量
    assert notifier.sent == []
    fresh = reload(session, lead)
    assert fresh.pool_status == "owned"
    assert fresh.recycle_count == 0
    assert session.scalars(select(LeadReminder)).all() == []
