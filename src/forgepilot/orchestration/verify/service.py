"""验证服务（design M6 / §2.3.4 / §4.2.5，proposal AC-11 / EDGE-03）。

**结论由平台自己记录**：``overall`` 不读 CI 平台的最终状态，而是由本次运行
**平台自己记录到的**用例结果算出（design §4.2.5 的 ``source = forgepilot``
就是这个意思）。CI 平台的「绿」与「这张单该跑的用例都跑了」不是一回事。

三态：

============  ==================================================
``PASS``      全部必跑用例通过，且回归扫描没有失败
``FAIL``      有必跑用例没过（含没跑到），或回归扫描有失败
``UNVERIFIABLE``  CI 不可用，本次没取到结果 —— **既不是 PASS 也不是 FAIL**
============  ==================================================

``UNVERIFIABLE`` 不是「失败」也不是「成功」：合入闸门对它和 ``FAIL`` 一视同仁地
拒绝（design §3.1.7），但原因不同 —— 前者是「暂时没法验证」，后者是「验证没过」。
把降级说成成功会让人误以为可以合入（design §7.3「降级 ≠ 成功」）。

服务**不改状态、不开新一轮**：只落一条 ``verification_results`` 记录并发
``verification.completed`` 事件（design §3.4.1 的事件契约）。
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from forgepilot.adapters.db.models import Ticket, VerificationResult
from forgepilot.domain.errors import TicketNotFoundError
from forgepilot.domain.events.publisher import VERIFICATION_COMPLETED, EventPublisher
from forgepilot.orchestration.verify.must_pass import bind_must_pass

#: 单条用例的结果
CASE_PASS = "PASS"  # noqa: S105 - 用例结果，不是密钥
CASE_FAIL = "FAIL"
CASE_SKIPPED = "SKIPPED"
#: 必跑用例本次没跑到（覆盖缺口）
CASE_MISSING = "MISSING"

#: 验证结论的三态
OVERALL_PASS = "PASS"  # noqa: S105 - 结论取值，不是密钥
OVERALL_FAIL = "FAIL"
OVERALL_UNVERIFIABLE = "UNVERIFIABLE"

#: 结论来源 —— 平台自己记录，不是 CI 平台的最终状态（design §4.2.5）
SOURCE_FORGEPILOT = "forgepilot"

#: 运行种类
RUN_KIND_MUST_PASS = "must_pass"  # noqa: S105 - 运行种类，不是密钥
RUN_KIND_REPRO = "repro"
RUN_KIND_REGRESSION = "regression"


@dataclass(frozen=True)
class RecordedCase:
    """平台自己记录到的一条用例结果。"""

    case_id: str
    status: str


@dataclass(frozen=True)
class RecordedRun:
    """一次运行里平台自己记录到的用例结果。"""

    run_id: str
    kind: str
    cases: tuple[RecordedCase, ...] = ()


@dataclass(frozen=True)
class VerificationOutcome:
    """一轮的验证结论。"""

    ticket_id: uuid.UUID
    round_no: int
    commit_sha: str
    overall: str
    must_pass: list[dict[str, Any]] = field(default_factory=list)
    regression: list[dict[str, Any]] = field(default_factory=list)
    uncovered: list[str] = field(default_factory=list)
    run_ids: list[str] = field(default_factory=list)
    source: str = SOURCE_FORGEPILOT

    def to_payload(self) -> dict[str, Any]:
        return {
            "ticket_id": str(self.ticket_id),
            "round": self.round_no,
            "commit_sha": self.commit_sha,
            "overall": self.overall,
            "must_pass": self.must_pass,
            "regression": self.regression,
            "uncovered": self.uncovered,
            "run_ids": self.run_ids,
            "source": self.source,
        }


class VerificationService:
    """验证服务 —— 产出验证结论对象。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._events = EventPublisher(session)

    async def record(
        self,
        *,
        ticket_id: uuid.UUID,
        round_no: int,
        commit_sha: str,
        runs: Sequence[RecordedRun],
        ci_available: bool = True,
    ) -> VerificationOutcome:
        """记录一轮验证并产出结论。

        每轮一条记录（``UNIQUE(ticket_id, round_no)``）—— 同轮重复记录会撞唯一
        约束，由数据库挡住，不在这里做「悄悄覆盖」。
        """
        ticket = await self._load_ticket(ticket_id)
        bound = await bind_must_pass(self._session, ticket)

        recorded: dict[str, str] = {}
        regression: list[dict[str, Any]] = []
        run_ids: list[str] = []

        for run in runs:
            run_ids.append(run.run_id)
            for case in run.cases:
                if run.kind == RUN_KIND_REGRESSION:
                    regression.append({"case_id": case.case_id, "status": case.status})
                else:
                    # 原 Bug 复现与必跑用例共用一张「这次跑出了什么」的表 ——
                    # 复现用例的 id 也在绑定集里，两边对得上。
                    recorded.setdefault(case.case_id, case.status)

        must_pass: list[dict[str, Any]] = []
        uncovered: list[str] = []
        for case_id in bound:
            status = recorded.get(case_id, CASE_MISSING)
            must_pass.append({"case_id": case_id, "status": status})
            if status == CASE_MISSING:
                uncovered.append(case_id)

        overall = _overall(
            ci_available=ci_available,
            must_pass=must_pass,
            regression=regression,
        )

        await self._session.execute(
            insert(VerificationResult).values(
                id=uuid.uuid4(),
                ticket_id=ticket_id,
                round_no=round_no,
                commit_sha=commit_sha,
                overall=overall,
                must_pass=must_pass,
                regression=regression,
                uncovered=uncovered,
                run_ids=run_ids,
                source=SOURCE_FORGEPILOT,
            )
        )

        outcome = VerificationOutcome(
            ticket_id=ticket_id,
            round_no=round_no,
            commit_sha=commit_sha,
            overall=overall,
            must_pass=must_pass,
            regression=regression,
            uncovered=uncovered,
            run_ids=run_ids,
        )
        await self._events.publish(
            event_type=VERIFICATION_COMPLETED,
            aggregate_type="ticket",
            aggregate_id=ticket_id,
            payload={
                "ticket_id": str(ticket_id),
                "round": round_no,
                "overall": overall,
                "must_pass": must_pass,
                "uncovered": uncovered,
                "run_ids": run_ids,
            },
        )
        return outcome

    async def _load_ticket(self, ticket_id: uuid.UUID) -> Ticket:
        # 用 scalars() 取实体本身 —— one_or_none() 给的是 Row，属性访问会落到
        # Row 的列键上（Ticket 的列不在其中）。
        ticket = (
            await self._session.execute(select(Ticket).where(Ticket.id == ticket_id))
        ).scalar_one_or_none()
        if ticket is None:
            raise TicketNotFoundError(
                f"工单 {ticket_id} 不存在", details={"ticket_id": str(ticket_id)}
            )
        return ticket


