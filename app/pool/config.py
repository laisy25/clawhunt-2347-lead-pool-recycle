"""公海参数读取：站点级覆盖组织级，缺省回落到环境变量默认值（7 / 5 / 15 天）。"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.models import PoolConfig

log = logging.getLogger("app.pool.config")


@dataclass(frozen=True)
class PoolParams:
    recycle_days: int
    reminder_days: int
    reclaim_block_days: int
    source: str = "env"

    def __post_init__(self) -> None:
        if self.recycle_days <= 0:
            raise ValueError("recycle_days 必须大于 0")
        if self.reclaim_block_days <= 0:
            raise ValueError("reclaim_block_days 必须大于 0")
        # 预警必须早于回收；参数被配反时夹到回收前一天，并留下日志，避免「回收了却从没提醒过」
        if self.reminder_days >= self.recycle_days:
            log.warning(
                "公海参数 reminder_days=%s 不早于 recycle_days=%s，夹到 %s",
                self.reminder_days,
                self.recycle_days,
                self.recycle_days - 1,
            )
            object.__setattr__(self, "reminder_days", self.recycle_days - 1)
        if self.reminder_days < 0:
            object.__setattr__(self, "reminder_days", 0)


def params_from_settings(settings: Settings) -> PoolParams:
    return PoolParams(
        recycle_days=settings.recycle_days,
        reminder_days=settings.reminder_days,
        reclaim_block_days=settings.reclaim_block_days,
        source="env",
    )


def get_pool_params(
    session: Session, org_id: str, site_id: str, settings: Settings
) -> PoolParams:
    """按「站点级 > 组织级 > 环境变量」解析本组织的公海参数。"""

    rows = session.scalars(
        select(PoolConfig).where(
            PoolConfig.org_id == org_id,
            PoolConfig.site_id.in_([site_id, ""]),
        )
    ).all()
    if not rows:
        return params_from_settings(settings)
    exact = next((row for row in rows if row.site_id == site_id), None)
    row = exact or next((item for item in rows if item.site_id == ""), rows[0])
    return PoolParams(
        recycle_days=row.recycle_days or settings.recycle_days,
        reminder_days=(
            settings.reminder_days if row.reminder_days is None else row.reminder_days
        ),
        reclaim_block_days=row.reclaim_block_days or settings.reclaim_block_days,
        source="site" if exact is not None else "org",
    )
