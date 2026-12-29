# ADR-0008：可观测性、结构化日志与 Celery 监控

- 状态：Proposed（待拍板）
- 日期：2026-12-29
- 相关里程碑：M4
- 关联 Spec：[M4-02 可观测性](../specs/M4-02-observability/spec.md)
- 前置决策：[ADR-0001](0001-architecture.md)、[ADR-0007](0007-worker-runtime.md)

## 背景

M4-01 已经让 Worker、Celery Beat、心跳续租和模拟 handler 跑通。现在可以执行任务，但可观测性还不完整：

- `app/workers/*` 使用标准 `logging` 的 `extra` 字段，但没有统一 JSON formatter；
- API 还没有请求级 correlation ID 和统一的访问日志；
- 没有 `/metrics`，系统只能通过 SQL 或管理 API 手动查询状态；
- Celery 的 Worker/任务执行没有专门的监控入口；
- `platform_request_logs` 在 PRD 中只有设计说明，尚未建表。

PRD 的约束：

- PR-011：结构化日志与关键指标；日志含 `shop_id` / `task_id` / `run_epoch`；指标可区分成功/失败/重试；
- NFR-005：关键路径日志结构化，错误可定位到具体阶段；
- G5：可审计、可排障。

M4-02 只增加**观察能力**，不改变任务、分片、租约和 Celery 执行语义。

## 待拍板决策

### D1 日志格式与请求关联

**推荐：应用日志统一 JSON + 请求 correlation ID。**

- `app.*` logger 输出 JSON 到 stdout；
- FastAPI 增加 middleware：
  - 读取请求头 `X-Request-ID`，缺失/不合法时生成；
  - 写入响应头 `X-Request-ID`；
  - 在 `contextvars` 中保存 request ID，日志 formatter 自动附带；
  - 记录 request method/path/status/duration，不记录 body、authorization、API key、webhook secret；
- Worker 日志沿用并补齐：
  - `worker_id`、`task_id` / `chunk_id`、`job_id`、`shop_id`、`run_epoch`、`status`、`error`；
  - Celery 自动日志仍由 Celery 自己打印；应用关键路径日志统一 JSON；
- 使用标准库实现，不新增日志依赖；
- 日志字段采取白名单/敏感字段过滤，禁止 payload、lease token、密钥。

备选：

- 本地文本、生产 JSON：更易读，但本地和 CI 行为不一致；
- 引入 `structlog`：模板化更好，但需要新依赖和额外配置，当前不必要。

### D2 指标：Prometheus `/metrics`

**推荐：DB 派生的 Prometheus 指标，使用 `prometheus-client`。**

- 新增 `GET /metrics`，使用 `prometheus-client` 输出 Prometheus 文本；
- 指标来自 MySQL 当前状态（而不是只在某个 API/Worker 进程内存中累计）：
  - 任务按状态计数；
  - 可领取任务数/分片数；
  - 作业按状态计数；
  - 分片按状态计数；
  - Webhook 事件计数；
- 标签保持低基数：只按 `status` 等，不使用 `shop_id` / `task_id` 作为标签；
- `/metrics` 与健康检查不同，建议要求 `X-API-Key`（Prometheus 可通过 `http_headers` 提供）；
- 不引入 OpenTelemetry SDK/Collector；
- 不在每个 Celery Worker 内另起 HTTP 指标服务器；Celery 运行态交给 D3。

备选：

- 不用依赖，手写 Prometheus 文本：依赖更少，但自行维护格式；
- 进程内累计的 Prometheus counter：无法自然覆盖多个 Worker 进程，除非额外部署/导出；
- 完全不做指标，只依赖 Flower + SQL：不满足 PR-011 的关键指标要求。

代价：

- 每次 scrape 会查询 MySQL，需要索引可支持；
- 这是“当前状态 gauge”，不是历史速率/延迟直方图；
- 新依赖 `prometheus-client` 必须说明用途并更新 `requirements*.txt`。

### D3 Celery 监控：Flower

**推荐：提供可选的本地 Flower 监控。**

- 新增 `flower` 依赖（如果确认采用）；
- 仅在本地或运维内网运行，默认绑定 `127.0.0.1`；
- 使用 basic auth 或反向代理保护，不把 Flower 暴露到公网；
- 独立启动命令：

```powershell
celery -A app.celery_app flower --address=127.0.0.1 --port=5555 --basic_auth=...
```

- Flower 只用于观察 Celery 运行态，不作为业务状态权威源；
- 不把 Flower 嵌入 FastAPI 应用。

备选：不引入 Flower，只保留 Celery 日志和数据库指标。实现更少，但看不到集中化的 Worker/任务执行视图。

