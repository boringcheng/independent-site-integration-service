# SPEC M4-01：Worker 运行时

- 状态：draft（待拍板）
- 里程碑：M4
- 关联 ADR：[ADR-0007](../../adr/0007-worker-runtime.md)
- 前置 Spec：[M2-01](../M2-01-claim-lease/spec.md)、[M3-01](../M3-01-chunk-barrier-publish/spec.md)、[M3-02](../M3-02-webhook-idempotency/spec.md)
- 最后更新：2026-12-19

## 1. 背景与目标

M2/M3 已经提供了完整的任务/分片状态机，但还没有执行者。M4-01 要新增一个可重复运行的 Worker 运行时：

- 轮询领取 task / chunk；
- 调用 handler 并提交结果；
- 在执行期间续租；
- 提供独立的回收循环；
- 支持多个 Worker 进程并行；
- 使用模拟 handler 跑通“入队 → 执行 → 失败 → 恢复”的调度链路。

目标：

- 一个新任务可以被 Worker 领取并完成；
- 一个 job producer 任务可以创建作业、进入 `BLOCKED`，由 chunk 执行推进；
- 所有分片完成后由既有 Barrier 逻辑一次性发布；
- Worker 崩溃后，reaper 能回收过期租约，另一个 Worker 可以接管；
- 不引入真实平台 API，不引入 Celery/Redis 执行层。

## 2. 非目标

- 不接真实 Shopify / SHOPLINE API，不做凭证、重试 HTTP、限流；
- 不引入 Celery / Redis 作为执行层；
- 不实现可观测性指标/请求日志（M4-02）；
- 不实现 chaos 脚本和完整演示脚本（M4-03）；
- 不新增数据库表或迁移；
- 不实现任务优先级、公平调度、跨店限流；
- 不保证外部副作用 exactly-once；只保证 DB 状态与 Fencing 语义。

## 3. 功能需求

| ID | 需求 |
| --- | --- |
| FR-001 | `run_once(engine)` 先领取一个 task；没有 task 时领取一个 chunk；都没有时返回 `False` |
| FR-002 | 任务执行流程：短事务领取并 commit → 启动心跳 → 执行 handler → 停止心跳 → 应用结果 |
| FR-003 | 默认 handler：`task_type='webhook'` 读取事件收据并模拟成功；其他任务视为 job producer，调用 `create_job_for_task`，任务进入 `BLOCKED` |
| FR-004 | job producer payload 缺少 `total_items` / `chunk_size` 或无法创建作业时，任务转 `FAILED` |
| FR-005 | task 结果支持成功 / 可重试失败 / 永久失败 / 不确定 / BLOCKED；分别调用既有 `complete` / `fail(retryable=True)` / `fail(retryable=False)` / `mark_uncertain` / 不重复提交 |
| FR-006 | chunk 执行：短事务领取并 commit → 心跳 → 模拟执行 → `complete_chunk` 或 `fail_chunk` |
| FR-007 | 心跳线程使用独立 Session，每 `lease_seconds / 3` 调用 `renew` / `renew_chunk`；租约丢失时记录并停止 |
| FR-008 | `run_forever(engine, stop_event, poll_interval)` 常驻轮询；无工作时在事务外 sleep；`stop_event` / `KeyboardInterrupt` 可优雅停止 |
| FR-009 | `run_reaper_once(engine)` 调用 `reap_expired` 与 `reap_expired_chunks`，返回回收数量；reaper 循环与 worker 循环独立 |
| FR-010 | `scripts/worker.py` 支持 `--once`、`--loop`、`--reap-once`、`--reap-loop`，可选 `--poll-interval`、`--worker-id` |
| FR-011 | Worker 日志包含 `worker_id`、`task_id`/`chunk_id`、`shop_id`、`run_epoch`、结果/错误；不记录 secret |
| FR-012 | 模拟 handler 不访问网络；测试可通过注入/替换 handler 覆盖失败、重试、UNCERTAIN |
| FR-013 | 运行时不改变任务/分片/作业状态机的语义，只调用已有仓储函数 |

## 4. 不变量

| ID | 不变量 | 强制方式 |
| --- | --- | --- |
| INV-001 | 领取后先 commit，再执行 handler | worker 控制流 |
| INV-002 | handler 执行期间不持有数据库事务/行锁 | 短事务 + 测试 |
| INV-003 | 所有完成/失败/不确定提交都带 `lease_token` + `run_epoch` | 复用既有条件更新 |
| INV-004 | 心跳不能在主 handler 事务中运行 | 独立 Session |
| INV-005 | job producer 任务进入 `BLOCKED` 后，Worker 不再对它 complete/fail | 结果类型 + 控制流 |
| INV-006 | 所有分片完成后的发布仍由既有 Barrier 逻辑决定 | 复用 `complete_chunk`/`fail_chunk` |
| INV-007 | 回收不重复实现回收 SQL，只调用既有 reaper | 代码约束 |
| INV-008 | 不在持有数据库事务/行锁时 sleep 或访问网络 | 控制流 + 测试 |
| INV-009 | 多个 Worker 进程不依赖本地锁，竞争由数据库保证 | 设计约束 |
| INV-010 | 不记录 API key、webhook secret、lease token | 日志字段白名单 |

## 5. 状态/调用关系

