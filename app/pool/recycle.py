"""定时任务 recycle_stale_leads 的核心实现。

规则（与需求一一对应）：
- 只处理 pool_status=owned 且 stage ∈ {new, contacted, visit_scheduled, quoting}；
  contracting / signed 不回收。
- 计时起点 = max(last_follow_up_at, assigned_at)，且 last_follow_up_at 只被「有效跟进」刷新。
- 满 reminder_days（默认 5）天：给负责人发「N 天后将回收」提醒，同一计时周期只发一次。
- 满 recycle_days（默认 7）天：owner_id 置空、pool_status=public、recycle_count+1、
  写归属日志 action=recycle，通知负责人与其主管，并在线索上写
  recycled_from_owner_id 与 reclaim_blocked_until（默认回收时间 + 15 天）。
- 幂等：同一计时周期重复运行不重复提醒、不重复回收；按 batch_size（默认 500）分批提交。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings, load_settings
from app.core.models import (
    Lead,
    LeadFollowUp,
    LeadOwnershipLog,
    LeadReminder,
    NotificationOutbox,
    PoolConfig,
    utcnow,
)
from app.core.timeutil import ensure_utc, iso
from app.pool.config import PoolParams, get_pool_params
from app.pool.followup import is_valid_followup
from app.pool.notify import (
    RECYCLED_KIND,
    REMINDER_KIND,
    LoggingNotifier,
    Notifier,
    PoolNotification,
    build_notifications,
    deliver,
    enqueue_outbox,
    resolve_supervisor,
)

log = logging.getLogger("app.pool.recycle")

RECYCLABLE_STAGES: frozenset[str] = frozenset(
    {"new", "contacted", "visit_scheduled", "quoting"}
)
EXCLUDED_STAGES: frozenset[str] = frozenset({"contracting", "signed"})


@dataclass
class RecycleStats:
    """一次运行的处理数量，直接作为日志与接口返回值。"""

    scanned: int = 0
    batches: int = 0
    reminded: int = 0
    recycled: int = 0
    duplicates: int = 0
    skipped_not_due: int = 0
    suppressed_warnings: int = 0
    failures: int = 0
    dry_run: bool = False
    started_at: datetime | None = None
    finished_at: datetime | None = None
    per_batch: list[dict] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "scanned": self.scanned,
            "batches": self.batches,
            "reminded": self.reminded,
            "recycled": self.recycled,
            "duplicates": self.duplicates,
            "skipped_not_due": self.skipped_not_due,
            "suppressed_warnings": self.suppressed_warnings,
            "failures": self.failures,
            "dry_run": self.dry_run,
            "started_at": iso(self.started_at) if self.started_at else None,
            "finished_at": iso(self.finished_at) if self.finished_at else None,
            "per_batch": self.per_batch,
        }


@dataclass
class FollowUpState:
    count: int = 0
    max_valid: datetime | None = None


def cycle_start_for(lead: Lead, state: FollowUpState | None) -> datetime:
    """计时起点 = max(last_follow_up_at, assigned_at)。

    线索有跟进流水时，以有效跟进流水为准（避免脏字段把占用时间无限延长）；
    没有流水（如从旧 CRM 导入）时才信任 last_follow_up_at。
    """

    candidates = [ensure_utc(lead.assigned_at)]
    if state is None or state.count == 0:
        if lead.last_follow_up_at is not None:
            candidates.append(ensure_utc(lead.last_follow_up_at))
    elif state.max_valid is not None:
        candidates.append(state.max_valid)
    return max(candidates)


def _min_reminder_days(session: Session, settings: Settings) -> int:
    """候选扫描下界：任何线索的预警都不可能早于该天数，用于缩小扫描范围。"""

    rows = session.execute(select(PoolConfig.reminder_days, PoolConfig.recycle_days)).all()
    candidates = [settings.reminder_days]
    for reminder, recycle in rows:
        effective_reminder = settings.reminder_days if reminder is None else reminder
        effective_recycle = settings.recycle_days if recycle is None else recycle
        candidates.append(min(effective_reminder, max(effective_recycle - 1, 0)))
    return max(0, min(candidates))


def _load_followups(session: Session, lead_ids: list[UUID]) -> dict[UUID, FollowUpState]:
    if not lead_ids:
        return {}
    rows = session.execute(
        select(
            LeadFollowUp.lead_id,
            LeadFollowUp.follow_up_type,
            LeadFollowUp.content,
            LeadFollowUp.occurred_at,
            LeadFollowUp.submitted_at,
        ).where(
            LeadFollowUp.lead_id.in_(lead_ids),
            LeadFollowUp.deleted_at.is_(None),
        )
    ).all()
    state: dict[UUID, FollowUpState] = {}
    for lead_id, follow_type, content, occurred_at, submitted_at in rows:
        item = state.setdefault(lead_id, FollowUpState())
        item.count += 1
        if not is_valid_followup(follow_type, content, occurred_at, submitted_at):
            continue
        occurred_utc = ensure_utc(occurred_at)
        if item.max_valid is None or occurred_utc > item.max_valid:
            item.max_valid = occurred_utc
    return state


def _load_reminder_cycles(session: Session, lead_ids: list[UUID]) -> dict[UUID, set[str]]:
    if not lead_ids:
        return {}
    rows = session.execute(
        select(LeadReminder.lead_id, LeadReminder.cycle_started_at).where(
            LeadReminder.lead_id.in_(lead_ids)
        )
    ).all()
    cycles: dict[UUID, set[str]] = {}
    for lead_id, cycle_started_at in rows:
        cycles.setdefault(lead_id, set()).add(iso(cycle_started_at))
    return cycles


def _remind(
    session: Session,
    lead: Lead,
    now: datetime,
    params: PoolParams,
    cycle_start: datetime,
    queue: list[tuple[PoolNotification, NotificationOutbox]],
) -> str:
    warning_due = cycle_start + timedelta(days=params.reminder_days)
    recycle_due = cycle_start + timedelta(days=params.recycle_days)
    payload = {
        "lead_id": str(lead.id),
        "stage": lead.stage,
        "pool_status": lead.pool_status,
        "cycle_started_at": iso(cycle_start),
        "warning_due_at": iso(warning_due),
        "recycle_due_at": iso(recycle_due),
        "reminder_days": params.reminder_days,
        "recycle_days": params.recycle_days,
    }
    reminder = LeadReminder(
        org_id=lead.org_id,
        site_id=lead.site_id,
        lead_id=lead.id,
        cycle_started_at=cycle_start,
        warning_due_at=warning_due,
        sent_at=now,
        channel="platform",
        created_at=now,
        updated_at=now,
    )
    supervisor = resolve_supervisor(lead)
    items = build_notifications(
        REMINDER_KIND,
        lead,
        payload,
        owner_id=lead.owner_id,
        supervisor_id=supervisor,
        include_supervisor=False,  # 需求原文：预警只给负责人，回收才通知负责人与主管
    )
    try:
        with session.begin_nested():
            session.add(reminder)
            session.flush()
            rows = [enqueue_outbox(session, item, now) for item in items]
    except IntegrityError:
        # 同一计时周期已有预警（多实例并发或重跑），不重复发
        log.info(
            "reminder duplicate skipped lead=%s cycle_started_at=%s",
            lead.id,
            iso(cycle_start),
        )
        return "duplicate"
    queue.extend(zip(items, rows))
    log.info(
        "reminder queued lead=%s owner=%s cycle_started_at=%s warning_due_at=%s",
        lead.id,
        lead.owner_id,
        iso(cycle_start),
        iso(warning_due),
    )
    return "reminded"


def _recycle(
    session: Session,
    lead: Lead,
    now: datetime,
    params: PoolParams,
    cycle_start: datetime,
    queue: list[tuple[PoolNotification, NotificationOutbox]],
) -> str:
    old_owner = lead.owner_id
    blocked_until = now + timedelta(days=params.reclaim_block_days)
    # 条件 UPDATE：只有仍处于 owned 的行才会被改到，多个实例同时跑也只有一个能成功
    result = session.execute(
        update(Lead)
        .where(
            Lead.id == lead.id,
            Lead.pool_status == "owned",
            Lead.deleted_at.is_(None),
        )
        .values(
            owner_id=None,
            pool_status="public",
            recycle_count=Lead.recycle_count + 1,
            recycled_from_owner_id=old_owner,
            reclaim_blocked_until=blocked_until,
            updated_at=now,
        )
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        log.info("recycle skipped lead=%s（已被其他实例回收）", lead.id)
        return "duplicate"

    payload = {
        "lead_id": str(lead.id),
        "stage": lead.stage,
        "cycle_started_at": iso(cycle_start),
        "recycled_at": iso(now),
        "reclaim_blocked_until": iso(blocked_until),
        "recycle_days": params.recycle_days,
        "recycle_count": lead.recycle_count + 1,
    }
    session.add(
        LeadOwnershipLog(
            org_id=lead.org_id,
            site_id=lead.site_id,
            lead_id=lead.id,
            action="recycle",
            from_owner_id=old_owner,
            to_owner_id=None,
            reason="stale_lead_recycled",
            detail={
                "cycle_started_at": iso(cycle_start),
                "recycled_at": iso(now),
                "reclaim_blocked_until": iso(blocked_until),
                "days_without_follow_up": round((now - cycle_start).total_seconds() / 86400, 3),
                "job": "recycle_stale_leads",
            },
            created_by="system:recycle_stale_leads",
            created_at=now,
            updated_at=now,
        )
    )
    supervisor = resolve_supervisor(lead)
    items = build_notifications(
        RECYCLED_KIND, lead, payload, owner_id=old_owner, supervisor_id=supervisor
    )
    rows = [enqueue_outbox(session, item, now) for item in items]
    queue.extend(zip(items, rows))
    log.info(
        "recycled lead=%s org=%s site=%s from_owner=%s blocked_until=%s",
        lead.id,
        lead.org_id,
        lead.site_id,
        old_owner,
        iso(blocked_until),
    )
    return "recycled"


def run_recycle_stale_leads(
    session_factory: sessionmaker[Session],
    *,
    now: datetime | None = None,
    settings: Settings | None = None,
    batch_size: int | None = None,
    notifier: Notifier | None = None,
    dry_run: bool = False,
) -> RecycleStats:
    """跑一次回收任务（可重复执行）。now 由调用方注入，便于冻结时间测试。"""

    settings = settings or load_settings()
    now_utc = ensure_utc(now or utcnow())
    size = batch_size or settings.batch_size
    if size <= 0:
        raise ValueError("batch_size 必须大于 0")
    notifier = notifier or LoggingNotifier()
    stats = RecycleStats(dry_run=dry_run, started_at=now_utc)

    params_cache: dict[tuple[str, str], PoolParams] = {}
    last_id: UUID | None = None

    with session_factory() as session:
        min_reminder = _min_reminder_days(session, settings)
        log.info(
            "recycle_stale_leads start now=%s tz=Asia/Shanghai batch_size=%s min_reminder_days=%s dry_run=%s",
            iso(now_utc),
            size,
            min_reminder,
            dry_run,
        )

    while True:
        with session_factory() as session:
            stmt = (
                select(Lead)
                .where(
                    Lead.pool_status == "owned",
                    Lead.stage.in_(RECYCLABLE_STAGES),
                    Lead.deleted_at.is_(None),
                    Lead.assigned_at <= now_utc - timedelta(days=min_reminder),
                )
                .order_by(Lead.id)
                .limit(size)
            )
            if last_id is not None:
                stmt = stmt.where(Lead.id > last_id)
            # PostgreSQL 多实例并行：锁住本批行，另一个实例跳过（SQLite 会忽略该子句）
            if session.get_bind().dialect.name == "postgresql":
                stmt = stmt.with_for_update(skip_locked=True)
            leads = list(session.scalars(stmt))
            if not leads:
                break

            stats.batches += 1
            stats.scanned += len(leads)
            followups = _load_followups(session, [lead.id for lead in leads])
            reminder_cycles = _load_reminder_cycles(session, [lead.id for lead in leads])
            queue: list[tuple[PoolNotification, NotificationOutbox]] = []
            batch_counts = {"reminded": 0, "recycled": 0, "skipped": 0, "duplicates": 0}

            try:
                for lead in leads:
                    key = (lead.org_id, lead.site_id)
                    params = params_cache.get(key)
                    if params is None:
                        params = get_pool_params(session, lead.org_id, lead.site_id, settings)
                        params_cache[key] = params
                    cycle_start = cycle_start_for(lead, followups.get(lead.id))
                    elapsed = now_utc - cycle_start
                    if elapsed < timedelta(days=params.reminder_days):
                        stats.skipped_not_due += 1
                        batch_counts["skipped"] += 1
                        continue
                    if elapsed >= timedelta(days=params.recycle_days):
                        if iso(cycle_start) not in reminder_cycles.get(lead.id, set()):
                            # 任务停跑后补跑：已经过了回收线，不再补发「2 天后回收」
                            stats.suppressed_warnings += 1
                        outcome = (
                            "recycled"
                            if dry_run
                            else _recycle(session, lead, now_utc, params, cycle_start, queue)
                        )
                        if outcome == "recycled":
                            stats.recycled += 1
                            batch_counts["recycled"] += 1
                        else:
                            stats.duplicates += 1
                            batch_counts["duplicates"] += 1
                    else:
                        outcome = (
                            "reminded"
                            if dry_run
                            else _remind(session, lead, now_utc, params, cycle_start, queue)
                        )
                        if outcome == "reminded":
                            stats.reminded += 1
                            batch_counts["reminded"] += 1
                        else:
                            stats.duplicates += 1
                            batch_counts["duplicates"] += 1

                for item, row in queue:
                    deliver(notifier, item, row, now_utc)

                if dry_run:
                    session.rollback()
                else:
                    session.commit()
            except Exception:  # noqa: BLE001 - 单批失败不拖垮整轮，记录后继续
                session.rollback()
                stats.failures += len(leads)
                log.exception("batch failed batch=%s leads=%s", stats.batches, len(leads))
                batch_counts = {
                    "reminded": 0,
                    "recycled": 0,
                    "skipped": 0,
                    "duplicates": 0,
                    "failed": len(leads),
                }

            stats.per_batch.append({"batch": stats.batches, "scanned": len(leads), **batch_counts})
            log.info(
                "recycle batch=%s scanned=%s reminded=%s recycled=%s skipped=%s duplicates=%s",
                stats.batches,
                len(leads),
                batch_counts["reminded"],
                batch_counts["recycled"],
                batch_counts["skipped"],
                batch_counts["duplicates"],
            )
            last_id = leads[-1].id

    stats.finished_at = ensure_utc(now or utcnow())
    log.info(
        "recycle_stale_leads done scanned=%s batches=%s reminded=%s recycled=%s duplicates=%s skipped=%s suppressed_warnings=%s failures=%s",
        stats.scanned,
        stats.batches,
        stats.reminded,
        stats.recycled,
        stats.duplicates,
        stats.skipped_not_due,
        stats.suppressed_warnings,
        stats.failures,
    )
    return stats


def is_reclaim_blocked(lead: Lead, now: datetime) -> bool:
    """领取接口的冷却期校验：原负责人在 reclaim_blocked_until 之前不能重新领取。"""

    if lead.reclaim_blocked_until is None or lead.recycled_from_owner_id is None:
        return False
    return ensure_utc(now) < ensure_utc(lead.reclaim_blocked_until)
