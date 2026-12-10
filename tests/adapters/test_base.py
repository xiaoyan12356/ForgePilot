"""Task 3 验收：适配器协议、故障注入矩阵、重试与熔断。

对应 tasks-v1.md「Task 3: 实现适配器层基类与故障注入机制」的七条验收标准。
"""

from __future__ import annotations

import inspect
from pathlib import Path
from typing import Any

import pytest

from forgepilot.adapters.base import (
    AdapterPolicy,
    BaseAdapter,
    Health,
    RestAdapter,
    RestRequest,
    RestResponse,
)
from forgepilot.adapters.ci import CiAdapter
from forgepilot.adapters.errors import (
    AdapterError,
    BadDataError,
    DependencyUnavailableError,
    TransientError,
)
from forgepilot.adapters.fault import FAULT_INJECTION_ENV, FaultMode
from forgepilot.adapters.git import GitAdapter
from forgepilot.adapters.local_device import LocalDeviceAdapter
from forgepilot.adapters.model import ModelAdapter, ModelRequest
from forgepilot.adapters.tapd import TapdAdapter
from forgepilot.adapters.vm import VmAdapter
from tests.adapters.conftest import FakeTransport, RecordingSleep

ADAPTER_CLASSES: tuple[type[RestAdapter], ...] = (
    TapdAdapter,
    GitAdapter,
    CiAdapter,
    ModelAdapter,
    VmAdapter,
    LocalDeviceAdapter,
)

#: 故障模式 → 期望抛出的异常类型
EXPECTED_ERRORS: dict[FaultMode, type[Exception]] = {
    FaultMode.UNAVAILABLE: DependencyUnavailableError,
    FaultMode.TIMEOUT: TransientError,
    FaultMode.BAD_DATA: BadDataError,
    FaultMode.SLOW: TransientError,
}

#: 测试用的短超时，避免 slow 模式真的睡很久
TEST_TIMEOUT = 0.05


def build_adapter(
    adapter_cls: type[RestAdapter],
    transport: FakeTransport,
    sleep: RecordingSleep,
    **overrides: Any,
) -> RestAdapter:
    policy = AdapterPolicy(
        max_retries=adapter_cls.policy.max_retries,
        timeout_seconds=TEST_TIMEOUT,
        circuit=adapter_cls.policy.circuit,
    )
    return adapter_cls(
        base_url="http://adapter.test",
        transport=transport,
        sleep=sleep,
        policy=policy,
        **overrides,
    )


# ---------------------------------------------------------------------------
# 验收标准 1：六个适配器均实现 Adapter 协议（call / health），call 为 async
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("adapter_cls", ADAPTER_CLASSES)
def test_adapter_implements_protocol(adapter_cls: type[RestAdapter]) -> None:
    adapter = adapter_cls(base_url="http://adapter.test", transport=FakeTransport())
    assert isinstance(adapter, BaseAdapter)
    assert isinstance(adapter.name, str)
    assert adapter.name
    assert inspect.iscoroutinefunction(adapter.call)
    health = adapter.health
    assert isinstance(health, Health)
    assert health.name == adapter.name
    assert health.healthy is True


@pytest.mark.parametrize("adapter_cls", ADAPTER_CLASSES)
def test_adapter_names_are_unique(adapter_cls: type[RestAdapter]) -> None:
    names = [cls.name for cls in ADAPTER_CLASSES]
    assert len(set(names)) == len(names)


# ---------------------------------------------------------------------------
# 验收标准 2：每个适配器可被 FAULT_INJECTION 命中，4 种模式
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("adapter_cls", ADAPTER_CLASSES)
@pytest.mark.parametrize("mode", list(FaultMode))
async def test_fault_injection_matrix(
    adapter_cls: type[RestAdapter],
    mode: FaultMode,
    monkeypatch: pytest.MonkeyPatch,
    fake_transport: FakeTransport,
    recording_sleep: RecordingSleep,
) -> None:
    monkeypatch.setenv(FAULT_INJECTION_ENV, f"adapters.{adapter_cls.name}:{mode}")
    adapter = build_adapter(adapter_cls, fake_transport, recording_sleep)

    with pytest.raises(EXPECTED_ERRORS[mode]) as exc_info:
        await adapter.call(RestRequest("GET", "/ping", idempotency_key="idem-1"))

    assert isinstance(exc_info.value, AdapterError)
    # 在重试上限内终止
    assert adapter.last_attempt_count <= adapter.policy.max_retries + 1
    # 注入命中时不应真正打到外部系统
    assert fake_transport.calls == []


