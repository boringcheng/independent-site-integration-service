# ADR-0007：Worker 运行时、续租与处理循环

- 状态：Proposed（待拍板）
- 日期：2026-12-19
- 相关里程碑：M4
- 关联 Spec：[M4-01 Worker 运行时](../specs/M4-01-worker-runtime/spec.md)
- 前置决策：[ADR-0001](0001-architecture.md)、[ADR-0003](0003-lease-fencing.md)、[ADR-0004](0004-chunk-barrier-publish.md)、[ADR-0006](0006-fastapi-webhook-endpoints.md)

## 背景

M2 已经实现任务领取/租约/回收，M3-01 实现作业/分片/Barrier/发布，M3-02 实现 Webhook 事件收据与入队，M3-03 实现 FastAPI 触点。

但目前还没有一个**真正执行任务和分片的进程**：

- `claim_one` 领取任务后，没人调用 handler；
- 任务创建作业后进入 `BLOCKED`，没人执行分片；
- 分片完成后没人推进 Barrier；
- 租约过期后需要有人调用回收；
- 没有一个可重复的“运行 → 失败 → 恢复”的演示入口。

M4-01 要补的是 **Worker 运行时**，不是新的业务规则。它应复用已有仓储函数，并通过数据库领取/租约保证多个 Worker 并行安全。

## 待拍板决策

### D1 Worker 的传输层

**推荐：DB 轮询，不引入 Celery / Redis 作为执行层。**

- Worker 循环直接调用 `claim_one` / `claim_chunk`；
- 没有任务时等待一个 poll interval（在事务外 sleep）；
- 多个 Worker 进程靠 MySQL 行锁 + `SKIP LOCKED` 竞争；
- Redis / Celery 以后可作为“加速触发”，但不承担顺序与状态。

备选：Worker 消费 Celery 队列。问题是任务状态仍在 MySQL，队列和状态可能不一致；对当前单机 demo 也增加部署复杂度。

### D2 Worker 的进程/循环模型

**推荐：单循环，先尝试领取一个 task，再尝试领取一个 chunk；可启动多个相同进程。**

```text
loop:
  claim task -> 有就处理 task
  else claim chunk -> 有就处理 chunk
  else sleep(poll_interval)
```

理由：

- task 和 chunk 使用同一套 DB 领取/租约机制；
- 一个进程即可跑通 demo；
- 多个进程并行时，数据库自动分配；
- 不把“task worker / chunk worker”拆成两种部署单元，减少演示复杂度。

备选：独立的 task worker 和 chunk worker。适合以后按负载拆分角色，但当前不是必需。

### D3 Handler 的实现方式

**推荐：M4-01 先使用确定性的模拟 handler，不接真实平台 API。**

- `webhook` 任务：读取事件收据，模拟处理；默认成功；
- 其他任务：视为 job producer，调用 `create_job_for_task`，把任务置为 `BLOCKED`；
- chunk：模拟处理分片，默认成功；
- 通过 monkeypatch / 注入 handler 覆盖失败、重试、UNCERTAIN 场景。

理由：

- 真实 Shopify / SHOPLINE 需要凭证、网络、限流，M4 不解决；
- M4 的重点是调度、租约、恢复、演示；
- 模拟 handler 可重复、无外网，适合 CI 和 chaos 演示。

备选：直接接真实 API。需要凭证与平台适配，超出当前里程碑。

### D4 续租与回收

**推荐：后台心跳续租 + 独立 reaper 循环。**

- 领取成功后启动心跳线程，每 `lease_seconds / 3` 调一次 `renew`；
- 心跳使用独立 Session，不在主事务中；
- handler 结束后停止心跳，再做 `complete` / `fail` / `mark_uncertain`；
- 回收由独立 reaper 循环调用 `reap_expired` 与 `reap_expired_chunks`；
- worker 崩溃不会带走 reaper，任务会被接管。

备选：不续租，靠长 TTL。实现简单，但长任务会被误判过期；无法展示续租语义。

### D5 任务类型派发契约

