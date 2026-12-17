# SPEC M3-01：分片执行、Barrier 与一次性发布

- 状态：implemented
- 里程碑：M3
- 关联 ADR：[ADR-0004](../../adr/0004-chunk-barrier-publish.md)
- 关联 Spec：M3-02 Webhook 幂等、M3-03 FastAPI 端点（待设计）
- 已确认：D1–D4（2026-12-17）
- 最后更新：2026-12-17

## 1. 背景与目标

M2 已经可以让一个店铺任务被安全领取。M3 的第一个切片要让“一个任务创建一个作业、多个 Worker 并行执行分片、全部分片完成后只发布一次”成立。

目标：

- 任务创建作业后进入 `BLOCKED`；同店后续任务继续被阻塞；
- 分片可以跨 Worker 并行领取、续租、重试、回收；
- 所有分片终态后，作业进入 `SUCCESS` 或 `FAILED`，任务同步进入终态；
- 成功的作业只允许一次数据库层发布；
- 任务、分片、作业的写入都遵循租约 + Fencing。

## 2. 非目标

- 不实现 M3-02 Webhook 幂等与 M3-03 FastAPI 端点；
- 不调用真实 Shopify / SHOPLINE API；
- 不实现 Worker 常驻循环、Celery、调度器进程（M4）；
- 不实现真实外部发布的 outbox / 重试 / 幂等键（M4）；
- 不给分片增加 `UNCERTAIN` 状态（真实 API 接入时再决策）；
- 不实现作业重试整个任务（D2 待拍板；推荐直接 `FAILED`）。

## 3. 功能需求

| ID | 需求 |
| --- | --- |
| FR-001 | 已领取的任务可以创建作业和 N 个分片；创建成功后任务进入 `BLOCKED`，清空租约 |
| FR-002 | 一个任务最多创建一个作业；`sync_jobs.queue_id` 唯一 |
| FR-003 | 作业创建时 `job_type = task.task_type`，payload 提供 `total_items`、`chunk_size`；参数非法时任务不被阻塞 |
| FR-004 | 只有 `sync_jobs.status = RUNNING` 的分片可以被领取；不同分片可以并行 |
| FR-005 | 分片领取写入租约、`run_epoch + 1`、`attempts + 1`，支持 `renew` / `complete` / `fail` / `reap_expired` |
| FR-006 | 分片成功时 `finished_chunks + 1`；分片永久失败时 `failed_chunks + 1`；可重试失败不计数 |
| FR-007 | 当 `finished_chunks + failed_chunks == total_chunks` 时作业进入终态：全成功 `SUCCESS`，否则 `FAILED` |
| FR-008 | 作业终态时同步更新任务：`SUCCESS` 或 `FAILED`；没有 `queue_id` 的作业不更新任务 |
| FR-009 | 作业进入 `SUCCESS` 后，`publish_once` 只能成功一次；`FAILED` 作业不可发布 |
| FR-010 | 迁移增加 `failed_chunks`、`published_at`、分片 `run_epoch` / `max_attempts`、索引与 CHECK |
| FR-011 | 分片执行者写入（`renew` / `complete` / `fail`）都带 `lease_token` + `run_epoch`；不匹配抛 `LeaseLostError` |
| FR-012 | 统一使用 `utcnow()` 或调用方传入的 `now`，不使用数据库当前时间 |

## 4. 不变量

| ID | 不变量 | 强制方式 |
| --- | --- | --- |
| INV-001 | 一个任务最多一个作业 | `UNIQUE(sync_jobs.queue_id)` |
| INV-002 | `0 <= finished_chunks + failed_chunks <= total_chunks` | 数据库 CHECK |
| INV-003 | 作业终态只能在所有分片终态后出现 | 计数器 + 条件更新 |
| INV-004 | 任务 `BLOCKED` 期间，同店后续任务不可领取 | M2 队首谓词 |
| INV-005 | 只有 `SUCCESS` 作业能写入 `published_at`，且只写一次 | 条件更新 |
| INV-006 | `RUNNING` 分片必须有租约、`run_epoch > 0`；非 `RUNNING` 不允许残留租约 | 数据库 CHECK |
| INV-007 | `0 <= attempts <= max_attempts`、`max_attempts > 0` | 数据库 CHECK |
| INV-008 | 分片重复完成、旧令牌提交不能重复计数 | 条件更新 + `LeaseLostError` |

## 5. 状态机

### 任务

| 从 | 到 | 触发 |
| --- | --- | --- |
| `RUNNING` | `BLOCKED` | 创建作业成功 |
| `BLOCKED` | `SUCCESS` | 作业 `SUCCESS` |
| `BLOCKED` | `FAILED` | 作业 `FAILED` |

### 作业

| 从 | 到 | 触发 |
| --- | --- | --- |
| `RUNNING` | `SUCCESS` | `finished == total` 且 `failed == 0` |
| `RUNNING` | `FAILED` | `finished + failed == total` 且 `failed > 0` |

### 分片

| 从 | 到 | 触发 |
| --- | --- | --- |
| `PENDING` / `RETRY_WAIT` | `RUNNING` | 领取 |
| `RUNNING` | `SUCCESS` | 条件提交成功 |
| `RUNNING` | `RETRY_WAIT` | 可重试失败 / 回收且未达上限 |
| `RUNNING` | `FAILED` | 永久失败 / 达到上限 / 回收达到上限 |

