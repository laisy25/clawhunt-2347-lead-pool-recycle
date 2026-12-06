"""冻结时间下的回收主流程：第 5 天预警、第 7 天回收、字段与通知（验收 1 与 4）。"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from app.core.config import Settings
from app.core.models import (
    Lead,
    LeadOwnershipLog,
    LeadReminder,
    NotificationOutbox,
    utcnow,
)
from app.core.timeutil import ensure_utc
from app.pool.notify import RecordingNotifier
from app.pool.recycle import is_reclaim_blocked, run_recycle_stale_leads
from tests.helpers import SUPERVISOR, T0, days, make_lead, reload

SETTINGS = Settings(recycle_days=7, reminder_days=5, reclaim_block_days=15, batch_size=500)


def run_job(session_factory, now, *, notifier=None, settings=SETTINGS, **kwargs):
    return run_recycle_stale_leads(
        session_factory,
        now=now,
        settings=settings,
        notifier=notifier,
        **kwargs,
    )


def test_warning_at_day_five_and_recycle_at_day_seven(session_factory, session):
    lead = make_lead(session)
    session.commit()
    notifier = RecordingNotifier()

    # 差 1 秒不到 5 天：什么都不做
    stats = run_job(
        session_factory, T0 + timedelta(days=5) - timedelta(seconds=1), notifier=notifier
    )
    assert (stats.reminded, stats.recycled) == (0, 0)
    assert notifier.sent == []

    # 满 5 天：只发「2 天后将回收」提醒，不回收
    now5 = T0 + timedelta(days=5)
    stats = run_job(session_factory, now5, notifier=notifier)
    assert (stats.reminded, stats.recycled) == (1, 0)
    reminders = session.scalars(select(LeadReminder)).all()
    assert len(reminders) == 1
    assert ensure_utc(reminders[0].cycle_started_at) == T0
    assert ensure_utc(reminders[0].warning_due_at) == now5
    assert ensure_utc(reminders[0].sent_at) == now5
    # 需求原文：预警只发负责人；回收才通知负责人与主管
    assert {item.recipient_role for item in notifier.sent} == {"owner"}
    assert {item.kind for item in notifier.sent} == {"lead_recycle_warning"}
    assert lead.pool_status == "owned"

    # 第 6 天再跑：同一计时周期不重复提醒
    stats = run_job(session_factory, T0 + timedelta(days=6), notifier=notifier)
    assert stats.reminded == 0
    assert stats.duplicates == 1
    assert len(session.scalars(select(LeadReminder)).all()) == 1

    # 满 7 天：回收
    now7 = T0 + timedelta(days=7)
    stats = run_job(session_factory, now7, notifier=notifier)
    assert (stats.recycled, stats.reminded) == (1, 0)

    fresh = reload(session, lead)
    assert fresh.owner_id is None
    assert fresh.pool_status == "public"
    assert fresh.recycle_count == 1
    assert fresh.recycled_from_owner_id is not None
    assert ensure_utc(fresh.reclaim_blocked_until) == now7 + timedelta(days=15)

    recycles = [
        item
        for item in notifier.sent
        if item.kind == "lead_recycled" and item.recipient_role in {"owner", "supervisor"}
    ]
    assert len(recycles) == 2
    assert {item.recipient_id for item in recycles} == {
        str(fresh.recycled_from_owner_id),
        str(SUPERVISOR),
    }
    assert sum(1 for item in notifier.sent if item.kind == "lead_recycle_warning") == 1


def test_reclaim_blocked_until_equals_recycle_time_plus_fifteen_days(session_factory, session):
    lead = make_lead(session)
    session.commit()
    now = T0 + timedelta(days=7, hours=3)

    stats = run_job(session_factory, now)
    assert stats.recycled == 1

    fresh = reload(session, lead)
    assert ensure_utc(fresh.reclaim_blocked_until) == ensure_utc(now) + timedelta(days=15)
    assert str(fresh.recycled_from_owner_id) == "11111111-1111-1111-1111-111111111111"

    # 冷却期内原负责人不能领取，满 15 天后可以
    assert is_reclaim_blocked(fresh, now + timedelta(days=14, hours=23)) is True
    assert is_reclaim_blocked(fresh, now + timedelta(days=15)) is False


def test_recycle_writes_ownership_log(session_factory, session):
    lead = make_lead(session)
    session.commit()
    now = T0 + timedelta(days=7)
    run_job(session_factory, now)

    logs = session.scalars(
        select(LeadOwnershipLog).where(LeadOwnershipLog.lead_id == lead.id)
    ).all()
    assert len(logs) == 1
    log = logs[0]
    fresh = reload(session, lead)
    assert log.action == "recycle"
    assert log.from_owner_id == fresh.recycled_from_owner_id
    assert log.to_owner_id is None
    assert log.reason == "stale_lead_recycled"
    assert log.detail["job"] == "recycle_stale_leads"
    blocked = now + timedelta(days=15)
    assert log.detail["reclaim_blocked_until"].startswith(blocked.date().isoformat())


def test_recycle_sends_to_owner_and_supervisor_only_once(session_factory, session):
    make_lead(session, supervisor_id=SUPERVISOR)
    session.commit()
    notifier = RecordingNotifier()
    now = T0 + timedelta(days=7)
    run_job(session_factory, now, notifier=notifier)
    run_job(session_factory, now + timedelta(hours=1), notifier=notifier)

    recycled = [item for item in notifier.sent if item.kind == "lead_recycled"]
    assert len(recycled) == 2
    assert {item.recipient_role for item in recycled} == {"owner", "supervisor"}

    outbox = session.scalars(select(NotificationOutbox)).all()
    assert len(outbox) == 2
    assert {row.status for row in outbox} == {"sent"}
    assert len({row.dedupe_key for row in outbox}) == 2


def test_notification_failure_does_not_rollback_recycle(session_factory, session):
    """通知接口失败只把发件箱标 failed，回收本身已经提交，补偿任务可重投。"""

    class FailingNotifier:
        def send(self, item):
            raise RuntimeError("notification platform unavailable")

    lead = make_lead(session)
    session.commit()
    stats = run_job(session_factory, T0 + timedelta(days=7), notifier=FailingNotifier())

    assert stats.recycled == 1
    assert stats.failures == 0  # 通知失败不是批失败
    assert reload(session, lead).pool_status == "public"

    outbox = session.scalars(select(NotificationOutbox)).all()
    assert len(outbox) == 2
    assert {row.status for row in outbox} == {"failed"}
    assert all(row.attempts == 1 and row.last_error for row in outbox)


def test_missing_supervisor_degrades_to_owner_only(session_factory, session, monkeypatch):
    """组织架构接口查不到主管时降级为只通知负责人，不阻塞提醒与回收。"""

    monkeypatch.delenv("LEAD_POOL_SUPERVISOR_MAP", raising=False)
    lead = make_lead(session, supervisor_id=None)
    session.commit()
    notifier = RecordingNotifier()

    run_job(session_factory, T0 + timedelta(days=5), notifier=notifier)
    assert [item.recipient_role for item in notifier.sent] == ["owner"]

    now = T0 + timedelta(days=7)
    stats = run_job(session_factory, now, notifier=notifier)
    assert stats.recycled == 1
    recycled = [item for item in notifier.sent if item.kind == "lead_recycled"]
    assert {item.recipient_role for item in recycled} == {"owner"}
    assert reload(session, lead).pool_status == "public"

    outbox = session.scalars(select(NotificationOutbox)).all()
    assert {row.recipient_role for row in outbox} == {"owner"}
    assert all(row.status == "sent" for row in outbox)


def test_late_run_recycles_without_stale_warning(session_factory, session):
    """任务停跑后补跑：已过回收线的线索直接回收，不补发「2 天后回收」。"""

    lead = make_lead(session)
    session.commit()
    notifier = RecordingNotifier()
    stats = run_job(session_factory, T0 + timedelta(days=9), notifier=notifier)

    assert stats.recycled == 1
    assert stats.reminded == 0
    assert stats.suppressed_warnings == 1
    assert notifier.sent and all(item.kind == "lead_recycled" for item in notifier.sent)
    assert session.scalars(select(LeadReminder)).all() == []
    assert reload(session, lead).pool_status == "public"


def test_valid_followup_resets_the_cycle(session_factory, session):
    from tests.helpers import add_followup

    lead = make_lead(session)
    add_followup(
        session,
        lead,
        follow_up_type="visit",
        occurred_at=T0 + timedelta(days=6),
        submitted_at=T0 + timedelta(days=6),
    )
    session.commit()
    notifier = RecordingNotifier()

    # 原计时起点 T0 的 7 天已过，但有效跟进把起点推到第 6 天
    stats = run_job(session_factory, T0 + timedelta(days=7), notifier=notifier)
    assert (stats.recycled, stats.reminded) == (0, 0)
    assert reload(session, lead).owner_id is not None

    # 新周期：第 11 天提醒，第 13 天回收
    stats = run_job(session_factory, T0 + timedelta(days=11), notifier=notifier)
    assert stats.reminded == 1
    reminder = session.scalars(select(LeadReminder)).one()
    assert ensure_utc(reminder.cycle_started_at) == T0 + timedelta(days=6)

    stats = run_job(session_factory, T0 + timedelta(days=13), notifier=notifier)
    assert stats.recycled == 1


def test_invalid_followups_do_not_extend_the_timer(session_factory, session):
    from tests.helpers import add_followup

    lead = make_lead(session)
    # 类型无效 + 内容过短 + 严重倒填，三种都无效
    add_followup(
        session, lead, follow_up_type="note", occurred_at=T0 + timedelta(days=6)
    )
    add_followup(
        session,
        lead,
        follow_up_type="phone",
        content="已联系",
        occurred_at=T0 + timedelta(days=6),
        submitted_at=T0 + timedelta(days=6),
    )
    add_followup(
        session,
        lead,
        follow_up_type="wechat",
        occurred_at=T0 + timedelta(days=6) - timedelta(hours=49),
        submitted_at=T0 + timedelta(days=6),
    )
    session.commit()

    stats = run_job(session_factory, T0 + timedelta(days=7))
    assert stats.recycled == 1
    assert reload(session, lead).pool_status == "public"


@pytest.mark.parametrize("stage", ["new", "contacted", "visit_scheduled", "quoting"])
def test_all_recyclable_stages_are_recycled(session_factory, session, stage):
    lead = make_lead(session, stage=stage)
    session.commit()
    stats = run_job(session_factory, T0 + timedelta(days=7))
    assert stats.recycled == 1
    assert reload(session, lead).pool_status == "public"


def test_reminder_payload_carries_both_deadlines(session_factory, session):
    make_lead(session)
    session.commit()
    run_job(session_factory, T0 + timedelta(days=5))
    outbox = session.scalars(select(NotificationOutbox)).all()
    assert outbox
    payload = outbox[0].payload
    assert payload["reminder_days"] == 5
    assert payload["recycle_days"] == 7
    assert payload["recycle_due_at"].startswith((T0 + timedelta(days=7)).date().isoformat())


def test_stats_are_json_serialisable(session_factory, session):
    make_lead(session)
    session.commit()
    stats = run_job(session_factory, utcnow())
    data = stats.as_dict()
    assert data["scanned"] == 1
    assert data["batches"] == 1
    assert isinstance(data["per_batch"], list)
