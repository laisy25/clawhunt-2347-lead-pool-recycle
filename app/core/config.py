"""运行配置：只从环境变量读取，不落明文密钥。

公海参数（回收天数 / 预警天数 / 冷却天数）有三级来源：
环境变量默认值 -> 组织级 crm_pool_config -> 站点级 crm_pool_config。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import timedelta, timezone, tzinfo

DEFAULT_DB_URL = "sqlite+pysqlite:///./var/lead_pool.db"
TIMEZONE_NAME = "Asia/Shanghai"


def shanghai_tz() -> tzinfo:
    """Asia/Shanghai 时区；缺少 tzdata 时退回固定的 +08:00（该地区自 1991 年起无夏令时）。"""

    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(TIMEZONE_NAME)
    except Exception:  # pragma: no cover - 依赖系统 tzdata
        return timezone(timedelta(hours=8), TIMEZONE_NAME)


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} 必须是整数，当前值 {raw!r}") from exc
    if value <= 0:
        raise ValueError(f"{name} 必须大于 0，当前值 {value}")
    return value


@dataclass(frozen=True)
class Settings:
    db_url: str = DEFAULT_DB_URL
    recycle_days: int = 7
    reminder_days: int = 5
    reclaim_block_days: int = 15
    batch_size: int = 500
    internal_token: str | None = None

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            db_url=os.environ.get("LEAD_POOL_DB_URL", DEFAULT_DB_URL),
            recycle_days=_env_int("LEAD_POOL_RECYCLE_DAYS", 7),
            reminder_days=_env_int("LEAD_POOL_REMINDER_DAYS", 5),
            reclaim_block_days=_env_int("LEAD_POOL_RECLAIM_BLOCK_DAYS", 15),
            batch_size=_env_int("LEAD_POOL_BATCH_SIZE", 500),
            internal_token=os.environ.get("LEAD_POOL_INTERNAL_TOKEN") or None,
        )


def load_settings() -> Settings:
    return Settings.from_env()
