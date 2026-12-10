"""故障注入。

design §3.5.1：``FAULT_INJECTION=adapters.git:unavailable`` 之类的环境变量，
命中时适配器按指定模式失败。支持四种模式：

- ``unavailable`` —— 依赖不可用（E2）
- ``timeout`` —— 调用超时（E1）
- ``bad_data`` —— 返回坏数据（E3）
- ``slow`` —— 响应慢到触发超时（E1）

多个注入用逗号分隔：``FAULT_INJECTION=adapters.git:unavailable,adapters.ci:timeout``。

**注入点只在环境变量**：被测代码里没有任何「测试分支」，故障注入与生产代码
走同一条路径，因此 AC-08 的用例测的是系统本身而不是注入器。
"""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass
from enum import StrEnum

from forgepilot.adapters.errors import BadDataError, DependencyUnavailableError

FAULT_INJECTION_ENV = "FAULT_INJECTION"

#: 注入目标前缀，``adapters.git`` 里的 ``adapters`` 是命名空间
NAMESPACE = "adapters"


class FaultMode(StrEnum):
    UNAVAILABLE = "unavailable"
    TIMEOUT = "timeout"
    BAD_DATA = "bad_data"
    SLOW = "slow"


@dataclass(frozen=True)
class FaultSpec:
    """一条注入规则。"""

    adapter: str
    mode: FaultMode

    @property
    def target(self) -> str:
        return f"{NAMESPACE}.{self.adapter}"


def parse_fault_specs(raw: str | None) -> dict[str, FaultSpec]:
    """解析 ``FAULT_INJECTION``，返回 ``{适配器名: 规则}``。

    解析不了的条目直接忽略而不是抛错 —— 故障注入是运维开关，
    配错一个字不该让整个服务起不来。
    """
    if not raw:
        return {}
    specs: dict[str, FaultSpec] = {}
    for chunk in raw.split(","):
        item = chunk.strip()
        if not item:
            continue
        target, _, mode_text = item.partition(":")
        if not mode_text:
            continue
        target = target.strip()
        if target.startswith(f"{NAMESPACE}."):
            target = target[len(NAMESPACE) + 1 :]
        adapter = target.strip()
        try:
            mode = FaultMode(mode_text.strip())
        except ValueError:
            continue
        if adapter:
            specs[adapter] = FaultSpec(adapter=adapter, mode=mode)
    return specs


class FaultInjector:
    """按环境变量决定本次调用是否注入故障。

    每次调用都重新读环境变量（按原始字符串缓存解析结果），
    这样测试可以在同一进程内切换注入目标。
    """

    def __init__(self, env: dict[str, str] | None = None) -> None:
        self._env = env if env is not None else os.environ
        self._cached_raw: str | None = None
        self._cached: dict[str, FaultSpec] = {}

    def current(self) -> dict[str, FaultSpec]:
        raw = self._env.get(FAULT_INJECTION_ENV)
        if raw != self._cached_raw:
            self._cached_raw = raw
            self._cached = parse_fault_specs(raw)
        return self._cached

    def spec_for(self, adapter: str) -> FaultSpec | None:
        return self.current().get(adapter)

    async def maybe_fail(self, adapter: str, timeout_seconds: float) -> None:
        """命中注入规则时按模式失败；未命中则原样返回。"""
        spec = self.spec_for(adapter)
        if spec is None:
            return
        match spec.mode:
            case FaultMode.UNAVAILABLE:
                raise DependencyUnavailableError(f"故障注入：{spec.target} 不可用", adapter=adapter)
            case FaultMode.TIMEOUT:
                raise TimeoutError(f"故障注入：{spec.target} 超时")
            case FaultMode.BAD_DATA:
                raise BadDataError(f"故障注入：{spec.target} 返回坏数据", adapter=adapter)
            case FaultMode.SLOW:
                # 睡到必然超过调用超时，由超时机制收敛为 E1
                await asyncio.sleep(timeout_seconds * 2 + 0.01)
