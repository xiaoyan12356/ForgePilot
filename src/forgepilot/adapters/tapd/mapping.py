"""TAPD ↔ 本地工单状态的映射（design §2.3.7）。

原表：

===========================================  ==========================  ============
TAPD 侧状态                                  本地工单状态                 同步方向
===========================================  ==========================  ============
新建 / 待处理                                分析中                       TAPD → 本地
已指派 / 处理中（未开工）                    分析中 → 等待初筛            TAPD → 本地
处理中（已开工，人工）                        修复中（标记「外部执行」）    TAPD → 本地
已解决 / 待验证                              待评审                       TAPD → 本地
已关闭                                       已完成                       TAPD → 本地
已关闭（但 TAPD 关闭时本地产物为「待评审」）   待评审 + 冲突标记            不自动改
（任意，本地状态）                            TAPD 的工单状态字段          本地 → TAPD
===========================================  ==========================  ============

两条硬规则：

1. **未收录的 TAPD 状态落入冲突分支**，不静默映射（未知状态不能猜）。
2. **回写白名单只有 4 个值**：``待修复·已就绪`` / ``修复中`` / ``待评审`` / ``已完成``。
   其余本地状态一律不回写 —— 防止双向同步互相覆盖。
"""

from __future__ import annotations

from dataclasses import dataclass

# --- TAPD 侧状态 -----------------------------------------------------------
TAPD_NEW = "新建"
TAPD_PENDING = "待处理"
TAPD_ASSIGNED = "已指派"
TAPD_PROCESSING = "处理中"
TAPD_RESOLVED = "已解决"
TAPD_VERIFYING = "待验证"
TAPD_CLOSED = "已关闭"

#: design §2.3.7 明确列出的 TAPD 状态
KNOWN_TAPD_STATUSES = (
    TAPD_NEW,
    TAPD_PENDING,
    TAPD_ASSIGNED,
    TAPD_PROCESSING,
    TAPD_RESOLVED,
    TAPD_VERIFYING,
    TAPD_CLOSED,
)

# --- 本地工单状态 ----------------------------------------------------------
LOCAL_ANALYZING = "分析中"
LOCAL_NEED_INFO = "待修复·待补充"
LOCAL_READY = "待修复·已就绪"
LOCAL_FIXING = "修复中"
LOCAL_IN_REVIEW = "待评审"
LOCAL_DONE = "已完成"
LOCAL_FAILED = "失败"

#: 允许回写到 TAPD 的本地状态（白名单，只有 4 个）
LOCAL_TO_TAPD_WHITELIST = frozenset({LOCAL_READY, LOCAL_FIXING, LOCAL_IN_REVIEW, LOCAL_DONE})

#: TAPD 侧对应白名单本地状态的取值
LOCAL_TO_TAPD_VALUE = {
    LOCAL_READY: TAPD_ASSIGNED,
    LOCAL_FIXING: TAPD_PROCESSING,
    LOCAL_IN_REVIEW: TAPD_VERIFYING,
    LOCAL_DONE: TAPD_CLOSED,
}


@dataclass(frozen=True)
class MappingResult:
    """一次状态折算的结果。"""

    local_status: str | None
    conflict: bool = False
    reason: str = ""
    external_execution: bool = False
    external_closed: bool = False

    @property
    def should_update(self) -> bool:
        """是否要改本地状态。冲突时为 False —— **不自动改**。"""
        return not self.conflict and self.local_status is not None


def map_tapd_status(tapd_status: str, *, local_status: str | None = None) -> MappingResult:
    """把 TAPD 状态折算成本地工单状态。

    ``local_status`` 是本地当前状态 —— 「处理中」与「已关闭」两行的折算依赖它
    （区分人工开工、以及 TAPD 关闭时本地是否还在待评审）。
    """
    status = tapd_status.strip()

    if status in (TAPD_NEW, TAPD_PENDING, TAPD_ASSIGNED):
        return MappingResult(local_status=LOCAL_ANALYZING, reason="TAPD 新建/待处理/已指派")

    if status == TAPD_PROCESSING:
        if local_status == LOCAL_FIXING:
            # 本地已在「修复中」→ 说明是人工在 TAPD 侧同步开工的
            return MappingResult(
                local_status=LOCAL_FIXING,
                reason="TAPD 处理中且本地已在修复中，标记为外部执行",
                external_execution=True,
            )
        return MappingResult(
            local_status=LOCAL_ANALYZING, reason="TAPD 处理中但本地未开工，等待初筛"
        )

    if status in (TAPD_RESOLVED, TAPD_VERIFYING):
        return MappingResult(local_status=LOCAL_IN_REVIEW, reason="TAPD 已解决/待验证")

    if status == TAPD_CLOSED:
        if local_status == LOCAL_IN_REVIEW:
            # design §2.3.7：TAPD 关闭时本地是「待评审」→ 不自动改，记冲突
            return MappingResult(
                local_status=None,
                conflict=True,
                reason="TAPD 已关闭但本地仍在待评审，不自动改本地状态",
            )
        return MappingResult(
            local_status=LOCAL_DONE,
            reason="TAPD 已关闭",
            external_closed=True,
        )

    return MappingResult(
        local_status=None,
        conflict=True,
        reason=f"未收录的 TAPD 状态「{status}」，不静默映射",
    )


def can_write_back(local_status: str) -> bool:
    """本地状态是否允许回写到 TAPD。"""
    return local_status in LOCAL_TO_TAPD_WHITELIST


def tapd_value_for(local_status: str) -> str | None:
    """本地状态对应的 TAPD 取值；不在白名单则返回 None（不回写）。"""
    if not can_write_back(local_status):
        return None
    return LOCAL_TO_TAPD_VALUE[local_status]
