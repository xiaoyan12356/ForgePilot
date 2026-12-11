"""意见与锚点（design §2.3.3 / §4.2.4，INV-4）。

两条核心语义：

1. **意见不阻塞任务**（INV-4）：提交意见**不改变**任务状态、**不改变**工单状态、
   **不新建工单**。意见只是被记下来，等 Agent 下一轮消费。
2. **「已收到」≠「已改好」**：意见状态**不会自动**变成 ``ADDRESSED``。
   只有启发式判定（Task 24）才会产出建议值，且用 ``addressed_by_heuristic`` 标记
   「这是建议不是硬判定」（EDGE-14）。

锚点必须**机器可解析**（design §2.3.3）：代码行锚点除了行号，还要固化**行原文**与
**函数签名** —— 行号会漂移，Agent 消费时以函数上下文为主，原文仅作参考。
坏锚点**被拒绝**，不静默接受。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from forgepilot.adapters.db.models import Opinion

STATUS_DRAFT = "DRAFT"
STATUS_PENDING_NEXT_ROUND = "PENDING_NEXT_ROUND"
STATUS_ADDRESSED = "ADDRESSED"
STATUS_NOT_ADDRESSED = "NOT_ADDRESSED"

ANCHOR_CODE_LINE = "code_line"
ANCHOR_SCREENSHOT = "screenshot"
ANCHOR_TEST_REPORT = "test_report"
ANCHOR_NONE = "none"

ANCHOR_TYPES = (ANCHOR_CODE_LINE, ANCHOR_SCREENSHOT, ANCHOR_TEST_REPORT, ANCHOR_NONE)

#: 每种锚点类型必须具备的字段
REQUIRED_ANCHOR_FIELDS: dict[str, tuple[str, ...]] = {
    ANCHOR_CODE_LINE: (
        "repo",
        "file_path",
        "line_no",
        "line_text",
        "function_signature",
        "base_commit",
    ),
    ANCHOR_SCREENSHOT: ("object_key", "sha256", "run_id"),
    ANCHOR_TEST_REPORT: ("run_id", "case_id", "report_object_key"),
    ANCHOR_NONE: (),
}


class InvalidAnchorError(ValueError):
    """锚点缺字段或类型不认识。"""


@dataclass(frozen=True)
class OpinionRecord:
    """一条意见的领域表示。

    刻意**不返回 ORM 实体**：领域层不泄漏持久化细节，且这样在
    ``AsyncConnection`` 与 ``AsyncSession`` 上行为一致。
    """

    id: uuid.UUID
    ticket_id: uuid.UUID
    author_principal_id: uuid.UUID
    body: str
    status: str
    anchor_type: str
    anchor: dict[str, Any] | None
    round_no: int | None = None
    pr_id: uuid.UUID | None = None
    addressed_round: int | None = None
    addressed_by_heuristic: bool = False
    created_at: datetime | None = None


@dataclass(frozen=True)
class OpinionDraft:
    """一条待提交的意见。"""

    ticket_id: uuid.UUID
    author_principal_id: uuid.UUID
    body: str
    anchor_type: str = ANCHOR_NONE
    anchor: dict[str, Any] | None = None
    round_no: int | None = None
    pr_id: uuid.UUID | None = None
    as_draft: bool = False


def validate_anchor(anchor_type: str, anchor: dict[str, Any] | None) -> dict[str, Any]:
    """校验锚点；不合格直接抛 ``InvalidAnchorError``。"""
    if anchor_type not in ANCHOR_TYPES:
        raise InvalidAnchorError(f"未知锚点类型 {anchor_type}")
    payload = dict(anchor or {})
    if payload.get("type") not in (None, anchor_type):
        raise InvalidAnchorError(
            f"锚点 type={payload.get('type')} 与 anchor_type={anchor_type} 不一致"
        )
    missing = [
        field for field in REQUIRED_ANCHOR_FIELDS[anchor_type] if payload.get(field) in (None, "")
    ]
    if missing:
        raise InvalidAnchorError(f"锚点缺少必填字段：{missing}")
    payload["type"] = anchor_type
    return payload


async def submit_opinion(session: AsyncSession, draft: OpinionDraft) -> OpinionRecord:
    """提交一条意见。

    **只写 opinions 一张表**：不碰任务状态、不碰工单状态、不新建工单（INV-4）。
    """
    if not draft.body.strip():
        raise ValueError("意见正文不能为空")

    anchor = validate_anchor(draft.anchor_type, draft.anchor)
    opinion = Opinion(
        id=uuid.uuid4(),
        ticket_id=draft.ticket_id,
        round_no=draft.round_no,
        pr_id=draft.pr_id,
        author_principal_id=draft.author_principal_id,
        body=draft.body,
        status=STATUS_DRAFT if draft.as_draft else STATUS_PENDING_NEXT_ROUND,
        anchor_type=draft.anchor_type,
        anchor=anchor,
        addressed_by_heuristic=False,
    )
    # 用 Core insert 而不是 session.add：这样 Connection 与 Session 都能调用
    await session.execute(
        insert(Opinion).values(
            id=opinion.id,
            ticket_id=opinion.ticket_id,
            round_no=opinion.round_no,
            pr_id=opinion.pr_id,
            author_principal_id=opinion.author_principal_id,
            body=opinion.body,
            status=opinion.status,
            anchor_type=opinion.anchor_type or ANCHOR_NONE,
            anchor=opinion.anchor,
            addressed_by_heuristic=opinion.addressed_by_heuristic,
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
        )
    )
    return OpinionRecord(
        id=opinion.id,
        ticket_id=opinion.ticket_id,
        author_principal_id=opinion.author_principal_id,
        body=opinion.body,
        status=opinion.status,
        anchor_type=opinion.anchor_type or ANCHOR_NONE,
        anchor=opinion.anchor,
        round_no=opinion.round_no,
        pr_id=opinion.pr_id,
        addressed_round=opinion.addressed_round,
        addressed_by_heuristic=opinion.addressed_by_heuristic,
        created_at=opinion.created_at,
    )


async def list_opinions(
    session: AsyncSession,
    *,
    ticket_id: uuid.UUID,
    round_no: int | None = None,
) -> list[OpinionRecord]:
    """列出工单上的意见（按创建时间正序）。"""
    statement = (
        select(*_columns())
        .where(Opinion.ticket_id == ticket_id)
        .order_by(Opinion.created_at, Opinion.id)
    )
    if round_no is not None:
        statement = statement.where(Opinion.round_no == round_no)
    result = await session.execute(statement)
    return [_to_record(row) for row in result.all()]


async def pending_opinions(session: AsyncSession, *, ticket_id: uuid.UUID) -> list[OpinionRecord]:
    """下一轮要消费的意见（``PENDING_NEXT_ROUND``）。

    闸门校验（AC-11①）也用这一批：存在待处理意见时不允许合入。
    """
    result = await session.execute(
        select(*_columns())
        .where(
            Opinion.ticket_id == ticket_id,
            Opinion.status == STATUS_PENDING_NEXT_ROUND,
        )
        .order_by(Opinion.created_at, Opinion.id)
    )
    return [_to_record(row) for row in result.all()]


def _columns() -> tuple[Any, ...]:
    return (
        Opinion.id,
        Opinion.ticket_id,
        Opinion.author_principal_id,
        Opinion.body,
        Opinion.status,
        Opinion.anchor_type,
        Opinion.anchor,
        Opinion.round_no,
        Opinion.pr_id,
        Opinion.addressed_round,
        Opinion.addressed_by_heuristic,
        Opinion.created_at,
    )


def _to_record(row: Any) -> OpinionRecord:
    return OpinionRecord(
        id=row.id,
        ticket_id=row.ticket_id,
        author_principal_id=row.author_principal_id,
        body=row.body,
        status=row.status,
        anchor_type=row.anchor_type,
        anchor=row.anchor,
        round_no=row.round_no,
        pr_id=row.pr_id,
        addressed_round=row.addressed_round,
        addressed_by_heuristic=row.addressed_by_heuristic,
        created_at=row.created_at,
    )


def to_payload(opinion: OpinionRecord) -> dict[str, Any]:
    """对外结构（design §3.1.6 的 ``data`` 体）。"""
    return {
        "id": str(opinion.id),
        "ticket_id": str(opinion.ticket_id),
        "round_no": opinion.round_no,
        "pr_id": str(opinion.pr_id) if opinion.pr_id else None,
        "author_principal_id": str(opinion.author_principal_id),
        "body": opinion.body,
        "status": opinion.status,
        "anchor_type": opinion.anchor_type,
        "anchor": opinion.anchor,
        "addressed_round": opinion.addressed_round,
        "addressed_by_heuristic": opinion.addressed_by_heuristic,
        "created_at": opinion.created_at.isoformat() if opinion.created_at else None,
    }


def build_code_line_anchor(
    *,
    repo: str,
    file_path: str,
    line_no: int,
    line_text: str,
    function_signature: str,
    base_commit: str,
) -> dict[str, Any]:
    """构造代码行锚点。

    ``line_text`` 与 ``function_signature`` 是**必填**：行号会漂移，Agent 消费时
    靠函数上下文定位，原文仅作参考（design §2.3.3）。
    """
    return {
        "type": ANCHOR_CODE_LINE,
        "repo": repo,
        "file_path": file_path,
        "line_no": line_no,
        "line_text": line_text,
        "function_signature": function_signature,
        "base_commit": base_commit,
    }


def build_screenshot_anchor(
    *, object_key: str, sha256: str, run_id: str, region_hint: str = ""
) -> dict[str, Any]:
    return {
        "type": ANCHOR_SCREENSHOT,
        "object_key": object_key,
        "sha256": sha256,
        "run_id": run_id,
        "region_hint": region_hint,
    }


def build_test_report_anchor(
    *,
    run_id: str,
    case_id: str,
    report_object_key: str,
    assertion_text: str = "",
) -> dict[str, Any]:
    return {
        "type": ANCHOR_TEST_REPORT,
        "run_id": run_id,
        "case_id": case_id,
        "report_object_key": report_object_key,
        "assertion_text": assertion_text,
    }


def now_utc() -> datetime:
    return datetime.now(UTC)
