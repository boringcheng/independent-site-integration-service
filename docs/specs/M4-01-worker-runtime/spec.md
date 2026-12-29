# SPEC M4-01：Celery Worker 运行时

- 状态：implemented
- 里程碑：M4
- 关联 ADR：[ADR-0007](../../adr/0007-worker-runtime.md)
- 前置 Spec：[M2-01](../M2-01-claim-lease/spec.md)、[M3-01](../M3-01-chunk-barrier-publish/spec.md)、[M3-02](../M3-02-webhook-idempotency/spec.md)、[M3-03](../M3-03-fastapi/spec.md)
- 最后更新：2026-12-29
- 已确认：Celery 作为 Worker 执行框架；MySQL 作为唯一事实源和调度权威
- 已确认细节：D2 通用唤醒 + DB claim；D3 模拟 handler；D4 Celery Beat 调度回收；D5 `webhook`/job producer 契约

## 1. 背景与目标

M2/M3 已经完成任务/分片状态机、租约、Fencing、Barrier 和 FastAPI 接入，但还没有 Worker 执行层。本项目从一开始就确定使用 Celery，MySQL 的队列表和租约机制就是为了给 Celery Worker 提供业务执行权准入。

M4-01 的目标：

- 用 Celery Worker 执行 MySQL 中的任务与分片；
- Celery 负责 Worker、消息投递、Beat 定时和后续监控生态；
- MySQL 负责顺序、租约、Fencing、幂等和审计；
- 事务提交后发送唤醒；消息丢失由 Celery Beat 补偿；
- 提供可重复的失败、续租和接管验证；
- 不接真实平台 API。

## 2. 非目标

- 不接真实 Shopify / SHOPLINE API，不做凭证、OAuth、限流；
- 不把 Celery Result Backend 当作业务状态源；
- 不用 Celery 决定同店顺序、租约或任务资格；
- 不实现可观测性指标/Flower 集成（M4-02）；
- 不实现 chaos 脚本和完整演示脚本（M4-03）；
- 不新增数据库表或迁移；
- 不实现 Outbox 表（本阶段依赖 Beat 补偿）；
- 不保证外部副作用 exactly-once。

## 3. 功能需求

| ID | 需求 |
| --- | --- |
| FR-001 | 提供 Celery app，使用 Redis broker；不把结果后台作为业务状态源 |
| FR-002 | 提供 `worker_run_once` Celery 任务；每次调用最多处理一个 DB task 或 chunk，不在 Worker 内实现空闲轮询循环 |
| FR-003 | `worker_run_once` 必须通过 `claim_one` / `claim_chunk` 申请 MySQL 执行权，领取失败直接返回 |
| FR-004 | 生产者在 DB 事务 commit 后发布唤醒消息；发送失败只记录，不回滚事务 |
| FR-005 | Celery Beat 定时执行 `dispatch_pending`，扫描待处理任务/分片并补发唤醒；定时执行 `reap_once` 回收过期租约 |
| FR-006 | 默认 handler：`webhook` 读取事件收据并模拟成功；其他类型视为 job producer，调用 `create_job_for_task`，任务进入 `BLOCKED` |
| FR-007 | 非法 payload / 非法任务类型：任务置 `FAILED` 并写入明确 `last_error` |
| FR-008 | Worker 对任务结果调用 `complete` / `fail` / `mark_uncertain`；对分片调用 `complete_chunk` / `fail_chunk`；作业进入 SUCCESS 后调用 `publish_once` |
| FR-009 | 执行期间使用独立 Session 的心跳线程续租；停止心跳后再提交结果 |
| FR-010 | 不启用 Celery 的业务自动重试；业务重试由 MySQL attempts/available_at/reaper 决定 |
| FR-011 | Celery 自动日志包含 Celery task id；Worker 业务日志包含 DB task/chunk id、shop_id、run_epoch、结果/错误；不记录 secret/API key |
| FR-012 | 模拟 handler 不访问网络；测试可注入失败/重试/UNCERTAIN handler |
| FR-013 | CI 增加 Redis service，用于 Celery broker 冒烟测试 |

## 4. 不变量

