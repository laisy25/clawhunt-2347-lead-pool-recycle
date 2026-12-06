"""时间归一化工具：数据库统一存 UTC，展示与日切按 Asia/Shanghai。"""

from __future__ import annotations

from datetime import datetime, timezone

from app.core.config import shanghai_tz


def ensure_utc(value: datetime) -> datetime:
    """把 datetime 归一到 UTC；SQLite 读回的 naive 值按 UTC 解释（写入时一律 UTC）。"""

    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def to_shanghai(value: datetime) -> datetime:
    return ensure_utc(value).astimezone(shanghai_tz())


def iso(value: datetime) -> str:
    return ensure_utc(value).isoformat()
