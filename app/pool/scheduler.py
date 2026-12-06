"""调度入口：每小时整点（Asia/Shanghai）跑一次 recycle_stale_leads。

两种部署方式（见 deploy/）：
- cron: `0 * * * *`，由 deploy/recycle-stale-leads.cron 提供；
- 常驻进程: `python -m app.pool.scheduler`，自己对齐到下一个整点再执行。

两者都调用同一个 run_once()，任务本身幂等，重复触发不会重复回收。
"""

from __future__ import annotations

import argparse
import logging
import time
from datetime import datetime, timedelta, timezone

from app.core.config import TIMEZONE_NAME, load_settings, shanghai_tz
from app.core.db import configure, get_session_factory
from app.core.timeutil import ensure_utc
from app.pool.recycle import RecycleStats, run_recycle_stale_leads

CRON_EXPRESSION = "0 * * * *"
TIMEZONE = TIMEZONE_NAME

log = logging.getLogger("app.pool.scheduler")


def next_hour_boundary(now: datetime | None = None, tz=None) -> datetime:
    """返回下一个整点（带 Asia/Shanghai 时区信息）。"""

    zone = tz or shanghai_tz()
    local = ensure_utc(now or datetime.now(timezone.utc)).astimezone(zone)
    return local.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)


def run_once(now: datetime | None = None, settings=None) -> RecycleStats:
    settings = settings or load_settings()
    configure(settings.db_url)
    return run_recycle_stale_leads(get_session_factory(), now=now, settings=settings)


def run_forever(
    *,
    sleep=time.sleep,
    clock=lambda: datetime.now(timezone.utc),
    max_rounds: int | None = None,
    settings=None,
) -> int:
    """常驻模式：睡到下一个整点再执行，时钟可注入便于测试。"""

    rounds = 0
    while max_rounds is None or rounds < max_rounds:
        boundary = next_hour_boundary(clock())
        delay = (boundary.astimezone(timezone.utc) - ensure_utc(clock())).total_seconds()
        log.info("next run at %s（%s）", boundary.isoformat(), TIMEZONE)
        if delay > 0:
            sleep(delay)
        run_once(now=boundary, settings=settings)
        rounds += 1
    return rounds


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="线索公海回收定时任务")
    parser.add_argument("--once", action="store_true", help="立即执行一次后退出（cron 用）")
    parser.add_argument("--verbose", action="store_true", help="打印 DEBUG 日志")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    if args.once:
        stats = run_once()
        log.info("run_once stats=%s", stats.as_dict())
        return 0
    run_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