### D4 审计数据面：按店铺查询 API vs `platform_request_logs`

**推荐：新增只读的按店铺查询 API，暂缓 `platform_request_logs` 表。**

- 新增管理 API（API Key）：
  - `GET /shops/{shop_id}/tasks`：按状态/分页查询任务摘要；
  - `GET /shops/{shop_id}/jobs`：按状态/分页查询作业摘要；
  - `GET /shops/{shop_id}/webhook-events`：按时间倒序查询事件收据摘要；
- 只读，不新增表、不新增迁移；
- 复用已有索引：任务 `(shop_id, status, id)`、作业 `(shop_id, status)`、事件 `(shop_id, received_at)`；
- `platform_request_logs` 留到真实平台 API 接入、保留策略和审计需求明确后再做；
- 请求访问审计先通过结构化访问日志完成，不保存原始请求体。

备选：

- 现在新增 `platform_request_logs` 表：审计更持久，但需要设计无外键、保留、脱敏和迁移策略，扩大 M4-02 范围；
- 只保留现有按 ID 查询：最省代码，但 PR-009 的“按店铺查询”仍不完整。

## 建议实现机制

### 1. 日志

- `app/observability/logging.py`：
  - `JsonFormatter`；
  - `configure_logging()`；
  - 请求上下文 `request_id`；
  - 敏感字段过滤；
- FastAPI middleware 在请求结束时记录访问日志；异常路径也带 `request_id`；
- Webhook API 记录 `webhook.accepted` / `webhook.duplicate` 字段，如 `shop_id` / `event_id` / `task_id`；
- Worker 日志已包含任务/分片字段，统一由 formatter 输出；
- JSON 字段示例：

```json
{
  "timestamp": "2026-12-29T12:00:00Z",
  "level": "INFO",
  "logger": "app.workers.runtime",
  "event": "worker.task.result",
  "request_id": null,
  "worker_id": "host:1234",
  "task_id": 42,
  "shop_id": 7,
  "run_epoch": 2,
  "status": "SUCCESS"
}
```

### 2. 指标

- `app/observability/metrics.py` 使用自定义 collector 查询 MySQL；
- `GET /metrics` 返回 Prometheus text；
- `prometheus-client` 只负责格式/注册表，不用进程内计数替代 DB 状态；
- 可选增加 `GET /healthz` 的指标区分：健康检查仍开放，指标需要 API Key。

### 3. Flower

- 不在应用启动时自动启动；
- README/本地文档提供命令与安全提示；
- 是否加入 `requirements.txt` 由 D3 决定。

### 4. 审计查询

- 列表接口只返回摘要字段，默认不返回完整 payload；
- 分页 `limit` 默认 50，最大 200，返回 `total`；
- 排序：任务/作业按 `id` 倒序，事件按 `received_at` / `id` 倒序；
- 未知 shop 返回 404。

## 反例

- **日志里出现 API Key / webhook secret / Authorization / lease token**：必须通过白名单和字段过滤阻止；
- **请求 ID 由外部传入恶意字符串**：只接受合理长度/字符，否则重新生成；
- **API 和 Worker 日志无法关联**：API 记录 event/task id；Worker 记录 task/chunk/job/shop/epoch；按 ID 能串起来；
- **指标每次 scrape 扫描大表**：先使用聚合计数和索引；后续量大时再考虑导出/缓存；
- **Flower 暴露公网**：只绑定本地/内网，必须认证；
- **`platform_request_logs` 过早建表**：保留策略、无外键设计、脱敏和审计需求尚未确定；M4-02 不建；
- **列表 API 返回大 payload**：列表只返回摘要，按 ID 查询才返回完整内容；
- **指标标签包含 shop_id/task_id**：会造成高基数；禁止。

## 后果

- M4-02 后可以从 API 请求 → DB 事件/任务 → Worker/分片 → 作业发布串起完整链路；
- 日志/metrics 输出增加，需要后续日志保留与脱敏策略；
- 如果采用 D2/D3，需要新增 `prometheus-client`、`flower` 依赖并更新依赖清单；
- 不改变 M2/M3/M4-01 的任务语义；
- 仍不实现 OpenTelemetry 分布式追踪、Grafana 看板、日志平台和请求日志表。

## 仍需拍板

1. D1：应用日志统一 JSON + request ID，还是本地文本/生产 JSON？
2. D2：DB 派生的 Prometheus `/metrics`（使用 `prometheus-client`），还是手写文本/进程内指标/不做？
3. D3：是否引入可选 Flower？
4. D4：是否新增按店铺的只读查询 API，并暂缓 `platform_request_logs` 表？
