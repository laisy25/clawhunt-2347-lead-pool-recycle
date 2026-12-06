"""有效跟进判定与计时起点（规则边界逐条钉住）。"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from app.core.models import LeadFollowUp
from app.core.timeutil import ensure_utc
from app.pool.followup import (
    MIN_CONTENT_CHARS,
    is_valid_followup,
    normalized_content,
    record_followup,
)
from app.pool.recycle import FollowUpState, cycle_start_for
from tests.helpers import (
    OTHER_OWNER,
    SHORT_CONTENT,
    T0,
    VALID_CONTENT,
    add_followup,
    make_lead,
)

TEN_CHARS = "电话联系客户确认需求"  # 恰好 10 个字符


@pytest.mark.parametrize("follow_type", ["phone", "wechat", "visit", "site_tour"])
def test_all_four_valid_types_are_accepted(follow_type):
    assert is_valid_followup(follow_type, VALID_CONTENT, T0, T0) is True


@pytest.mark.parametrize("follow_type", ["email", "note", "sms", "", None, "PHONE"])
def test_other_types_are_rejected(follow_type):
    assert is_valid_followup(follow_type, VALID_CONTENT, T0, T0) is False


def test_short_content_is_rejected():
    assert len(SHORT_CONTENT) < MIN_CONTENT_CHARS
    assert is_valid_followup("phone", SHORT_CONTENT, T0, T0) is False


def test_exactly_ten_chars_is_accepted():
    assert len(TEN_CHARS) == MIN_CONTENT_CHARS
    assert is_valid_followup("phone", TEN_CHARS, T0, T0) is True


def test_whitespace_is_trimmed_before_counting():
    assert normalized_content("  \n " + TEN_CHARS + " \t ") == TEN_CHARS
    assert is_valid_followup("wechat", "  " + TEN_CHARS + "  ", T0, T0) is True
    assert is_valid_followup("wechat", "   " + SHORT_CONTENT + "   ", T0, T0) is False


def test_backdating_boundary_48h_is_accepted():
    submitted = T0
    occurred = submitted - timedelta(hours=48)
    assert is_valid_followup("visit", VALID_CONTENT, occurred, submitted) is True


def test_backdating_over_48h_is_rejected():
    submitted = T0
    occurred = submitted - timedelta(hours=48, seconds=1)
    assert is_valid_followup("visit", VALID_CONTENT, occurred, submitted) is False


def test_follow_up_after_submission_still_counts():
    # 规则只限制「不早于提交前 48 小时」，晚于提交时间的补录不属违规
    assert is_valid_followup("phone", VALID_CONTENT, T0 + timedelta(hours=1), T0) is True


def test_record_followup_updates_last_follow_up_only_when_valid(session):
    lead = make_lead(session)
    session.commit()

    assert (
        record_followup(
            session,
            lead=lead,
            follow_up_type="phone",
            content=SHORT_CONTENT,
            occurred_at=T0 + timedelta(days=2),
            submitted_at=T0 + timedelta(days=2),
        )
        is False
    )
    assert lead.last_follow_up_at is None

    assert (
        record_followup(
            session,
            lead=lead,
            follow_up_type="wechat",
            content=VALID_CONTENT,
            occurred_at=T0 + timedelta(days=3),
            submitted_at=T0 + timedelta(days=3),
        )
        is True
    )
    session.commit()
    assert ensure_utc(lead.last_follow_up_at) == T0 + timedelta(days=3)

    rows = session.scalars(select(LeadFollowUp)).all()
    assert len(rows) == 2  # 无效跟进也留痕


def test_record_followup_keeps_latest_valid_time(session):
    lead = make_lead(session)
    record_followup(
        session,
        lead=lead,
        follow_up_type="visit",
        content=VALID_CONTENT,
        occurred_at=T0 + timedelta(days=4),
        submitted_at=T0 + timedelta(days=4),
    )
    record_followup(
        session,
        lead=lead,
        follow_up_type="phone",
        content=VALID_CONTENT,
        occurred_at=T0 + timedelta(days=2),
        submitted_at=T0 + timedelta(days=2),
    )
    assert ensure_utc(lead.last_follow_up_at) == T0 + timedelta(days=4)


def test_cycle_start_is_max_of_assigned_and_last_follow_up(session):
    lead = make_lead(session, assigned_at=T0, last_follow_up_at=T0 + timedelta(days=3))
    assert cycle_start_for(lead, None) == T0 + timedelta(days=3)

    late_assigned = make_lead(
        session,
        name="虚构企业 B",
        assigned_at=T0 + timedelta(days=5),
        last_follow_up_at=T0 + timedelta(days=1),
    )
    assert cycle_start_for(late_assigned, None) == T0 + timedelta(days=5)


def test_cycle_start_uses_valid_followup_rows_over_dirty_field(session):
    """脏字段（被无效跟进刷新过）不能延长占用：以有效跟进流水为准。"""

    lead = make_lead(session, last_follow_up_at=T0 + timedelta(days=6))
    add_followup(session, lead, follow_up_type="note", occurred_at=T0 + timedelta(days=1))
    state = FollowUpState(count=1, max_valid=None)
    assert cycle_start_for(lead, state) == T0


def test_cycle_start_falls_back_to_assigned_without_followups(session):
    lead = make_lead(session, assigned_at=T0, last_follow_up_at=None)
    assert cycle_start_for(lead, None) == T0
    assert cycle_start_for(lead, FollowUpState(count=0, max_valid=None)) == T0
