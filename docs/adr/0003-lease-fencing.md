# ADR-0003：店铺任务的领取、租约与 Fencing

- 状态：Accepted
- 日期：2026-12-16
- 相关里程碑：M2
- 关联 Spec：[M2-01 领取与租约](../specs/M2-01-claim-lease/spec.md)
- 前置决策：[ADR-0001](0001-architecture.md)、[ADR-0002](0002-testing.md)

## 背景

`shop_task_queue` 已有任务状态、`lease_token`、`run_epoch`、`lease_expires_at` 等字段，但 M1 只实现了入队和查询。M2 需要把字段变成真正的执行权：

- 两个 Worker 同时领取同一店铺的任务时，只能有一个成功；
- Worker 崩溃后，过期的执行权必须能被回收；
- 被接管后的旧 Worker 即使恢复，也不能覆盖新执行者的结果；
- 分片作业和后续 Worker 运行时都要复用这套语义。

## 决策

### 1. 一次只领取一个任务

`claim_one` 每次只返回一个可执行任务；需要更多任务时由 Worker 循环调用。

不采用批量领取，因为租约从领取时开始计时，批量领取会让尚未开始执行的任务提前消耗租约。

### 2. 严格队首语义

同店任务按自增 `id` 排队。一个任务只有在以下条件同时满足时才能被领取：

- `status IN ('PENDING', 'RETRY_WAIT')`；
- `available_at <= now`；
- `attempts < max_attempts`；
- 同店不存在 `id` 更小且状态不是 `SUCCESS` / `FAILED` 的任务。

这意味着：

- `PENDING`、`RUNNING`、`RETRY_WAIT`、`BLOCKED`、`UNCERTAIN` 都会挡住同店后面的任务；
- 首任务处于退避期时，整个店铺要等它到期；
- `BLOCKED` / `UNCERTAIN` 的流转由后续里程碑实现，但 M2 的领取谓词现在就把它们当作阻塞。

候选 SQL 的形态：

```sql
SELECT t.*
FROM shop_task_queue t
WHERE t.status IN ('PENDING', 'RETRY_WAIT')
  AND t.available_at <= :now
  AND t.attempts < t.max_attempts
  AND NOT EXISTS (
      SELECT 1
      FROM shop_task_queue b
      WHERE b.shop_id = t.shop_id
        AND b.id < t.id
        AND b.status NOT IN ('SUCCESS', 'FAILED')
  )
ORDER BY t.id
LIMIT 1
FOR UPDATE OF t SKIP LOCKED
```

然后执行条件更新：只有任务仍处于可领取状态且 `id` 未变化时才写入 `RUNNING`。`SKIP LOCKED` 负责跨 Worker 的并行，`uq_running_shop` 兜底同店单 `RUNNING`。

不使用“锁 `shops` 主表”的方案：领取是高频路径，锁店铺主数据会把调度与店铺资料写入耦合在一起，ADR-0001 已拒绝该方向。

### 3. 租约、epoch 与 attempts

领取成功时，在同一条 UPDATE 中写入：

- `status = RUNNING`；
- `lease_token = secrets.token_hex(16)`；
- `lease_expires_at = now + settings.lease_seconds`；
- `run_epoch = run_epoch + 1`；
- `attempts = attempts + 1`。

`attempts` 在领取时递增，而不是失败时递增：Worker 领取后崩溃也应消耗一次尝试机会，否则无限崩溃不会被 `max_attempts` 限制。

`run_epoch` 每次领取单调递增，用作 Fencing 的版本号；`lease_token` 是随机值，二者缺一不可。

### 4. Fencing 写入规则

`renew`、`complete`、`fail`、`mark_uncertain` 都必须带：

```text
task_id + lease_token + run_epoch
```

并且要求当前状态为 `RUNNING`。条件不匹配时：

- 不静默成功；
- 抛出 `LeaseLostError`；
- 不改任务状态。

两个例外需要明确：

- `renew` 要求租约尚未过期（`lease_expires_at > now`），过期后不能续期；
- `complete` / `fail` / `mark_uncertain` 只要令牌、epoch、状态仍匹配就允许提交，即使租约刚刚过期但尚未被回收。这样处理的是“租约到期不等于执行权立即被抢走”；一旦被回收或被新 Worker 接管，`run_epoch` 变化，旧写入自动失败。

