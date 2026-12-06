"""阶段与范围规则：contracting / signed 不回收，public / 软删除不重复处理（验收 2）。"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from app.core.config import Settings
from app.core.models import LeadOwnershipLog, LeadReminder
from app.pool.recycle import EXCLUDED_STAGES, RECYCLABLE_STAGES, run_recycle_stale_leads
from tests.helpers import T0, make_lead, reload

SETTINGS = Settings(recycle_days=7, reminder_days=5, reclaim_block_days=15)


def run_job(session_factory, now, **kwargs):
    return run_recycle_stale_leads(session_factory, now=now, settings=SETTINGS, **kwargs)


def test_stage_constants_match_the_ticket():
    assert RECYCLABLE_STAGES == {"new", "contacted", "visit_scheduled", "quoting"}
    assert EXCLUDED_STAGES == {"contracting", "signed"}


@pytest.mark.parametrize("stage", ["contracting", "signed"])
def test_contracting_and_signed_are_never_recycled(session_factory, session, stage):
    lead = make_lead(session, stage=stage)
    session.commit()

    # 即使 30 天无跟进、且多次运行，也不回收、也不发预警
    for offset in (8, 15, 30):
        stats = run_job(session_factory, T0 + timedelta(days=offset))
        assert stats.recycled == 0
        assert stats.reminded == 0

    fresh = reload(session, lead)
    assert fresh.owner_id is not None
    assert fresh.pool_status == "owned"
    assert fresh.recycle_count == 0
    assert fresh.recycled_from_owner_id is None
    assert fresh.reclaim_blocked_until is None
    assert session.scalars(select(LeadReminder)).all() == []
    assert session.scalars(select(LeadOwnershipLog)).all() == []


def test_contracting_lead_is_ignored_while_others_are_recycled(session_factory, session):
    contracting = make_lead(session, name="虚构企业 C", stage="contracting")
    stale = make_lead(session, name="虚构企业 D", stage="contacted")
    session.commit()
    stats = run_job(session_factory, T0 + timedelta(days=7))
    assert stats.recycled == 1
    assert reload(session, contracting).pool_status == "owned"
    assert reload(session, stale).pool_status == "public"


def test_public_lead_is_not_processed_again(session_factory, session):
    lead = make_lead(session, pool_status="public", owner_id=None)
    session.commit()
    stats = run_job(session_factory, T0 + timedelta(days=30))
    assert stats.scanned == 0
    assert stats.recycled == 0
    assert reload(session, lead).recycle_count == 0


def test_soft_deleted_lead_is_not_processed(session_factory, session):
    lead = make_lead(session, deleted_at=T0 + timedelta(days=1))
    session.commit()
    stats = run_job(session_factory, T0 + timedelta(days=30))
    assert stats.scanned == 0
    assert stats.recycled == 0
    assert reload(session, lead).pool_status == "owned"


def test_lead_with_recent_valid_followup_is_skipped(session_factory, session):
    from tests.helpers import add_followup

    lead = make_lead(session)
    add_followup(
        session,
        lead,
        occurred_at=T0 + timedelta(days=6, hours=23),
        submitted_at=T0 + timedelta(days=6, hours=23),
    )
    session.commit()
    stats = run_job(session_factory, T0 + timedelta(days=7))
    assert stats.recycled == 0
    assert stats.skipped_not_due == 1  # 已进入候选（assigned_at 早），但计时未到
    assert reload(session, lead).owner_id is not None
