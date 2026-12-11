"""工单状态机的转换表 —— 合法流转的**唯一事实源**（design §4.6 / ADR-011）。

design §4.6 的原始表::

    TRANSITIONS = {
        ("分析中",       "submit_missing_info", None): {},          # 非合法转换
        ("待修复·待补充", "submit_missing_info", "分析中"): {...},
        ("待修复·已就绪", "start_repair",       "修复中"): {...},
        ("待评审",       "request_changes",    "修复中"): {...},
        ("待评审",       "merge",              "已完成"): {...},
        ("分析中",       "re_triage",          "分析中"): {...},
        ("失败",         "re_triage",          "分析中"): {...},
    }

本模块把这份表**补全为 7 状态 × 5 命令 = 35 种组合**：合法组合带目标状态与副作用，
其余组合显式标记为「非合法转换」。这样 ``TRANSITIONS`` 可直接枚举，新增状态或命令时
漏掉的组合会以「缺项」的形式暴露，而不是静默落到「未命中」。

本模块一共声明**三条通道**，它们共用同一张状态图：

============  ==========================================  ==========================
通道          合法性判据                                  触发者
============  ==========================================  ==========================
命令          :data:`TRANSITIONS`（命令 → 目标状态）        客户端（5 个封闭命令）
外部          :data:`EXTERNAL_TRANSITIONS`（TAPD 映射）     TAPD 同步作业
事件          :data:`STATE_GRAPH`（design §2.3.1 状态图）   领域事件（如 ``ticket.triaged``）
============  ==========================================  ==========================

**状态写入始终只有一个出口**（:mod:`forgepilot.domain.tickets.state_machine`）。

> **不要用 ``StrEnum`` 的成员做字典键**：``enum.Enum.__hash__`` 基于成员**名字**而非值，
> ``Command.MERGE`` 与字符串 ``"merge"`` 哈希不同，查表会全部落空。
> 因此这里的命令与状态都用普通字符串常量。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from forgepilot.adapters.db.models import TICKET_STATUS

# --------------------------------------------------------------------------
# 命令集（design §2.3.1b「客户端命令集（封闭）」）
# --------------------------------------------------------------------------
START_REPAIR = "start_repair"
SUBMIT_MISSING_INFO = "submit_missing_info"
RE_TRIAGE = "re_triage"
REQUEST_CHANGES = "request_changes"
MERGE = "merge"

COMMANDS: tuple[str, ...] = (
    START_REPAIR,
    SUBMIT_MISSING_INFO,
    RE_TRIAGE,
    REQUEST_CHANGES,
    MERGE,
)

#: 本地工单状态（与 design §4.6 一致）
ANALYZING = "分析中"
NEED_INFO = "待修复·待补充"
READY = "待修复·已就绪"
FIXING = "修复中"
IN_REVIEW = "待评审"
DONE = "已完成"
FAILED = "失败"


class EffectKind(StrEnum):
    """转换产生的副作用类型。"""

    #: 开启新轮次（写 ticket_rounds）
    OPEN_ROUND = "open_round"
    #: 向其它模块发命令事件（``command.<命令名>``）
    EMIT_COMMAND_EVENT = "emit_command_event"
    #: 清空初筛结论（``triage_state`` 回到 pending），等待重新初筛
    RESET_TRIAGE = "reset_triage"


@dataclass(frozen=True)
class Effect:
    """一个副作用。"""

    kind: EffectKind
    params: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Transition:
    """一条转换规则。

    ``to_status`` 为 None 表示**非合法转换** —— 与 design §4.6 里那条
    ``("分析中", "submit_missing_info", None)`` 的显式标记同义。
    """

    from_status: str
    command: str
    to_status: str | None
    effects: tuple[Effect, ...] = ()
    reason: str = ""

    @property
    def is_legal(self) -> bool:
        return self.to_status is not None


@dataclass(frozen=True)
class CommandSpec:
    """命令元信息（design §3.2.2「命令一览」）。"""

    name: str
    #: 允许发起该命令的角色（design §2.3.1b 的「发起人」列）
    allowed_actor: str
    description: str


COMMAND_SPECS: Mapping[str, CommandSpec] = {
    spec.name: spec
    for spec in (
        CommandSpec(
            name=START_REPAIR,
            allowed_actor="工单负责人 且 具备 can_start_repair",
            description="确认工单与执行环境后开工",
        ),
        CommandSpec(
            name=SUBMIT_MISSING_INFO,
            allowed_actor="工单负责人",
            description="补充缺失信息，触发重新初筛",
        ),
        CommandSpec(
            name=RE_TRIAGE,
            allowed_actor="工单负责人",
            description="重新跑一次初筛",
        ),
        CommandSpec(
            name=REQUEST_CHANGES,
            allowed_actor="该单所属模块的 owner",
            description="评审不通过，要求返修并开启下一轮",
        ),
        CommandSpec(
            name=MERGE,
            allowed_actor="该单所属模块的 owner",
            description="评审通过，执行合入",
        ),
    )
}


# --------------------------------------------------------------------------
# 合法流转（design §4.6）
# --------------------------------------------------------------------------
_LEGAL: dict[tuple[str, str], Transition] = {
    (READY, START_REPAIR): Transition(
        from_status=READY,
        command=START_REPAIR,
        to_status=FIXING,
        effects=(
            Effect(EffectKind.OPEN_ROUND),
            Effect(EffectKind.EMIT_COMMAND_EVENT),
        ),
        reason="用户确认开工",
    ),
    (NEED_INFO, SUBMIT_MISSING_INFO): Transition(
        from_status=NEED_INFO,
        command=SUBMIT_MISSING_INFO,
        to_status=ANALYZING,
        effects=(
            Effect(EffectKind.EMIT_COMMAND_EVENT),
            Effect(EffectKind.RESET_TRIAGE),
        ),
        reason="补充信息后重新初筛",
    ),
    (ANALYZING, RE_TRIAGE): Transition(
        from_status=ANALYZING,
        command=RE_TRIAGE,
        to_status=ANALYZING,
        effects=(
            Effect(EffectKind.EMIT_COMMAND_EVENT),
            Effect(EffectKind.RESET_TRIAGE),
        ),
        reason="人工重跑初筛",
    ),
    (FAILED, RE_TRIAGE): Transition(
        from_status=FAILED,
        command=RE_TRIAGE,
        to_status=ANALYZING,
        effects=(
            Effect(EffectKind.EMIT_COMMAND_EVENT),
            Effect(EffectKind.RESET_TRIAGE),
        ),
        reason="失败后重跑初筛",
    ),
    (IN_REVIEW, REQUEST_CHANGES): Transition(
        from_status=IN_REVIEW,
        command=REQUEST_CHANGES,
        to_status=FIXING,
        effects=(
            Effect(EffectKind.OPEN_ROUND),
            Effect(EffectKind.EMIT_COMMAND_EVENT),
        ),
        reason="评审要求返修",
    ),
    (IN_REVIEW, MERGE): Transition(
        from_status=IN_REVIEW,
        command=MERGE,
        to_status=DONE,
        effects=(Effect(EffectKind.EMIT_COMMAND_EVENT),),
        reason="评审通过并合入",
    ),
}


def _illegal(from_status: str, command: str) -> Transition:
    return Transition(from_status=from_status, command=command, to_status=None)


#: 7 状态 × 5 命令 = 35 种组合的完整转换表
TRANSITIONS: Mapping[tuple[str, str], Transition] = {
    (status, command): _LEGAL.get((status, command), _illegal(status, command))
    for status in TICKET_STATUS
    for command in COMMANDS
}


# --------------------------------------------------------------------------
# 工单状态图（design §2.3.1）—— 领域事件驱动通道的判据
# --------------------------------------------------------------------------
#: design §2.3.1「工单状态机」的状态图。**合法流转的唯一事实源** ——
#: 命令通道（:data:`TRANSITIONS`）的每一条边都必须是本图的子集，
#: 由 ``tests/domain/test_transitions.py`` 静态守住，两张表不会各说各话。
#:
#: design §2.3.1 的表格只列了「可转出到」，因此漏掉了 ``re_triage`` 的自环
#: （§2.3.1b 里 ``re_triage`` 的结果状态是「分析中」）—— 这里补上。
#:
#: 事件通道的典型用途：``ticket.triaged`` 到达后，「分析中 → 待修复·已就绪 /
#: 待修复·待补充 / 失败」这三条边既不是 5 个命令、也不是 TAPD 状态映射，
#: 只在这张图里。
STATE_GRAPH: Mapping[str, frozenset[str]] = {
    ANALYZING: frozenset({ANALYZING, NEED_INFO, READY, FAILED}),
    NEED_INFO: frozenset({ANALYZING}),
    READY: frozenset({FIXING}),
    FIXING: frozenset({IN_REVIEW, FAILED}),
    IN_REVIEW: frozenset({DONE, FIXING}),
    DONE: frozenset(),
    FAILED: frozenset({ANALYZING, READY}),
}


def graph_transition_allowed(from_status: str, to_status: str) -> bool:
    """状态图上的边是否合法（事件驱动通道的判据）。"""
    return to_status in STATE_GRAPH.get(from_status, frozenset())


def allowed_next_statuses(from_status: str) -> tuple[str, ...]:
    """状态图上当前状态可转出到哪些状态。"""
    return tuple(sorted(STATE_GRAPH.get(from_status, frozenset())))


# --------------------------------------------------------------------------
# 外部驱动的流转（TAPD 同步，design §2.3.7）
# --------------------------------------------------------------------------
#: TAPD 状态变化允许带来的本地状态变更。
#: 来源是 §2.3.7 的映射表：
#:   已解决 / 待验证        → 待评审
#:   已关闭（本地非待评审） → 已完成
#:   处理中（本地已在修复中）→ 修复中（外部执行标记）
#: 注意 **待评审 → 已完成 不在此列**：design §2.3.7 明确要求「TAPD 关闭而本地是
#: 待评审时不自动改本地状态」，只记冲突。
#:
#: 这张表**独立于** :data:`STATE_GRAPH`：TAPD 能做的事比状态图窄
#: （例如状态图允许「待评审 → 已完成」，但那必须由 ``merge`` 命令或外部合入回读
#: 触发，不能由 TAPD 的关闭动作顺手改掉）。
EXTERNAL_TRANSITIONS: Mapping[tuple[str, str], str] = {
    (ANALYZING, IN_REVIEW): IN_REVIEW,
    (NEED_INFO, IN_REVIEW): IN_REVIEW,
    (READY, IN_REVIEW): IN_REVIEW,
    (FIXING, IN_REVIEW): IN_REVIEW,
    (ANALYZING, DONE): DONE,
    (NEED_INFO, DONE): DONE,
    (READY, DONE): DONE,
    (FIXING, DONE): DONE,
}


def external_transition_allowed(from_status: str, to_status: str) -> bool:
    """TAPD 同步驱动的状态变更是否被允许。"""
    if from_status == to_status:
        return True
    return EXTERNAL_TRANSITIONS.get((from_status, to_status)) == to_status


def lookup(from_status: str, command: str) -> Transition | None:
    """查表；命令不在命令集内时返回 None。"""
    if command not in COMMAND_SPECS:
        return None
    return TRANSITIONS.get((from_status, command))


def allowed_commands(from_status: str) -> tuple[str, ...]:
    """当前状态下允许的命令（design §4.6：未命中时在 details 里返回）。"""
    return tuple(command for command in COMMANDS if TRANSITIONS[(from_status, command)].is_legal)