### 5. 失败与重试语义

`fail(..., retryable=...)`：

- `retryable=True` 且 `attempts < max_attempts` → `RETRY_WAIT`；
- `retryable=True` 且 `attempts >= max_attempts` → `FAILED`；
- `retryable=False` → `FAILED`。

`RETRY_WAIT` 的 `available_at` 使用指数退避：

```text
delay = min(retry_base_seconds * 2^(attempts - 1), retry_max_seconds)
```

默认 `retry_base_seconds=30`、`retry_max_seconds=600`，放在 `app.config.Settings` 中。

`UNCERTAIN` 使用单独的 `mark_uncertain`，用于“外部副作用是否成功未知”的情况；它不自动重试，等待对账或人工处理。租约和 Fencing 不能解决 exactly-once，这一点在 ADR-0001 和 PRD 中已经明确。

### 6. 过期回收

`reap_expired` 只处理：

```text
status = RUNNING
AND lease_expires_at < now - settings.lease_grace_seconds
```

回收时：

- `attempts >= max_attempts` → `FAILED`；
- 否则 → `RETRY_WAIT`，按上述退避计算 `available_at`；
- 清空 `lease_token` / `lease_expires_at`；
- 写入 `last_error`；
- 不修改 `run_epoch`（下一次领取才递增）。

回收与正常提交竞争时，由行锁和条件更新保证只有一个生效；回收本身必须幂等，重复执行不会重复计数。

不处理 `BLOCKED` / 终态 / 未过期租约。

### 7. 时间与事务

- 统一使用 `app.utils.utcnow()` 的 naive UTC；SQL 接收 `:now` 参数，不在 SQL 中调用 `NOW()` / `UTC_TIMESTAMP()`；
- 领取在一个短事务中完成并提交，之后才执行任务；
- 持有事务/行锁时不发 HTTP、不 `sleep`；
- M2 的写入只涉及 `shop_task_queue`，不引入跨表锁顺序问题。

### 8. 数据库约束与索引

M2 迁移增加：

- 索引 `(status, lease_expires_at)`，服务回收扫描；
- CHECK：`RUNNING` 必须有 `lease_token`、`lease_expires_at`，且 `run_epoch > 0`；
- CHECK：非 `RUNNING` 必须没有租约字段；
- CHECK：`0 <= attempts <= max_attempts`；
- CHECK：`max_attempts > 0`、`run_epoch >= 0`。

这些是数据库层的底线，应用层仍保留显式校验。

## 为什么不选其它方案

| 方案 | 不选的原因 |
| --- | --- |
| 应用层 `task.attempts += 1` / `finished_chunks += 1` | 读-改-写存在丢失更新 |
| Redis 分布式锁 | 锁与任务状态分离，崩溃后无法用同一份数据恢复和审计 |
| 只锁 `shops` 行 | 领取高频，和店铺主数据写入耦合 |
| 只查 `status` 不检查队首 | 后面的任务可能越过前面的 `PENDING` / `BLOCKED` |
| 批量领取 | 未执行的任务提前消耗租约 |
| 只校验 `lease_token` | 令牌轮换通常够用，但缺少单调的轮次审计；与任务表的 `run_epoch` 不一致 |

## 后果

正面：

- 同店串行、跨店并行由数据库约束和领取 SQL 共同保证；
- 崩溃后可回收，旧执行者写入会被 Fencing 拒绝；
- 任务状态、租约、尝试次数同在一行，便于排查和审计。

代价：

- 严格队首会让退避中的任务占住店铺队列，这是产品上接受的行为；
- 回收依赖 `lease_grace_seconds`，长任务必须续租；
- 领取和提交需要短事务；Worker 必须在提交后再执行外部调用；
- 不会自动解决外部 API 的 exactly-once 问题，仍需幂等键和对账。

## 后续

- M3：实现 `BLOCKED` 流转与分片 Barrier/Publish，Chunk 也复用租约 + Fencing 语义；
- M4：Worker 运行时、续租循环、指标与 chaos 演示；
- 如果未来需要跨库扩展，本 ADR 的队首语义需要重新评估。
