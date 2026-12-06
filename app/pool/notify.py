"""通知桩：平台通知接口未就绪时，先把消息写入发件箱并调用注入的 Notifier。

接入真实平台时只需替换 Notifier 实现（HTTP 调用），发件箱与 dedupe_key 保留，
重试不会重复打扰；发送失败的消息保留 status=failed 与 last_error 供补偿任务重投。
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from sqlalchemy.orm import Session

from app.core.models import Lead, NotificationOutbox
from app.core.timeutil import iso

log = logging.getLogger("app.pool.notify")

REMINDER_KIND = "lead_recycle_warning"
RECYCLED_KIND = "lead_recycled"


@dataclass(frozen=True)
class PoolNotification:
    """一条待发通知。recipient_role 为 owner / supervisor。"""

    kind: str
    lead_id: UUID
    org_id: str
    site_id: str
    recipient_id: str | None
    recipient_role: str
    payload: dict
    dedupe_key: str = ""


class Notifier(Protocol):
    def send(self, item: PoolNotification) -> None: ...


class RecordingNotifier:
    """测试与本地演示用：把通知收进列表。"""

    def __init__(self) -> None:
        self.sent: list[PoolNotification] = []

    def send(self, item: PoolNotification) -> None:
        self.sent.append(item)


class LoggingNotifier:
    """默认实现：只写结构化日志（平台通知接口的替身）。"""

    def send(self, item: PoolNotification) -> None:
        log.info(
            "notify kind=%s role=%s recipient=%s lead=%s due=%s",
            item.kind,
            item.recipient_role,
            item.recipient_id,
            item.lead_id,
            item.payload.get("recycle_due_at") or item.payload.get("reclaim_blocked_until"),
        )


def resolve_supervisor(lead: Lead) -> str | None:
    """负责人主管：优先线索上的 supervisor_id，其次环境变量映射（组织架构接口的桩）。"""

    if lead.supervisor_id is not None:
        return str(lead.supervisor_id)
    raw = os.environ.get("LEAD_POOL_SUPERVISOR_MAP", "").strip()
    if not raw:
        return None
    try:
        mapping = json.loads(raw)
    except ValueError:
        log.warning("LEAD_POOL_SUPERVISOR_MAP 不是合法 JSON，忽略")
        return None
    if not isinstance(mapping, dict) or lead.owner_id is None:
        return None
    return mapping.get(str(lead.owner_id))


def build_notifications(
    kind: str,
    lead: Lead,
    payload: dict,
    *,
    owner_id: UUID | None,
    supervisor_id: str | None,
    include_supervisor: bool = True,
) -> list[PoolNotification]:
    """按角色生成通知：预警只发负责人，回收才同时发主管。"""

    cycle_key = payload.get("cycle_started_at") or payload.get("recycled_at") or ""
    items: list[PoolNotification] = []
    if owner_id is not None:
        items.append(
            PoolNotification(
                kind=kind,
                lead_id=lead.id,
                org_id=lead.org_id,
                site_id=lead.site_id,
                recipient_id=str(owner_id),
                recipient_role="owner",
                payload=payload,
                dedupe_key=f"{kind}:{lead.id}:owner:{cycle_key}",
            )
        )
    if include_supervisor and supervisor_id:
        items.append(
            PoolNotification(
                kind=kind,
                lead_id=lead.id,
                org_id=lead.org_id,
                site_id=lead.site_id,
                recipient_id=supervisor_id,
                recipient_role="supervisor",
                payload=payload,
                dedupe_key=f"{kind}:{lead.id}:supervisor:{cycle_key}",
            )
        )
    return items


def enqueue_outbox(
    session: Session, item: PoolNotification, now
) -> NotificationOutbox:
    """写发件箱；dedupe_key 唯一，冲突由调用方的 savepoint 兜住。"""

    row = NotificationOutbox(
        org_id=item.org_id,
        site_id=item.site_id,
        lead_id=item.lead_id,
        kind=item.kind,
        recipient_id=item.recipient_id,
        recipient_role=item.recipient_role,
        dedupe_key=item.dedupe_key,
        status="pending",
        attempts=0,
        payload=dict(item.payload),
        created_at=now,
        updated_at=now,
    )
    session.add(row)
    session.flush()
    return row


def deliver(notifier: Notifier, item: PoolNotification, row: NotificationOutbox, now) -> None:
    """投递并把结果写回发件箱；通知失败不阻断回收主流程。"""

    try:
        notifier.send(item)
    except Exception as exc:  # noqa: BLE001 - 通知失败必须降级，不能回滚业务
        row.attempts += 1
        row.status = "failed"
        row.last_error = str(exc)[:500]
        row.updated_at = now
        log.exception("通知发送失败 lead=%s role=%s", item.lead_id, item.recipient_role)
        return
    row.attempts += 1
    row.status = "sent"
    row.sent_at = now
    row.updated_at = now


def payload_dates(cycle_started_at, warning_due_at, recycle_due_at) -> dict:
    return {
        "cycle_started_at": iso(cycle_started_at),
        "warning_due_at": iso(warning_due_at),
        "recycle_due_at": iso(recycle_due_at),
    }
