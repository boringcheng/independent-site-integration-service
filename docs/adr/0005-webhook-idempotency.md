# ADR-0005：Webhook 幂等与事件入队

- 状态：Accepted
- 日期：2026-12-17（2026-12-18 拍板）
- 相关里程碑：M3
- 已确认：D1 最小收据表；D2 平台 ID 优先 + 正文哈希回退；D3 `task_type='webhook'` + `event_id` 引用；D4 幂等友好 HTTP 语义
- 关联 Spec：[M3-02 Webhook 幂等](../specs/M3-02-webhook-idempotency/spec.md)
- 前置决策：[ADR-0001](0001-architecture.md)、[ADR-0003](0003-lease-fencing.md)

## 背景

平台 Webhook 采用“至少一次”投递：网络重试、平台重发、消费者 ACK 丢失都会导致同一事件到达多次。如果每次到达都直接入队，会产生重复任务和重复副作用。

M3-02 需要解决的是：**在任务入队之前，把重复事件挡掉**，并且保留事件收据供审计。

约束：

- 同一事件只能产生一个队列任务；
- 查重必须由数据库唯一约束兜底，不能只靠应用层“先查再插”；
- 事件收据和任务创建在同一事务中，失败时平台可以安全重试；
- M3-02 只做数据层与服务函数；HTTP、签名校验、平台适配放在 M3-03。

## 待拍板决策

### D1 事件表结构

**推荐：最小收据表 `webhook_events`。**

字段：

- `id` BIGINT 主键；
- `shop_id` FK `shops.id`，`ON DELETE RESTRICT`；
- `platform` VARCHAR(32)，与 `shops.platform` 一致；
- `event_key` VARCHAR(128)，平台事件 ID 或正文哈希；
- `event_key_source` VARCHAR(16)：`header` / `body_hash`；
- `topic` VARCHAR(64)；
- `payload` JSON；
- `task_id` FK `shop_task_queue.id`，`ON DELETE SET NULL`；
- `received_at` DATETIME（naive UTC）。

约束/索引：

- `UNIQUE(shop_id, platform, event_key)`；
- `UNIQUE(task_id)`（一个事件最多对应一个任务，NULL 可重复）；
- `INDEX(shop_id, received_at)`；
- CHECK `platform IN ('shopify', 'shopline')`；
- CHECK `event_key_source IN ('header', 'body_hash')`。

不增加 `status` / `processed_at`：M3-02 只负责“收据 + 入队”，事件是否处理完成由任务状态表达；真实处理状态留到 M4 需要时再加。

备选：加 `status`、`processed_at`、`error` 的 inbox 状态机。更完整，但会把 M3-02 扩大到事件处理生命周期。

### D2 事件键的策略

**推荐：优先平台事件 ID，缺失时用正文哈希。**

- 如果平台提供事件 ID（例如 header）：`event_key = 事件 ID`，`event_key_source = 'header'`；
- 如果事件 ID 过长（>128）或不存在：`event_key = sha256(raw_body).hexdigest()`，`event_key_source = 'body_hash'`；
- 唯一约束包含 `shop_id` 与 `platform`：不同店铺或不同平台的相同 key 不互相影响；
- 正文哈希回退的代价：如果平台对“完全相同的正文”发送了两个不同事件，会被误判为重复。M3 接受这个代价，并在 Spec 中写明。

备选：只用正文哈希。实现简单，但会忽略平台提供的事件 ID，遇到正文相同但事件不同的场景更容易误判。

### D3 事件到任务的契约

**推荐：`task_type = 'webhook'`，任务 payload 只放引用。**

```json
{
  "event_id": 123,
  "topic": "products/update",
  "platform": "shopline"
}
```

原始 payload 保存在 `webhook_events.payload`，任务只保存事件 ID。Worker 处理时通过 `event_id` 读取事件，再按 `topic` 分发。

理由：

- 避免大 payload 在事件表和任务表重复存储；
- 任务行保持轻量，便于队列扫描；
- 事件收据是唯一事实源。

备选：`task_type = topic`，任务 payload 直接保存完整事件。Worker 取任务即可处理，但会重复存储 payload，任务表膨胀。

### D4 重复事件与未知店铺的 HTTP 语义

**推荐（M3-03 实现）：**

- 新事件或重复事件都返回 `200`，响应体带 `duplicate: true/false` 和 `task_id`；
- 重复事件不创建新任务；
- 未知店铺返回 `404`，不创建事件/任务；
- 店铺平台与请求平台不一致返回 `400`；
- 签名校验失败返回 `401`，不进入事件表。

用 `200` 而不是 `409`：平台通常会对非 2xx 重试，重复事件返回 `409` 会触发无意义的重试循环。

### D5 Webhook 签名校验

**推荐（M3-03 实现）：**

- 使用 `settings.webhook_secret` 做 HMAC-SHA256；
- 对原始请求体计算，使用常量时间比较；
- 平台 header 适配放在 M3-03 的适配层，不污染 M3-02 的服务函数；
- 未签名请求不进入事件表。

Shopify 与 SHOPLINE 的 header 名称和签名算法需要按平台确认；M3-03 再定具体映射。若平台算法不是通用 HMAC-SHA256，则在该切片补充 ADR。

## 幂等流程（推荐方案）

在一个事务内：

1. 校验 `shop_id` 存在，`platform` 与店铺平台一致；
2. 校验 `event_key`、`event_key_source`、`topic`、`payload`；
3. 尝试插入 `webhook_events`（使用 savepoint 捕获 `IntegrityError`）；
4. 如果唯一键冲突：查询已有事件，返回 `(event, duplicate=True)`，不创建任务；
5. 如果是新事件：调用 `enqueue` 创建任务，写 `event.task_id`，返回 `(event, task, duplicate=False)`；
6. 任何一步失败都回滚整个事务，事件和任务都不落库，平台重试是安全的。

并发重复到达时，唯一索引是最后一道防线；第二个事务在 savepoint 回滚后查询已提交的事件，返回已有任务。

## 反例

- **同一事件并发到达两次**：唯一索引保证只插入一行；只有一个事务创建任务。
- **事件插入成功、任务创建失败**：同一事务回滚，事件不保留，平台重试可重新入队。
- **重复事件在任务完成后到达**：事件仍存在，返回已有事件和 `task_id`，不创建新任务。
- **任务被归档删除**：`task_id` 变为 NULL，事件仍保留，重复事件不会再次入队。
- **未知店铺/平台不匹配**：在插入前拒绝，不留下脏事件。
- **正文完全相同但事件 ID 不同**：优先使用事件 ID，不会误判；只有缺少事件 ID 时才有哈希碰撞风险。

## 后果

- 新增一张事件表与唯一约束，换来确定性的去重；
- 任务 payload 只存引用，Worker 需要读取事件表；这是 M3-02 到 M4 的耦合点；
- 事件表需要保留策略，避免无限增长；M3 不做清理，M4 再定归档；
- 真实 HTTP、签名、平台 header 映射留到 M3-03；
- 外部副作用的 exactly-once 仍由 M4 的幂等键/对账处理。

## 仍需拍板

1. D1：最小收据表（推荐）还是加 `status`/`processed_at` 的 inbox 状态机？
2. D2：事件键用“平台 ID 优先 + 正文哈希回退”（推荐），还是只用正文哈希？
3. D3：任务用 `task_type='webhook'` + `event_id` 引用（推荐），还是 `task_type=topic` + 完整 payload？
4. D4：重复事件返回 `200 + duplicate`（推荐），未知店铺 `404`，平台不匹配 `400`，是否接受？