@pytest.mark.parametrize("adapter_cls", ADAPTER_CLASSES)
async def test_fault_injection_not_configured_calls_through(
    adapter_cls: type[RestAdapter],
    monkeypatch: pytest.MonkeyPatch,
    fake_transport: FakeTransport,
    recording_sleep: RecordingSleep,
) -> None:
    monkeypatch.delenv(FAULT_INJECTION_ENV, raising=False)
    adapter = build_adapter(adapter_cls, fake_transport, recording_sleep)

    response = await adapter.call(RestRequest("GET", "/ping", idempotency_key="idem-1"))

    assert isinstance(response, RestResponse)
    assert len(fake_transport.calls) == 1
    call = fake_transport.calls[0]
    assert call["url"].startswith("http://adapter.test")
    assert call["url"].endswith("/ping")
    assert call["method"] == "GET"


# ---------------------------------------------------------------------------
# 验收标准 3：熔断 —— 连续 5 次失败后打开，快速失败，30s 后半开，2 次成功恢复
# ---------------------------------------------------------------------------
async def test_circuit_opens_after_consecutive_failures(
    monkeypatch: pytest.MonkeyPatch,
    fake_transport: FakeTransport,
    recording_sleep: RecordingSleep,
) -> None:
    monkeypatch.setenv(FAULT_INJECTION_ENV, "adapters.git:unavailable")
    adapter = build_adapter(GitAdapter, fake_transport, recording_sleep)

    for _ in range(5):
        with pytest.raises(AdapterError):
            await adapter.call(RestRequest("GET", "/ping", idempotency_key="idem-1"))

    assert adapter.breaker.state == "open"
    assert adapter.health.healthy is False


async def test_circuit_open_fails_fast_without_retry(
    monkeypatch: pytest.MonkeyPatch,
    fake_transport: FakeTransport,
    recording_sleep: RecordingSleep,
) -> None:
    """熔断打开后直接快速失败，不再重试、不再打外部系统。"""
    monkeypatch.setenv(FAULT_INJECTION_ENV, "adapters.git:unavailable")
    adapter = build_adapter(GitAdapter, fake_transport, recording_sleep)
    for _ in range(5):
        with pytest.raises(AdapterError):
            await adapter.call(RestRequest("GET", "/ping", idempotency_key="idem-1"))
    attempts_before = adapter.last_attempt_count
    delays_before = len(recording_sleep.delays)

    with pytest.raises(DependencyUnavailableError):
        await adapter.call(RestRequest("GET", "/ping", idempotency_key="idem-2"))

    assert adapter.last_attempt_count == attempts_before
    assert len(recording_sleep.delays) == delays_before


async def test_circuit_half_opens_after_30s_and_closes_after_two_successes(
    monkeypatch: pytest.MonkeyPatch,
    fake_transport: FakeTransport,
    recording_sleep: RecordingSleep,
) -> None:
    from tests.adapters.conftest import FakeClock

    clock = FakeClock()
    monkeypatch.setenv(FAULT_INJECTION_ENV, "adapters.git:unavailable")
    adapter = GitAdapter(
        base_url="http://adapter.test",
        transport=fake_transport,
        sleep=recording_sleep,
        clock=clock,
        policy=AdapterPolicy(max_retries=0, timeout_seconds=TEST_TIMEOUT),
    )
    for _ in range(5):
        with pytest.raises(AdapterError):
            await adapter.call(RestRequest("GET", "/ping", idempotency_key="idem-1"))
    assert adapter.breaker.state == "open"

    # 未到 30s 仍是 open
    clock.advance(29)
    assert adapter.breaker.state == "open"

    # 到 30s 进入半开
    clock.advance(2)
    assert adapter.breaker.state == "half_open"

    # 探测成功一次还不够
    monkeypatch.delenv(FAULT_INJECTION_ENV, raising=False)
    await adapter.call(RestRequest("GET", "/ping", idempotency_key="idem-2"))
    assert adapter.breaker.state == "half_open"

    # 探测连续成功 2 次后关闭
    await adapter.call(RestRequest("GET", "/ping", idempotency_key="idem-3"))
    assert adapter.breaker.state == "closed"
    assert adapter.health.healthy is True


# ---------------------------------------------------------------------------
# 验收标准 4：指数退避 1s → 2s → 4s，带 ±20% 抖动，最多重试 3 次
# ---------------------------------------------------------------------------
async def test_backoff_is_exponential_with_jitter(
    monkeypatch: pytest.MonkeyPatch,
    fake_transport: FakeTransport,
    recording_sleep: RecordingSleep,
) -> None:
    monkeypatch.setenv(FAULT_INJECTION_ENV, "adapters.git:unavailable")
    adapter = build_adapter(GitAdapter, fake_transport, recording_sleep)

    with pytest.raises(AdapterError):
        await adapter.call(RestRequest("GET", "/ping", idempotency_key="idem-1"))

    delays = recording_sleep.delays
    assert len(delays) == 3, f"最多重试 3 次，实际 {len(delays)}"
    for index, expected in enumerate((1.0, 2.0, 4.0)):
        low, high = expected * 0.8, expected * 1.2
        assert low <= delays[index] <= high, (
            f"第 {index} 次退避 {delays[index]} 不在 [{low}, {high}]"
        )


