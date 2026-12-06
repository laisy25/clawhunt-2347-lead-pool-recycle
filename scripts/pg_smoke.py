"""PostgreSQL 16 冒烟：在真实 PG 上把预警、回收、幂等与行锁跑一遍（不进 pytest）。

用法：
    PG_URL=postgresql+psycopg://postgres@127.0.0.1:64763/postgres python scripts/pg_smoke.py
"""

from __future__ import annotations

import sys
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from sqlalchemy import func, select  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402

from app.core.config import Settings  # noqa: E402
from app.core.db import Base, make_engine  # noqa: E402
from app.core.models import (  # noqa: E402
    Lead,
    LeadOwnershipLog,
    LeadReminder,
    NotificationOutbox,
)
from app.core.timeutil import ensure_utc  # noqa: E402
from app.pool.notify import RecordingNotifier  # noqa: E402
from app.pool.recycle import run_recycle_stale_leads  # noqa: E402
from tests.helpers import T0, add_followup, make_lead  # noqa: E402

SETTINGS = Settings(recycle_days=7, reminder_days=5, reclaim_block_days=15, batch_size=500)


def main() -> int:
    import os

    url = os.environ.get("PG_URL")
    if not url:
        print("缺少 PG_URL", file=sys.stderr)
        return 2

    engine = make_engine(url)
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    print(f"connected: {engine.url.render_as_string(hide_password=True)}")
    print(f"server:     {engine.dialect.name} {engine.dialect.server_version_info}")
    factory = sessionmaker(bind=engine, expire_on_commit=False, future=True)

    with factory() as session:
        due = make_lead(session, name="PG·到期回收", stage="contacted")
        warning = make_lead(session, name="PG·满 5 天预警", stage="new")
        contracting = make_lead(session, name="PG·签约中", stage="contracting")
        signed = make_lead(session, name="PG·已签约", stage="signed")
        followed = make_lead(session, name="PG·有效跟进", stage="quoting")
        add_followup(
            session,
            followed,
            follow_up_type="site_tour",
            occurred_at=T0 + timedelta(days=6),
            submitted_at=T0 + timedelta(days=6),
        )
        session.commit()
        ids = {lead.name: lead.id for lead in (due, warning, contracting, signed, followed)}

    notifier = RecordingNotifier()
    first = run_recycle_stale_leads(
        factory, now=T0 + timedelta(days=5), settings=SETTINGS, notifier=notifier
    )
    print(f"day5 stats: {first.as_dict()}")
    assert first.reminded == 2, first.as_dict()  # 到期回收 + 满 5 天预警两条线索各一条提醒
    assert first.recycled == 0, first.as_dict()

    with factory() as session:
        reminders = session.scalars(select(LeadReminder)).all()
        assert len(reminders) == 2
        assert all(ensure_utc(row.cycle_started_at) == T0 for row in reminders)
        warning_lead = session.get(Lead, ids["PG·满 5 天预警"])
        assert warning_lead.pool_status == "owned"
        outbox = session.scalars(select(NotificationOutbox)).all()
        # 预警只发负责人（需求原文），2 条线索 → 2 条发件箱记录
        assert {row.recipient_role for row in outbox} == {"owner"}
        assert len(outbox) == 2
        print(
            "day5 reminder cycles:",
            sorted({str(ensure_utc(row.cycle_started_at)) for row in reminders}),
            "recipient=owner only",
        )

    # 多实例：SKIP LOCKED 下第二个会话看不到第一个会话锁住的行
    with factory() as first_session, factory() as second_session:
        statement = (
            select(Lead)
            .where(Lead.pool_status == "owned", Lead.stage.in_(["new", "contacted", "visit_scheduled", "quoting"]))
            .with_for_update(skip_locked=True)
        )
        locked = first_session.scalars(statement).all()
        assert locked, "预期能锁到候选行"
        skipped = second_session.scalars(statement).all()
        assert skipped == [], "SKIP LOCKED 未生效：第二个实例看到了被锁行"
        first_session.rollback()
    print("skip locked: PASS（第二个实例看不到被锁候选行）")

    now = T0 + timedelta(days=7, hours=2)
    second = run_recycle_stale_leads(factory, now=now, settings=SETTINGS, notifier=notifier)
    third = run_recycle_stale_leads(factory, now=now, settings=SETTINGS, notifier=notifier)
    print(f"day7 run1 stats: {second.as_dict()}")
    print(f"day7 run2 stats: {third.as_dict()}")
    assert second.recycled == 2, second.as_dict()  # 到期回收 + 满 5 天预警（followed 第 6 天有效跟进，尚未到期）
    assert third.recycled == 0, third.as_dict()
    assert third.reminded == 0, third.as_dict()
    assert third.skipped_not_due == 1, third.as_dict()  # 只剩计时重置过的那条

    with factory() as session:
        for name in ("PG·到期回收", "PG·已签约"):
            lead = session.get(Lead, ids[name])
            if name == "PG·到期回收":
                assert lead.pool_status == "public"
                assert lead.owner_id is None
                assert lead.recycle_count == 1
                assert lead.recycled_from_owner_id is not None
                assert ensure_utc(lead.reclaim_blocked_until) == ensure_utc(now) + timedelta(days=15)
                print(
                    f"recycled {name}: pool_status={lead.pool_status} recycle_count={lead.recycle_count} "
                    f"blocked_until={ensure_utc(lead.reclaim_blocked_until)}"
                )
            if name == "PG·已签约":
                assert lead.pool_status == "owned", "signed 阶段不应回收"
        contracting_lead = session.get(Lead, ids["PG·签约中"])
        assert contracting_lead.pool_status == "owned"
        signed_lead = session.get(Lead, ids["PG·已签约"])
        assert signed_lead.pool_status == "owned"
        followed_lead = session.get(Lead, ids["PG·有效跟进"])
        assert followed_lead.pool_status == "owned"  # 新计时周期未到

        logs = session.scalars(
            select(LeadOwnershipLog).where(LeadOwnershipLog.action == "recycle")
        ).all()
        assert len(logs) == 2, [log.lead_id for log in logs]
        assert session.scalar(select(func.count()).select_from(LeadReminder)) == 2
        outbox_count = session.scalar(select(func.count()).select_from(NotificationOutbox))
        print(f"ownership logs={len(logs)} reminders=2 outbox={outbox_count}")

    engine.dispose()
    print("PASS postgres recycle smoke")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
