"""有效跟进判定。

规则（本单原文）：
- 类型必须是 电话 / 微信 / 上门拜访 / 到访参观；
- 内容不少于 10 字（按去首尾空白后的字符数）；
- 发生时间不早于提交时间 48 小时。

只有有效跟进才刷新 lead.last_follow_up_at；无效跟进只留痕，不影响回收计时。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Final

from sqlalchemy.orm import Session

from app.core.models import Lead, LeadFollowUp
from app.core.timeutil import ensure_utc

# 电话 / 微信 / 上门拜访 / 到访参观
VALID_FOLLOWUP_TYPES: Final[frozenset[str]] = frozenset(
    {"phone", "wechat", "visit", "site_tour"}
)

TYPE_LABELS: Final[dict[str, str]] = {
    "phone": "电话",
    "wechat": "微信",
    "visit": "上门拜访",
    "site_tour": "到访参观",
}

MIN_CONTENT_CHARS: Final[int] = 10
MAX_BACKDATE: Final[timedelta] = timedelta(hours=48)


def normalized_content(content: str | None) -> str:
    return (content or "").strip()


def is_valid_followup(
    follow_up_type: str | None,
    content: str | None,
    occurred_at: datetime | None,
    submitted_at: datetime | None,
) -> bool:
    """判断一条跟进是否算有效跟进。"""

    if follow_up_type not in VALID_FOLLOWUP_TYPES:
        return False
    if occurred_at is None or submitted_at is None:
        return False
    if len(normalized_content(content)) < MIN_CONTENT_CHARS:
        return False
    # 「发生时间不早于提交时间 48 小时」：occurred_at >= submitted_at - 48h
    return ensure_utc(occurred_at) >= ensure_utc(submitted_at) - MAX_BACKDATE


def record_followup(
    session: Session,
    *,
    lead: Lead,
    follow_up_type: str,
    content: str,
    occurred_at: datetime,
    submitted_at: datetime,
    created_by: str | None = None,
) -> bool:
    """记录一条跟进；只有有效跟进才刷新 lead.last_follow_up_at。

    返回该跟进是否有效。无效跟进照样落库留痕，但不会延长回收计时。
    """

    row = LeadFollowUp(
        org_id=lead.org_id,
        site_id=lead.site_id,
        lead_id=lead.id,
        follow_up_type=follow_up_type,
        content=content,
        occurred_at=ensure_utc(occurred_at),
        submitted_at=ensure_utc(submitted_at),
        created_by=created_by,
        created_at=ensure_utc(submitted_at),
        updated_at=ensure_utc(submitted_at),
    )
    session.add(row)
    session.flush()

    if not is_valid_followup(follow_up_type, content, occurred_at, submitted_at):
        return False
    occurred_utc = ensure_utc(occurred_at)
    current = ensure_utc(lead.last_follow_up_at) if lead.last_follow_up_at else None
    if current is None or occurred_utc > current:
        lead.last_follow_up_at = occurred_utc
    return True