```text
run_once(engine):
  claim_one -> commit
    有 task:
      heartbeat(task)
      task handler:
        webhook -> 读取 webhook_events -> SUCCESS
        other   -> create_job_for_task -> BLOCKED
      heartbeat stop
      应用结果（SUCCESS/RETRY/FAILED/UNCERTAIN/BLOCKED）

  else claim_chunk -> commit
    有 chunk:
      heartbeat(chunk)
      simulated handler -> SUCCESS
      heartbeat stop
      complete_chunk -> 可能推进 job / 任务

  else: no work
```

## 6. 反例

- **Worker 在 claim 后崩溃**：任务/分片保持 RUNNING；租约到期；reaper 回收；另一个 Worker 接管；
- **Worker 执行很久**：心跳持续续租，避免被误回收；
- **旧 Worker 被接管后醒来**：旧 lease/epoch 的 complete/fail 会失败，不会覆盖新结果；
- **Worker 在外部动作后、提交前崩溃**：外部副作用可能重复；M4-01 只保证 DB 调度恢复；
- **任务创建作业后进入 BLOCKED**：Worker 不得再调用 `complete`，否则 lease 已清空会失败；
- **所有分片完成**：由 `complete_chunk` 推进 Barrier 和任务，Worker 不重复实现发布；
- **job producer payload 非法**：任务应 `FAILED` 并记录明确错误，不能永久卡在 RUNNING；
- **Reaper 与 Worker 同时处理同一过期租约**：条件更新 + 行锁保证只有一个成功；
- **两个 Worker 同时领取**：数据库领取函数保证只有一个拿到；
- **sleep 在事务里**：会占连接/锁；Worker 必须在事务外 sleep。

## 7. 验收标准（计划）

| AC | Given / When / Then | 计划测试 |
| --- | --- | --- |
| AC-001 | Given 一个 webhook 任务与事件；When run_once；Then 任务 SUCCESS，不创建作业 | `tests/test_worker_runtime.py::test_ac_001_run_once_webhook_task` |
| AC-002 | Given 一个 job producer 任务；When run_once；Then 创建 job、任务 BLOCKED | `tests/test_worker_runtime.py::test_ac_002_run_once_job_task_blocks` |
| AC-003 | Given 一个已创建 job 的分片；When 反复 run_once；Then 分片完成、job 发布、任务 SUCCESS | `tests/test_worker_runtime.py::test_ac_003_run_once_chunks_complete_job_and_task` |
| AC-004 | Given handler 返回可重试失败；Then 任务 RETRY_WAIT | `tests/test_worker_runtime.py::test_ac_004_handler_retryable_failure` |
| AC-005 | Given handler 返回永久失败；Then 任务 FAILED | `tests/test_worker_runtime.py::test_ac_005_handler_permanent_failure` |
| AC-006 | Given handler 返回不确定；Then 任务 UNCERTAIN | `tests/test_worker_runtime.py::test_ac_006_handler_uncertain` |
| AC-007 | Given chunk handler 返回可重试失败；Then chunk RETRY_WAIT | `tests/test_worker_runtime.py::test_ac_007_chunk_retryable_failure` |
| AC-008 | Given handler 执行超过原租约时间；When 心跳续租；Then 任务仍可成功完成 | `tests/test_worker_runtime.py::test_ac_008_heartbeat_extends_lease` |
| AC-009 | Given 过期 RUNNING 任务/分片；When reaper 运行；Then 回收为可重试状态 | `tests/test_worker_runtime.py::test_ac_009_reap_once_recovers` |
| AC-010 | Given stop_event 已置位；When run_forever；Then 在没有工作时退出 | `tests/test_worker_runtime.py::test_ac_010_worker_loop_stops` |
| AC-011 | Given 非法 job payload；When run_once；Then 任务 FAILED 并写入 last_error | `tests/test_worker_runtime.py::test_ac_011_invalid_job_payload_fails` |
| AC-012 | Given handler 被注入并返回指定结果；When run_once；Then Worker 只调用一次结果应用 | `tests/test_worker_runtime.py::test_ac_012_handler_injection_isolated` |

## 8. 实现约束（计划）

- `app/workers/__init__.py`；
- `app/workers/runtime.py`：`run_once`、`run_forever`、`run_reaper_once`；
- `app/workers/handlers.py`：`TaskOutcome`、`ChunkOutcome`、默认 handler；
- `app/workers/heartbeat.py`：`LeaseHeartbeat`；
- `scripts/worker.py`：CLI；
- `app/config.py`：按需新增 `worker_poll_seconds`；
- 复用 `claim_one`、`claim_chunk`、`renew`、`renew_chunk`、`complete`、`fail`、`mark_uncertain`、`complete_chunk`、`fail_chunk`、`reap_expired`、`reap_expired_chunks`、`create_job_for_task`；
- 不新增迁移；
- 不新增第三方依赖；
- 不使用 Redis / Celery；
- 不把业务逻辑放进 API 层。

## 9. 验证命令（实现后）

```powershell
python scripts/dev.py check
python -m pytest tests/test_worker_runtime.py -q
python -m pytest -m concurrency
```

## 10. 待拍板

1. D1：DB 轮询（推荐）还是 Celery/Redis？
2. D2：单循环 + 多进程（推荐）还是拆 task/chunk 两种 Worker？
3. D3：先做模拟 handler（推荐）还是接真实平台 API？
4. D4：后台心跳续租 + 独立 reaper（推荐）还是长 TTL、不做心跳？
5. D5：`webhook` 与其他任务类型的派发契约，是否接受？

> M4-02 可观测性、M4-03 chaos/demo 不在本 Spec 范围；这里只做 Worker 运行时。
