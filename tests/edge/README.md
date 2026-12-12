# 边界场景用例套件（proposal §3.3 EDGE-01~EDGE-26）

Task 37 的产出。**编号 ↔ 用例一一对应**，函数名以 `test_edge_NN_` 开头，
用例文件为 `tests/edge/test_edge_cases.py`。

**已落地的编号**（13 条，全部为真断言 —— 没有占位用例）：

| 编号 | 场景 | 用例 |
|---|---|---|
| EDGE-02 | Git 不可用 | `test_edge_02_git_unavailable_fails_at_push_and_keeps_changes` |
| EDGE-03 | CI 不可用 | `test_edge_03_ci_unavailable_is_unverifiable_and_gate_rejects` |
| EDGE-08 | 同一张单被两人同时开工 | `test_edge_08_second_worker_cannot_start_same_ticket` |
| EDGE-12 | 合入执行中失败 | `test_edge_12_merge_failure_keeps_ticket_and_allows_retry` |
| EDGE-13 | PR 被人在平台侧直接合入 | `test_edge_13_external_merge_is_read_back` |
| EDGE-15 | 已合入的 PR 发起返修 | `test_edge_15_request_changes_after_merge_is_rejected` |
| EDGE-17 | 权限变更（离职） | `test_edge_17_resigned_account_cannot_act` |
| EDGE-19 | 越权访问 | `test_edge_19_unauthorized_access_is_denied` |
| EDGE-21 | 今天没有可处理的单 | `test_edge_21_empty_list_returns_empty_not_error` |
| EDGE-22 | 一单多 PR | `test_edge_22_current_unmerged_pr_is_the_deliverable` |
| EDGE-23 | round 与 PR 的对应 | `test_edge_23_each_round_has_at_most_one_deliverable_pr` |
| EDGE-25 | 非模块 owner 试图合入 | `test_edge_25_non_module_owner_cannot_merge` |
| EDGE-26 | 客户端传 `target_status` | `test_edge_26_client_cannot_specify_target_status` |

**待补的编号**（13 条）：

| 编号 | 场景 | 备注 |
|---|---|---|
| EDGE-01 | TAPD 不可用 | 需走 `orchestration/sync/service.py` 的降级路径 |
| EDGE-04 | 模型不可用 / 限流 | 需走初筛的重试与「系统原因」标注 |
| EDGE-05 | 模型返回坏数据 | 需走初筛的坏数据丢弃路径 |
| EDGE-06 | 服务重启 / 进程被杀 | 需走 `workers/resume.py` 的续跑 |
| EDGE-07 | 任务超时 / Agent 跑飞 | 需走熔断路径 |
| EDGE-09 | 返修期间目标分支被推进 | 需走下一轮重放 |
| EDGE-10 | 用户手工改了同一分支 | 需走沙箱的脏工作区检测 |
| EDGE-11 | 人在修复期间改了需求 | 需走 TAPD 正文变更触发重新初筛 |
| EDGE-14 | 返修意见提了但 Agent 没改 | 需走意见状态机（`domain/review/opinions.py`） |
| EDGE-16 | 工单在 TAPD 侧被删除 / 关闭 | 需走同步的「外部已关闭」标记 |
| EDGE-18 | 本地执行器断连 | 需走「环境不可用」而非「修复失败」 |
| EDGE-20 | 非工作时间的同步与调度 | 需核对 Asia/Shanghai 时区口径 |
| EDGE-24 | 初筛触发竞态 | 需走「后到者作废」 |

**为什么先落这 13 条**：它们是本轮实现里**已经摸清 API** 的边界（验证服务、
合入执行、PR 服务、命令集、能力判定、查询接口），断言可以落在真实的领域
行为上。剩下的 13 条依赖 worker / 沙箱 / 调度器的端到端路径，需要先读那些
模块的实际接口。

**不做占位用例**：一个「不验证任何行为、只标着编号」的用例看起来是齐了，
实际上什么都没验 —— 那正是 proposal X13 不做的「看起来像」的东西。

## 故障注入

`FAULT_INJECTION` 环境变量（`adapters/fault.py` 的 `FAULT_INJECTION_ENV`），
格式 `adapters.<名字>:<模式>`，多个用逗号分隔：

```bash
FAULT_INJECTION=adapters.git:unavailable,adapters.ci:timeout
```

模式：`unavailable` / `timeout` / `bad_data` / `slow`。
解析不了的条目**直接忽略**（故障注入是运维开关，配错一个字不该让服务起不来）。

**用例不修改被测代码** —— 故障一律经环境变量注入。