def _overall(
    *,
    ci_available: bool,
    must_pass: Sequence[dict[str, Any]],
    regression: Sequence[dict[str, Any]],
) -> str:
    """三态判定。

    ``PASS`` 要求两件事同时成立：必跑用例全过、回归扫描没有失败项。
    验收标准 3 的原文是「``PASS`` 当且仅当全部 ``must_pass`` 用例 status 为 PASS」
    —— 这里按更严的口径实现，把回归失败也算作不通过：M6 的一半职责就是回归扫描
    （design §3.2.1），若回归失败仍判 PASS，一个打破别的模块的改动会被放行合入。
    """
    if not ci_available:
        return OVERALL_UNVERIFIABLE
    if any(item["status"] != CASE_PASS for item in must_pass):
        return OVERALL_FAIL
    if any(item["status"] == CASE_FAIL for item in regression):
        return OVERALL_FAIL
    return OVERALL_PASS


__all__ = [
    "CASE_FAIL",
    "CASE_MISSING",
    "CASE_PASS",
    "CASE_SKIPPED",
    "OVERALL_FAIL",
    "OVERALL_PASS",
    "OVERALL_UNVERIFIABLE",
    "RUN_KIND_MUST_PASS",
    "RUN_KIND_REGRESSION",
    "RUN_KIND_REPRO",
    "SOURCE_FORGEPILOT",
    "RecordedCase",
    "RecordedRun",
    "VerificationOutcome",
    "VerificationService",
]