| ID | 不变量 | 强制方式 |
| --- | --- | --- |
| INV-001 | Celery 消息不是执行授权；执行前必须成功 claim | Worker 控制流 |
| INV-002 | Worker 空闲时不持续轮询 DB；由 Celery 消息或 Beat 扫描触发 | 任务模型 + code review |
| INV-003 | DB 是任务顺序、状态、租约、尝试次数的唯一权威源 | 仓库设计 + 测试 |
| INV-004 | 所有完成/失败/不确定提交都带 `lease_token` + `run_epoch` | 复用既有条件更新 |
| INV-005 | handler 执行期间不持有数据库事务/行锁 | 短事务 + 测试 |
| INV-006 | 心跳使用独立 Session；不能与 handler 共用事务 | 控制流 |
| INV-007 | job producer 进入 `BLOCKED` 后，Worker 不再调用 `complete` / `fail` | 结果类型 + 控制流 |
| INV-008 | 所有分片完成后的发布仍由既有 Barrier 逻辑决定；Worker 在 job SUCCESS 后调用 `publish_once` | 复用 `complete_chunk` / `publish_once` |
| INV-009 | 业务重试只由 MySQL 决定；Celery redelivery 不增加业务 attempts | Celery 配置 + handler 映射 |
| INV-010 | 不使用 Celery Result Backend 作为权威状态 | `task_ignore_result` + 设计约束 |
| INV-011 | 唤醒发送失败不回滚已提交的 DB 状态 | 发送时机 + 错误处理 |
| INV-012 | 不记录 secret、API key、lease token | 日志字段白名单 |

## 5. 状态/调用关系

```text
API / Webhook / CLI
  -> 写 MySQL（事件/任务/作业状态）
  -> session.commit()
  -> notify_work_available()  # 尽力而为
  -> 返回

Celery Worker（worker_run_once）
  -> claim_one() / claim_chunk()  # MySQL
  -> 有工作：心跳 -> handler -> 心跳停止 -> 应用 DB 结果
  -> 无工作：直接返回并 ack

Celery Beat
  -> dispatch_pending()  # 扫描 DB 补发唤醒
  -> reap_once()         # 调用既有 reaper
```

### Worker 内部结果映射

| handler 结果 | DB 调用 |
| --- | --- |
| SUCCESS | `complete` / `complete_chunk` |
| RETRYABLE | `fail(retryable=True)` / `fail_chunk(retryable=True)` |
| PERMANENT | `fail(retryable=False)` / `fail_chunk(retryable=False)` |
| UNCERTAIN | `mark_uncertain`（仅 task） |
| BLOCKED | 不调用完成接口（job 已创建，task 已 BLOCKED） |

## 6. 反例

- **Celery 消息重复**：多个 Worker 同时收到；MySQL claim 只允许一个执行；
- **Celery 消息丢失**：DB 任务仍在；Beat `dispatch_pending` 补发唤醒；
- **提交 DB 后、发送唤醒前崩溃**：事务已经提交；Beat 后续扫描发现任务；
- **提交 DB 前发送唤醒**：Worker 可能提前收到消息，但 claim 不到任务，安全返回；
- **Worker 崩溃**：消息可能重投；DB 租约到期后由 reaper 回收；其他 Worker 接管；
- **Worker 在外部 API 后、DB 结果提交前崩溃**：外部副作用可能重复；M4-01 只保证 DB 调度恢复，真实 API 需业务幂等/对账；
- **Celery redelivery 与 MySQL 重试叠加**：业务尝试次数只由 DB 控制；额外消息只产生额外 claim 尝试；
- **Redis 不可用**：DB 任务仍保存；唤醒发送失败；Redis 恢复后 Beat/生产者重新触发；
- **Beat 未启动**：丢消息后无法补偿；DB 状态正确但需要运维；
- **任务创建 job 后进入 BLOCKED**：Worker 不得再调用任务 complete；
- **分片全部完成**：由 `complete_chunk` 驱动 Barrier 和任务，Worker 不重复实现；
- **Worker 进程使用 prefork**：每个进程必须持有自己的 Engine/Session；不能把父进程连接池直接共享给子进程。

## 7. 验收标准

