"""线索回收字段与预警记录表。

本单负责的两个字段：crm_lead.recycled_from_owner_id、crm_lead.reclaim_blocked_until；
同时建 crm_lead_reminder（同一计时周期唯一，保证提醒只发一次）。

Revision ID: 0001_lead_recycle
Revises:
Create Date: 2026-12-06
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0001_lead_recycle"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "crm_lead", sa.Column("recycled_from_owner_id", sa.Uuid(), nullable=True)
    )
    op.add_column(
        "crm_lead",
        sa.Column("reclaim_blocked_until", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_crm_lead_reclaim_blocked_until",
        "crm_lead",
        ["reclaim_blocked_until"],
    )
    op.create_table(
        "crm_lead_reminder",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("org_id", sa.String(length=64), nullable=False),
        sa.Column("site_id", sa.String(length=64), nullable=False),
        sa.Column("lead_id", sa.Uuid(), nullable=False),
        sa.Column("cycle_started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("warning_due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "channel", sa.String(length=24), nullable=False, server_default="platform"
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.ForeignKeyConstraint(["lead_id"], ["crm_lead.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "org_id", "lead_id", "cycle_started_at", name="uq_crm_lead_reminder_cycle"
        ),
    )
    op.create_index(
        "ix_crm_lead_reminder_lead",
        "crm_lead_reminder",
        ["org_id", "lead_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_crm_lead_reminder_lead", table_name="crm_lead_reminder")
    op.drop_table("crm_lead_reminder")
    op.drop_index("ix_crm_lead_reclaim_blocked_until", table_name="crm_lead")
    op.drop_column("crm_lead", "reclaim_blocked_until")
    op.drop_column("crm_lead", "recycled_from_owner_id")
