"""证据包物化（design §2.3.5 / §4.3，proposal AC-04 / AC-05 / INV-5 / X13）。

证据包是**不可变快照**：物化一次内容就冻结 —— 同一轮再物化拿回的还是那一份
（逐字节相同），新 round 物化也**不会**改动旧 round 的 payload。

四条硬规则（design §4.3）：

1. 四个 section **必须都存在**；不可用时写 ``{"status": "MISSING", "reason": "..."}``，
   **不允许省略 key**（AC-04）
2. ``MISSING.reason`` **只能来自系统事实**（CI 不可用、用例集缺失、这一轮没产物），
   **不得由模型生成** —— X13 不做「看起来像」的证据
3. 每条产物必须带 ``produced_by_run_id``，或出现在 ``provenance.run_ids`` 里；
   否则**不得进入证据包**（X13 的可检测判据）
4. 产物在库里只存**指针**（``object_key`` / ``sha256``），不存二进制 —— 前端走
   对象存储直链，不必把大对象穿过 API（AC-06 的首屏 P95 < 2s）
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from forgepilot.adapters.db.models import EvidencePackage, Opinion, TicketRound, VerificationResult
from forgepilot.adapters.objectstore.artifacts import Artifact, assert_enters_evidence_package
from forgepilot.domain.errors import DomainError

#: 证据包 payload 版本
PACKAGE_VERSION = 1

#: 四个 section（design §4.3）
SECTION_BEFORE_AFTER = "before_after"
SECTION_REGRESSION = "regression"
SECTION_COVERAGE = "coverage"
SECTION_OPINIONS = "opinions"

#: section 的两种状态
STATUS_PRESENT = "PRESENT"
STATUS_MISSING = "MISSING"

#: 证据来源（design §4.3 的 provenance.produced_by）
PRODUCED_BY_FORGEPILOT = "forgepilot"


class EvidenceError(DomainError):
    """证据包物化失败。

    错误码是 design §3.1.7 之外的补充，需回填该表。
    """

    error_code = "EVIDENCE_ERROR"
    http_status = 409


@dataclass(frozen=True)
class RoundArtifacts:
    """一轮的产物集合。

    修前 / 修后分开给 —— 「修前/修后对比」是证据包的第一段，产物归属哪一侧
    是**事实**，不能靠猜。
    """

    baseline: tuple[Artifact, ...] = ()
    patched: tuple[Artifact, ...] = ()
    diff: Artifact | None = None


@dataclass(frozen=True)
class EvidenceSnapshot:
    """物化出来的证据包。"""

    id: uuid.UUID
    ticket_id: uuid.UUID
    round_no: int
    payload: dict[str, Any] = field(default_factory=dict)
    object_prefix: str | None = None
    immutable: bool = True

    def to_payload(self) -> dict[str, Any]:
        return {
            "package_id": str(self.id),
            "ticket_id": str(self.ticket_id),
            "round": self.round_no,
            "payload": self.payload,
            "object_prefix": self.object_prefix,
            "immutable": self.immutable,
        }


def _missing(reason: str) -> dict[str, Any]:
    """缺失的 section —— reason 必须是系统事实，不是模型生成的话。"""
    return {"status": STATUS_MISSING, "reason": reason}


def _artifact_ref(artifact: Artifact) -> dict[str, Any]:
    return {
        "object_key": artifact.object_key,
        "sha256": artifact.sha256,
        "size": artifact.size,
        "content_type": artifact.content_type,
        "produced_by_run_id": artifact.produced_by_run_id,
    }


class EvidenceService:
    """证据包物化。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def materialize(
        self,
        *,
        ticket_id: uuid.UUID,
        round_no: int,
        artifacts: RoundArtifacts | None = None,
    ) -> EvidenceSnapshot:
        """物化一轮的证据包。

        **幂等且不可变**：同一轮已经物化过就原样返回那一份 —— 不可变不是靠
        「大家别改它」，是靠「改了也没用」。
        """
        existing = await self._existing(ticket_id, round_no)
        if existing is not None:
            return _to_snapshot(existing)

        artifacts = artifacts or RoundArtifacts()
        round_row = await self._load_round(ticket_id, round_no)
        verification = await self._load_verification(ticket_id, round_no)
        opinions = await self._load_opinions(ticket_id, round_no)

        run_ids = self._collect_run_ids(artifacts, verification)

        sections = {
            SECTION_BEFORE_AFTER: self._before_after(artifacts, round_row),
            SECTION_REGRESSION: self._regression(verification),
            SECTION_COVERAGE: self._coverage(verification),
            SECTION_OPINIONS: self._opinions(opinions),
        }

        payload: dict[str, Any] = {
            "package_version": PACKAGE_VERSION,
            "ticket_id": str(ticket_id),
            "round_no": round_no,
            "commit_sha": round_row.head_commit or round_row.base_commit or "",
            "sections": sections,
            "provenance": {"run_ids": run_ids, "produced_by": PRODUCED_BY_FORGEPILOT},
        }

        package = EvidencePackage(
            id=uuid.uuid4(),
            ticket_id=ticket_id,
            round_no=round_no,
            payload=payload,
            object_prefix=self._object_prefix(round_row),
            immutable=True,
        )
        self._session.add(package)
        await self._session.flush()
        return _to_snapshot(package)

    async def read(self, *, ticket_id: uuid.UUID, round_no: int) -> EvidenceSnapshot | None:
        """取一份已物化的证据包（没有就返回 None —— 缺失的证据包**仍可取回**）。"""
        existing = await self._existing(ticket_id, round_no)
        return None if existing is None else _to_snapshot(existing)

    # -- 内部 ---------------------------------------------------------------
    async def _existing(self, ticket_id: uuid.UUID, round_no: int) -> EvidencePackage | None:
        return (
            await self._session.execute(
                select(EvidencePackage).where(
                    EvidencePackage.ticket_id == ticket_id,
                    EvidencePackage.round_no == round_no,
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
            raise EvidenceError(
                f"第 {round_no} 轮不存在",
                details={"ticket_id": str(ticket_id), "round": round_no},
            )
        return row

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

    async def _load_opinions(self, ticket_id: uuid.UUID, round_no: int) -> list[Opinion]:
        rows = (
            await self._session.execute(
                select(Opinion)
                .where(Opinion.ticket_id == ticket_id, Opinion.round_no == round_no)
                .order_by(Opinion.created_at)
            )
        ).scalars()
        return list(rows.all())

    def _collect_run_ids(
        self,
        artifacts: RoundArtifacts,
        verification: VerificationResult | None,
    ) -> list[str]:
        """证据的来源运行集合。

        每条产物都要么自带 ``produced_by_run_id``，要么出现在验证结论的
        ``run_ids`` 里 —— 否则不得进入证据包（X13）。
        """
        run_ids: list[str] = []
        for artifact in self._all_artifacts(artifacts):
            assert_enters_evidence_package(artifact)
            if artifact.produced_by_run_id not in run_ids:
                run_ids.append(artifact.produced_by_run_id)
        if verification is not None:
            for run_id in verification.run_ids or []:
                if run_id not in run_ids:
                    run_ids.append(run_id)
        return run_ids

    @staticmethod
    def _all_artifacts(artifacts: RoundArtifacts) -> list[Artifact]:
        items = [*artifacts.baseline, *artifacts.patched]
        if artifacts.diff is not None:
            items.append(artifacts.diff)
        return items

    def _before_after(self, artifacts: RoundArtifacts, round_row: TicketRound) -> dict[str, Any]:
        if not artifacts.baseline and not artifacts.patched and artifacts.diff is None:
            return _missing("这一轮没有产物，无法做修前/修后对比")
        return {
            "status": STATUS_PRESENT,
            "baseline": {
                "commit": round_row.base_commit or "",
                "artifacts": [_artifact_ref(item) for item in artifacts.baseline],
            },
            "patched": {
                "commit": round_row.head_commit or "",
                "artifacts": [_artifact_ref(item) for item in artifacts.patched],
            },
            "diff_ref": (_artifact_ref(artifacts.diff) if artifacts.diff is not None else None),
        }

    def _regression(self, verification: VerificationResult | None) -> dict[str, Any]:
        if verification is None:
            return _missing("这一轮没有验证结论")
        cases = list(verification.regression or [])
        if not cases:
            return _missing("本轮验证没有回归记录")
        return {
            "status": STATUS_PRESENT,
            "cases": cases,
            "summary": {
                "passed": sum(1 for item in cases if item.get("status") == "PASS"),
                "total": len(cases),
            },
        }

    def _coverage(self, verification: VerificationResult | None) -> dict[str, Any]:
        if verification is None:
            return _missing("这一轮没有验证结论")
        uncovered = list(verification.uncovered or [])
        if not uncovered:
            return _missing("本轮验证没有覆盖缺口")
        return {
            "status": STATUS_PRESENT,
            "uncovered": uncovered,
            "reason": "用例集中不含这些场景",
        }

    def _opinions(self, opinions: Sequence[Opinion]) -> dict[str, Any]:
        if not opinions:
            return _missing("这一轮没有评审意见")
        return {
            "status": STATUS_PRESENT,
            "items": [
                {
                    "opinion_id": str(opinion.id),
                    "anchor_type": opinion.anchor_type,
                    "anchor": opinion.anchor,
                    "status": opinion.status,
                    "body": opinion.body,
                }
                for opinion in opinions
            ],
        }

    @staticmethod
    def _object_prefix(round_row: TicketRound) -> str | None:
        branch = round_row.branch
        if not branch:
            return None
        return branch


def _to_snapshot(package: EvidencePackage) -> EvidenceSnapshot:
    return EvidenceSnapshot(
        id=package.id,
        ticket_id=package.ticket_id,
        round_no=package.round_no,
        payload=dict(package.payload or {}),
        object_prefix=package.object_prefix,
        immutable=package.immutable,
    )


__all__ = [
    "PACKAGE_VERSION",
    "PRODUCED_BY_FORGEPILOT",
    "SECTION_BEFORE_AFTER",
    "SECTION_COVERAGE",
    "SECTION_OPINIONS",
    "SECTION_REGRESSION",
    "STATUS_MISSING",
    "STATUS_PRESENT",
    "EvidenceError",
    "EvidenceService",
    "EvidenceSnapshot",
    "RoundArtifacts",
]
