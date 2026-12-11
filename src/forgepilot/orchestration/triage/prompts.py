"""初筛提示词与判定规则（design §1.4.1 / §4.2.1）。

两条红线写进提示词里，也写进 schema 里：

- **X6 不做智能分诊到人**：输出**不含**负责人建议。schema 的 ``extra="forbid"``
  从结构上保证模型多吐一个 assignee 字段就算坏数据。
- **X12 不代写工单正文**：初筛只做「抽取 + 判缺口」，不改写工单内容。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

#: 四个必填要素 → 中文名（design §4.2.1 的 triage 字段）
TRIAGE_FIELDS: dict[str, str] = {
    "affected_version": "受影响版本",
    "reproduce_condition": "复现条件",
    "expected_behavior": "预期行为",
    "target_branch": "目标分支",
}

#: 缺口的说明模板（每项含 field 与 reason）
GAP_REASONS: dict[str, str] = {
    "affected_version": "工单未说明受影响版本，无法确认修复范围",
    "reproduce_condition": "工单未给出可复现的步骤或触发条件",
    "expected_behavior": "工单未说明预期行为，无法判断修复是否达标",
    "target_branch": "工单未指明目标分支，无法确定改动落点",
    "repairable": "当前信息下无法判定是否可修",
}

TRIAGE_SYSTEM_PROMPT = """你是缺陷初筛助手。阅读工单内容，抽取以下四项信息：

1. affected_version —— 受影响的版本号
2. reproduce_condition —— 复现条件（步骤、机型、环境）
3. expected_behavior —— 预期行为（应该怎样才算正常）
4. target_branch —— 应当修复的目标分支

另外给出 repairable：在上述四项齐全时，你认为是否具备修复条件。

严格约束：
- **不要给出负责人建议**，你不负责分派工单。
- **不要改写工单正文**，你只做抽取与判断，原文由系统保留。
- 抽不到就填 null，不要猜测、不要编造。
- 只输出 JSON 对象，字段就是上面五个，不要多输出任何字段。
"""


@dataclass(frozen=True)
class TicketSnapshot:
    """初筛输入：工单的只读快照。"""

    ticket_no: str
    title: str
    description: str
    comments: tuple[str, ...] = ()
    module: str = ""
    version: int = 1

    def to_prompt_text(self) -> str:
        parts = [
            f"工单号：{self.ticket_no}",
            f"标题：{self.title}",
        ]
        if self.module:
            parts.append(f"所属模块：{self.module}")
        parts.append(f"正文：\n{self.description}")
        if self.comments:
            joined = "\n".join(f"- {comment}" for comment in self.comments)
            parts.append(f"评论：\n{joined}")
        return "\n\n".join(parts)


def build_triage_messages(snapshot: TicketSnapshot) -> list[dict[str, Any]]:
    """构造初筛的消息列表。"""
    return [
        {"role": "system", "content": TRIAGE_SYSTEM_PROMPT},
        {"role": "user", "content": snapshot.to_prompt_text()},
    ]
