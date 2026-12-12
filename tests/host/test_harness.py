"""Task 22 验收：Harness 的上下文、预算、停止条件与验收扫描。

对应 tasks-v1.md「Task 22」的 7 条验收标准：

1. Harness 提供上下文记忆的组合与裁剪接口；上下文超出预算时按规则截断，不报错
2. 预算同时覆盖 token 预算与墙钟预算，任一耗尽即触发停止
3. 停止条件同时支持「步数上限」与「验收扫描通过」两种触发
4. 验收扫描在指定 commit 上运行并返回结构化结果
5. Harness 不直接写工单、不直接调外部系统（外部调用只经插件）
6. 单轮修复的 Agent Loop 阶段耗时预算 ≤ 20min（PERF-03 分解项）
7. Harness 不含模型训练/微调/权重相关代码（X5）
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from forgepilot.host.harness.acceptance import (
    CHECK_FAILED,
    CHECK_PASSED,
    AcceptanceScanner,
)
from forgepilot.host.harness.budget import (
    AGENT_LOOP_PHASE_BUDGET_SECONDS,
    Budget,
    BudgetKind,
    estimate_tokens,
)
from forgepilot.host.harness.context import (
    PRIORITY_HISTORY,
    PRIORITY_OPINION,
    PRIORITY_TASK,
    ContextBuilder,
    MemoryItem,
)
from forgepilot.host.harness.stop import StopController, StopReason
from forgepilot.host.plugins.protocols import ArtifactRef, CommandResult

HARNESS_DIR = Path(__file__).resolve().parents[2] / "src" / "forgepilot" / "host" / "harness"


class FakeClock:
    """可控时钟 —— 墙钟预算才能被确定性地验证。"""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class EmptyWorkspace:
    """空的受限工作区 —— Harness 的验收扫描用不到文件。"""

    root = "/workspace"

    async def read(self, path: str) -> Any:
        raise FileNotFoundError(path)

    async def write(self, path: str, content: str) -> None:
        raise PermissionError(path)

    async def list_files(self, path: str = "") -> list[str]:
        return []


class FakeContext:
    def __init__(self, results: dict[str, CommandResult] | None = None) -> None:
        self.workspace = EmptyWorkspace()
        self.commands: list[str] = []
        self._results = results or {}

    async def run_command(self, cmd: str) -> CommandResult:
        self.commands.append(cmd)
        return self._results.get(cmd, CommandResult(command=cmd, exit_code=0, stdout="ok"))

    async def emit_progress(self, step: str, summary: str) -> None:
        return None

    async def append_artifact(self, kind: str, content: bytes) -> ArtifactRef:
        return ArtifactRef(kind=kind, object_key="k", sha256="a" * 64, size=len(content))


# ---------------------------------------------------------------------------
# 验收标准 1：上下文组合与裁剪，超预算按规则截断而不是报错
# ---------------------------------------------------------------------------
def test_context_composes_items_in_priority_order() -> None:
    budget = Budget(max_tokens=1000, max_wall_clock_seconds=60)
    builder = ContextBuilder(budget)
    builder.add(MemoryItem(key="hist", content="历史", priority=PRIORITY_HISTORY))
    builder.add(MemoryItem(key="task", content="任务", priority=PRIORITY_TASK))
    builder.add(MemoryItem(key="op", content="意见", priority=PRIORITY_OPINION))

    context = builder.compose()

    assert [item.key for item in context.items] == ["task", "op", "hist"]
    assert context.dropped == ()


def test_context_drops_lowest_priority_first() -> None:
    budget = Budget(max_tokens=10, max_wall_clock_seconds=60)
    builder = ContextBuilder(budget)
    builder.add(MemoryItem(key="task", content="任务", priority=PRIORITY_TASK, tokens=8))
    builder.add(MemoryItem(key="hist", content="历史摘要", priority=PRIORITY_HISTORY, tokens=8))

    context = builder.compose()

    assert [item.key for item in context.items] == ["task"]
    assert context.dropped == ("hist",)


def test_context_truncates_instead_of_raising() -> None:
    """超出预算**不报错** —— 一次上下文超预算不该让整轮修复失败。"""
    budget = Budget(max_tokens=12, max_wall_clock_seconds=60)
    builder = ContextBuilder(budget)
    builder.add(MemoryItem(key="big", content="很长的内容" * 50, priority=PRIORITY_TASK))

    context = builder.compose()  # 不抛错

    assert context.total_tokens <= 12
    assert len(context.items) == 1
    assert context.items[0].metadata.get("truncated") is True


def test_context_latest_memory_wins() -> None:
    """同 key 的新记忆顶掉旧的。"""
    budget = Budget(max_tokens=1000, max_wall_clock_seconds=60)
    builder = ContextBuilder(budget)
    builder.add(MemoryItem(key="op-1", content="旧意见"))
    builder.add(MemoryItem(key="op-1", content="新意见"))

    context = builder.compose()

    assert len(context.items) == 1
    assert context.items[0].content == "新意见"


def test_context_never_loses_everything() -> None:
    """预算极小时也要保住「有内容」。"""
    budget = Budget(max_tokens=1, max_wall_clock_seconds=60)
    builder = ContextBuilder(budget)
    builder.add(MemoryItem(key="a", content="内容", priority=PRIORITY_TASK))

    context = builder.compose()

    assert not context.is_empty


# ---------------------------------------------------------------------------
# 验收标准 2：预算同时覆盖 token 与墙钟
# ---------------------------------------------------------------------------
def test_token_budget_exhaustion() -> None:
    budget = Budget(max_tokens=100, max_wall_clock_seconds=60)
    assert budget.exhausted_kind() is None

    budget.consume_tokens(100)

    assert budget.exhausted_kind() is BudgetKind.TOKEN
    assert budget.remaining_tokens == 0


def test_wall_clock_budget_exhaustion() -> None:
    clock = FakeClock()
    budget = Budget(max_tokens=1000, max_wall_clock_seconds=60, clock=clock)
    assert budget.exhausted_kind() is None

    clock.advance(61)

    assert budget.exhausted_kind() is BudgetKind.WALL_CLOCK
    assert budget.remaining_seconds == 0


def test_budget_covers_both_kinds_independently() -> None:
    clock = FakeClock()
    budget = Budget(max_tokens=1000, max_wall_clock_seconds=60, clock=clock)

    budget.consume_tokens(1000)
    clock.advance(61)

    assert budget.exhausted_kind() in (BudgetKind.TOKEN, BudgetKind.WALL_CLOCK)


def test_estimate_tokens_scales_with_length() -> None:
    assert estimate_tokens("a" * 400) > estimate_tokens("a" * 40)
    assert estimate_tokens("") >= 1


# ---------------------------------------------------------------------------
# 验收标准 3：停止条件支持步数上限与验收通过
# ---------------------------------------------------------------------------
def test_step_limit_stops_the_loop() -> None:
    budget = Budget(max_tokens=1000, max_wall_clock_seconds=60)
    controller = StopController(max_steps=3, budget=budget)

    assert controller.evaluate(step=2).should_stop is False
    decision = controller.evaluate(step=3)
    assert decision.should_stop is True
    assert decision.reason is StopReason.STEP_LIMIT


def test_acceptance_passed_stops_the_loop() -> None:
    budget = Budget(max_tokens=1000, max_wall_clock_seconds=60)
    controller = StopController(max_steps=10, budget=budget)

    decision = controller.evaluate(step=1, acceptance_passed=True)

    assert decision.should_stop is True
    assert decision.reason is StopReason.ACCEPTANCE_PASSED


def test_acceptance_passed_wins_over_step_limit() -> None:
    """两者同时成立时，「改好了」比「撞上限了」更有信息量。"""
    budget = Budget(max_tokens=1000, max_wall_clock_seconds=60)
    controller = StopController(max_steps=1, budget=budget)

    decision = controller.evaluate(step=1, acceptance_passed=True)

    assert decision.reason is StopReason.ACCEPTANCE_PASSED


def test_budget_exhaustion_triggers_stop() -> None:
    clock = FakeClock()
    budget = Budget(max_tokens=10, max_wall_clock_seconds=60, clock=clock)
    controller = StopController(max_steps=10, budget=budget)

    budget.consume_tokens(10)
    assert controller.evaluate(step=1).reason is StopReason.TOKEN_BUDGET

    clock.advance(61)
    assert controller.evaluate(step=1).reason is StopReason.TOKEN_BUDGET


def test_wall_clock_exhaustion_triggers_stop() -> None:
    clock = FakeClock()
    budget = Budget(max_tokens=1000, max_wall_clock_seconds=60, clock=clock)
    controller = StopController(max_steps=10, budget=budget)

    clock.advance(61)
    decision = controller.evaluate(step=1)

    assert decision.should_stop is True
    assert decision.reason is StopReason.WALL_CLOCK_BUDGET


# ---------------------------------------------------------------------------
# 验收标准 4：验收扫描在指定 commit 上跑并返回结构化结果
# ---------------------------------------------------------------------------
async def test_acceptance_scan_runs_on_the_given_commit() -> None:
    context = FakeContext()
    scanner = AcceptanceScanner(context, commands=("npm test", "npm run lint"))

    result = await scanner.scan("abc123")

    assert result.commit_sha == "abc123"
    assert result.passed is True
    assert context.commands == ["npm test", "npm run lint"]
    assert [check.name for check in result.checks] == ["npm test", "npm run lint"]
    assert all(check.status == CHECK_PASSED for check in result.checks)


async def test_acceptance_scan_stops_at_the_first_failure() -> None:
    """已经失败之后，后面的检查没有信息量。"""
    context = FakeContext(
        {"npm test": CommandResult(command="npm test", exit_code=1, stderr="挂了")}
    )
    scanner = AcceptanceScanner(context, commands=("npm test", "npm run lint"))

    result = await scanner.scan("abc123")

    assert result.passed is False
    assert context.commands == ["npm test"]
    assert result.checks[0].status == CHECK_FAILED
    assert "挂了" in result.checks[0].output


async def test_acceptance_result_is_structured() -> None:
    context = FakeContext()
    scanner = AcceptanceScanner(context, commands=("npm test",))

    payload = (await scanner.scan("sha-1")).to_payload()

    assert payload["commit_sha"] == "sha-1"
    assert payload["passed"] is True
    assert payload["checks"][0]["name"] == "npm test"
    assert "summary" in payload


# ---------------------------------------------------------------------------
# 验收标准 5/6/7：静态约束
# ---------------------------------------------------------------------------
def test_harness_does_not_import_the_domain_layer() -> None:
    """Harness 不写工单，也不直接调外部系统。"""
    offenders: list[str] = []
    for path in sorted(HARNESS_DIR.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if re.search(r"^\s*(from|import)\s+forgepilot\.domain", text, re.MULTILINE):
            offenders.append(path.name)
    assert offenders == [], f"Harness 不得依赖领域层：{offenders}"


def test_harness_does_not_open_network_connections() -> None:
    """外部调用只经插件（TaskContext）。"""
    forbidden = re.compile(r"\b(httpx|requests|aiohttp|socket|asyncpg|psycopg)\b")
    offenders: list[str] = []
    for path in sorted(HARNESS_DIR.rglob("*.py")):
        if forbidden.search(path.read_text(encoding="utf-8")):
            offenders.append(path.name)
    assert offenders == [], f"Harness 不得直接调外部系统：{offenders}"


def test_harness_has_no_model_training_code() -> None:
    """X5 红线：不含训练 / 微调 / 权重相关代码。"""
    forbidden = re.compile(
        r"\b(torch|tensorflow|keras|transformers|peft|accelerate|train_step|fine_tune|loss_fn)\b",
        re.IGNORECASE,
    )
    offenders: list[str] = []
    for path in sorted(HARNESS_DIR.rglob("*.py")):
        if forbidden.search(path.read_text(encoding="utf-8")):
            offenders.append(path.name)
    assert offenders == [], f"Harness 不得含训练相关代码：{offenders}"


def test_agent_loop_phase_budget_is_within_twenty_minutes() -> None:
    """PERF-03：单轮修复的 Agent Loop 阶段 ≤ 20min。"""
    assert AGENT_LOOP_PHASE_BUDGET_SECONDS <= 20 * 60
    assert AGENT_LOOP_PHASE_BUDGET_SECONDS == 1200


def test_budget_is_usable_as_the_phase_budget() -> None:
    budget = Budget(
        max_tokens=100_000,
        max_wall_clock_seconds=AGENT_LOOP_PHASE_BUDGET_SECONDS,
    )
    assert budget.exhausted_kind() is None
    assert budget.state().value == "ok"


def test_acceptance_scanner_uses_the_plugin_boundary() -> None:
    """验收扫描跑命令走 TaskContext，不自己开进程。"""
    context: Any = FakeContext()
    scanner = AcceptanceScanner(context, commands=("npm test",))

    assert scanner._context is context
