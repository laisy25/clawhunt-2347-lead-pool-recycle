"""幂等：连续跑两次不重复回收、不重复提醒（验收 3）。"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.core.config import Settings
from app.core.models import Lead, LeadOwnershipLog, LeadReminder, NotificationOutbox
from app.core.timeutil import ensure_utc
from app.pool.notify import RecordingNotifier
from app.pool.recycle import run_recycle_stale_leads
from tests.helpers import T0, make_lead, reload

SETTINGS = Settings(recycle_days=7, reminder_days=5, reclaim_block_days=15)


def run_job(session_factory, now, **kwargs):
    return run_recycle_stale_leads(session_factory, now=now, settings=SETTINGS, **kwargs)


def test_two_runs_at_day_seven_recycle_only_once(session_factory, session):
    lead = make_lead(session)
    session.commit()
    now = T0 + timedelta(days=7, hours=2)
    notifier = RecordingNotifier()

    first = run_job(session_factory, now, notifier=notifier)
    second = run_job(session_factory, now, notifier=notifier)

    assert first.recycled == 1
    assert second.recycled == 0
    assert second.scanned == 0  # 已变成 public，不再进入候选
    fresh = reload(session, lead)
    assert fresh.recycle_count == 1
    assert fresh.pool_status == "public"
    assert fresh.recycled_from_owner_id is not None

    logs = session.scalars(select(LeadOwnershipLog)).all()
    assert len(logs) == 1
    recycled_notifications = [
        item for item in notifier.sent if item.kind == "lead_recycled"
    ]
    assert len(recycled_notifications) == 2  # 负责人 + 主管，各一次


def test_two_runs_at_day_five_send_one_reminder(session_factory, session):
    make_lead(session)
    session.commit()
    now = T0 + timedelta(days=5)
    notifier = RecordingNotifier()

    first = run_job(session_factory, now, notifier=notifier)
    second = run_job(session_factory, now + timedelta(hours=1), notifier=notifier)

    assert first.reminded == 1
    assert second.reminded == 0
    assert second.duplicates == 1
    assert session.scalar(select(func.count()).select_from(LeadReminder)) == 1
    warnings = [item for item in notifier.sent if item.kind == "lead_recycle_warning"]
    assert len(warnings) == 1  # 只发负责人，且同一计时周期只发一次
    assert warnings[0].recipient_role == "owner"


def test_recycle_field_values_stable_across_runs(session_factory, session):
    lead = make_lead(session)
    session.commit()
    now = T0 + timedelta(days=7)
    run_job(session_factory, now)
    first = reload(session, lead)
    blocked_until = ensure_utc(first.reclaim_blocked_until)
    recycled_from = first.recycled_from_owner_id

    run_job(session_factory, now + timedelta(hours=2))
    second = reload(session, lead)
    assert ensure_utc(second.reclaim_blocked_until) == blocked_until
    assert second.recycled_from_owner_id == recycled_from
    assert second.recycle_count == 1


def test_reminder_unique_constraint_rejects_second_same_cycle(session):
    lead = make_lead(session)
    first = LeadReminder(
        org_id=lead.org_id,
        site_id=lead.site_id,
        lead_id=lead.id,
        cycle_started_at=T0,
        warning_due_at=T0 + timedelta(days=5),
        sent_at=T0 + timedelta(days=5),
    )
    session.add(first)
    session.commit()

    duplicate = LeadReminder(
        org_id=lead.org_id,
        site_id=lead.site_id,
        lead_id=lead.id,
        cycle_started_at=T0,
        warning_due_at=T0 + timedelta(days=5),
        sent_at=T0 + timedelta(days=6),
    )
    session.add(duplicate)
    with pytest.raises(IntegrityError):
        session.commit()
    session.rollback()

    count = session.scalar(select(func.count()).select_from(LeadReminder))
    assert count == 1


def test_outbox_dedupe_key_is_unique(session):
    lead = make_lead(session)
    common = dict(
        org_id=lead.org_id,
        site_id=lead.site_id,
        lead_id=lead.id,
        kind="lead_recycle_warning",
        recipient_id=str(lead.owner_id),
        recipient_role="owner",
        dedupe_key="lead_recycle_warning:fixed",
        payload={},
    )
    session.add(NotificationOutbox(**common))
    session.commit()
    session.add(NotificationOutbox(**common))
    with pytest.raises(IntegrityError):
        session.commit()
    session.rollback()
    assert session.scalar(select(func.count()).select_from(NotificationOutbox)) == 1


def test_new_cycle_after_reassignment_gets_its_own_reminder(session_factory, session):
    """回收后线索被他人重新领取，新的计时周期应能再提醒一次。"""

    lead = make_lead(session)
    session.commit()
    run_job(session_factory, T0 + timedelta(days=5))  # 第一周期预警
    run_job(session_factory, T0 + timedelta(days=7))  # 回收
    session.expire_all()

    fresh = reload(session, lead)
    fresh.pool_status = "owned"
    fresh.owner_id = fresh.recycled_from_owner_id
    fresh.assigned_at = T0 + timedelta(days=8)
    session.commit()

    stats = run_job(session_factory, T0 + timedelta(days=13))
    assert stats.reminded == 1
    cycles = {
        ensure_utc(row.cycle_started_at)
        for row in session.scalars(select(LeadReminder)).all()
    }
    assert cycles == {T0, T0 + timedelta(days=8)}
    assert session.scalar(select(func.count()).select_from(Lead)) == 1
    assert ensure_utc(reload(session, lead).assigned_at) == T0 + timedelta(days=8)
