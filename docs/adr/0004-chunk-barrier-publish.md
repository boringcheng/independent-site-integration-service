# ADR-0004：分片执行、Barrier 与一次性发布

- 状态：Accepted
- 日期：2026-12-16（2026-12-17 拍板）
- 相关里程碑：M3
- 已确认：D1 wait-all + `failed_chunks`；D2 任务直接 `FAILED`；D3 数据库层发布门闩；D4 `job_type = task.task_type`
- 关联 Spec：[M3-01 分片、Barrier 与发布](../specs/M3-01-chunk-barrier-publish/spec.md)
- 前置决策：[ADR-0001](0001-architecture.md)、[ADR-0003](0003-lease-fencing.md)

## 背景

M1 已经建立 `sync_jobs` / `sync_job_chunks`，M2 已经建立任务领取、租约与 Fencing。M3 要把“一个任务创建一个作业、多个 Worker 并行执行分片、全部分片完成后只发布一次”跑通。

当前模型还缺几块：

- Chunk 只有 `lease_token` / `lease_expires_at`，没有 `run_epoch` 与 `max_attempts`；
- Job 只有 `finished_chunks`，没有失败分片计数，无法表达“全部终态但存在失败”；
- Job 没有“发布”标记；
- `sync_jobs.queue_id` 没有唯一约束，无法保证一个任务只创建一个作业；
- 任务从 `RUNNING` 到 `BLOCKED`、以及作业终态回到任务终态的路径还没有定义。

## 待拍板决策

### D1 分片失败策略

**推荐：wait-all + `failed_chunks` 计数。**

每个分片进入终态时：

- `SUCCESS` → `finished_chunks + 1`；
- `FAILED`（永久失败或重试耗尽）→ `failed_chunks + 1`。

当 `finished_chunks + failed_chunks == total_chunks` 时，作业进入终态：

- `failed_chunks == 0` → `SUCCESS`；
- `failed_chunks > 0` → `FAILED`。

推荐理由：

- 任务的 `BLOCKED` 状态一直持有店铺队列，直到所有分片终态，保证“同店串行”在作业层也成立；
- 不会出现任务已释放、但旧作业分片仍在跑的窗口；
- 进度可准确表达为“成功数 / 失败数 / 总数”。

备选：**fail-fast**。第一个分片永久失败就立刻把作业标 `FAILED`，并批量取消其余分片。实现更简单，但需要额外处理运行中分片的取消与迟到提交，任务何时释放也要另定。

### D2 作业失败后任务进入什么状态

**推荐：任务直接 `FAILED`。**

分片已经各自重试并在 `max_attempts` 后失败，说明整个作业无法完成；任务再自动重试会创建新作业并重复消耗大量工作。需要重试时由上层重新入队一个新任务。

备选：任务进入 `RETRY_WAIT`，重试整个作业。需要额外的作业重试策略和幂等键，M3 不建议。

### D3 “发布”在 M3 的边界

**推荐：M3 只做数据库层的发布门闩。**

- `sync_jobs` 增加 `published_at`；
- 作业进入 `SUCCESS` 后，`publish_once` 用条件更新：

```sql
UPDATE sync_jobs
SET published_at = :now
WHERE id = :job_id
  AND status = 'SUCCESS'
  AND published_at IS NULL;
```

- 只有影响行数为 1 的调用者获得“发布权”；
- M3 不调用真实平台 API，发布动作由测试替身/回调验证；
- 真正的外部副作用、outbox、幂等键和重试留到 M4，ADR 会另行记录。

备选：M3 直接建 publish outbox 表。更接近生产，但会把 M3 扩成第二套领取/租约系统，超出当前最小范围。

### D4 任务到作业的契约

**推荐：`job_type = task.task_type`，payload 提供分片参数。**

- 任务 `payload` 包含 `total_items`、`chunk_size`；
- 创建作业的仓储/服务函数校验这两个字段；
- `sync_jobs.payload` 保存任务的 payload；
- `sync_jobs.queue_id` 加唯一约束，保证“一任务一作业”。

备选：在任务 payload 里再放一个 `job_type`。灵活但容易出现任务类型与作业类型两套命名。

### D5 Chunk 是否也需要 `run_epoch`

**推荐：需要。**

Chunk 与 Task 使用同一套 Fencing 语义：

- 领取时 `run_epoch + 1`；
- `renew` / `complete` / `fail` 都校验 `lease_token + run_epoch`；
- 同时补 `max_attempts`，避免分片无限重试。

## 详细机制（推荐方案）

### 1. 任务创建作业

在一个短事务内：

1. 校验任务仍为 `RUNNING`，且 `lease_token`、`run_epoch` 匹配；
2. 创建 `SyncJob` 与 N 个 `SyncJobChunk`；
3. 把任务置为 `BLOCKED`，清空 `lease_token` / `lease_expires_at`。

