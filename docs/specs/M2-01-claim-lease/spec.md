# SPEC M2-01：店铺任务领取、租约与 Fencing

- 状态：implemented
- 里程碑：M2
- 关联 ADR：[ADR-0003](../../adr/0003-lease-fencing.md)
- 测试文件：`tests/test_claim_lease.py`
- 最后更新：2026-12-16

## 1. 背景与目标

M1 已经落成 `shop_task_queue` 的表结构、入队与查询，但还没有执行权语义。M2 要让任务可以被安全地领取、续租、提交、失败和回收。

目标：

- 同店严格顺序：更早的非终态任务挡住后面的任务；
- 跨店并行：不同店铺的任务可以同时被领取；
- 崩溃恢复：过期租约可以被回收，旧执行者不能覆盖新执行者；
- 状态收敛：成功、可重试失败、永久失败、结果未知都有明确出口。

## 2. 非目标

- 不创建 `sync_jobs` / `sync_job_chunks`（M3）；
- 不实现 `RUNNING -> BLOCKED` 与分片 Barrier/Publish（M3）；
- 不实现 Worker 常驻循环、Celery、HTTP API（M3/M4）；
- 不解决外部 API 的 exactly-once；只提供租约、Fencing 和幂等的基础；
- 不实现 `BLOCKED` / `UNCERTAIN` 的人工处理接口。

## 3. 功能需求

| ID | 需求 |
| --- | --- |
| FR-001 | `claim_one` 每次最多领取一个任务；没有可领取任务时返回 `None` |
| FR-002 | 只能领取同店 `id` 最小、且没有更早非终态任务的合格任务 |
| FR-003 | 任务必须满足 `status IN (PENDING, RETRY_WAIT)`、`available_at <= now`、`attempts < max_attempts` |
| FR-004 | 领取时写入 `RUNNING`、随机 `lease_token`、`lease_expires_at`，并递增 `run_epoch` 与 `attempts` |
| FR-005 | `renew` 只能延长未过期租约；令牌、epoch、状态不匹配时抛 `LeaseLostError` |
| FR-006 | `complete` 把匹配的执行权推进到 `SUCCESS`，清空租约字段 |
| FR-007 | `fail` 区分可重试与永久失败；可重试且未达上限进入 `RETRY_WAIT`，否则进入 `FAILED` |
| FR-008 | `mark_uncertain` 进入 `UNCERTAIN`，不自动重试，清空租约 |
| FR-009 | `reap_expired` 回收超过宽限期的过期 `RUNNING` 任务；达到上限则 `FAILED`，否则 `RETRY_WAIT` |
| FR-010 | 所有提交/续租/失败/未知操作都必须带 `lease_token` 与 `run_epoch` |
| FR-011 | 统一使用 `app.utils.utcnow()` 或调用方传入的 `now`，不读取数据库当前时间 |
| FR-012 | 迁移增加租约过期索引和状态/尝试次数相关 CHECK 约束 |

## 4. 不变量

| ID | 不变量 | 强制方式 |
| --- | --- | --- |
| INV-001 | 同店最多一个 `RUNNING` | 生成列 `active_shop_id` + 唯一索引 `uq_running_shop` |
| INV-002 | `RUNNING` 必须有 `lease_token`、`lease_expires_at` 且 `run_epoch > 0` | 数据库 CHECK `ck_task_lease_state` + 应用层 |
| INV-003 | 非 `RUNNING` 必须没有租约字段 | 数据库 CHECK `ck_task_lease_state` |
| INV-004 | `0 <= attempts <= max_attempts`，`max_attempts > 0` | 数据库 CHECK |
| INV-005 | 更早的非终态任务挡住同店后面的任务 | 领取 SQL 的 `NOT EXISTS` |
| INV-006 | 旧 token / 旧 epoch 的写入不能成功 | 条件更新 + `LeaseLostError` |
| INV-007 | 任务在提交前不持长事务；事务内不做外部调用 | 调用方约定 + 代码评审 |
| INV-008 | 一次领取只增加一次 `attempts`，一次回收只降低一次执行权 | 同一事务中的条件状态转换 |

