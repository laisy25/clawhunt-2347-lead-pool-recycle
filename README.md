# 会员空间平台 · 线索公海自动回收（S3-SALES-008 / #2347）

会员空间平台的业务员工作台：线索 7 天无有效跟进后自动回收到公海，回收前 2 天提醒负责人。
本仓库是该工单的完整交付：定时任务、调度配置、新增字段迁移、冻结时间单元测试、运行日志样例与 README。

- 代码仓库：https://github.com/laisy25/clawhunt-2347-lead-pool-recycle
- CI（GitHub Actions，pytest 71 例 + PostgreSQL 16 冒烟）：见 `evidence/ci-run.md`

全部数据为虚构测试数据，不含客户名称与真实个人信息。

## 交付物

| 交付物 | 位置 | 说明 |
| --- | --- | --- |
| 定时任务 | `app/pool/recycle.py` | `recycle_stale_leads`：预警、回收、归属日志、通知桩、分批与幂等 |
| 有效跟进判定 | `app/pool/followup.py` | 四类跟进、≥10 字、倒填不超过 48 小时 |
| 公海参数 | `app/pool/config.py` | 站点级 > 组织级 > 环境变量（默认 7 / 5 / 15 天） |
| 调度配置 | `app/pool/scheduler.py`、`deploy/` | 每小时整点（Asia/Shanghai），常驻或 cron / systemd timer |
| 新增字段迁移 | `migrations/versions/0001_lead_recycle.py` | `recycled_from_owner_id`、`reclaim_blocked_until` + 预警表 |
| 单元测试 | `tests/` | 71 个用例，全部冻结时间 |
| 运行日志样例 | `evidence/run-log.txt` | 第 5/6/7 天各跑一次的真实输出 |
| 测试与数据库证据 | `evidence/tests.txt`、`evidence/pg-smoke.txt` | 本地 pytest、PostgreSQL 16.9 冒烟 |
| HTTP 入口 | `app/main.py` | `/health` 与内部手动触发接口（令牌保护） |

## 环境变量

| 变量 | 必填 | 默认 | 说明 |
| --- | --- | --- | --- |
| `LEAD_POOL_DB_URL` | 否 | `sqlite+pysqlite:///./var/lead_pool.db` | 生产为 `postgresql+psycopg://...` |
| `LEAD_POOL_RECYCLE_DAYS` | 否 | `7` | 未跟进多少天回收 |
| `LEAD_POOL_REMINDER_DAYS` | 否 | `5` | 回收前多少天提醒 |
| `LEAD_POOL_RECLAIM_BLOCK_DAYS` | 否 | `15` | 回收后原负责人冷却期 |
| `LEAD_POOL_BATCH_SIZE` | 否 | `500` | 每批处理并提交的线索条数 |
| `LEAD_POOL_INTERNAL_TOKEN` | 否 | 无 | 配置后才启用内部手动触发接口 |
| `LEAD_POOL_SUPERVISOR_MAP` | 否 | 无 | 主管查询桩：JSON，如 `{"<owner_uuid>":"<supervisor_uuid>"}` |

公海参数也可按组织/站点写入 `crm_pool_config`（`site_id=""` 表示组织级）；数据库里的值优先于环境变量。
密钥与连接串只从环境变量读取，不落配置文件。

## 快速开始

```bash
pip install -r requirements.txt -r requirements-test.txt
python -m pytest
```

建库（生产用 Alembic；本地演示可直接 `create_all`）：

```bash
LEAD_POOL_DB_URL=postgresql+psycopg://lead_pool@127.0.0.1:5432/lead_pool alembic upgrade head
```

跑一次任务：

```bash
LEAD_POOL_DB_URL=... python -m app.pool.scheduler --once
```

起 HTTP 入口：

```bash
LEAD_POOL_DB_URL=... LEAD_POOL_INTERNAL_TOKEN=dev-token python -m uvicorn app.main:app --port 8099
curl -X POST -H "X-Internal-Token: dev-token" \
  http://127.0.0.1:8099/internal/jobs/recycle-stale-leads:run
```

调度：`deploy/recycle-stale-leads.cron` 是 `0 * * * *` 的 crontab 片段；
`deploy/recycle-stale-leads.service` + `.timer` 是 systemd 版本（`Timezone=Asia/Shanghai`）。
常驻进程 `python -m app.pool.scheduler` 会自行对齐到下一个整点，适合容器里没有 cron 的环境。
三种方式调用同一个 `run_once()`，任务本身幂等，重复触发不会重复回收。

## 规则落地

**回收对象**：`pool_status=owned` 且 `stage ∈ {new, contacted, visit_scheduled, quoting}`。
`contracting`、`signed` 不回收（也不发预警）。软删除与已在公海的线索不进入候选。

**计时起点** = `max(last_follow_up_at, assigned_at)`。线索存在跟进流水时，任务以有效跟进流水的
最大发生时间为准（自愈被无效跟进刷脏的字段）；没有流水（如从旧 CRM 导入）时才信任
`last_follow_up_at`。这两条路径都有用例。

