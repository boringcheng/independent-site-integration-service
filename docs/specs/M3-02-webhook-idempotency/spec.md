# SPEC M3-02：Webhook 幂等与事件入队

- 状态：approved
- 里程碑：M3
- 关联 ADR：[ADR-0005](../../adr/0005-webhook-idempotency.md)
- 关联 Spec：M3-03 FastAPI 端点（待设计）
- 已确认：D1 最小收据表；D2 平台 ID 优先 + 正文哈希回退；D3 `task_type='webhook'` + `event_id` 引用；D4 幂等友好 HTTP 语义
- 最后更新：2026-12-18

## 1. 背景与目标

平台 Webhook 可能重复投递。M3-02 要在任务入队之前完成去重：同一事件只产生一条事件收据和一个任务，重复投递返回已有结果；事件收据保留用于审计。

目标：

- 新增 `webhook_events` 收据表；
- 提供事件键生成和事件入队函数；
- 用数据库唯一约束保证并发去重；
- 事件收据与任务创建在同一事务；
- 为 M3-03 的 HTTP / 签名校验提供干净的服务接口。

## 2. 非目标

- 不实现 FastAPI 路由、HTTP 状态码、签名校验（M3-03）；
- 不实现平台 header 适配（M3-03）；
- 不实现 Webhook 事件的实际业务处理（M4）；
- 不实现事件状态机 / `processed_at`（D1 待拍板；推荐先不做）；
- 不实现事件清理/归档；
- 不保证外部副作用的 exactly-once。

## 3. 功能需求

| ID | 需求 |
| --- | --- |
| FR-001 | 新增 `webhook_events`，保存 `shop_id`、`platform`、`event_key`、`event_key_source`、`topic`、`payload`、`task_id`、`received_at` |
| FR-002 | 事件键优先使用平台事件 ID；缺失或过长时使用正文 SHA-256；记录来源 `header` / `body_hash` |
| FR-003 | 唯一约束 `(shop_id, platform, event_key)` 保证同一店铺、同一平台的同一事件只落一条 |
| FR-004 | 新事件在同一个事务里创建事件收据和一个 `task_type='webhook'` 的任务 |
| FR-005 | 任务 payload 只保存引用：`event_id`、`topic`、`platform`；原始 payload 存在事件表 |
| FR-006 | 重复事件返回已有事件和已有任务，不创建新任务 |
| FR-007 | 事件与任务创建失败时整体回滚；平台重试可以重新入队 |
| FR-008 | `task_id` 唯一（NULL 允许多个）；任务被删除时事件保留、`task_id` 置 NULL |
| FR-009 | 校验店铺存在且 `platform` 与店铺平台一致；非法输入不留下事件 |
| FR-010 | 提供事件键生成函数：平台 ID 非空且不超长时原样使用，否则对正文做 SHA-256 |
| FR-011 | 所有时间使用 naive UTC；事件 `received_at` 使用 `utcnow()` 或调用方传入的 `now` |

## 4. 不变量

| ID | 不变量 | 强制方式 |
| --- | --- | --- |
| INV-001 | 同一 `(shop_id, platform, event_key)` 只有一行 | 数据库 UNIQUE `uq_webhook_events_key` |
| INV-002 | 一个事件最多对应一个任务 | 数据库 UNIQUE `uq_webhook_events_task` |
| INV-003 | 重复事件不会产生新任务 | 唯一约束 + 查询已有事件 |
| INV-004 | 事件收据与任务创建同事务 | 调用方事务 + 仓储不 commit |
| INV-005 | 任务删除后事件收据仍存在 | FK `SET NULL` |
| INV-006 | 事件平台与店铺平台一致 | 应用层校验 |
| INV-007 | `event_key_source` 只能是 `header` / `body_hash` | 数据库 CHECK + 应用层校验 |

## 5. 状态机

本切片不引入事件状态机。事件的“是否处理”由它关联的任务状态表达：

```text
事件收据（唯一）
  task_id -> 任务 PENDING / RUNNING / BLOCKED / SUCCESS / FAILED
```

如果任务被归档，事件收据保留，`task_id = NULL`；重复事件仍会被去重，但不再创建新任务。

## 6. 反例与并发语义