**推荐：**

| task_type | 处理方式 |
| --- | --- |
| `webhook` | 读取事件收据，模拟处理，完成后 `complete` |
| 其他 | 视为 job producer：payload 必须有 `total_items` / `chunk_size`，调用 `create_job_for_task`，任务进入 `BLOCKED` |
| 无法识别的 task_type / 非法 payload | 转 `FAILED`，写入明确 `last_error` |

chunk 的处理由 `claim_chunk` 返回的 `job_id` / `idx` / `payload` 驱动，默认模拟成功。

## 详细机制（推荐方案）

### 1. 一次运行

```text
run_once(engine):
  claim task -> commit
    有: 启动心跳 -> 执行 handler -> 停止心跳 -> 应用结果
  else claim chunk -> commit
    有: 启动心跳 -> 执行 chunk handler -> 停止心跳 -> complete/fail
  else: 无工作
```

### 2. 事务边界

- 领取函数：短事务，commit 后才执行 handler；
- handler：不持有数据库行锁，不开启长事务；
- 结果提交：新的短事务，`complete` / `fail` / `mark_uncertain` 仍然带 lease + epoch；
- 心跳：独立 Session 每次续租后 commit；
- 所有写操作仍受 Fencing 保护，不因为“Worker 是本地实现”而绕开。

### 3. 失败与重试

- handler 返回可重试失败：`fail(retryable=True)`；
- 永久失败 / 非法任务：`fail(retryable=False)`；
- 结果未知：`mark_uncertain`；
- chunk 可重试失败：`fail_chunk(retryable=True)`；
- 租约丢失：`LeaseLostError` 说明旧执行者已失去权利，Worker 不重试旧令牌。

### 4. 回收与进程退出

- `reap_once(engine)`：调用 `reap_expired` + `reap_expired_chunks`，各自短事务；
- reaper 循环与 worker 循环独立；
- Worker 捕获 `KeyboardInterrupt`，停止领取但让当前短事务完成；
- 不提供自动重启/进程管理（M4-03 用脚本演示）。

### 5. CLI（计划）

```powershell
python scripts/worker.py --once          # 处理一个 task 或 chunk
python scripts/worker.py --loop          # 常驻轮询
python scripts/worker.py --reap-once     # 回收一次
python scripts/worker.py --reap-loop     # 回收循环
```

可选参数：`--poll-interval`、`--worker-id`。

## 反例

- **两个 Worker 同时领取**：由 M2/M3-01 的行锁和唯一约束保证，Worker 层不额外做应用锁；
- **Worker 在 handler 中崩溃**：进程退出，心跳停止；租约到期，reaper 回收；下一个 Worker 接管；
- **Worker 领取后处理很久**：心跳续租，避免被误回收；
- **崩溃发生在 handler 外部调用之后、结果提交之前**：外部副作用可能重复；M4 只演示调度恢复，真实副作用幂等留到接入平台时处理；
- **任务创建作业后任务进入 BLOCKED**：Worker 不再对它调用 complete，避免与 lease 约束冲突；
- **旧 Worker 在租约被接管后醒来**：complete/fail 都带 lease_token + run_epoch，旧令牌会失败。

## 后果

- M4-01 后可以用多个进程演示“领取 → 执行 → 失败/回滚 → 接管”；
- 没有 Celery/Redis 执行层，部署简单，但需要自己实现轮询、重试、进程管理；
- Handler 是模拟的，不代表真实平台 API 联调；
- 心跳线程增加连接与并发复杂度，需要测试；
- 可观测性和 chaos 脚本分别留给 M4-02/M4-03。

## 仍需拍板

1. D1：DB 轮询（推荐）还是 Celery/Redis？
2. D2：单循环 + 多进程（推荐）还是拆 task/chunk 两种 Worker？
3. D3：先做模拟 handler（推荐）还是接真实平台 API？
4. D4：后台心跳续租 + 独立 reaper（推荐）还是长 TTL、不做心跳？
5. D5：`webhook` 与其他任务类型的派发契约，是否接受？