## 6. 反例与并发语义

- **两个分片同时完成**：作业计数行锁串行化；只有最后一个满足终态条件。
- **分片成功与失败并发**：计数互斥；`failed_chunks` 决定最终 `SUCCESS` / `FAILED`。
- **分片失败但其他分片还在跑**：作业保持 `RUNNING`，任务保持 `BLOCKED`，其他分片继续；全部终态后再收敛。
- **重复完成 / 旧 Worker 晚到**：token/epoch 不匹配，不能推进分片或计数。
- **发布竞争**：`publish_once` 条件更新只有一方影响 1 行。
- **任务提前释放**：不存在；任务由 `BLOCKED` 持有直到作业终态。
- **作业失败后发布**：`publish_once` 要求 `status = SUCCESS`，失败作业永远拿不到发布权。
- **任务重复创建作业**：`queue_id` 唯一约束兜底。

## 7. 验收标准

| AC | Given / When / Then | 测试 |
| --- | --- | --- |
| AC-001 | Given 已领取任务；When 创建作业；Then 任务 BLOCKED、作业 RUNNING、分片数为 `ceil(total_items / chunk_size)`；非法 payload 保持 RUNNING | `tests/test_chunk_barrier.py::test_ac_001_create_job_for_task`、`test_ac_001_invalid_payload_keeps_task_running` |
| AC-002 | Given 任务已有作业；When 再次创建；Then 唯一约束拒绝，任务状态不变 | `tests/test_chunk_barrier.py::test_ac_002_one_job_per_task` |
| AC-003 | Given 作业 FAILED/SUCCESS；When 领取分片；Then 返回 None | `tests/test_chunk_barrier.py::test_ac_003_chunk_claim_requires_running_job` |
| AC-004 | Given PENDING 分片；When 领取；Then RUNNING、租约、`run_epoch=1`、`attempts=1` | `tests/test_chunk_barrier.py::test_ac_004_chunk_claim_fields` |
| AC-005 | Given 多个分片、两个 Worker；When 同时领取；Then 各自拿到不同分片（并发） | `tests/test_chunk_barrier.py::test_ac_005_concurrent_chunk_claim` |
| AC-006 | Given 作业有多个分片；When 完成一个；Then `finished_chunks=1`，作业仍 RUNNING | `tests/test_chunk_barrier.py::test_ac_006_partial_barrier` |
| AC-007 | Given 最后一个分片完成；When 提交；Then 作业 SUCCESS、任务 SUCCESS；`publish_once` 第一次 True、第二次 False | `tests/test_chunk_barrier.py::test_ac_007_barrier_and_publish_once` |
| AC-008 | Given 分片永久失败；When 全部分片终态；Then 作业 FAILED、任务 FAILED，`publish_once` 返回 False | `tests/test_chunk_barrier.py::test_ac_008_failed_job` |
| AC-009 | Given 分片可重试失败；When 未达上限；Then RETRY_WAIT 且不计数；达到上限后 FAILED 并计数 | `tests/test_chunk_barrier.py::test_ac_009_chunk_retry_and_exhaust` |
| AC-010 | Given 分片租约过期；When 回收；Then 未达上限 RETRY_WAIT，达到上限 FAILED 并计数；旧提交失败 | `tests/test_chunk_barrier.py::test_ac_010_chunk_reap` |
| AC-011 | Given 旧分片 token/epoch；When complete/renew/fail；Then `LeaseLostError` | `tests/test_chunk_barrier.py::test_ac_011_stale_chunk_token` |
| AC-012 | Given 非法租约/越界 attempts；When 写入分片；Then 数据库 CHECK 拒绝 | `tests/test_chunk_barrier.py::test_ac_012_chunk_checks` |
| AC-013 | Given 作业 RUNNING、任务 BLOCKED；When 同店新任务尝试领取；Then 被阻塞；作业终态后可领取 | `tests/test_chunk_barrier.py::test_ac_013_task_blocked_until_job_done` |
| AC-014 | Given 作业 FAILED/未完成；When `publish_once`；Then 返回 False | `tests/test_chunk_barrier.py::test_ac_014_publish_requires_success` |

## 8. 实现约束

- `app/models/job.py`：新增列、CHECK、索引、唯一约束；
- `app/repositories/jobs.py`：领取/续租/完成/失败/回收、Barrier、`publish_once`；
- 任务作业创建函数（`repositories/jobs.py` 或 `services`）：在一个事务里创建作业并把任务置 `BLOCKED`；
- 新迁移：M3-01 schema；
- 新测试文件：`tests/test_chunk_barrier.py`，并发用例标 `concurrency`；
- 不修改 M2 的 `claim_one` 语义；`BLOCKED` 已经是阻塞态。

## 9. 验证命令

```powershell
python scripts/dev.py check
python -m pytest -m concurrency
alembic upgrade head
alembic downgrade -1
alembic upgrade head
```

## 10. 已确认决策

1. D1：wait-all + `failed_chunks`；
2. D2：作业失败后任务直接 `FAILED`；
3. D3：M3 发布只做数据库门闩；
4. D4：`job_type = task.task_type` + payload 传 `total_items`/`chunk_size`。

> M3-02 Webhook 幂等与 M3-03 FastAPI 端点尚未展开设计；M3-01 完成后单独设计。
