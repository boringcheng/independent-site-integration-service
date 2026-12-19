# ADR-0006：FastAPI 端点、Webhook 验签与鉴权

- 状态：Accepted
- 日期：2026-12-19（2026-12-19 拍板）
- 相关里程碑：M3
- 已确认：D1 `X-API-Key`；D2 Shopify 适配器 + 适配器接口；D3 shop domain header 解析；D4 完整管理 API
- 关联 Spec：[M3-03 FastAPI 端点与 Webhook 验签](../specs/M3-03-fastapi/spec.md)
- 前置决策：[ADR-0001](0001-architecture.md)、[ADR-0002](0002-testing.md)、[ADR-0005](0005-webhook-idempotency.md)

## 背景

M3-02 已经有了：

- `webhook_events` 事件收据与唯一键；
- `build_event_key`；
- `ingest_webhook`：新事件入队、重复事件返回已有结果。

M3-03 要把这些能力通过 HTTP 暴露出去：

- 接收平台 Webhook；
- 验签、解析 header、解析 shop；
- 转成事件并调用 M3-02 的入队服务；
- 提供最小管理 API 与健康检查。

M3-03 不接真实 Shopify / SHOPLINE API，也没有真实平台凭证；测试使用本地计算签名。

## 待拍板决策

### D1 管理端点鉴权

**推荐：API Key。**

- 管理端点要求 header `X-API-Key`；
- 与 `settings.api_key` 做常量时间比较；
- 缺失或错误返回 `401`；
- 健康检查 `GET /healthz` 不要求鉴权；
- Webhook 端点不使用 API Key，使用平台 HMAC 验签。

备选：

- 无鉴权：仅本地开发，简单，但不适合展示安全边界；
- JWT / OAuth：更完整，但对当前单人学习项目过重，留到后续。

### D2 平台适配器

Webhook 的 header 名称与签名算法由平台决定，不能硬编码成一个通用格式。

**推荐：先实现 Shopify 适配器 + 适配器接口。**

- Shopify 使用：
  - `X-Shopify-Hmac-Sha256`：base64 编码的 HMAC-SHA256(raw body, secret)；
  - `X-Shopify-Shop-Domain`；
  - `X-Shopify-Topic`；
  - `X-Shopify-Webhook-Id`（可选，缺失时使用正文哈希回退）。
- SHOPLINE 的官方 header/签名文档确认后，再实现第二个适配器。

备选：

- **通用 HMAC 适配器**：自己定义 header 契约，同时支持 shopify/shopline；实现快，但真实平台接入时需要重写；
- **两个官方适配器同时做**：需要先确认 SHOPLINE 的 header 与签名算法，当前信息不足，不建议猜。

### D3 店铺解析方式

Webhook 到达时，必须知道它属于哪个店铺。

**推荐：从领域 header 解析 shop domain。**

- Shopify：`X-Shopify-Shop-Domain`；
- 通用/测试：`X-Webhook-Shop-Domain`；
- 用 `shops.domain` 查询店铺；
- 未知店铺返回 `404`；
- 请求路径里的 `{platform}` 必须与店铺平台一致，否则 `400`。

备选：路径直接带 `shop_id`，例如 `/webhooks/{platform}/{shop_id}`。实现简单，但真实平台通常只发送域名，路径带内部 ID 不自然。

### D4 端点范围

**推荐：完整的最小管理 API。**

| 方法 | 路径 | 鉴权 | 作用 |
| --- | --- | --- | --- |
| GET | `/healthz` | 无 | DB ping / 健康检查 |
| POST | `/webhooks/{platform}` | 平台 HMAC | 接收 Webhook、验签、解析、入队 |
| POST | `/shops/{shop_id}/tasks` | API Key | 手动创建任务 |
| GET | `/tasks/{task_id}` | API Key | 查询任务状态 |
| GET | `/jobs/{job_id}` | API Key | 查询作业进度 |
| GET | `/webhook-events/{event_id}` | API Key | 查询事件收据 |

备选：

- **只做 webhook + healthz**：范围最小，但没有管理/查询能力；
- **只做 webhook + healthz + 只读管理接口**：不提供手动创建任务，`POST /tasks` 留到 M4。

## 详细机制（推荐方案）

### 1. Webhook 处理顺序

```text
读取原始请求体
  -> 选择平台适配器
  -> 验签（原始 body，不是重新序列化的 JSON）
  -> 解析平台 header：shop domain / topic / event id
  -> 解析 JSON（必须是对象）
  -> 查询 shop（domain 唯一）
  -> 校验 platform 与 shop.platform
  -> build_event_key(event_id, raw_body)
  -> ingest_webhook(...)
  -> commit
  -> 返回 200 + {event_id, task_id, duplicate}
```

关键点：

- **必须先验签，再解析 JSON**；
- 使用原始 body 验签，避免 JSON 重新序列化导致签名不一致；
- 签名失败返回 401，不插入事件；
- 未知店铺 404，不插入事件；
- 平台不匹配 400；
- 重复事件 200 + `duplicate: true`；
- 新事件 200 + `duplicate: false`。

### 2. Shopify 验签

Shopify 的签名是 base64 编码的 HMAC-SHA256：

```python
expected = base64.b64encode(
    hmac.new(secret, raw_body, hashlib.sha256).digest()
).decode()
hmac.compare_digest(expected, received)
```

没有签名或签名不匹配，返回 401。

### 3. 应用结构

- `app/api/main.py`：`create_app(engine=None)` 与模块级 `app = create_app()`；
- `app/api/deps.py`：engine/session 依赖、API Key 校验；
- `app/api/schemas.py`：Pydantic 请求/响应模型；
- `app/api/webhook_security.py`：平台适配器、验签、header 解析；
- 路由可以拆成 `health.py` / `webhooks.py` / `management.py`，也可以先集中在一个模块。

### 4. 事务与错误映射

- 每个请求使用独立 Session；
- 端点成功时 `commit`，异常时回滚；
- 仓储不 commit；
- 不在事务中调用外部 HTTP；
- 应用启动不自动迁移、不自动 `create_all`；
- 错误映射：

| 异常/场景 | HTTP |
| --- | --- |
| 签名缺失/不匹配 | 401 |
| 店铺不存在 | 404 |
| 平台与店铺不匹配、非法平台、非法 payload | 400 |
| 重复事件 | 200 + `duplicate: true` |
| 任务/作业/事件不存在 | 404 |

### 5. 测试

- `TestClient` + 真实 MySQL；
- 计算 Shopify 签名，覆盖成功/失败；
- 重复 Webhook 返回 200 + duplicate，任务数不变；
- 未知店铺、平台不匹配、非法 JSON；
- API Key 缺失/错误/正确；
- 任务/作业/事件查询；
- 不在 API 测试中调用真实平台。

## 后果

- M3-03 后可以通过 HTTP 接收 Webhook，直接复用 M3-02 的幂等逻辑；
- 管理 API 可以查询任务/作业/事件，便于 M4 Worker demo；
- 需要新增 `api_key` 配置和 API 层依赖；
- 没有解决平台真实凭证、限流、时间戳重放、JWT/OAuth；
- 平台适配器接口保留扩展点，SHOPLINE 等官方适配器后续接入；
- 应用启动仍不自动迁移。

## 仍需拍板

1. D1：管理端点用 API Key（推荐）还是暂时不鉴权？
2. D2：先做 Shopify 适配器（推荐），还是先做通用 HMAC 适配器，或两个官方适配器一起做？
3. D3：按 shop domain header 解析（推荐），还是路径带 `shop_id`？
4. D4：完整管理 API（推荐），还是只做 webhook + health？