- **同一事件并发到达**：唯一索引保证只有一方插入成功；另一方在 savepoint 回滚后查询已提交事件，返回 `duplicate=True`。
- **事件插入成功但任务创建失败**：同一事务回滚，事件不落库；平台重试可以重新入队。
- **重复事件在任务完成后到达**：事件仍在，返回原事件和原 `task_id`，不创建新任务。
- **任务被归档删除**：事件保留、`task_id` 变 NULL；重复事件仍被去重。
- **不同店铺相同事件键**：唯一约束包含 `shop_id`，两边都允许。
- **平台事件 ID 过长**：转成正文/ID 的哈希，避免超过 `VARCHAR(128)`。
- **缺少事件 ID**：正文哈希回退；如果正文完全相同，存在误判为重复的风险，已在 ADR-0005 记录。

## 7. 验收标准（计划）

| AC | Given / When / Then | 计划测试 |
| --- | --- | --- |
| AC-001 | Given 新事件；When ingest；Then 事件落库、任务创建、`duplicate=False`，任务 payload 只含引用 | `tests/test_webhook_events.py::test_ac_001_ingest_new_event` |
| AC-002 | Given 已存在事件；When 再次 ingest；Then 返回同一事件/任务，`duplicate=True`，任务数不变 | `tests/test_webhook_events.py::test_ac_002_duplicate_returns_existing` |
| AC-003 | Given 两个线程同时 ingest 同一事件；Then 只有一个事件、一个任务，两边得到同一事件 | `tests/test_webhook_events.py::test_ac_003_concurrent_duplicate` |
| AC-004 | Given 两个店铺使用相同事件键；When ingest；Then 两边都创建事件/任务 | `tests/test_webhook_events.py::test_ac_004_same_key_different_scope` |
| AC-005 | Given 店铺不存在或平台不匹配；When ingest；Then 抛错且没有事件/任务落库 | `tests/test_webhook_events.py::test_ac_005_invalid_shop_or_platform` |
| AC-006 | Given 平台事件 ID / 超长 ID / 缺失 ID；When 生成事件键；Then 返回正确 key 与 source | `tests/test_webhook_events.py::test_ac_006_event_key_helper` |
| AC-007 | Given 事件对应的任务被删除；When 重复 ingest；Then 事件仍在、`task_id=None`、不再创建任务 | `tests/test_webhook_events.py::test_ac_007_task_delete_keeps_event` |
| AC-008 | Given 非法 topic / 空事件键 / 非法 payload；When ingest；Then 拒绝且无落库 | `tests/test_webhook_events.py::test_ac_008_validation` |
| AC-009 | Given 非法平台/source/重复任务关联；When 写事件表；Then 数据库约束拒绝 | `tests/test_webhook_events.py::test_ac_009_db_constraints` |
| AC-010 | Given 新事件；When 创建任务；Then `task_type='webhook'`，payload 包含 `event_id`/`topic`/`platform` | `tests/test_webhook_events.py::test_ac_010_task_contract` |
| AC-011 | Given 任务创建失败；When ingest；Then 事件回滚，不留下收据 | `tests/test_webhook_events.py::test_ac_011_task_failure_rolls_back_event` |

## 8. 实现约束（计划）

- `app/models/webhook.py`：`WebhookEvent`；
- `app/models/__init__.py`：导出 `WebhookEvent`；
- `app/repositories/webhooks.py`：`build_event_key`、`ingest_webhook`、`WebhookIngestResult`；
- `app/repositories/errors.py`：按需新增 `ShopNotFoundError`；
- 迁移：`webhook_events` 表、唯一约束、索引、CHECK；
- 测试：`tests/test_webhook_events.py`，并发用例标 `concurrency`；
- 服务函数不 commit，事件与任务由调用方同一事务提交；
- 不在仓储中调用 HTTP / 签名校验。

## 9. 验证命令（实现后）

```powershell
python scripts/dev.py check
python -m pytest -m concurrency
alembic upgrade head
alembic downgrade -1
alembic upgrade head
```

## 10. 待拍板

1. D1：最小事件收据表（推荐），还是加 `status` / `processed_at` 的 inbox 状态机？
2. D2：事件键“平台 ID 优先 + 正文哈希回退”（推荐），还是只用正文哈希？
3. D3：`task_type='webhook'` + `event_id` 引用（推荐），还是 `task_type=topic` + 完整 payload？
4. D4：重复事件返回 `200 + duplicate`；未知店铺 `404`；平台不匹配 `400`；签名失败 `401`，是否接受？

> HTTP、签名校验、平台 header 适配在 M3-03 实现；M3-02 只做事件收据、去重与入队。