## 5. 状态机

| 从 | 到 | 触发 | 条件 |
| --- | --- | --- | --- |
| `PENDING` | `RUNNING` | `claim_one` | 队首、到期、`attempts < max_attempts` |
| `RETRY_WAIT` | `RUNNING` | `claim_one` | 同上，且 `available_at <= now` |
| `RUNNING` | `SUCCESS` | `complete` | token + epoch + `status=RUNNING` |
| `RUNNING` | `RETRY_WAIT` | `fail(retryable=True)` | 未达 `max_attempts` |
| `RUNNING` | `FAILED` | `fail(retryable=False)` 或达到上限 | 匹配执行权 |
| `RUNNING` | `UNCERTAIN` | `mark_uncertain` | 匹配执行权 |
| `RUNNING` | `RETRY_WAIT` / `FAILED` | `reap_expired` | 过期 + 宽限期；是否达上限决定终态 |
| `BLOCKED` | 任意 | 后续里程碑 | M2 只把 `BLOCKED` 当作队列阻塞 |

## 6. 反例与并发语义

- **两个 Worker 同时领取同店任务**：`SELECT ... FOR UPDATE SKIP LOCKED` 让一个拿到任务；另一个看到更早的非终态任务或锁行，得到 `None`。`uq_running_shop` 是最后一道防线。
- **Worker 崩溃**：租约到期并被 `reap_expired` 回收，任务进入 `RETRY_WAIT` 或 `FAILED`；旧 Worker 恢复后，token/epoch 不再匹配，提交抛 `LeaseLostError`。
- **旧 Worker 晚到**：即使任务刚过期但尚未被回收，只要 token/epoch 仍匹配，`complete` 允许提交；一旦被回收或重新领取，`run_epoch` 变化，旧提交失败。
- **回收与完成竞争**：两者都要求 `status=RUNNING`，行锁和条件更新保证只有一个生效。
- **队首未到期 / `BLOCKED` / `UNCERTAIN`**：后面的任务不能领取，即使后面的任务已经到期。
- **尝试次数耗尽**：`attempts` 在领取时 +1；达到上限后 `fail` 或回收都进入 `FAILED`，不再领取。
- **重复提交**：第二次 `complete` 看到任务已不是 `RUNNING`，抛 `LeaseLostError`，不会重复计数或重复推进。

## 7. 验收标准

