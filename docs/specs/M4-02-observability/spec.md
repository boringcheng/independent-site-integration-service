# SPEC M4-02：可观测性、结构化日志与操作监控

- 状态：draft（待拍板）
- 里程碑：M4
- 关联 ADR：[ADR-0008](../../adr/0008-observability.md)
- 前置 Spec：[M4-01 Celery Worker 运行时](../M4-01-worker-runtime/spec.md)
- 最后更新：2026-12-29

## 1. 背景与目标

M4-01 已经实现 Celery Worker 运行时，但系统还缺少：

- 统一的 JSON 日志格式和请求级 correlation ID；
- 可按 `shop_id` 查询任务/作业/事件的只读 API；
- Prometheus 指标端点；
- 集中查看 Celery Worker/任务运行态的入口。

M4-02 的目标：

- 让一次 API 请求、事件收据、任务、分片和作业之间的链路可追踪；
- 让关键指标能区分任务/分片/作业的成功、失败、重试和积压；
- 让管理端可以按店铺查看历史状态；
- 可选地提供本地 Flower 监控；
- **不改变任务领取、租约、Fencing、Celery 执行和幂等语义**。

## 2. 非目标

- 不接入真实 Shopify/SHOPLINE API；
- 不实现 OpenTelemetry trace/metrics backend；
- 不部署 Prometheus/Grafana/Loki/ELK；
- 不新增 `platform_request_logs` 表；
- 不新增任务优先级、公平调度或延迟采集管道；
- 不改变 M4-01 的 `claim_one` / `claim_chunk` 行为；
- 不记录请求 body、Authorization、API key、webhook secret、lease token 或完整 payload。

## 3. 功能需求

| ID | 需求 |
| --- | --- |
| FR-001 | 应用日志 `app.*` 输出 JSON；字段至少含 timestamp、level、logger、event，以及可用时的 request_id / worker_id / task_id / chunk_id / job_id / shop_id / event_id / run_epoch / status / error |
| FR-002 | FastAPI middleware 接受/生成 `X-Request-ID`，在响应头回写，并写入 contextvar 供日志使用 |
| FR-003 | 每个 HTTP 请求产生一条访问日志，包含 method、path、status、duration_ms、request_id；不记录查询参数中的敏感值/body/headers |
| FR-004 | Webhook 接入记录 accepted/duplicate 日志，包含 shop_id/event_id/task_id；任务创建记录 task_id/shop_id |
| FR-005 | 日志 formatter 过滤/丢弃敏感字段，不输出 payload、Authorization、API key、webhook secret、lease token |
| FR-006 | `GET /metrics` 返回 Prometheus text，指标从 MySQL 当前状态派生；使用低基数标签；要求 `X-API-Key` |
| FR-007 | 指标覆盖：任务按状态计数、可领取任务数、作业按状态计数、分片按状态计数、可领取分片数、Webhook 事件数 |
| FR-008 | 可选提供 Flower 本地监控命令；Flower 不作为业务状态源，不自动随 API/Worker 启动，不暴露公网 |
| FR-009 | 新增只读管理 API：`GET /shops/{shop_id}/tasks`、`GET /shops/{shop_id}/jobs`、`GET /shops/{shop_id}/webhook-events` |
| FR-010 | 列表 API 支持分页，默认 50、最大 200，返回 `items` 与 `total`；不存在店铺 404；要求 `X-API-Key` |
| FR-011 | 列表接口只返回摘要字段，不返回完整 payload；按 id/时间倒序取最新记录 |
| FR-012 | 不新增数据库迁移；列表 API 复用现有索引；指标查询不改变业务数据 |

## 4. 不变量

| ID | 不变量 | 强制方式 |
| --- | --- | --- |
| INV-001 | 日志中不出现密钥、API key、webhook secret、lease token、Authorization、请求 body | 白名单 formatter + 测试 |
| INV-002 | 每个 HTTP 请求最多/至少一条访问日志，并带同一 request_id | middleware + 测试 |
| INV-003 | request_id 不出现在业务 payload；仅作为关联字段 | 设计约束 |
| INV-004 | `/metrics` 和列表 API 不改变数据库状态 | 只读查询 |
| INV-005 | 指标标签不包含 shop_id/task_id 等高基数字段 | 代码 review + 测试 |
| INV-006 | 列表 API 只返回摘要，不能把大 payload 带出 | response schema |
| INV-007 | 列表 API 仅管理 API Key 可访问；healthz 保持开放 | FastAPI 依赖 |
| INV-008 | 不新增 `platform_request_logs` 表；不对调度流程做副作用 | 迁移/代码约束 |

## 5. 调用关系

