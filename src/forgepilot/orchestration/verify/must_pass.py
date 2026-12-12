"""必跑用例集的映射与**每单绑定**（proposal A9）。

A9 的原文：「``must_pass`` 用例集怎么定 —— 每单绑定：按工单所属模块映射到一组
固定用例；**工单可覆盖**」。proposal §3.1 也写着「变更需走评审」。

因此这里有**两层**：

1. **模块映射**（:data:`MODULE_MUST_PASS`）—— 规则随代码走，改它等于改规则
2. **工单上的绑定**（``tickets.must_pass_case_ids``）—— 一旦绑定就不再随模块
   映射变化；工单要改用例集，走评审改自己那一行

绑定只在工单**首次**验证时写入；工单也可以一开始就自己指定（覆盖模块映射）。
"""

from __future__ import annotations

from collections.abc import Mapping

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from forgepilot.adapters.db.models import Ticket

#: 模块 → 必跑用例集。每组第一个是**原 Bug 复现**用例，其后是模块冒烟用例。
MODULE_MUST_PASS: Mapping[str, tuple[str, ...]] = {
    "交易": ("TX-REPRO-001", "TX-SMOKE-001"),
    "支付": ("PAY-REPRO-001", "PAY-SMOKE-001"),
}

#: 未知模块的兜底用例集 —— 宁可跑一个通用用例，也不要因为模块名没登记就
#: 变成「没有必跑用例」，那样闸门会失去意义。
DEFAULT_MUST_PASS: tuple[str, ...] = ("CORE-REPRO-001", "CORE-SMOKE-001")


def module_must_pass(module: str) -> tuple[str, ...]:
    """模块对应的必跑用例集。"""
    return MODULE_MUST_PASS.get(module, DEFAULT_MUST_PASS)


async def bind_must_pass(session: AsyncSession, ticket: Ticket) -> list[str]:
    """确保工单上有一份绑定的必跑用例集，返回这份用例集。

    已绑定 → 原样返回（每单绑定，变更需走评审）。
    未绑定 → 按模块映射写入工单。
    """
    if ticket.must_pass_case_ids:
        return list(ticket.must_pass_case_ids)

    bound = list(module_must_pass(ticket.module))
    await session.execute(
        update(Ticket).where(Ticket.id == ticket.id).values(must_pass_case_ids=bound)
    )
    ticket.must_pass_case_ids = bound
    return bound


__all__ = [
    "DEFAULT_MUST_PASS",
    "MODULE_MUST_PASS",
    "bind_must_pass",
    "module_must_pass",
]
