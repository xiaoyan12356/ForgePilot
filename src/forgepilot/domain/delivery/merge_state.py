"""合入子状态机（design §4.2.7 ``prs.merge_state``，proposal EDGE-12）。

状态与合法流转：

.. code-block:: text

    未开始 ──start──► 合并中 ──succeed──► 已合入
                        │
                        └──fail──► 合并失败 ──start──► 合并中（可重试）

「已合入」是终态；「合并失败」**不是**「已合入」—— 它不触发「禁止重复合入」，
可以重试。

这个模块独立出来，是因为**闸门**（:mod:`forgepilot.domain.delivery.merge_gate`）
与**执行器**（:mod:`forgepilot.domain.delivery.merge`）都要用同一份口径：
闸门要知道「哪些状态允许发起合入」，执行器要知道「哪些流转合法」。
放在一处，两边才不会各说各话。
"""

from __future__ import annotations

from collections.abc import Mapping

from forgepilot.domain.errors import MergeStateError

#: 合入子状态机的状态（design §4.2.7）
MERGE_NOT_STARTED = "NOT_STARTED"
MERGE_MERGING = "MERGING"
MERGE_MERGED = "MERGED"
MERGE_FAILED = "MERGE_FAILED"

#: 子状态机的事件
MERGE_EVENT_START = "start"
MERGE_EVENT_SUCCEED = "succeed"
MERGE_EVENT_FAIL = "fail"

#: 合法流转。**「合并失败 → 合并中」是允许的** —— 失败可重试（EDGE-12）。
MERGE_TRANSITIONS: Mapping[tuple[str, str], str] = {
    (MERGE_NOT_STARTED, MERGE_EVENT_START): MERGE_MERGING,
    (MERGE_FAILED, MERGE_EVENT_START): MERGE_MERGING,
    (MERGE_MERGING, MERGE_EVENT_SUCCEED): MERGE_MERGED,
    (MERGE_MERGING, MERGE_EVENT_FAIL): MERGE_FAILED,
}

#: 允许**发起**合入的起始态：未开始 / 上次失败可重试。
#: 「已合入」不在其中 —— 那正是「禁止重复合入」（INV-2③）。
MERGEABLE_MERGE_STATES = (MERGE_NOT_STARTED, MERGE_FAILED)


def next_merge_state(current: str, event: str) -> str:
    """子状态机的一步。非法流转抛 :class:`MergeStateError`。"""
    try:
        return MERGE_TRANSITIONS[(current, event)]
    except KeyError:
        allowed = sorted(e for (state, e) in MERGE_TRANSITIONS if state == current)
        raise MergeStateError(
            f"合入子状态机不允许 {current} --{event}-->",
            details={"current": current, "event": event, "allowed_events": allowed},
        ) from None


__all__ = [
    "MERGEABLE_MERGE_STATES",
    "MERGE_EVENT_FAIL",
    "MERGE_EVENT_START",
    "MERGE_EVENT_SUCCEED",
    "MERGE_FAILED",
    "MERGE_MERGED",
    "MERGE_MERGING",
    "MERGE_NOT_STARTED",
    "MERGE_TRANSITIONS",
    "MergeStateError",
    "next_merge_state",
]
