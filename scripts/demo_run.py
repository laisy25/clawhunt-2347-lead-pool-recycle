"""生成人类可读的运行日志样例（evidence/run-log.txt 的来源）。

场景 A：第 5 天预警、第 6 天不重复、第 7 天回收、第 8 天补跑不再动。
场景 B：1203 条到期线索按 500 条一批处理，验证分批提交日志。

用法：python scripts/demo_run.py [--out PATH]
"""

from __future__ import annotations

import argparse
import logging
import sys
import tempfile
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from sqlalchemy import delete, func, select  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from app.core.config import Settings  # noqa: E402
from app.core.db import Base, make_engine  # noqa: E402
from app.core.models import (  # noqa: E402
    Lead,
    LeadOwnershipLog,
    LeadReminder,
    NotificationOutbox,
)
from app.pool.notify import RecordingNotifier  # noqa: E402
from app.pool.recycle import run_recycle_stale_leads  # noqa: E402
from tests.helpers import T0, add_followup, make_lead  # noqa: E402

SETTINGS = Settings(recycle_days=7, reminder_days=5, reclaim_block_days=15, batch_size=500)


def seed_scenario_a(session) -> dict[str, object]:
    leads = {
        "new": make_lead(session, name="虚构企业·新线索", stage="new"),
        "contacted": make_lead(session, name="虚构企业·已联系", stage="contacted"),
        "visit": make_lead(session, name="虚构企业·已约到访", stage="visit_scheduled"),
        "quoting": make_lead(session, name="虚构企业·报价中", stage="quoting"),
        "contracting": make_lead(session, name="虚构企业·签约中", stage="contracting"),
        "signed": make_lead(session, name="虚构企业·已签约", stage="signed"),
        "followed": make_lead(
            session,
            name="虚构企业·第 3 天有效跟进",
            stage="contacted",
        ),
    }
    add_followup(
        session,
        leads["followed"],
        follow_up_type="visit",
        occurred_at=T0 + timedelta(days=3),
        submitted_at=T0 + timedelta(days=3),
    )
    return leads


def banner(title: str) -> None:
    print()
    print("=" * 78)
    print(title)
    print("=" * 78)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=None, help="同时写入的文件路径（UTF-8/LF）")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        stream=sys.stdout,
    )

    tmpdir = Path(tempfile.mkdtemp(prefix="lead-pool-demo-"))
    engine = make_engine(f"sqlite+pysqlite:///{tmpdir / 'demo.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False, future=True)
    notifier = RecordingNotifier()

    banner("场景 A：第 5 天预警 / 第 6 天不重复 / 第 7 天回收 / 有效跟进后新周期（冻结时间，虚构数据）")
    with factory() as session:
        leads = seed_scenario_a(session)
        session.commit()
        print(
            f"预置线索 {len(leads)} 条：new / contacted / visit_scheduled / quoting / contracting / "
            "signed / 第 3 天有有效跟进（计时重置）"
        )

    for label, now in (
        ("第 5 天 09:00", T0 + timedelta(days=5)),
        ("第 6 天 09:00", T0 + timedelta(days=6)),
        ("第 7 天 09:00", T0 + timedelta(days=7)),
        ("第 8 天 09:00", T0 + timedelta(days=8)),
        ("第 10 天 09:00", T0 + timedelta(days=10)),
    ):
        banner(f"run @ {label}")
        stats = run_recycle_stale_leads(factory, now=now, settings=SETTINGS, notifier=notifier)
        print(f"stats: {stats.as_dict()}")

    banner("场景 A 结果核对")
    with factory() as session:
        for stage in ("new", "contacted", "visit_scheduled", "quoting", "contracting", "signed"):
            for lead in session.scalars(
                select(Lead).where(Lead.stage == stage).order_by(Lead.name)
            ).all():
                print(
                    f"{lead.name:<24} stage={lead.stage:<15} pool_status={lead.pool_status:<7} "
                    f"recycle_count={lead.recycle_count} "
                    f"reclaim_blocked_until={lead.reclaim_blocked_until}"
                )
        print("预警记录数:", session.scalar(select(func.count()).select_from(LeadReminder)))
        print(
            "归属日志:",
            [
                f"{row.action}/{row.reason}"
                for row in session.scalars(select(LeadOwnershipLog)).all()
            ],
        )
        print(
            "通知发件箱:",
            [
                f"{row.kind}->{row.recipient_role}/{row.status}"
                for row in session.scalars(select(NotificationOutbox)).all()
            ],
        )

    banner("场景 B：1203 条到期线索，batch_size=500")
    with factory() as session:
        session.execute(delete(NotificationOutbox))
        session.execute(delete(LeadReminder))
        session.execute(delete(LeadOwnershipLog))
        session.execute(delete(Lead))
        session.commit()
        for index in range(1203):
            session.add(
                Lead(
                    org_id="org-b",
                    site_id="site-2",
                    name=f"虚构企业批量 {index:04d}",
                    owner_id=leads["new"].owner_id,
                    supervisor_id=leads["new"].supervisor_id,
                    pool_status="owned",
                    stage="contacted",
                    assigned_at=T0,
                    created_by="demo",
                )
            )
        session.commit()

    # 批量场景逐条 INFO 会刷屏，这里只看每批汇总（stats.per_batch 同样能证明分批）
    recycle_logger = logging.getLogger("app.pool.recycle")
    previous_level = recycle_logger.level
    recycle_logger.setLevel(logging.WARNING)
    try:
        stats = run_recycle_stale_leads(
            factory, now=T0 + timedelta(days=8), settings=SETTINGS, notifier=notifier
        )
    finally:
        recycle_logger.setLevel(previous_level)
    print("（逐条明细日志已降级，仅保留每批汇总）")
    print(f"stats: {stats.as_dict()}")

    with factory() as session:
        print(
            "已进公海:",
            session.scalar(
                select(func.count()).select_from(Lead).where(Lead.pool_status == "public")
            ),
            "/ 1203",
        )

    engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