| AC | Given / When / Then | 测试 |
| --- | --- | --- |
| AC-001 | Given Celery 配置；When 检查 app；Then broker/acks_late/ignore_result/Beat 配置正确 | `tests/test_worker_runtime.py::test_ac_001_celery_app_configured` |
| AC-002 | Given webhook 任务与事件；When `worker_run_once`；Then 任务 SUCCESS，不创建作业 | `tests/test_worker_runtime.py::test_ac_002_worker_run_once_webhook_task` |
| AC-003 | Given job producer 任务；When 连续调用 `worker_run_once`；Then job 创建、分片完成、任务 SUCCESS、作业已发布 | `tests/test_worker_runtime.py::test_ac_003_worker_run_once_job_task_and_chunks` |
| AC-004 | Given 注入的 task/chunk handler 返回失败结果；Then DB 状态正确 | `tests/test_worker_runtime.py::test_ac_004_failure_outcomes`、`test_ac_004_chunk_failure` |
| AC-005 | Given API 完成 DB 提交；When 创建任务；Then 发布唤醒消息 | `tests/test_api.py::test_ac_014_after_commit_wakeup` |
| AC-006 | Given 有 pending 任务但唤醒丢失；When `dispatch_pending`；Then 补发唤醒 | `tests/test_worker_runtime.py::test_ac_006_beat_dispatch_pending_recovers` |
| AC-007 | Given handler 执行超过原租约时间；When 心跳续租；Then 任务仍可成功完成 | `tests/test_worker_runtime.py::test_ac_007_heartbeat_extends_lease` |
| AC-008 | Given 过期 RUNNING 任务/分片；When `reap_once` Celery 任务运行；Then 回收为可重试状态 | `tests/test_worker_runtime.py::test_ac_008_reap_once_recovers` |
| AC-009 | Given Redis 可用；When 通过 broker 投递唤醒；Then Redis 中可查到 Celery 任务消息 | `tests/test_worker_runtime.py::test_ac_009_celery_broker_roundtrip` |
| AC-010 | Given 非法 job payload 或非法 task_type；When Worker 处理；Then 任务 FAILED 且错误明确 | `tests/test_worker_runtime.py::test_ac_010_invalid_job_payload_fails`、`test_ac_010_invalid_task_type_fails` |

## 8. 实现约束

- `app/celery_app.py`：Celery 实例、Redis broker、Beat schedule、可靠性配置；
- `app/workers/runtime.py`：`run_once`、`run_reap`、结果映射；
- `app/workers/celery_tasks.py`：`worker_run_once`、`dispatch_pending`、`reap_once`；
- `app/workers/handlers.py`：`TaskOutcome`、`ChunkOutcome`、默认模拟 handler；
- `app/workers/heartbeat.py`：`LeaseHeartbeat`；
- `app/workers/notify.py`：提交后唤醒发送与错误处理；
- `app/api/routes.py`：DB commit 后调用 notify；
- `app/config.py`：按需增加 Beat 间隔/worker 配置；
- `.github/workflows/ci.yml`：增加 Redis service；
- 复用所有既有 claim / lease / complete / fail / reaper / create_job_for_task / publish_once 函数；
- 不新增迁移；不新增第三方依赖（Celery / Redis 已在依赖中）；
- 不使用 Celery 业务重试；不把 Result Backend 当权威状态。

## 9. 验证命令

```powershell
python scripts/dev.py check
python -m pytest tests/test_worker_runtime.py -q
python -m pytest -m concurrency
```

本地运行：

```powershell
# Linux / CI 或 Windows 使用 --pool=solo
celery -A app.celery_app worker --loglevel=INFO
celery -A app.celery_app beat --loglevel=INFO
```

真实 Worker/Beat 冒烟（2026-12-29，临时库 + 本机 Redis）：

```text
wakeup True
task_status SUCCESS
job_status SUCCESS
published_at 2026-12-29 09:43:36
chunks 3 / 3
```

## 10. 已确认决策

1. **D1**：Celery + Redis 作为 Worker 执行层；MySQL 是调度权威。
2. **D2**：通用唤醒 + DB claim。
3. **D3**：M4-01 使用模拟 handler。
4. **D4**：Celery Beat 调度回收。
5. **D5**：`webhook` / job producer 的派发契约。

> M4-02 可观测性、M4-03 chaos/demo 不在本 Spec 范围。
