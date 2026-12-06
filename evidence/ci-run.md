# CI 运行记录

- 仓库：https://github.com/laisy25/clawhunt-2347-lead-pool-recycle
- 工作流：`.github/workflows/ci.yml`（push / pull_request / workflow_dispatch）
- 运行：https://github.com/laisy25/clawhunt-2347-lead-pool-recycle/actions/runs/47590972917
- 结论：completed / **success**，两个 job 全绿，耗时约 30 秒

| Job | 结果 | 内容 |
| --- | --- | --- |
| pytest（70 个冻结时间用例） | success | compileall + `python -m pytest` |
| PostgreSQL 16 冒烟 + 运行日志样例 | success | GitHub 托管 `postgres:16` 服务容器 + `scripts/demo_run.py` + `scripts/pg_smoke.py` |

本地同一份代码：`python -m pytest` → 70 passed；真实 PostgreSQL 16.9（`_pg/ext/pgsql`）
冒烟 PASS，含 SKIP LOCKED 多实例验证；见 `evidence/tests.txt`、`evidence/pg-smoke.txt`。

注：后续提交（README/证据补充）会触发新的运行，仓库 Actions 页面可查看每次运行的结论。
