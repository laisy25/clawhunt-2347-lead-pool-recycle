# CI 运行记录

- 仓库：https://github.com/laisy25/clawhunt-2347-lead-pool-recycle
- 工作流：`.github/workflows/ci.yml`（push / pull_request / workflow_dispatch）
- 运行：https://github.com/laisy25/clawhunt-2347-lead-pool-recycle/actions/runs/47591721225
- 结论：completed / **success**，两个 job 全绿，耗时约 34 秒

| Job | 结果 | 内容 |
| --- | --- | --- |
| pytest（71 个冻结时间用例） | success | compileall + `python -m pytest` |
| PostgreSQL 16 冒烟 + 运行日志样例 | success | GitHub 托管 `postgres:16` 服务容器 + `scripts/demo_run.py` + `scripts/pg_smoke.py` |

同一份代码本地实跑：`python -m pytest` → 71 passed；真实 PostgreSQL 16.9（本机
`_pg/ext/pgsql`）冒烟 PASS，含 SKIP LOCKED 多实例验证；见 `evidence/tests.txt`、
`evidence/pg-smoke.txt`、`evidence/run-log.txt`。

说明：上面的运行对应代码提交 `test: 主管缺失时降级为只通知负责人；口径 71 例`；
之后再提交本文件只会改文档、不改代码，仓库 Actions 页面可查看每次运行的结论。
