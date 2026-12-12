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
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from forgepilot.adapters.db.models import Ticket, TicketRound, VerificationResult
from forgepilot.domain.errors import DomainError, TicketNotFoundError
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


@dataclass(frozen=True)
class _Conclusion:
    """一次运行的结论内容（还没落到某个工单/轮次上）。"""

    overall: str
    must_pass: list[dict[str, Any]]
    regression: list[dict[str, Any]]
    uncovered: list[str]
    run_ids: list[str]


class RerunViolationError(DomainError):
    """「仅重跑验证」破坏了不变量。

    错误码是 design §3.1.7 之外的补充，需回填该表。
    """

    error_code = "RERUN_VIOLATION"
    http_status = 409


@dataclass(frozen=True)
class RerunResult:
    """一次重跑的结果。

    三个字段都是**不变量**，不是可选信息：服务端要拿它们核对「同一提交、
    仓库 HEAD 未变、沙箱无写操作」（design §3.2.4 / AC-14）。
    """

    #: 实际跑的是哪个提交 —— 必须等于原结论的 commit_sha
    commit_sha: str
    #: 跑完之后仓库的 HEAD —— 必须仍等于 commit_sha（没产生新 commit）
    head_commit: str
    #: 本次运行有没有写文件（由沙箱写审计日志得出）—— 必须为 False
    wrote_files: bool
    #: 重跑产出的运行记录
    runs: tuple[RecordedRun, ...] = ()


