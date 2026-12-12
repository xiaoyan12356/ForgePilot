"""PR 产出与回读（design §4.2.7 prs / §4.2.2 ticket_rounds / §3.3 PR 导领）。

X3 红线：只对接既有代码托管平台，**不自建仓库** —— 因此本模块不碰任何文件内容，
只做三件事：

1. 把适配器创建出来的 PR 落库（``prs`` 表）
2. 维护 round 与 PR 的对应（``ticket_rounds.pr_id`` 可空；PR 关闭后下一 round 新建 PR）
3. 回读平台侧状态（外部合入检测，EDGE-13）

**命名一律带 ticket 号**：分支 ``forgepilot/<ticket_no>``、commit message、PR 标题
都含 ticket 号 —— 平台上出问题时一眼能看出是哪个单，不用回查。

**round 与 PR 是 1:N**（EDGE-22 / EDGE-23）：一个 round 至多对应一个「当前交付 PR」；
PR 被关闭或放弃后，下一 round 新建 PR，历史 PR 归档保留但**不参与合入决策**。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol, runtime_checkable

from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from forgepilot.adapters.db.models import (
    EvidencePackage,
    Opinion,
    Pr,
    TicketRound,
    VerificationResult,
)
from forgepilot.domain.errors import PrNotFoundError

#: 分支前缀 —— 固定前缀便于在平台上按名字回溯（design §4.2.2 的分支约定）
BRANCH_PREFIX = "forgepilot"

#: PR 状态（design §4.2.7）
PR_OPEN = "open"
PR_MERGED = "merged"
PR_CLOSED = "closed"

#: **当前交付 PR** 的状态：只有未合入、未关闭的 PR 才是交付物
DELIVERABLE_STATES = (PR_OPEN,)

#: 合入子状态机（design §4.2.7，EDGE-12）
MERGE_NOT_STARTED = "NOT_STARTED"
MERGE_MERGING = "MERGING"
MERGE_MERGED = "MERGED"
MERGE_FAILED = "MERGE_FAILED"

#: 证据包 / PR 导领的 section 状态（proposal AC-04）
SECTION_PRESENT = "PRESENT"
SECTION_MISSING = "MISSING"

#: PR 导领的四个 section（design §3.3 / §4.3）
SECTION_BEFORE_AFTER = "before_after"
SECTION_REGRESSION = "regression"
SECTION_COVERAGE = "coverage"
SECTION_OPINIONS = "opinions"


def branch_name(ticket_no: str) -> str:
    """分支名固定为 ``forgepilot/<ticket_no>``。"""
    return f"{BRANCH_PREFIX}/{ticket_no}"


def commit_message(ticket_no: str, summary: str) -> str:
    """commit message 带 ticket 号。"""
    return f"{ticket_no}: {summary}"


def pr_title(ticket_no: str, summary: str) -> str:
    """PR 标题带 ticket 号。"""
    return f"{ticket_no}: {summary}"


@runtime_checkable
class GitPublisher(Protocol):
    """PR 产出需要的代码托管能力。

    领域层**声明**自己要什么形状，不 import 适配器、也不 import 宿主层 ——
    ``adapters.git.GitAdapter`` 按结构满足它（protocol 是结构化匹配）。
    """

    async def create_branch(
        self, *, project: str, branch: str, base_commit: str, idempotency_key: str | None = None
    ) -> Any: ...

    async def push_commit(
        self,
        *,
        project: str,
        branch: str,
        commit_message: str,
        actions: list[dict[str, str]],
        idempotency_key: str | None = None,
    ) -> Any: ...

    async def create_pull_request(
        self,
        *,
        project: str,
        source_branch: str,
        target_branch: str,
        title: str,
        description: str,
        idempotency_key: str | None = None,
    ) -> Any: ...


@dataclass(frozen=True)
class PrRef:
    """一条 PR 的引用。"""

    id: uuid.UUID
    ticket_id: uuid.UUID
    round_no: int | None
    pr_no: str
    repo: str
    branch: str
    base_commit: str | None
    head_commit: str | None
    state: str
    merge_state: str
    external_merge: bool
    merged_by: uuid.UUID | None
    merged_at: datetime | None

    def to_payload(self) -> dict[str, Any]:
        return {
            "pr_id": str(self.id),
            "ticket_id": str(self.ticket_id),
            "round": self.round_no,
            "pr_no": self.pr_no,
            "repo": self.repo,
            "branch": self.branch,
            "base_commit": self.base_commit,
            "head_commit": self.head_commit,
            "state": self.state,
            "merge_state": self.merge_state,
            "external_merge": self.external_merge,
            "merged_by": str(self.merged_by) if self.merged_by else None,
            "merged_at": self.merged_at.isoformat() if self.merged_at else None,
        }


class PrService:
    """PR 的落库与回读。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def publish(
        self,
        *,
        git: GitPublisher,
        ticket_id: uuid.UUID,
        ticket_no: str,
        round_no: int,
        project: str,
        base_commit: str,
        summary: str,
        actions: list[dict[str, str]],
        target_branch: str = "main",
    ) -> PrRef:
        """推分支 → 建 PR → 落库。

        顺序固定：**先推送成功，才建 PR**。Git 不可用时失败就停在「推分支」这一步
        （EDGE-02）—— 此时不落任何 PR 记录，沙箱里已产生的改动保留、可重试。
        """
        branch = branch_name(ticket_no)
        await git.create_branch(project=project, branch=branch, base_commit=base_commit)
        await git.push_commit(
            project=project,
            branch=branch,
            commit_message=commit_message(ticket_no, summary),
            actions=actions,
        )
        response = await git.create_pull_request(
            project=project,
            source_branch=branch,
            target_branch=target_branch,
            title=pr_title(ticket_no, summary),
            description=commit_message(ticket_no, summary),
        )
        body = getattr(response, "body", None) or {}
        pr_no = str(body.get("iid") or body.get("number") or body.get("pr_no") or "")
        head_commit = body.get("sha") or body.get("head_commit")
        return await self.record_created(
            ticket_id=ticket_id,
            round_no=round_no,
            pr_no=pr_no,
            repo=project,
            branch=branch,
            base_commit=base_commit,
            head_commit=str(head_commit) if head_commit else None,
            target_branch=target_branch,
        )

    async def record_created(
        self,
        *,
        ticket_id: uuid.UUID,
        round_no: int,
        pr_no: str,
        repo: str,
        branch: str,
        base_commit: str | None = None,
        head_commit: str | None = None,
        target_branch: str = "main",
    ) -> PrRef:
        """把适配器创建出来的 PR 落库，并挂到对应 round 上。

        ``ticket_rounds.pr_id`` **可空**：round 先开、PR 后建是正常时序；
        PR 关闭后下一 round 新建 PR，于是 round 与 PR 成为 1:N。
        """
        pr = Pr(
            id=uuid.uuid4(),
            ticket_id=ticket_id,
            round_no=round_no,
            pr_no=pr_no,
            repo=repo,
            branch=branch,
            base_commit=base_commit,
            head_commit=head_commit,
            state=PR_OPEN,
            merge_state=MERGE_NOT_STARTED,
            merged_by=None,
            merged_at=None,
            external_merge=False,
            merge_error=None,
        )
        await self._session.execute(
            insert(Pr).values(
                id=pr.id,
                ticket_id=pr.ticket_id,
                round_no=pr.round_no,
                pr_no=pr.pr_no,
                repo=pr.repo,
                branch=pr.branch,
                base_commit=pr.base_commit,
                head_commit=pr.head_commit,
                state=pr.state,
                merge_state=pr.merge_state,
                merged_by=pr.merged_by,
                merged_at=pr.merged_at,
                external_merge=pr.external_merge,
                merge_error=pr.merge_error,
            )
        )
        await self._session.execute(
            update(TicketRound)
            .where(TicketRound.ticket_id == ticket_id, TicketRound.round_no == round_no)
            .values(pr_id=pr.id)
        )
        return _to_ref(pr)

    async def get(self, pr_id: uuid.UUID) -> PrRef:
        """按 id 取一条 PR。"""
        row = (await self._session.execute(select(Pr).where(Pr.id == pr_id))).scalar_one_or_none()
        if row is None:
            raise PrNotFoundError(f"PR {pr_id} 不存在", details={"pr_id": str(pr_id)})
        return _to_ref(row)

    async def current_pr(self, ticket_id: uuid.UUID) -> PrRef | None:
        """当前**未合入**的 PR —— 也就是「交付物」。

        历史 PR（已合入 / 已关闭）归档保留，但**不参与合入决策**（EDGE-22）。
        """
        row = await current_deliverable(self._session, ticket_id)
        return None if row is None else _to_ref(row)

    async def sync_status(
        self,
        *,
        pr_id: uuid.UUID,
        state: str,
        external_merge: bool = False,
        merged_by: uuid.UUID | None = None,
        merged_at: datetime | None = None,
        merge_state: str | None = None,
        merge_error: dict[str, Any] | None = None,
    ) -> PrRef:
        """回读平台侧状态（EDGE-13：PR 被人在平台侧直接合入）。

        回读只**记录**外部发生的合入，不代替人发起合入（X4）。
        """
        values: dict[str, Any] = {"state": state, "external_merge": external_merge}
        if merged_by is not None:
            values["merged_by"] = merged_by
        if merged_at is not None:
            values["merged_at"] = merged_at
        if merge_state is not None:
            values["merge_state"] = merge_state
        if merge_error is not None:
            values["merge_error"] = merge_error
        await self._session.execute(update(Pr).where(Pr.id == pr_id).values(**values))

        row = (await self._session.execute(select(Pr).where(Pr.id == pr_id))).scalar_one_or_none()
        if row is None:
            raise LookupError(f"PR {pr_id} 不存在")
        return _to_ref(row)

    async def review_bundle(self, pr_id: uuid.UUID) -> dict[str, Any]:
        """PR 导领数据包（design §3.3 ``GET /prs/{id}/review``）。

        四个 section：修前/修后对比、回归结果、覆盖缺口、已锚定意见。
        每个 section 三态之一：``PRESENT`` / ``MISSING`` —— **不允许 section
        悄悄消失**（proposal AC-04、X13 不做「看起来像」的证据）。
        """
        pr = (await self._session.execute(select(Pr).where(Pr.id == pr_id))).scalar_one_or_none()
        if pr is None:
            raise LookupError(f"PR {pr_id} 不存在")

        package = await self._latest_evidence(pr.ticket_id, pr.round_no)
        verification = await self._latest_verification(pr.ticket_id, pr.round_no)
        opinions = await self._anchored_opinions(pr.id)

        before_after = None
        if package is not None:
            before_after = (package.payload or {}).get(SECTION_BEFORE_AFTER)

        regression = list(verification.regression or []) if verification else []
        uncovered = list(verification.uncovered or []) if verification else []

        return {
            "pr": _to_ref(pr).to_payload(),
            "sections": {
                SECTION_BEFORE_AFTER: _section(before_after),
                SECTION_REGRESSION: _section(regression if regression else None),
                SECTION_COVERAGE: _section(uncovered if uncovered else None),
                SECTION_OPINIONS: _section(opinions if opinions else None),
            },
        }

    async def _latest_evidence(
        self, ticket_id: uuid.UUID, round_no: int | None
    ) -> EvidencePackage | None:
        if round_no is None:
            return None
        return (
            await self._session.execute(
                select(EvidencePackage)
                .where(
                    EvidencePackage.ticket_id == ticket_id,
                    EvidencePackage.round_no == round_no,
                )
                .order_by(EvidencePackage.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()

    async def _latest_verification(
        self, ticket_id: uuid.UUID, round_no: int | None
    ) -> VerificationResult | None:
        if round_no is None:
            return None
        return (
            await self._session.execute(
                select(VerificationResult)
                .where(
                    VerificationResult.ticket_id == ticket_id,
                    VerificationResult.round_no == round_no,
                )
                .order_by(VerificationResult.round_no.desc())
                .limit(1)
            )
        ).scalar_one_or_none()

    async def _anchored_opinions(self, pr_id: uuid.UUID) -> list[dict[str, Any]]:
        rows = (
            await self._session.execute(
                select(Opinion).where(Opinion.pr_id == pr_id).order_by(Opinion.created_at)
            )
        ).scalars()
        return [
            {
                "id": str(row.id),
                "author_principal_id": str(row.author_principal_id),
                "body": row.body,
                "status": row.status,
                "anchor_type": row.anchor_type,
                "anchor": row.anchor,
            }
            for row in rows.all()
        ]


def _section(data: Any) -> dict[str, Any]:
    """section 的三态包装（proposal AC-04）。"""
    if data is None or data == [] or data == {}:
        return {"state": SECTION_MISSING, "data": None}
    return {"state": SECTION_PRESENT, "data": data}


async def current_deliverable(session: AsyncSession, ticket_id: uuid.UUID) -> Pr | None:
    """当前**未合入**的 PR —— 也就是「交付物」。

    历史 PR（已合入 / 已关闭）归档保留，但**不参与合入决策**（EDGE-22）。
    合入闸门也用这个口径，两边不会各说各话。
    """
    return (
        await session.execute(
            select(Pr)
            .where(Pr.ticket_id == ticket_id, Pr.state.in_(DELIVERABLE_STATES))
            .order_by(Pr.round_no.desc().nullslast(), Pr.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


def _to_ref(pr: Pr) -> PrRef:
    return PrRef(
        id=pr.id,
        ticket_id=pr.ticket_id,
        round_no=pr.round_no,
        pr_no=pr.pr_no,
        repo=pr.repo,
        branch=pr.branch,
        base_commit=pr.base_commit,
        head_commit=pr.head_commit,
        state=pr.state,
        merge_state=pr.merge_state,
        external_merge=pr.external_merge,
        merged_by=pr.merged_by,
        merged_at=pr.merged_at,
    )


__all__ = [
    "BRANCH_PREFIX",
    "DELIVERABLE_STATES",
    "MERGE_FAILED",
    "MERGE_MERGED",
    "MERGE_MERGING",
    "MERGE_NOT_STARTED",
    "PR_CLOSED",
    "PR_MERGED",
    "PR_OPEN",
    "SECTION_BEFORE_AFTER",
    "SECTION_COVERAGE",
    "SECTION_MISSING",
    "SECTION_OPINIONS",
    "SECTION_PRESENT",
    "SECTION_REGRESSION",
    "PrRef",
    "PrService",
    "branch_name",
    "commit_message",
    "pr_title",
]
