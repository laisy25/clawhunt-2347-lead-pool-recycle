"""迁移与模型一致性：新增两字段、预警表与唯一约束真的落到库里。"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker

from app.core.config import Settings
from app.core.models import Base
from app.pool.recycle import run_recycle_stale_leads
from tests.helpers import T0, make_lead

ROOT = Path(__file__).resolve().parents[1]

OLD_SCHEMA = """
CREATE TABLE crm_lead (
    id CHAR(32) NOT NULL PRIMARY KEY,
    org_id VARCHAR(64) NOT NULL,
    site_id VARCHAR(64) NOT NULL,
    name VARCHAR(128) NOT NULL,
    owner_id CHAR(32),
    supervisor_id CHAR(32),
    pool_status VARCHAR(16) NOT NULL,
    stage VARCHAR(32) NOT NULL,
    assigned_at DATETIME NOT NULL,
    last_follow_up_at DATETIME,
    recycle_count INTEGER NOT NULL DEFAULT 0,
    created_by VARCHAR(64),
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    deleted_at DATETIME
);
"""


def _alembic_config(url: str) -> Config:
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    config.set_main_option("sqlalchemy.url", url)
    return config


def test_migration_upgrade_adds_columns_and_reminder_table(tmp_path, monkeypatch):
    monkeypatch.delenv("LEAD_POOL_DB_URL", raising=False)
    db_path = tmp_path / "migrated.db"
    url = f"sqlite+pysqlite:///{db_path}"

    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(text(OLD_SCHEMA))
    engine.dispose()

    command.upgrade(_alembic_config(url), "head")

    engine = create_engine(url)
    inspector = inspect(engine)
    columns = {column["name"] for column in inspector.get_columns("crm_lead")}
    assert {"recycled_from_owner_id", "reclaim_blocked_until"} <= columns
    assert "crm_lead_reminder" in inspector.get_table_names()

    reminder_columns = {
        column["name"] for column in inspector.get_columns("crm_lead_reminder")
    }
    assert {
        "id",
        "org_id",
        "site_id",
        "lead_id",
        "cycle_started_at",
        "warning_due_at",
        "sent_at",
    } <= reminder_columns
    uniques = {
        constraint["name"]
        for constraint in inspector.get_unique_constraints("crm_lead_reminder")
    }
    assert "uq_crm_lead_reminder_cycle" in uniques
    indexes = {index["name"] for index in inspector.get_indexes("crm_lead_reminder")}
    assert "ix_crm_lead_reminder_lead" in indexes
    engine.dispose()


def test_migrated_schema_can_run_the_job(tmp_path, monkeypatch):
    monkeypatch.delenv("LEAD_POOL_DB_URL", raising=False)
    db_path = tmp_path / "migrated-run.db"
    url = f"sqlite+pysqlite:///{db_path}"
    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(text(OLD_SCHEMA))
    engine.dispose()

    command.upgrade(_alembic_config(url), "head")

    engine = create_engine(url)
    # 老库里的其他表（跟进、归属日志、公海参数、通知发件箱）由既有迁移提供，这里补建
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False, future=True)
    with factory() as session:
        make_lead(session)
        session.commit()

    settings = Settings(recycle_days=7, reminder_days=5, reclaim_block_days=15)
    first = run_recycle_stale_leads(factory, now=T0 + timedelta(days=5), settings=settings)
    assert first.reminded == 1
    second = run_recycle_stale_leads(factory, now=T0 + timedelta(days=7), settings=settings)
    assert second.recycled == 1

    with factory() as session:
        row = session.execute(
            text(
                "SELECT pool_status, recycled_from_owner_id, reclaim_blocked_until, recycle_count "
                "FROM crm_lead"
            )
        ).one()
    assert row.pool_status == "public"
    assert row.recycled_from_owner_id is not None
    assert row.reclaim_blocked_until is not None
    assert row.recycle_count == 1
    engine.dispose()


def test_model_metadata_matches_the_migration():
    lead_columns = {column.name for column in Base.metadata.tables["crm_lead"].columns}
    assert {"recycled_from_owner_id", "reclaim_blocked_until"} <= lead_columns

    reminder = Base.metadata.tables["crm_lead_reminder"]
    constraints = {constraint.name for constraint in reminder.constraints}
    assert "uq_crm_lead_reminder_cycle" in constraints
    assert {"cycle_started_at", "warning_due_at", "sent_at"} <= {
        column.name for column in reminder.columns
    }