任一步失败整体回滚，任务仍然 `RUNNING`，由 Worker 走 `fail` 或重试。

### 2. 分片领取

- 只领取 `sync_jobs.status = 'RUNNING'` 的作业下的分片；
- 分片条件：`status IN (PENDING, RETRY_WAIT)`、`available_at <= now`、`attempts < max_attempts`；
- 不同分片可以并行，不要求作业内队首；
- `ORDER BY id LIMIT 1 FOR UPDATE OF chunk SKIP LOCKED`；
- 领取时写 `RUNNING`、租约、`run_epoch + 1`、`attempts + 1`；
- **实现注意**：不要把 `EXISTS (SELECT ... FROM sync_jobs ...)` 放进同一条 `FOR UPDATE ... SKIP LOCKED` 语句。MySQL 8.4 在 `EXISTS` + 范围索引 + `LIMIT` 下会扩大锁范围，第二个 Worker 的 `SKIP LOCKED` 可能拿不到下一行（CI 的并发用例曾因此偶发只领到一个分片）。实现改为先用不带 job 子查询的语句锁一个分片，再用普通读校验 job 状态；`BLOCKED`/终态作业不会被领取。

### 3. Barrier

- 分片 `SUCCESS` 条件更新成功后，`finished_chunks + 1`；
- 分片永久 `FAILED`（或回收时达到上限）条件更新成功后，`failed_chunks + 1`；
- 每次计数后尝试推进作业：
  - 仅当 `finished_chunks + failed_chunks == total_chunks` 且 `status = 'RUNNING'`；
  - 全部成功则 `SUCCESS`，否则 `FAILED`，写 `finished_at`；
- 同一个事务内更新任务：
  - 若 `queue_id` 存在且任务为 `BLOCKED`，置为 `SUCCESS` 或 `FAILED`。

### 4. 发布

- 只有作业 `SUCCESS` 才允许 `publish_once`；
- 条件更新 `published_at`，返回是否获得发布权；
- 重复调用返回 `False`。

### 5. 失败与重试

- 分片领取时 `attempts + 1`；
- 可重试且未达上限 → `RETRY_WAIT` + 指数退避；
- 永久失败或达到上限 → `FAILED`，并计入 `failed_chunks`；
- 过期回收：未达上限 → `RETRY_WAIT`；达到上限 → `FAILED` 并计数；
- 分片没有 `UNCERTAIN` 状态；真实外部 API 的“结果未知”留到 M4 处理（M3 不调用真实 API）。

## Schema 变更（推荐方案）

- `sync_jobs`
  - `failed_chunks` int default 0 not null；
  - `published_at` datetime null；
  - `total_chunks > 0` CHECK；
  - `finished_chunks + failed_chunks <= total_chunks` CHECK；
  - `queue_id` 唯一约束 `uq_jobs_queue`（NULL 允许多个）。
- `sync_job_chunks`
  - `run_epoch` bigint default 0 not null；
  - `max_attempts` int default 3 not null；
  - `RUNNING` 必须有租约且 `run_epoch > 0`；非 `RUNNING` 不允许残留租约；
  - `0 <= attempts <= max_attempts`、`max_attempts > 0`、`run_epoch >= 0` CHECK；
  - 索引 `(status, available_at, id)`、`(status, lease_expires_at)`。

## 反例与并发

- **两个分片同时完成**：计数与作业终态更新由 `UPDATE` 行锁串行化；只有最后一个把作业推进到终态，`publish_once` 也只会有一次返回 `True`。
- **分片成功与失败并发**：计数互斥；最终结果由 `failed_chunks` 是否为 0 决定。
- **重复完成**：分片状态已不是 `RUNNING`，条件更新影响 0 行，抛 `LeaseLostError`，不重复计数。
- **旧 Worker 晚到**：token/epoch 不匹配，不能推进分片或计数。
- **作业失败但任务提前释放**：wait-all 方案不会出现；任务保持 `BLOCKED` 直到所有分片终态。
- **发布重复**：`published_at` 条件更新保证数据库层只有一个发布者；外部副作用仍需 M4 的幂等键/outbox。

## 后果

- 作业失败后，其他分片仍会执行完；这是 wait-all 的代价，换来任务不会提前释放店铺。
- 多一个 `failed_chunks` 列和若干 CHECK/索引，但表达更完整。
- M3 的发布只是数据库门闩，不是真正的端到端 exactly-once；文档和简历口径必须保持一致。
- M4 要在真实 API 接入时补 `UNCERTAIN`、outbox 与幂等键。

## 仍需拍板

1. D1 采用 wait-all + `failed_chunks`，还是 fail-fast + 取消其余分片？
2. D2 作业失败后任务直接 `FAILED`，还是 `RETRY_WAIT` 重试整个作业？
3. D3 M3 发布只做数据库门闩，还是现在引入 outbox？
4. D4 `job_type = task.task_type` + payload 传 `total_items`/`chunk_size`，是否接受？
