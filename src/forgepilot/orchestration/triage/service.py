"""初筛服务（design §1.4.1 / §4.2.1）。

职责边界（design §1.2「M3 初筛」一行）：

- **抽取**四要素 + 判定信息是否齐全，产出缺口清单
- **不发**工单状态：结论以 ``ticket.triaged`` 事件发出，状态由 M2 消费事件后落库
- **不做**分诊到人（X6）、**不代写**工单正文（X12）

两条边界判定：

- **模型坏数据重试耗尽** → 结论标注 ``failure_kind = "system"``（**系统原因**），
  与「信息不足」区分开（EDGE-04 / EDGE-05）。前者是平台的问题，后者是工单的问题。
- **竞态**（EDGE-24）：同一工单被同步更新与人工重跑同时触发时，**先落库者胜出**，
  后到者作废，不产生两次结论。靠 ``version`` 乐观锁做 compare-and-set 实现。
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from typing import Any, cast

from sqlalchemy import CursorResult, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from forgepilot.adapters.db.models import Ticket
from forgepilot.adapters.errors import BadDataError
from forgepilot.adapters.pl_ai import PlAi
from forgepilot.adapters.schemas import TriageExtraction
from forgepilot.domain.events.publisher import EventPublisher
from forgepilot.orchestration.triage.prompts import (
    GAP_REASONS,
    TRIAGE_FIELDS,
    TicketSnapshot,
    build_triage_messages,
)

#: 初筛结论的事件类型（design §3.4.2）
TRIAGED_EVENT = "ticket.triaged"

#: triage_state 取值（design §4.2.1）
TRIAGE_STATE_PENDING = "pending"
TRIAGE_STATE_READY = "ready"
TRIAGE_STATE_NEED_INFO = "need_info"
TRIAGE_STATE_FAILED = "failed"

#: 失败原因分类：系统原因 vs 内容不足
FAILURE_KIND_SYSTEM = "system"
FAILURE_KIND_CONTENT = "content"


@dataclass(frozen=True)
class TriageGap:
    """一处缺口。"""

    field: str
    reason: str

    def to_payload(self) -> dict[str, str]:
        return {"field": self.field, "reason": self.reason}


@dataclass(frozen=True)
class TriageConclusion:
    """初筛结论。"""

    ticket_id: uuid.UUID
    ready: bool
    extracted: dict[str, str | None]
    gaps: tuple[TriageGap, ...] = ()
    failure_kind: str | None = None
    failure_reason: str | None = None

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ready": self.ready,
            "extracted": dict(self.extracted),
            "gaps": [gap.to_payload() for gap in self.gaps],
        }
        if self.failure_kind is not None:
            payload["failure_kind"] = self.failure_kind
        if self.failure_reason is not None:
            payload["failure_reason"] = self.failure_reason
        return payload


@dataclass(frozen=True)
class TriageOutcome:
    """一次初筛的结果。"""

    conclusion: TriageConclusion
    #: True 表示本次结论**作废**——同一工单已有更早的结论落库（EDGE-24）
    superseded: bool = False
    duration_seconds: float = 0.0
    event_id: uuid.UUID | None = None


class TriageService:
    """初筛服务。"""

    def __init__(
        self,
        session: AsyncSession,
        model: PlAi,
        *,
        clock: Any = time.monotonic,
    ) -> None:
        self._session = session
        self._model = model
        self._clock = clock
        self._publisher = EventPublisher(session)

    async def triage(
        self,
        ticket_id: uuid.UUID,
        snapshot: TicketSnapshot,
    ) -> TriageOutcome:
        """对一张工单做初筛。

        **不写 ``tickets.status``** —— 结论以事件发出，状态由 M2 消费后落库。
        """
        started = self._clock()
        conclusion = await self._extract(ticket_id, snapshot)
        outcome = await self._persist(ticket_id, snapshot, conclusion)
        return TriageOutcome(
            conclusion=outcome.conclusion,
            superseded=outcome.superseded,
            duration_seconds=self._clock() - started,
            event_id=outcome.event_id,
        )

    # -- 内部 ---------------------------------------------------------------
    async def _extract(self, ticket_id: uuid.UUID, snapshot: TicketSnapshot) -> TriageConclusion:
        """调模型抽四要素，并做就绪判定。"""
        try:
            extraction = await self._model.complete_structured(
                build_triage_messages(snapshot), TriageExtraction
            )
        except BadDataError as exc:
            # 模型坏数据重试耗尽 → **系统原因**，不是「信息不足」（EDGE-04 / EDGE-05）
            return TriageConclusion(
                ticket_id=ticket_id,
                ready=False,
                extracted={},
                gaps=(),
                failure_kind=FAILURE_KIND_SYSTEM,
                failure_reason=f"模型输出无法解析：{exc}",
            )

        extracted = {
            "affected_version": extraction.affected_version,
            "reproduce_condition": extraction.reproduce_condition,
            "expected_behavior": extraction.expected_behavior,
            "target_branch": extraction.target_branch,
        }
        gaps = _collect_gaps(extracted, repairable=extraction.repairable)
        return TriageConclusion(
            ticket_id=ticket_id,
            ready=not gaps,
            extracted=extracted,
            gaps=gaps,
        )

    async def _persist(
        self,
        ticket_id: uuid.UUID,
        snapshot: TicketSnapshot,
        conclusion: TriageConclusion,
    ) -> TriageOutcome:
        """落库初筛结论并发事件；同事务。

        用 ``version`` 做 compare-and-set：先落库者胜出，后到者作废（EDGE-24）。
        """
        triage_state = _triage_state(conclusion)
        result = cast(
            "CursorResult[Any]",
            await self._session.execute(
                update(Ticket)
                .where(Ticket.id == ticket_id, Ticket.version == snapshot.version)
                .values(
                    affected_version=conclusion.extracted.get("affected_version"),
                    reproduce_condition=conclusion.extracted.get("reproduce_condition"),
                    expected_behavior=conclusion.extracted.get("expected_behavior"),
                    target_branch=conclusion.extracted.get("target_branch"),
                    triage_state=triage_state,
                    triage_gaps=[gap.to_payload() for gap in conclusion.gaps],
                    triage_failure_kind=conclusion.failure_kind,
                    version=Ticket.version + 1,
                )
            ),
        )
        if result.rowcount == 0:
            # 后到者作废：已有更早的结论落库（EDGE-24）
            return TriageOutcome(conclusion=conclusion, superseded=True)

        envelope = await self._publisher.publish(
            event_type=TRIAGED_EVENT,
            aggregate_type="ticket",
            aggregate_id=ticket_id,
            payload={
                "ticket_id": str(ticket_id),
                **conclusion.to_payload(),
            },
        )
        return TriageOutcome(conclusion=conclusion, superseded=False, event_id=envelope.event_id)

    async def load_snapshot(self, ticket_id: uuid.UUID) -> TicketSnapshot | None:
        """读一张工单并组装初筛输入快照。"""
        row = (
            await self._session.execute(
                select(
                    Ticket.ticket_no,
                    Ticket.title,
                    Ticket.module,
                    Ticket.version,
                ).where(Ticket.id == ticket_id)
            )
        ).one_or_none()
        if row is None:
            return None
        return TicketSnapshot(
            ticket_no=row.ticket_no,
            title=row.title,
            description="",
            module=row.module or "",
            version=row.version,
        )


def _collect_gaps(extracted: dict[str, str | None], *, repairable: bool) -> tuple[TriageGap, ...]:
    """四要素缺任一项即判定信息不足，逐项给出缺口原因。"""
    gaps: list[TriageGap] = []
    for field in TRIAGE_FIELDS:
        value = extracted.get(field)
        if value is None or not str(value).strip():
            gaps.append(TriageGap(field=field, reason=GAP_REASONS[field]))
    if not gaps and not repairable:
        gaps.append(TriageGap(field="repairable", reason=GAP_REASONS["repairable"]))
    return tuple(gaps)


def _triage_state(conclusion: TriageConclusion) -> str:
    if conclusion.failure_kind == FAILURE_KIND_SYSTEM:
        return TRIAGE_STATE_FAILED
    return TRIAGE_STATE_READY if conclusion.ready else TRIAGE_STATE_NEED_INFO
