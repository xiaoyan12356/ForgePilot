"""熔断器单元测试（design §8.4）。"""

from __future__ import annotations

from forgepilot.adapters.circuit import CircuitBreaker, CircuitConfig, CircuitState
from tests.adapters.conftest import FakeClock


def state_of(breaker: CircuitBreaker) -> CircuitState:
    """重新读取状态，避免断言把属性窄化成上一个字面量类型。"""
    return breaker.state


def make_breaker(config: CircuitConfig | None = None) -> tuple[CircuitBreaker, FakeClock]:
    clock = FakeClock()
    return CircuitBreaker("test", config, clock=clock), clock


def test_opens_after_five_consecutive_failures() -> None:
    breaker, _ = make_breaker()
    for _ in range(4):
        breaker.record_failure()
        assert state_of(breaker) == CircuitState.CLOSED
    breaker.record_failure()
    assert state_of(breaker) == CircuitState.OPEN


def test_open_fast_fails() -> None:
    breaker, _ = make_breaker()
    for _ in range(5):
        breaker.record_failure()
    assert breaker.allow_request() is False


def test_half_open_after_30_seconds_allows_one_probe() -> None:
    breaker, clock = make_breaker()
    for _ in range(5):
        breaker.record_failure()
    clock.advance(30)
    assert state_of(breaker) == CircuitState.HALF_OPEN
    assert breaker.allow_request() is True
    # 半开期间只放行一个探测请求
    assert breaker.allow_request() is False


def test_closes_after_two_successful_probes() -> None:
    breaker, clock = make_breaker()
    for _ in range(5):
        breaker.record_failure()
    clock.advance(30)
    assert breaker.allow_request() is True
    breaker.record_success()
    assert state_of(breaker) == CircuitState.HALF_OPEN
    assert breaker.allow_request() is True
    breaker.record_success()
    assert state_of(breaker) == CircuitState.CLOSED


def test_failed_probe_reopens_circuit() -> None:
    breaker, clock = make_breaker()
    for _ in range(5):
        breaker.record_failure()
    clock.advance(30)
    assert breaker.allow_request() is True
    breaker.record_failure()
    assert state_of(breaker) == CircuitState.OPEN
    # 重新计时，30s 内仍不放行
    clock.advance(10)
    assert breaker.allow_request() is False


def test_failure_rate_opens_circuit() -> None:
    """30s 内失败率 > 50% 且样本数达标时打开。"""
    breaker, _ = make_breaker(CircuitConfig(min_calls=4))
    breaker.record_failure()
    breaker.record_success()
    breaker.record_failure()
    breaker.record_success()
    breaker.record_failure()
    breaker.record_success()
    breaker.record_failure()
    assert state_of(breaker) == CircuitState.OPEN


def test_failure_rate_ignores_small_samples() -> None:
    """样本数不足时不按失败率判定，避免 1 次失败 / 1 次请求就打开。"""
    breaker, _ = make_breaker(CircuitConfig(min_calls=10))
    breaker.record_failure()
    assert state_of(breaker) == CircuitState.CLOSED


def test_disabled_circuit_never_opens() -> None:
    breaker, _ = make_breaker(CircuitConfig(enabled=False))
    for _ in range(20):
        breaker.record_failure()
    assert state_of(breaker) == CircuitState.CLOSED
    assert breaker.allow_request() is True


def test_failures_outside_window_do_not_accumulate() -> None:
    """滑动窗口外的失败不计入连续失败数。"""
    breaker, clock = make_breaker()
    for _ in range(4):
        breaker.record_failure()
    clock.advance(31)
    breaker.record_success()
    breaker.record_failure()
    assert state_of(breaker) == CircuitState.CLOSED
