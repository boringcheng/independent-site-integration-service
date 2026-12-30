# ADR-0009：SHOPLINE 私有应用入站 Webhook 接入

- 状态：Accepted
- 日期：2026-12-30
- 相关里程碑：M4（真实平台接入）
- 前置决策：[ADR-0001](0001-architecture.md)、[ADR-0005](0005-webhook-idempotency.md)、[ADR-0006](0006-fastapi-webhook-endpoints.md)

## 背景

项目原先只实现了 Shopify Webhook 适配器；SHOPLINE 虽然有 `platform` 约束，但没有 Webhook 验签和 header 解析。

目标店铺是 `godgoods.myshopline.com`，使用 SHOPLINE **私有应用**。

## 决策

### 1. 先使用私有应用，不做 OAuth

私有应用在 SHOPLINE 商家后台创建、授权和获取 Access Token；当前是单店铺，不需要立即实现开发者中心应用的 OAuth 流程、回调地址和 token 刷新。

以后需要多店铺或公共应用时，再增加 OAuth 安装流程和每店铺凭证存储。

### 2. 当前先使用 `.env` 保存应用级凭证

本地联调先通过环境变量读取：

```text
SHOPLINE_APP_KEY
SHOPLINE_APP_SECRET
SHOPLINE_ACCESS_TOKEN
```

其中：

- `SHOPLINE_APP_SECRET` 用于 Webhook HMAC 验签；
- `SHOPLINE_ACCESS_TOKEN` 供后续 Admin API 调用使用，当前只配置、不调用；
- 长期存储应迁移到加密数据库或 Secret Manager；`.env` 只适合本地联调；
- 不在日志、异常、管理 API 或测试输出中打印密钥。

### 3. Webhook 适配

新增 `ShoplineAdapter`，解析：

```text
X-Shopline-Topic
X-Shopline-Hmac-Sha256
X-Shopline-Shop-Domain
X-Shopline-Webhook-Id
```

规则：

- 使用原始请求体计算 HMAC-SHA256；
- 密钥为 `SHOPLINE_APP_SECRET`；
- 官方 Webhook 示例使用 Base64，通用加签文档示例使用 hex；当前同时接受同一 HMAC 的两种文本编码，真实投递时复核；
- `X-Shopline-Webhook-Id` 作为事件键的首选来源，缺失时由既有 `build_event_key` 回退正文哈希；
- 通过 `X-Shopline-Shop-Domain` 查找 `shops.domain`；
- 请求路径仍为 `POST /webhooks/shopline`；
- 事件和任务仍通过 M3-02 的 `ingest_webhook` 创建。

### 4. 当前不实现真实同步

Webhook 入站只验证“平台事件能到达并进入 MySQL”；M4-01 的 handler 仍是模拟实现。

真实商品、订单、库存同步需要另一个切片，包括：

- Access Token 加密存储与店铺隔离；
- SHOPLINE Admin API 客户端；
- 商品/订单/库存数据模型与迁移；
- 真实 handler；
- 限流、重试、分页和幂等；
- 外部平台 IP 白名单配置。

### 5. URL 验证挑战

SHOPLINE 旧版开发文档提到 Webhook URL 验证挑战；当前新版 Webhook 概览未要求。当前先按标准 Webhook 验签实现，真实接入时如果平台发送 `{"topic":"webhook/verification"}`，再根据实际请求和验证 token 补齐。

## 反例

- **使用错误的 secret**：SHOPLINE 必须使用该私有应用的 App Secret；不能复用 Shopify 的 `WEBHOOK_SECRET`；
- **先解析 JSON 再验签**：会改变原始 body，必须使用 raw body；
- **只支持 Base64 或只支持 hex**：文档示例存在差异；当前兼容两种编码，真实投递确认后可收窄；
- **未知店铺**：返回 404，不创建事件；
- **重复事件**：仍由 `webhook_events` 唯一事件键幂等处理；
- **把 Access Token 写入日志或测试**：禁止；
- **把 token 长期放 `.env`**：仅限本地联调，后续迁移。

## 后果

- SHOPLINE 私有应用的入站 Webhook 已可接入；
- 仍不能调用 SHOPLINE API 做真实商品/订单/库存同步；
- 多店铺时需要凭证表和按店铺密钥；
- 需要公网 HTTPS Webhook URL、SHOPLINE 后台配置和 IP 白名单；
- 本地测试使用测试 secret，不依赖真实 `.env` 密钥。

## 依据

- [SHOPLINE Webhook 推送规约](https://developer.shopline.com/docs/apps/api-instructions-for-use/webhooks/overview)
- [SHOPLINE 私有应用配置说明](https://developer.shopline.com/zh-hans-cn/docs/apps/v20260601/application-management/configuring-private-applications)
- [SHOPLINE 加签和验签](https://developer.shopline.com/zh-hans-cn/docs/apps/v20260601/api-instructions-for-use/generate-and-verify-signatures)
