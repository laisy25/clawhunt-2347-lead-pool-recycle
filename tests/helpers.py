"""测试数据工厂：全部为虚构企业/人员，不含真实信息。"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from app.core.models import Lead, LeadFollowUp

# 固定冻结时间：上海时间 2026-03-02 09:00
T0 = datetime(2026, 3, 2, 1, 0, tzinfo=timezone.utc)

OWNER = uuid.UUID("11111111-1111-1111-1111-111111111111")
OTHER_OWNER = uuid.UUID("22222222-2222-2222-2222-222222222222")
SUPERVISOR = uuid.UUID("33333333-3333-3333-3333-333333333333")

VALID_CONTENT = "电话沟通确认需求，客户愿意下周到访参观"
SHORT_CONTENT = "已电话联系客户"


def days(value: float) -> timedelta:
    return timedelta(days=value)


def make_lead(
    session: Session,
    *,
    name: str = "虚构企业 A",
    org_id: str = "org-a",
    site_id: str = "site-1",
    stage: str = "new",
    pool_status: str = "owned",
    owner_id: uuid.UUID | None = OWNER,
    supervisor_id: uuid.UUID | None = SUPERVISOR,
    assigned_at: datetime = T0,
    last_follow_up_at: datetime | None = None,
    recycle_count: int = 0,
    deleted_at: datetime | None = None,
) -> Lead:
    lead = Lead(
        org_id=org_id,
        site_id=site_id,
        name=name,
        owner_id=owner_id,
        supervisor_id=supervisor_id,
        pool_status=pool_status,
        stage=stage,
        assigned_at=assigned_at,
        last_follow_up_at=last_follow_up_at,
        recycle_count=recycle_count,
        created_by="tester",
        deleted_at=deleted_at,
    )
    session.add(lead)
    session.flush()
    return lead


def bulk_leads(session: Session, count: int, **overrides) -> list[Lead]:
    leads = []
    for index in range(count):
        leads.append(
            Lead(
                org_id=overrides.get("org_id", "org-a"),
                site_id=overrides.get("site_id", "site-1"),
                name=f"虚构企业 {index:04d}",
                owner_id=overrides.get("owner_id", OWNER),
                supervisor_id=overrides.get("supervisor_id", SUPERVISOR),
                pool_status=overrides.get("pool_status", "owned"),
                stage=overrides.get("stage", "new"),
                assigned_at=overrides.get("assigned_at", T0),
                created_by="tester",
            )
        )
    session.add_all(leads)
    session.flush()
    return leads


def add_followup(
    session: Session,
    lead: Lead,
    *,
    follow_up_type: str = "phone",
    content: str = VALID_CONTENT,
    occurred_at: datetime | None = None,
    submitted_at: datetime | None = None,
    deleted_at: datetime | None = None,
) -> LeadFollowUp:
    occurred_at = occurred_at or T0
    submitted_at = submitted_at or occurred_at
    row = LeadFollowUp(
        org_id=lead.org_id,
        site_id=lead.site_id,
        lead_id=lead.id,
        follow_up_type=follow_up_type,
        content=content,
        occurred_at=occurred_at,
        submitted_at=submitted_at,
        created_by="tester",
        created_at=submitted_at,
        updated_at=submitted_at,
        deleted_at=deleted_at,
    )
    session.add(row)
    session.flush()
    return row


def reload(session: Session, lead: Lead) -> Lead:
    session.expire_all()
    fresh = session.get(Lead, lead.id)
    assert fresh is not None
    return fresh
