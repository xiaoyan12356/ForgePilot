"""初筛标注集评测的执行器（proposal AC-09）。

把「标注集」与「真实初筛服务」接起来的那一段：

1. 把标注集里的工单**物化**到 ``tickets`` 表（评测要跑真的初筛服务，
   而初筛服务的结论要落库才有出处）
2. 用**真模型**对每张单跑一次初筛（:class:`~forgepilot.orchestration.triage.service.TriageService`）
3. 把初筛结论折算成评测用的 :class:`~forgepilot.orchestration.triage.evaluation.Prediction`
4. 交给 :func:`~forgepilot.orchestration.triage.evaluation.evaluate` 算指标

**模型由调用方注入。** 评测要能复现，模型就不能在流水线内部构造 ——
「同一模型两次跑出不同指标」时，只有注入才能定位到是模型变了还是数据变了。

物化工单时**不复用线上工单库**：评测要能在任何环境里跑，且标注集自带
输入（标题 / 正文 / 评论），线上库的工单内容与标注集可能已经漂移。

**版本号必须与物化后一致。** 初筛的落库用 ``version`` 做 compare-and-set
（EDGE-24：先落库者胜出）。因此物化时推进了 ``version``，构造的快照就
必须带上**同一个**值 —— 否则初筛会被判成「后到者作废」，评测白跑。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any, Protocol

from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from forgepilot.adapters.db.models import Principal, Ticket
from forgepilot.orchestration.triage.evaluation import (
    LabelEntry,
    LabelSet,
    Prediction,
    TriageEvalReport,
    evaluate,
    prediction_from_conclusion,
)
from forgepilot.orchestration.triage.prompts import TicketSnapshot
from forgepilot.orchestration.triage.service import TriageService


class ModelProvider(Protocol):
    """模型接入的最窄接口。

    只要求 ``complete_structured`` —— 与 :class:`~forgepilot.adapters.pl_ai.PlAi`
    的方法签名一致，因此真模型与测试里的假模型可以互换。
    """

    async def complete_structured(
        self, messages: list[dict[str, Any]], schema: type[Any]
    ) -> Any: ...


@dataclass(frozen=True)
class EvaluationOutcome:
    """一次评测跑完的结果。"""

    report: TriageEvalReport
    #: 逐条预测（可复算指标，便于排查某一条为什么被判错）
    predictions: tuple[Prediction, ...] = ()


@dataclass(frozen=True)
class _Materialized:
    """一张被物化的工单。"""

    ticket_id: uuid.UUID
    #: 物化之后的 version —— 初筛快照必须带这个值
    version: int


class TriageEvaluationRunner:
    """在标注集上跑初筛并出指标。"""

    def __init__(self, session: AsyncSession, model: ModelProvider) -> None:
        self._session = session
        self._model = model

    async def run(self, label_set: LabelSet) -> EvaluationOutcome:
        """跑一次评测。

        单张单的模型故障**不中断整轮** —— 初筛服务本身会把坏数据降级成
        「系统原因失败」的结论（EDGE-05），评测把它单独记在报告里。
        整轮评测因为一张单就全废，等于拿偶发故障否掉整批标注。
        """
        owner_id = await self._ensure_owner()
        predictions: list[Prediction] = []
        for entry in label_set.entries:
            materialized = await self._materialize(entry, owner_id)
            snapshot = _snapshot_of(entry, materialized)
            service = TriageService(self._session, self._model)  # type: ignore[arg-type]
            outcome = await service.triage(materialized.ticket_id, snapshot)
            predictions.append(prediction_from_conclusion(entry.ticket_no, outcome.conclusion))

        report = evaluate(label_set, predictions)
        return EvaluationOutcome(report=report, predictions=tuple(predictions))

    # -- 内部 ---------------------------------------------------------------
    async def _ensure_owner(self) -> uuid.UUID:
        """取一个负责人账号。

        工单投影的负责人是必填外键；评测用的是**占位负责人**，不是真人 ——
        标注集里没有也不该有员工信息。
        """
        row = (
            await self._session.execute(
                select(Principal.id).where(Principal.external_id == EVAL_OWNER_EXTERNAL_ID).limit(1)
            )
        ).one_or_none()
        if row is not None:
            return row[0]
        owner_id = uuid.uuid4()
        await self._session.execute(
            insert(Principal).values(
                id=owner_id,
                external_id=EVAL_OWNER_EXTERNAL_ID,
                name="初筛评测占位账号",
                groups=[],
                active=True,
            )
        )
        return owner_id

    async def _materialize(self, entry: LabelEntry, owner_id: uuid.UUID) -> _Materialized:
        """把一条标注物化成一张工单。

        已存在则复用（同一张单重复评测时不重复插入），并把 ``version``
        推进一格、把 ``triage_state`` 复位成 ``pending`` —— 复位是必要的：
        初筛的落库是 compare-and-set，``triage_state`` 不是「待补充」时
        结论就与上一轮混在一起，重复评测的结果不可比。
        """
        row = (
            await self._session.execute(
                select(Ticket.id, Ticket.version).where(Ticket.ticket_no == entry.ticket_no)
            )
        ).one_or_none()
        if row is not None:
            ticket_id, version = row
            next_version = version + 1
            await self._session.execute(
                update(Ticket)
                .where(Ticket.id == ticket_id)
                .values(
                    version=next_version,
                    triage_state="pending",
                    triage_gaps=[],
                    triage_failure_kind=None,
                )
            )
            return _Materialized(ticket_id=ticket_id, version=next_version)

        ticket_id = uuid.uuid4()
        await self._session.execute(
            insert(Ticket).values(
                id=ticket_id,
                ticket_no=entry.ticket_no,
                title=entry.title or entry.ticket_no,
                module=entry.module or "未分类",
                status="分析中",
                owner_principal_id=owner_id,
                triage_state="pending",
                triage_gaps=[],
                current_round=0,
                auto_fix_eligible=False,
                external_closed=False,
                external_merged=False,
                version=1,
            )
        )
        return _Materialized(ticket_id=ticket_id, version=1)


#: 评测占位账号的外部 ID（固定值，重复评测不会造出多个账号）
EVAL_OWNER_EXTERNAL_ID = "forgepilot-triage-eval"


def _snapshot_of(entry: LabelEntry, materialized: _Materialized) -> TicketSnapshot:
    """用标注集自带的内容构造初筛输入。

    **不从数据库读工单正文** —— 标注集自带正文与评论，评测输入以标注集
    为准，否则改了标注集却拿旧正文去评测，指标就不可信了。
    """
    return TicketSnapshot(
        ticket_no=entry.ticket_no,
        title=entry.title,
        description=entry.description,
        comments=entry.comments,
        module=entry.module,
        version=materialized.version,
    )


__all__ = [
    "EVAL_OWNER_EXTERNAL_ID",
    "EvaluationOutcome",
    "ModelProvider",
    "TriageEvaluationRunner",
]
