# SPEC M3-03：FastAPI 端点与 Webhook 验签

- 状态：implemented
- 里程碑：M3
- 关联 ADR：[ADR-0006](../../adr/0006-fastapi-webhook-endpoints.md)
- 前置 Spec：[M3-02 Webhook 幂等与事件入队](../M3-02-webhook-idempotency/spec.md)
- 已确认：D1 `X-API-Key`；D2 Shopify 适配器 + 适配器接口；D3 shop domain header 解析；D4 完整管理 API
- 最后更新：2026-12-19

## 1. 背景与目标

M3-02 已经完成事件收据、事件键、幂等入队；现在要把这些能力通过 FastAPI 暴露：

- `POST /webhooks/{platform}`：接收平台 Webhook，验签、解析、入队；
- 健康检查；
- 管理端点：任务创建/查询、作业查询、事件查询；
- 所有管理端点使用 API Key；Webhook 使用平台签名。

目标：

- Webhook 重复投递不产生重复任务；
- 验签失败不落库；
- 店铺/平台错误有明确 HTTP 状态；
- 管理 API 可以直接用来查看 M2/M3-01 的任务、作业状态；
- 不接真实平台 API，不需要真实凭证。

## 2. 非目标

- 不接真实 Shopify / SHOPLINE API 或 OAuth；
- 不实现平台凭证管理、限流、重放时间戳校验；
- 不实现 JWT / OAuth / RBAC；
- 不实现 Webhook 事件的真实业务处理（M4 Worker）；
- 不实现任务/作业/事件的列表分页（先按 ID 查询）；
- 不实现前端、运营后台；
- 不新增数据库迁移（M3-03 只加 API 层与配置）。

## 3. 功能需求

| ID | 需求 |
| --- | --- |
| FR-001 | 提供 `create_app(engine=None)` 与默认 `app`；测试可注入 engine |
| FR-002 | `GET /healthz` 返回数据库健康状态；不要求鉴权 |
| FR-003 | `POST /webhooks/{platform}` 读取原始 body，先验签再解析 JSON |
| FR-004 | 平台适配器解析 shop domain、topic、event id、签名 header；使用原始 body 验签 |
| FR-005 | 通过 shop domain 查店铺；未知店铺 404，平台不匹配 400 |
| FR-006 | 使用 M3-02 的 `build_event_key` 与 `ingest_webhook`；提交事务后返回 |
| FR-007 | 新事件与重复事件都返回 200；响应包含 `event_id`、`task_id`、`duplicate` |
| FR-008 | 签名缺失/失败返回 401；非法 JSON/缺少必要 header 返回 400；均不落库 |
| FR-009 | 管理端点要求 `X-API-Key`；缺失/错误返回 401；healthz 与 webhook 不使用 API Key |
| FR-010 | `POST /shops/{shop_id}/tasks` 创建任务；店铺不存在 404 |
| FR-011 | `GET /tasks/{task_id}`、`GET /jobs/{job_id}`、`GET /webhook-events/{event_id}` 返回当前状态；不存在 404 |
| FR-012 | 每个请求独立 Session；成功 commit，异常回滚；仓储不 commit |
| FR-013 | 应用启动不自动执行迁移、不调用 `create_all` |
| FR-014 | 不在事务中发外部 HTTP；不返回 webhook secret / API key / lease token |

## 4. 不变量

| ID | 不变量 | 强制方式 |
| --- | --- | --- |
| INV-001 | 签名失败不可能创建事件/任务 | 验签先于 DB 写入 |
| INV-002 | 重复事件不创建第二个任务 | M3-02 唯一约束 + API 复用 `ingest_webhook` |
| INV-003 | 未知店铺不创建事件/任务 | shop 查询先于 ingest |
| INV-004 | 平台不匹配不创建事件/任务 | 服务校验 + API 映射 400 |
| INV-005 | 管理端点必须携带正确 API Key | FastAPI 依赖 + 常量时间比较 |
| INV-006 | 请求失败不留下半成品 | 每请求 Session；异常回滚 |
| INV-007 | 不暴露密钥、Token、租约 | 响应 schema 白名单 |

## 5. 状态/调用关系

```text
POST /webhooks/{platform}
  -> 验签
  -> shop 查询
  -> webhook_events + shop_task_queue（M3-02 ingest_webhook）
  -> 200 {event_id, task_id, duplicate}

POST /shops/{shop_id}/tasks
  -> 校验店铺
  -> shop_task_queue（enqueue）
  -> 201

GET /tasks/{task_id}       -> 任务状态/尝试次数/错误
GET /jobs/{job_id}         -> 作业进度/发布时间
GET /webhook-events/{id}   -> 事件收据/关联任务
```

