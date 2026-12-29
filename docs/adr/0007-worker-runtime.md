# ADR-0007：Celery Worker 运行时与 MySQL 调度权威

- 状态：Accepted
- 日期：2026-12-19（2026-12-20 按 Celery 执行层修正，2026-12-29 拍板）
- 相关里程碑：M4
- 关联 Spec：[M4-01 Celery Worker 运行时](../specs/M4-01-worker-runtime/spec.md)
- 前置决策：[ADR-0001](0001-architecture.md)、[ADR-0003](0003-lease-fencing.md)、[ADR-0004](0004-chunk-barrier-publish.md)、[ADR-0005](0005-webhook-idempotency.md)、[ADR-0006](0006-fastapi-webhook-endpoints.md)
- 已确认：Celery 是 Worker 执行框架；MySQL 继续是唯一事实源、顺序、租约和 Fencing 的权威源
- 已确认细节：D2 通用唤醒 + DB claim；D3 模拟 handler；D4 Celery Beat 调度回收；D5 `webhook`/job producer 契约

## 背景

M1–M3 已经建立了：

- 店铺级任务队列 `shop_task_queue`；
- 任务领取、租约、续租、Fencing 与回收；
- 作业 `sync_jobs`、分片 `sync_job_chunks`、Barrier 与一次性发布；
- Webhook 事件收据与幂等入队；
- FastAPI 接入层。

这些数据结构的核心目的不是“自己实现一个队列”，而是为异步执行提供：

- 同店严格顺序；
- 唯一执行权；
- 崩溃恢复；
- 可审计状态；
- 平台幂等。

Celery 是项目既定的 Worker 执行框架。**Celery 负责执行与投递，MySQL 负责业务状态与调度权威。** 之前的 M4-01 草案建议用自研 DB 轮询 Worker，这不符合 Celery 执行层的既定方向；本 ADR 将其纠正。

关键认知：

> Celery 不知道某个任务是否符合业务条件；它只负责把任务函数交给 Worker 执行。Worker 必须在执行前向 MySQL 申请执行权。

## 决策

### D1 执行层：Celery + Redis broker

- Celery 作为 Worker 执行框架；
- Redis 作为 broker；
- 不把 Celery Result Backend 作为业务状态源；
- MySQL 保持唯一事实源；
- Worker 不在空闲时持续轮询数据库，而是由 Celery 消息触发。

### D2 Worker 入口：通用唤醒 + DB claim

推荐使用 **通用唤醒任务**：

```text
worker_run_once()
  -> run_once(engine)
  -> claim_one() 或 claim_chunk()
  -> 领取成功才执行 handler
```

- Celery 消息是“唤醒”，不是业务任务的完整载体；
- 生产者提交数据库事务后发布唤醒；
- 即使唤醒丢失，Celery Beat 的 `dispatch_pending` 也能扫描数据库补偿；
- 即使唤醒重复，MySQL claim/lease 也只会让一个 Worker 拿到执行权；
- 任务/分片 ID、租约、状态、重试次数始终以 MySQL 为准。

推荐 `worker_run_once` 每次只处理一个 task 或一个 chunk。Celery 的多个 Worker/并发槽位负责并行；待处理工作的补齐由后续唤醒、Beat dispatcher 和数据库状态完成。

备选：每个业务任务对应一条 Celery 消息，消息携带 DB `task_id`。这会引入“消息顺序、重复投递、任务尚未就绪、同店阻塞”等复杂情况，而且 DB 仍然要做执行权判断；当前不采用。

### D3 Handler：M4-01 使用模拟实现

- `webhook` 任务：读取事件收据，模拟处理并完成；
- 其他 task_type：视为 job producer，调用 `create_job_for_task`，任务进入 `BLOCKED`；
- chunk：模拟执行并调用 `complete_chunk` / `fail_chunk`；作业进入 `SUCCESS` 后调用 `publish_once`；
- 通过注入/替换 handler 测试重试、永久失败、UNCERTAIN；
- 不接入真实 Shopify / SHOPLINE API，不访问外网。

### D4 续租与回收

- 领取成功后，Worker 启动后台心跳线程；
- 心跳使用独立 Session，每 `lease_seconds / 3` 续租；
- 心跳不属于 Celery 的 `task_acks_late` 机制，它只是保持 MySQL 执行权；
- 回收由 Celery Beat 定时调度的 `reap_once` 任务执行，调用既有 `reap_expired` 和 `reap_expired_chunks`；
- 不另起独立 reaper 进程（M4-01 先由 Celery Beat 管理；后续可按规模拆分）。