```text
HTTP request
  -> request ID middleware
  -> FastAPI route
  -> 业务日志（event_id/task_id/shop_id）
  -> access log（method/path/status/duration/request_id）

Celery worker
  -> 现有 task/chunk 日志字段
  -> JSON formatter
  -> stdout

Prometheus / operator
  -> GET /metrics（API Key）
  -> 查询 MySQL 状态聚合
  -> Prometheus text

Management API
  -> GET /shops/{shop_id}/tasks|jobs|webhook-events
  -> 只读摘要列表

Flower（可选）
  -> 独立的本地 Celery 监控 UI
```

## 6. 反例

- **外部传入的 `X-Request-ID` 含换行/超长/控制字符**：必须重新生成；
- **API key 被写入访问日志**：header 不进入日志；
- **webhook secret / payload 出现在异常日志**：exception 日志也不能包含这些字段；
- **Worker 日志无法关联 API 请求**：用 task_id/event_id 关联；不伪造端到端 trace；
- **指标 scrape 扫描整张大表**：使用 `COUNT(*)` 与状态索引，保持低基数；
- **指标每次 scrape 都更新写库**：只读；
- **Flower 公网暴露**：禁止；仅本地/内网 + 认证；
- **列表 API 一次返回完整 payload**：禁止；只返回摘要；
- **店铺不存在时返回空列表**：应返回 404，避免掩盖配置错误；
- **为了“可观测”修改任务状态**：禁止。

## 7. 验收标准（计划）

| AC | Given / When / Then | 计划测试 |
| --- | --- | --- |
| AC-001 | Given 一条应用日志；Then JSON 字段完整，含 timestamp/event | `tests/test_observability.py::test_ac_001_json_logging` |
| AC-002 | Given 无/有合法/非法 X-Request-ID；Then 请求响应/日志携带正确 request_id | `tests/test_observability.py::test_ac_002_request_id` |
| AC-003 | Given 日志包含敏感字段；Then 输出不包含密钥/lease token/payload | `tests/test_observability.py::test_ac_003_secret_filtering` |
| AC-004 | Given 一个新 Webhook；Then 访问日志与 webhook accepted 日志带 request_id/event/task | `tests/test_observability.py::test_ac_004_webhook_logs` |
| AC-005 | Given Worker 执行任务；Then task_id/shop_id/run_epoch/status 被记录 | `tests/test_observability.py::test_ac_005_worker_logs` |
| AC-006 | Given 分类状态数据；When GET `/metrics`；Then Prometheus 指标数量正确且需 API Key | `tests/test_observability.py::test_ac_006_metrics` |
| AC-007 | Given 任务/分片/作业/事件表状态变化；Then 指标能区分状态 | `tests/test_observability.py::test_ac_007_metrics_statuses` |
| AC-008 | Given 任务与参数；When GET `/shops/{shop_id}/tasks`；Then 分页/摘要/认证/404 正常 | `tests/test_observability.py::test_ac_008_task_list` |
| AC-009 | Given 作业与事件；When GET 对应列表；Then 倒序摘要与总数正确 | `tests/test_observability.py::test_ac_009_job_and_event_lists` |
| AC-010 | Given API Key 缺失/错误；When 访问 metrics/列表；Then 401 | `tests/test_observability.py::test_ac_010_metrics_and_lists_auth` |
| AC-011 | Given 无新增表要求；When 运行 Alembic check；Then 无迁移漂移 | `alembic check` / CI |

## 8. 实现约束（计划）

- `app/observability/logging.py`：JSON formatter、敏感字段过滤、configure；
- `app/observability/middleware.py`：request ID/访问日志；
- `app/observability/metrics.py`：数据库派生 collector/指标生成；
- `app/api/main.py`：安装 middleware、配置日志；
- `app/celery_app.py`：应用日志配置（Celery 自身日志保持框架默认）；
- `app/api/routes.py`：`/metrics`、按店铺列表接口；
- `app/api/schemas.py`：列表项/分页模型；
- `app/repositories/*`：列表查询辅助函数；
- `app/config.py`：日志/指标相关配置（如需要）；
- `requirements*.txt`：若确认 D2/D3，添加 `prometheus-client`、`flower` 并说明理由；
- 不新增迁移；
- 不引入 OpenTelemetry。

## 9. 验证命令（实现后）

```powershell
python scripts/dev.py check
python -m pytest tests/test_observability.py -q
python -m pytest tests/test_api.py -q
alembic check
```

可选监控：

```powershell
celery -A app.celery_app flower --address=127.0.0.1 --port=5555 --basic_auth=...
```

## 10. 待拍板

1. **D1**：应用日志统一 JSON + request ID（推荐），还是本地文本/生产 JSON？
2. **D2**：DB 派生 Prometheus `/metrics`（使用 `prometheus-client`，推荐），还是手写文本/进程内指标/不做？
3. **D3**：是否引入可选 Flower？（推荐：提供本地可选命令）
4. **D4**：是否新增按店铺只读列表 API，并暂缓 `platform_request_logs` 表？（推荐：新增列表 API，暂缓表）

> M4-03 chaos/demo 不在本 Spec 范围；真实平台 API 也不在本切片。
