"""最小 HTTP 入口：健康检查 + 内部手动触发任务（便于运维与联调）。

定时执行不依赖本服务；本服务只是把同一个任务暴露成可被平台任务系统调用的接口。
"""

from __future__ import annotations

from fastapi import FastAPI, Header, HTTPException

from app.core.config import TIMEZONE_NAME, load_settings
from app.core.db import configure, get_engine, get_session_factory
from app.core.models import Base
from app.pool.recycle import run_recycle_stale_leads

app = FastAPI(title="lead-pool-recycle", version="1.0.0")


@app.get("/health")
def health() -> dict:
    settings = load_settings()
    return {
        "status": "ok",
        "timezone": TIMEZONE_NAME,
        "batch_size": settings.batch_size,
        "recycle_days": settings.recycle_days,
        "reminder_days": settings.reminder_days,
    }


@app.post("/internal/jobs/recycle-stale-leads:run")
def run_job(x_internal_token: str | None = Header(default=None)) -> dict:
    settings = load_settings()
    if not settings.internal_token:
        raise HTTPException(status_code=503, detail="内部任务接口未启用：未配置 LEAD_POOL_INTERNAL_TOKEN")
    if not x_internal_token or x_internal_token != settings.internal_token:
        raise HTTPException(status_code=401, detail="内部任务令牌无效")
    configure(settings.db_url)
    Base.metadata.create_all(get_engine())  # 本地/演示自建表；生产以 alembic upgrade head 为准
    stats = run_recycle_stale_leads(get_session_factory(), settings=settings)
    return {"status": "ok", "stats": stats.as_dict()}