**有效跟进**：类型为电话 / 微信 / 上门拜访 / 到访参观，内容去首尾空白后不少于 10 字，
发生时间不早于提交时间 48 小时（恰好 48 小时算有效，48 小时零 1 秒算无效）。
`record_followup()` 只在有效时刷新 `last_follow_up_at`，无效跟进照样落库留痕。

**第 5 天提醒**：`now - 计时起点 ≥ reminder_days` 且未到回收线时，**只给负责人**发
「2 天后将回收」（需求原文如此；主管只在回收时收到通知）。`crm_lead_reminder` 的
`(org_id, lead_id, cycle_started_at)` 唯一键保证同一计时周期只发一次；换新周期
（有效跟进或重新分配）会再提醒一次。

**第 7 天回收**：条件 UPDATE（`WHERE pool_status='owned'`）把 `owner_id` 置空、
`pool_status='public'`、`recycle_count+1`，同时写 `recycled_from_owner_id` 与
`reclaim_blocked_until = 回收时间 + 15 天`，写 `crm_lead_ownership_log`（`action=recycle`，
`from_owner_id` 为原负责人），并通知负责人与其主管。回收后原负责人在冷却期内领取会被
`is_reclaim_blocked()` 拒绝（供领取接口直接调用）。

**补跑**：如果任务停跑导致第一次运行时已经越过回收线，直接回收，不补发「2 天后回收」
（`stats.suppressed_warnings` 计数），避免刚提醒就回收。

**幂等**：提醒靠唯一键 + 发件箱 `dedupe_key` 唯一；回收靠条件 UPDATE 的行锁语义，
两个实例同时跑只有一个能把 `owned` 改成 `public`，另一个计入 `duplicates` 并跳过。
`recycle_count`、归属日志、通知都不会重复。

**分批**：每批 `LEAD_POOL_BATCH_SIZE`（默认 500）条，按主键游标翻页，批末提交；
单批异常回滚该批并继续下一批，失败条数计入 `stats.failures`。每次运行输出
`start` / 每批 `recycle batch=... scanned=... reminded=... recycled=...` / `done` 三行日志。

## 数据与配置来源

| 数据/配置 | 来源 | 获取方式 |
| --- | --- | --- |
| 线索、跟进、归属 | 本单表 `crm_lead`、`crm_lead_followup`、`crm_lead_ownership_log` | SQLAlchemy 2 模型；上一工单已建表 |
| 公海参数 | `crm_pool_config`（管理端维护） | 站点级 > 组织级 > 环境变量默认 7/5/15 |
| 主管 | 线索 `supervisor_id`，或组织架构接口桩 `LEAD_POOL_SUPERVISOR_MAP` | 取不到主管时只通知负责人，不阻塞回收 |
| 通知 | 平台通知接口（未就绪，先用桩） | `app/pool/notify.py` 的 `Notifier` 协议；发件箱表可回放 |
| 数据库连接 | 环境变量 `LEAD_POOL_DB_URL` | 代码中无任何硬编码口令 |
| 时区 | 环境变量/系统 tzdata 的 `Asia/Shanghai` | 任务按整点运行，日期展示按上海时区 |

对接点（相邻工单）：领取接口调用 `is_reclaim_blocked()` 校验原负责人冷却期；
业务员工作台调用 `record_followup()` 落跟进；通知接口就绪后替换 `Notifier` 实现即可。

## 迁移

`alembic upgrade head` 做两件事：给 `crm_lead` 加 `recycled_from_owner_id`、
`reclaim_blocked_until`（并建索引），以及新建 `crm_lead_reminder`（含同周期唯一键）。
`tests/test_migration.py` 在一张「旧结构」表上真实跑 `alembic upgrade head`，断言字段、
表、唯一约束落库，并在迁移后的库上把第 5 天提醒、第 7 天回收跑通。

## 验收对照

| 验收原文 | 交付物 | 用例 |
| --- | --- | --- |
| 1 第 5 天发提醒、第 7 天回收 | `app/pool/recycle.py` | `tests/test_cycle_flow.py::test_warning_at_day_five_and_recycle_at_day_seven` |
| 2 contracting 满 7 天不回收 | `app/pool/recycle.py` | `tests/test_stage_rules.py::test_contracting_and_signed_are_never_recycled` |
| 3 连续跑两次不重复回收/提醒 | `app/pool/recycle.py` | `tests/test_idempotency.py::test_two_runs_at_day_seven_recycle_only_once`、`::test_two_runs_at_day_five_send_one_reminder` |
| 4 `reclaim_blocked_until` = 回收时间 + 15 天 | `app/pool/recycle.py` | `tests/test_cycle_flow.py::test_reclaim_blocked_until_equals_recycle_time_plus_fifteen_days` |

## 复跑

```bash
python -m pytest
python scripts/demo_run.py          # 生成运行日志样例
PG_URL=postgresql+psycopg://postgres@127.0.0.1:64763/postgres python scripts/pg_smoke.py
```

## 边界

含：本单任务、调度、两字段迁移、预警表、测试、日志样例。
不含：领取/分配接口改造（相邻工单，只提供冷却期校验函数）、通知平台真实对接（先用桩）、
历史数据回填、CRM 线索导入。修改边界：验收标准内缺陷 14 天内免费返工；新增跟进类型或
新增公海参数按人日另计。