@runtime_checkable
class VerificationRunner(Protocol):
    """重跑固定用例的执行端。

    实现方（CI 适配器 + 沙箱）必须保证：**在给定提交上重跑**，不产生新 commit、
    不写代码、不开新轮次。
    """

    async def rerun_fixed_cases(
        self,
        *,
        repo: str,
        branch: str,
        commit_sha: str,
        cases: tuple[str, ...],
    ) -> RerunResult: ...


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
        concluded = self._conclude(bound, runs, ci_available=ci_available)

        await self._session.execute(
            insert(VerificationResult).values(
                id=uuid.uuid4(),
                ticket_id=ticket_id,
                round_no=round_no,
                commit_sha=commit_sha,
                overall=concluded.overall,
                must_pass=concluded.must_pass,
                regression=concluded.regression,
                uncovered=concluded.uncovered,
                run_ids=concluded.run_ids,
                source=SOURCE_FORGEPILOT,
            )
        )

        await self._events.publish(
            event_type=VERIFICATION_COMPLETED,
            aggregate_type="ticket",
            aggregate_id=ticket_id,
            payload={
                "ticket_id": str(ticket_id),
                "round": round_no,
                "overall": concluded.overall,
                "must_pass": concluded.must_pass,
                "uncovered": concluded.uncovered,
                "run_ids": concluded.run_ids,
            },
        )
        return VerificationOutcome(
            ticket_id=ticket_id,
            round_no=round_no,
            commit_sha=commit_sha,
            overall=concluded.overall,
            must_pass=concluded.must_pass,
            regression=concluded.regression,
            uncovered=concluded.uncovered,
            run_ids=concluded.run_ids,
        )

    async def rerun(
        self,
        *,
        ticket_id: uuid.UUID,
        round_no: int,
        runner: VerificationRunner,
    ) -> VerificationOutcome:
        """**仅重跑验证**：在同一提交上重跑固定用例，就地更新那一轮的结论。

        服务端保证（design §3.2.4 / AC-14）：

        - **同一 commit** —— 重跑用的提交就是原结论那一版，不换提交
        - **不产生新 commit** —— 跑完后仓库 HEAD 仍等于该提交
        - **不写代码** —— 沙箱写审计日志里没有本次运行的写操作
        - **不开新 round** —— 不新建轮次行，工单轮次号不变
        - **不改变工单状态** —— 本接口不在命令集内
        - **就地更新** —— ``UNIQUE(ticket_id, round_no)`` 仍成立，不新增行
        """
        existing = await self._load_verification(ticket_id, round_no)
        if existing is None:
            raise RerunViolationError(
                f"第 {round_no} 轮还没有验证结论，无法重跑",
                details={"ticket_id": str(ticket_id), "round": round_no},
            )
        ticket = await self._load_ticket(ticket_id)
        round_row = await self._load_round(ticket_id, round_no)

        commit_sha = existing.commit_sha
        cases = tuple(
            str(item["case_id"])
            for item in (existing.must_pass or [])
            if isinstance(item, dict) and "case_id" in item
        )

        result = await runner.rerun_fixed_cases(
            repo=ticket.target_repo or "",
            branch=round_row.branch or "",
            commit_sha=commit_sha,
            cases=cases,
        )

        self._assert_rerun_invariants(existing=existing, result=result)

        concluded = self._conclude(cases, result.runs, ci_available=True)

        # 就地更新 —— 不新增行，UNIQUE(ticket_id, round_no) 仍成立
        await self._session.execute(
            update(VerificationResult)
            .where(
                VerificationResult.ticket_id == ticket_id,
                VerificationResult.round_no == round_no,
            )
            .values(
                overall=concluded.overall,
                must_pass=concluded.must_pass,
                regression=concluded.regression,
                uncovered=concluded.uncovered,
                run_ids=concluded.run_ids,
                source=SOURCE_FORGEPILOT,
            )
        )

        await self._events.publish(
            event_type=VERIFICATION_COMPLETED,
            aggregate_type="ticket",
            aggregate_id=ticket_id,
            payload={
                "ticket_id": str(ticket_id),
                "round": round_no,
                "overall": concluded.overall,
                "must_pass": concluded.must_pass,
                "uncovered": concluded.uncovered,
                "run_ids": concluded.run_ids,
                "rerun": True,
                "commit_sha": commit_sha,
            },
        )
        return VerificationOutcome(
            ticket_id=ticket_id,
            round_no=round_no,
            commit_sha=commit_sha,
            overall=concluded.overall,
            must_pass=concluded.must_pass,
            regression=concluded.regression,
            uncovered=concluded.uncovered,
            run_ids=concluded.run_ids,
        )

    def _assert_rerun_invariants(
        self,
        *,
        existing: VerificationResult,
        result: RerunResult,
    ) -> None:
        """核对「仅重跑」的三条不变量。"""
        if result.commit_sha != existing.commit_sha:
            raise RerunViolationError(
                "重跑用了别的提交 —— 仅重跑验证必须跑同一个提交",
                details={"expected": existing.commit_sha, "actual": result.commit_sha},
            )
        if result.head_commit != existing.commit_sha:
            raise RerunViolationError(
                "重跑之后仓库 HEAD 变了 —— 仅重跑验证不产生新提交",
                details={"expected": existing.commit_sha, "head": result.head_commit},
            )
        if result.wrote_files:
            raise RerunViolationError(
                "重跑期间写了文件 —— 仅重跑验证不写代码",
                details={"commit_sha": existing.commit_sha},
            )

    def _conclude(
        self,
        bound: Sequence[str] | Sequence[Mapping[str, Any]],
        runs: Sequence[RecordedRun],
        *,
        ci_available: bool,
        bound_cases: Sequence[str] | None = None,
    ) -> _Conclusion:
        """由本次运行记录算出结论（三态）。

        ``bound`` 可以是绑定集里的用例 id，也可以是 ``[{case_id, status}]`` 结构 ——
        重跑时用后者（沿用原结论的绑定集，不重新绑定）。
        """
        case_ids = (
            list(bound_cases)
            if bound_cases is not None
            else [str(item) if isinstance(item, str) else str(item["case_id"]) for item in bound]
        )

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
        for case_id in case_ids:
            status = recorded.get(case_id, CASE_MISSING)
            must_pass.append({"case_id": case_id, "status": status})
            if status == CASE_MISSING:
                uncovered.append(case_id)

        overall = _overall(
            ci_available=ci_available,
            must_pass=must_pass,
            regression=regression,
        )

        return _Conclusion(
            overall=overall,
            must_pass=must_pass,
            regression=regression,
            uncovered=uncovered,
            run_ids=run_ids,
        )

    async def _load_verification(
        self, ticket_id: uuid.UUID, round_no: int
    ) -> VerificationResult | None:
        return (
            await self._session.execute(
                select(VerificationResult).where(
                    VerificationResult.ticket_id == ticket_id,
                    VerificationResult.round_no == round_no,
                )
            )
        ).scalar_one_or_none()

    async def _load_round(self, ticket_id: uuid.UUID, round_no: int) -> TicketRound:
        row = (
            await self._session.execute(
                select(TicketRound).where(
                    TicketRound.ticket_id == ticket_id,
                    TicketRound.round_no == round_no,
                )
            )
        ).scalar_one_or_none()
        if row is None:
            raise RerunViolationError(
                f"第 {round_no} 轮不存在",
                details={"ticket_id": str(ticket_id), "round": round_no},
            )
        return row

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
