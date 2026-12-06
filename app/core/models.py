"""业务数据模型：线索、跟进、归属日志、预警记录、公海参数、通知发件箱。

统一约定：UUID 主键、org_id / site_id 多租户隔离、时间统一 UTC、软删除走 deleted_at。
金额不在本单范围，未引入金额字段。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    JSON,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )


class SoftDeleteMixin:
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Lead(TimestampMixin, SoftDeleteMixin, Base):
    """线索主表。pool_status=owned 时由 owner_id 持有，public 表示在公海。"""

    __tablename__ = "crm_lead"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[str] = mapped_column(String(64), nullable=False)
    site_id: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    owner_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    supervisor_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    pool_status: Mapped[str] = mapped_column(String(16), nullable=False, default="owned")
    stage: Mapped[str] = mapped_column(String(32), nullable=False, default="new")
    assigned_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_follow_up_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    recycle_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # 本单新增的两个字段（迁移 0001）：回收后给领取接口做原负责人冷却期校验
    recycled_from_owner_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    reclaim_blocked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_by: Mapped[str | None] = mapped_column(String(64), nullable=True)

    __table_args__ = (
        Index("ix_crm_lead_pool_scan", "org_id", "pool_status", "stage", "assigned_at"),
        Index("ix_crm_lead_owner", "org_id", "owner_id"),
    )


class LeadFollowUp(TimestampMixin, SoftDeleteMixin, Base):
    """跟进流水。有效跟进才会刷新 lead.last_follow_up_at（见 app.pool.followup）。"""

    __tablename__ = "crm_lead_followup"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[str] = mapped_column(String(64), nullable=False)
    site_id: Mapped[str] = mapped_column(String(64), nullable=False)
    lead_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("crm_lead.id", ondelete="CASCADE"), nullable=False
    )
    follow_up_type: Mapped[str] = mapped_column(String(24), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False, default="")
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    submitted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_by: Mapped[str | None] = mapped_column(String(64), nullable=True)

    __table_args__ = (Index("ix_crm_lead_followup_lead", "org_id", "lead_id", "occurred_at"),)


class LeadOwnershipLog(TimestampMixin, Base):
    """归属变更日志：assign / claim / recycle。"""

    __tablename__ = "crm_lead_ownership_log"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[str] = mapped_column(String(64), nullable=False)
    site_id: Mapped[str] = mapped_column(String(64), nullable=False)
    lead_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("crm_lead.id", ondelete="CASCADE"), nullable=False
    )
    action: Mapped[str] = mapped_column(String(16), nullable=False)
    from_owner_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    to_owner_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    reason: Mapped[str | None] = mapped_column(String(200), nullable=True)
    detail: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    created_by: Mapped[str | None] = mapped_column(String(64), nullable=True)

    __table_args__ = (Index("ix_crm_lead_ownership_lead", "org_id", "lead_id", "action"),)


class LeadReminder(TimestampMixin, Base):
    """「2 天后将回收」预警记录。唯一键保证同一计时周期只发一次。"""

    __tablename__ = "crm_lead_reminder"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[str] = mapped_column(String(64), nullable=False)
    site_id: Mapped[str] = mapped_column(String(64), nullable=False)
    lead_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("crm_lead.id", ondelete="CASCADE"), nullable=False
    )
    cycle_started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    warning_due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    channel: Mapped[str] = mapped_column(String(24), nullable=False, default="platform")

    __table_args__ = (
        UniqueConstraint(
            "org_id", "lead_id", "cycle_started_at", name="uq_crm_lead_reminder_cycle"
        ),
        Index("ix_crm_lead_reminder_lead", "org_id", "lead_id"),
    )


class PoolConfig(TimestampMixin, Base):
    """公海参数：站点级覆盖组织级，缺省回落到环境变量默认值（7 / 5 / 15）。"""

    __tablename__ = "crm_pool_config"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[str] = mapped_column(String(64), nullable=False)
    site_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    recycle_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    reminder_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    reclaim_block_days: Mapped[int | None] = mapped_column(Integer, nullable=True)

    __table_args__ = (
        UniqueConstraint("org_id", "site_id", name="uq_crm_pool_config_org_site"),
    )


class NotificationOutbox(TimestampMixin, Base):
    """平台通知接口的桩：先把消息写发件箱，再调用注入的 Notifier。

    真实通知接口接入后，只需把 outbox 投递给平台；dedupe_key 保证重试不重复打扰。
    """

    __tablename__ = "crm_notification_outbox"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[str] = mapped_column(String(64), nullable=False)
    site_id: Mapped[str] = mapped_column(String(64), nullable=False)
    lead_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("crm_lead.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    recipient_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    recipient_role: Mapped[str] = mapped_column(String(16), nullable=False)
    dedupe_key: Mapped[str] = mapped_column(String(180), nullable=False, unique=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
