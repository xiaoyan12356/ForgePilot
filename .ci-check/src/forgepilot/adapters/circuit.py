"""熔断器。

对应 design §8.4：

====================  ============================================
打开条件              连续 5 次失败，或 30s 内失败率 > 50%
半开                  30s 后放 1 个探测请求
打开后行为            快速失败（不排队等待），错误码 ``DEPENDENCY_UNAVAILABLE``
恢复                  探测成功 2 次后关闭
粒度                  每个适配器独立；模型按 provider + model 维度
====================  ============================================

失败率规则需要**最小样本数**：1 次失败 / 1 次请求的失败率是 100%，
若直接生效则「连续 5 次失败」这条规则将永不被触发，与设计意图冲突。
因此失败率规则只在窗口内请求数达到 ``min_calls`` 时才参与判定。
"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum


class CircuitState(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


@dataclass(frozen=True)
class CircuitConfig:
    """熔断参数（默认值取自 design §8.4）。"""

    #: 为 False 时熔断器永不打开（VM / 本地设备等「不可用即降级」的依赖）
    enabled: bool = True
    failure_threshold: int = 5
    window_seconds: float = 30.0
    failure_rate_threshold: float = 0.5
    min_calls: int = 10
    half_open_after_seconds: float = 30.0
    recovery_successes: int = 2


@dataclass
class _Window:
    """滑动窗口内的调用记录。"""

    events: deque[tuple[float, bool]] = field(default_factory=deque)
    consecutive_failures: int = 0
    half_open_successes: int = 0

    def prune(self, now: float, window_seconds: float) -> None:
        cutoff = now - window_seconds
        while self.events and self.events[0][0] < cutoff:
            self.events.popleft()


class CircuitBreaker:
    """单适配器一个熔断器实例。"""

    def __init__(
        self,
        name: str,
        config: CircuitConfig | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.name = name
        self.config = config or CircuitConfig()
        self._clock = clock
        self._window = _Window()
        self._state = CircuitState.CLOSED
        self._opened_at = 0.0
        self._probe_in_flight = False

    # -- 状态 ---------------------------------------------------------------
    @property
    def state(self) -> CircuitState:
        """当前状态；OPEN 超过半开等待时间后自动进入 HALF_OPEN。"""
        if (
            self._state is CircuitState.OPEN
            and self._clock() - self._opened_at >= self.config.half_open_after_seconds
        ):
            self._state = CircuitState.HALF_OPEN
            self._window.half_open_successes = 0
            self._probe_in_flight = False
        return self._state

    @property
    def is_open(self) -> bool:
        return self.state is CircuitState.OPEN

    # -- 闸门 ---------------------------------------------------------------
    def allow_request(self) -> bool:
        """是否放行本次调用。

        CLOSED 放行；OPEN 直接拒绝（快速失败，不排队）；HALF_OPEN 只放行 1 个探测请求。
        """
        state = self.state
        if state is CircuitState.CLOSED:
            return True
        if state is CircuitState.OPEN:
            return False
        if self._probe_in_flight:
            return False
        self._probe_in_flight = True
        return True

    # -- 记账 ---------------------------------------------------------------
    def record_success(self) -> None:
        now = self._clock()
        self._window.prune(now, self.config.window_seconds)
        self._window.events.append((now, True))
        self._window.consecutive_failures = 0
        self._probe_in_flight = False
        if self._state is CircuitState.HALF_OPEN:
            self._window.half_open_successes += 1
            if self._window.half_open_successes >= self.config.recovery_successes:
                self._close()

    def record_failure(self) -> None:
        now = self._clock()
        self._window.prune(now, self.config.window_seconds)
        self._window.events.append((now, False))
        self._window.consecutive_failures += 1
        self._probe_in_flight = False
        if self._state is CircuitState.HALF_OPEN:
            # 探测失败 → 回到 OPEN，重新计时
            self._open(now)
            return
        if self._should_open():
            self._open(now)

    # -- 内部 ---------------------------------------------------------------
    def _should_open(self) -> bool:
        if not self.config.enabled:
            return False
        if self._window.consecutive_failures >= self.config.failure_threshold:
            return True
        total = len(self._window.events)
        if total < self.config.min_calls:
            return False
        failures = sum(1 for _, ok in self._window.events if not ok)
        return failures / total > self.config.failure_rate_threshold

    def _open(self, now: float) -> None:
        self._state = CircuitState.OPEN
        self._opened_at = now
        self._window.half_open_successes = 0

    def _close(self) -> None:
        self._state = CircuitState.CLOSED
        self._window.events.clear()
        self._window.consecutive_failures = 0
        self._window.half_open_successes = 0