async def test_non_idempotent_request_is_not_retried(
    monkeypatch: pytest.MonkeyPatch,
    fake_transport: FakeTransport,
    recording_sleep: RecordingSleep,
) -> None:
    """无幂等键的请求失败后不自动重试（design §8.3：重试必须幂等）。"""
    monkeypatch.setenv(FAULT_INJECTION_ENV, "adapters.git:unavailable")
    adapter = build_adapter(GitAdapter, fake_transport, recording_sleep)

    with pytest.raises(AdapterError):
        await adapter.call(RestRequest("GET", "/ping"))

    assert adapter.last_attempt_count == 1
    assert recording_sleep.delays == []


# ---------------------------------------------------------------------------
# 验收标准 5：每次调用记录指标
# ---------------------------------------------------------------------------
async def test_metrics_are_recorded(
    monkeypatch: pytest.MonkeyPatch,
    fake_transport: FakeTransport,
    recording_sleep: RecordingSleep,
) -> None:
    from prometheus_client import REGISTRY

    monkeypatch.delenv(FAULT_INJECTION_ENV, raising=False)
    adapter = build_adapter(GitAdapter, fake_transport, recording_sleep)

    def total(adapter_name: str, outcome: str) -> float:
        value = REGISTRY.get_sample_value(
            "forgepilot_adapter_requests_total",
            {"adapter": adapter_name, "outcome": outcome},
        )
        return value or 0.0

    before = total("git", "success")
    await adapter.call(RestRequest("GET", "/ping", idempotency_key="idem-1"))
    assert total("git", "success") == before + 1

    state = REGISTRY.get_sample_value("forgepilot_adapter_circuit_state", {"adapter": "git"})
    assert state is not None


async def test_metrics_record_failures(
    monkeypatch: pytest.MonkeyPatch,
    fake_transport: FakeTransport,
    recording_sleep: RecordingSleep,
) -> None:
    from prometheus_client import REGISTRY

    monkeypatch.setenv(FAULT_INJECTION_ENV, "adapters.git:unavailable")
    adapter = build_adapter(GitAdapter, fake_transport, recording_sleep)
    with pytest.raises(AdapterError):
        await adapter.call(RestRequest("GET", "/ping", idempotency_key="idem-1"))

    value = REGISTRY.get_sample_value(
        "forgepilot_adapter_requests_total",
        {"adapter": "git", "outcome": "DEPENDENCY_UNAVAILABLE"},
    )
    assert value is not None
    assert value >= 1


# ---------------------------------------------------------------------------
# 验收标准 6：参数化测试覆盖 6 适配器 × 4 注入模式
# ---------------------------------------------------------------------------
def test_matrix_covers_all_adapters_and_modes() -> None:
    assert len(ADAPTER_CLASSES) == 6
    assert len(list(FaultMode)) == 4
    assert set(EXPECTED_ERRORS) == set(FaultMode)


# ---------------------------------------------------------------------------
# 验收标准 7：故障注入只经环境变量生效，代码中无测试专用分支
# ---------------------------------------------------------------------------
def test_no_test_only_branches_in_adapter_source() -> None:
    adapters_dir = Path(__file__).resolve().parents[2] / "src" / "forgepilot" / "adapters"
    forbidden = ("PYTEST_CURRENT_TEST", "import pytest", "unittest.mock", "if testing")
    offenders: list[str] = []
    for path in sorted(adapters_dir.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        for marker in forbidden:
            if marker in text:
                offenders.append(f"{path.name}: {marker}")
    assert not offenders, f"适配器层出现测试专用分支：{offenders}"


def test_fault_injection_reads_env_only() -> None:
    """注入规则只能来自环境变量，没有其它入口。"""
    from forgepilot.adapters.fault import FaultInjector

    injector = FaultInjector(env={FAULT_INJECTION_ENV: "adapters.git:unavailable"})
    assert injector.spec_for("git") is not None
    assert injector.spec_for("ci") is None
    assert FaultInjector(env={}).spec_for("git") is None


async def test_model_health_aggregates_provider_breakers(
    monkeypatch: pytest.MonkeyPatch,
    fake_transport: FakeTransport,
    recording_sleep: RecordingSleep,
) -> None:
    """模型按 provider+model 分熔断，健康状态必须聚合反映（不能永远 closed）。"""
    monkeypatch.setenv(FAULT_INJECTION_ENV, "adapters.model:unavailable")
    adapter = build_adapter(ModelAdapter, fake_transport, recording_sleep)

    # 一次调用最多 4 次尝试，熔断需连续 5 次失败 —— 调用两次才会打开
    for index in range(2):
        with pytest.raises(AdapterError):
            await adapter.call(
                ModelRequest(
                    "POST",
                    "/chat/completions",
                    idempotency_key=f"idem-{index}",
                    provider="acme",
                    model="gpt-x",
                )
            )

    health = adapter.health
    assert health.detail["breakers"] == 1
    assert health.detail["open_breakers"] == 1
    assert health.healthy is False