### D5 任务类型派发契约

| task_type | 处理方式 |
| --- | --- |
| `webhook` | 读取 `webhook_events` 事件收据，模拟处理，成功后完成 |
| 其他 | job producer：payload 必须有 `total_items` / `chunk_size`，调用 `create_job_for_task`，任务进入 `BLOCKED` |
| 无法识别 / 非法 payload | 任务 `FAILED`，写入明确 `last_error` |

chunk 由 `claim_chunk` 返回的 `job_id` / `idx` / `payload` 驱动，不依赖 task_type。

### D6 可靠性语义

- Celery 消息是 at-least-once：可能重复，也可能在故障时丢失；
- MySQL 的 claim + lease + epoch 是执行权权威；
- Celery 的 `acks_late`、visibility timeout、重投只影响消息层，不替代 MySQL lease；
- 业务重试由 MySQL `attempts` / `available_at` / reaper 决定，不启用 Celery 的业务自动重试；
- 外部副作用仍需要业务幂等；Celery 不提供 exactly-once；
- Celery 结果后台不保存业务状态，`task_ignore_result=True`；
- 生产者发送唤醒失败不影响数据库任务存在，由 Beat 补偿。

### D7 事务与触发时机

- 数据库事务提交后才发送唤醒；
- 发送唤醒失败只记录日志，不回滚已提交的任务；
- 发送过早、发送重复、发送丢失，都不能改变 DB 的权威状态；
- 本阶段不引入 Outbox 表；Beat 的定期补偿足以覆盖丢失的唤醒。后续如果要更严格的事务性调度，再增加 Outbox。

## 处理流程

```text
API / Webhook / CLI
  -> 写 MySQL（任务/事件/作业状态）
  -> commit
  -> 发布 Celery 唤醒（尽力而为）
  -> 返回

Celery Worker
  -> 收到唤醒
  -> worker_run_once()
  -> claim_one / claim_chunk（MySQL）
  -> 启动心跳
  -> handler
  -> 停止心跳
  -> complete / fail / mark_uncertain / complete_chunk / fail_chunk
  -> job SUCCESS 时 publish_once

Celery Beat
  -> dispatch_pending：扫描 MySQL，为待处理工作补发唤醒
  -> reap_once：调用既有过期租约回收
```

Celery Beat 的 `dispatch_pending` 是**补偿性扫描**，不是 Worker 的空闲轮询。即使 Redis 丢消息，数据库中的任务还在，下一轮扫描会重新唤醒 Worker。

## 反例

- **两个 Worker 收到同一唤醒**：MySQL 领取函数只让一个获得执行权；
- **唤醒丢失**：数据库任务仍在；Beat `dispatch_pending` 补偿；
- **Worker 崩溃**：消息可能重投；MySQL 租约到期后由 reaper 回收，其他 Worker 接管；
- **Worker 在外部 API 调用后、结果提交前崩溃**：外部副作用可能重复；需要业务幂等/对账，M4-01 不解决真实 API；
- **Celery 重投与 MySQL 重试同时发生**：MySQL attempts/lease 是唯一业务重试依据；重复唤醒只是额外 claim 尝试；
- **Beat 未运行**：任务不会因消息丢失而被补偿；数据库状态仍正确，但需要运维保证 Beat 可用；
- **Redis 不可用**：数据库任务仍会保留；唤醒发送失败；Redis 恢复后 Beat 或生产者会继续触发；
- **任务创建 job 后进入 BLOCKED**：Worker 不调用 `complete`，由 chunk 执行与 Barrier 推进；
- **提交前发唤醒**：消息可能到达但 DB 任务尚不可见；Worker claim 返回空是安全行为。

## 后果

- M4-01 之后，Celery 真正承担 Worker 执行、投递、Beat 定时和后续监控生态；
- MySQL 继续负责顺序、租约、Fencing、幂等和审计；
- 需要 Redis 作为 broker，CI 和本地环境都要可用；
- 增加 Redis/Celery 基础设施、Beat 运维和分布式排障复杂度；
- Celery 与 MySQL 之间的边界必须持续保持：**Celery 不决定业务状态，MySQL 不替代消息投递**；
- M4-02 可以接入 Celery/Flower 监控与结构化日志；
- M4-03 用杀掉 Worker、等待租约过期、重新接管演示恢复。

## 已确认细节

1. D2：通用唤醒 + DB claim；
2. D3：M4-01 使用模拟 handler；
3. D4：Celery Beat 调度回收；
4. D5：`webhook` / job producer 的派发契约。