## 6. 反例

- **签名校验后再读取 JSON**：避免 body 被重新序列化导致签名不一致；
- **重复 Webhook**：返回 200 + `duplicate: true`，不创建任务；
- **未知店铺**：404，事件表和任务表都不增加；
- **平台不匹配**：400，不落库；
- **非法 JSON / 缺少 topic / 缺少 shop domain**：400，不落库；
- **并发重复 Webhook**：由 M3-02 唯一约束兜底，API 层不额外去重；
- **API Key 缺失/错误**：401；不会因为错误而泄露真值；
- **数据库不可用**：healthz 返回 503，请求失败时不假装成功。

## 7. 验收标准

| AC | Given / When / Then | 测试 |
| --- | --- | --- |
| AC-001 | Given 数据库可用；When GET `/healthz`；Then 200 + status ok | `tests/test_api.py::test_ac_001_healthz` |
| AC-002 | Given Shopify 店铺与正确签名；When POST webhook；Then 200、`duplicate=false`、事件/任务各一条 | `tests/test_api.py::test_ac_002_webhook_new_event` |
| AC-003 | Given 已接收事件；When 再次 POST 同事件；Then 200、`duplicate=true`、任务数不变 | `tests/test_api.py::test_ac_003_webhook_duplicate` |
| AC-004 | Given 错误/缺失签名；When POST webhook；Then 401，事件/任务不落库 | `tests/test_api.py::test_ac_004_webhook_signature_rejected` |
| AC-005 | Given 未知 shop domain；When POST webhook；Then 404，不落库 | `tests/test_api.py::test_ac_005_webhook_unknown_shop` |
| AC-006 | Given 店铺平台与路径平台不一致；When POST webhook；Then 400，不落库 | `tests/test_api.py::test_ac_006_webhook_platform_mismatch` |
| AC-007 | Given 非法 JSON / 缺少 topic；When POST webhook；Then 400，不落库 | `tests/test_api.py::test_ac_007_webhook_invalid_payload` |
| AC-008 | Given 管理端点；When 缺少/错误/正确 API Key；Then 401/401/200 | `tests/test_api.py::test_ac_008_management_api_key` |
| AC-009 | Given shop 存在；When POST task + GET task；Then 201/200，状态为 PENDING | `tests/test_api.py::test_ac_009_create_and_get_task` |
| AC-010 | Given 已创建的 job 与 event；When GET 查询；Then 返回 200 与当前进度/关联 | `tests/test_api.py::test_ac_010_get_job_and_event` |
| AC-011 | Given 不存在的 task/job/event；When GET；Then 404 | `tests/test_api.py::test_ac_011_management_not_found` |
| AC-012 | Given 重复 webhook 响应；When 读取响应体；Then 不包含 secret/API key/lease token | `tests/test_api.py::test_ac_012_response_redaction` |
| AC-013 | Given 未实现的平台；When POST webhook；Then 400，不落库 | `tests/test_api.py::test_ac_013_unsupported_platform` |

## 8. 实现约束

- `app/api/main.py`：`create_app(engine=None)`、模块级 `app`；
- `app/api/deps.py`：engine/session、API Key 校验；
- `app/api/schemas.py`：请求/响应模型；
- `app/api/webhook_security.py`：平台适配器接口 + 验签；
- `app/api/routes.py`：健康检查 / Webhook / 管理路由；
- `app/config.py`：新增 `api_key`；
- `app/repositories/tasks.py`：新增 `get_task`；
- `app/repositories/webhooks.py`：新增 `get_event`；
- 不修改 M3-02 的幂等语义；
- 不使用新的第三方依赖（FastAPI/httpx 已在依赖中）。

## 9. 验证命令

```powershell
python scripts/dev.py check
python -m pytest -m integration
python -m pytest tests/test_api.py -q
```

可选本地启动：

```powershell
uvicorn app.api.main:app --reload
```

## 10. 已确认决策

1. D1：管理端点使用 `X-API-Key`；
2. D2：先实现 Shopify 适配器 + 适配器接口；
3. D3：按 shop domain header 解析；
4. D4：完整管理 API（healthz + webhook + task 创建/查询 + job/event 查询）。

> Webhook 真实平台凭证、签名重放、JWT/OAuth 不在本切片；M3-03 只验证 HTTP 契约和 M3-02 幂等逻辑。