| AC | Given / When / Then | 测试 |
| --- | --- | --- |
| AC-001 | Given 同店 #1、#2 两条 PENDING；When claim；Then 返回 #1，#2 仍 PENDING；#1 完成后可领取 #2 | `tests/test_claim_lease.py::test_ac_001_claim_head_only` |
| AC-002 | Given #1 的 `available_at` 在未来，#2 已到期；When claim；Then 返回 None | `tests/test_claim_lease.py::test_ac_002_future_head_blocks_later` |
| AC-003 | Given 队首为 `BLOCKED` / `RETRY_WAIT`（未到期）/ `UNCERTAIN`；When claim；Then 后面的任务不可领取 | `tests/test_claim_lease.py::test_ac_003_non_claimable_head_blocks_later` |
| AC-004 | Given 一条 PENDING 任务；When claim；Then 状态为 RUNNING，token/expiry 存在，`run_epoch=1`、`attempts=1` | `tests/test_claim_lease.py::test_ac_004_claim_sets_lease_fields` |
| AC-005 | Given 同店两条任务、两个 Worker 同时 claim；Then 只有一个成功，另一个返回 None | `tests/test_claim_lease.py::test_ac_005_concurrent_same_shop_one_winner` |
| AC-006 | Given 两个店各一条任务、两个 Worker 同时 claim；Then 两边都成功且任务不同 | `tests/test_claim_lease.py::test_ac_006_concurrent_cross_shop_both_claim` |
| AC-007 | Given 已领取任务；When renew 在有效期内；Then 延长过期时间并返回新时间；过期后 renew 抛 `LeaseLostError` | `tests/test_claim_lease.py::test_ac_007_renew_extends_and_rejects_expired` |
| AC-008 | Given 已领取任务；When complete；Then SUCCESS、租约清空；再次 complete 抛 `LeaseLostError` | `tests/test_claim_lease.py::test_ac_008_complete_success_and_rejects_duplicate` |
| AC-009 | Given 已领取任务；When 可重试失败；Then RETRY_WAIT + 退避；永久失败或达到上限；Then FAILED | `tests/test_claim_lease.py::test_ac_009_fail_retryable_and_permanent`、`test_ac_009_fail_exhausts_attempts` |
| AC-010 | Given 已领取任务；When mark_uncertain；Then UNCERTAIN、租约清空、不会自动领取 | `tests/test_claim_lease.py::test_ac_010_mark_uncertain_not_claimable` |
| AC-011 | Given 过期 RUNNING（宽限期内/外）；When reap；Then 宽限期内不回收，宽限期外回收为 RETRY_WAIT 或 FAILED，旧提交失败，重复回收幂等 | `tests/test_claim_lease.py::test_ac_011_reap_respects_grace_and_rejects_stale`、`test_ac_011_reap_max_attempts_and_ignores_non_running` |
| AC-012 | Given 非法 RUNNING 无租约或 attempts 越界；When 写入；Then 数据库 CHECK 拒绝 | `tests/test_claim_lease.py::test_ac_012_lease_state_check`、`test_ac_012_attempt_range_checks` |
| AC-013 | Given 延迟任务；When 到期前 claim；Then None；到期后可领取 | `tests/test_claim_lease.py::test_ac_013_delayed_task_not_claimable_until_due` |
| AC-014 | Given 旧执行者；When 被回收并重新领取后执行 complete/renew/fail/mark_uncertain；Then 全部抛 `LeaseLostError`，新执行者可以提交 | `tests/test_claim_lease.py::test_ac_014_stale_token_rejected_for_all_transitions` |
| AC-015 | Given 任务 `attempts == max_attempts`；When claim；Then 返回 None | `tests/test_claim_lease.py::test_ac_015_exhausted_task_not_claimable` |

## 8. 实现约束

- 文件：
  - `app/repositories/tasks.py`：`ClaimedTask`、`LeaseLostError`、`claim_one`、`renew`、`complete`、`fail`、`mark_uncertain`、`reap_expired`
  - `app/config.py`：`retry_base_seconds`、`retry_max_seconds`
  - `app/models/task.py`：CHECK 约束、`(status, lease_expires_at)` 索引
  - `alembic/versions/`：M2 迁移
  - `tests/test_claim_lease.py`：AC 测试
- 仓储函数不 commit，事务由调用方控制；
- 领取提交后再执行任务，不允许在事务中发 HTTP/sleep；
- 所有写操作都带 `lease_token` 与 `run_epoch`。

## 9. 验证命令

```powershell
python scripts/dev.py check
python -m pytest -m concurrency
alembic upgrade head
alembic downgrade -1
alembic upgrade head
```

## 10. 已知假设与待确认

- 严格队首：`RETRY_WAIT` 未到期也会挡住同店后续任务；
- `BLOCKED` / `UNCERTAIN` 在 M2 只作为阻塞，流转留到 M3；
- `attempts` 在领取时递增；
- `renew` 要求租约未过期；`complete` / `fail` / `mark_uncertain` 允许在刚过期但尚未被接管时提交；
- 退避使用确定性指数退避，不加入抖动（抖动留到 Worker 运行时）。

> 上述技术决策已记录在 ADR-0003；产品级 Q1/Q2/Q3/Q8 仍待 PRD review，但不阻塞 M2。
