"""Agent Loop 主循环（design §1.4.2 修复与验证链路 / INV-3 / INV-4）。

一个 round = 一次完整的四步 + 一次验证 + 一个证据包（design §1.4.2 的说明）。
本模块只负责**四步的编排与意见消费**；验证在 Task 25、证据包在 Task 28。

三条硬约束：

1. **四步按序执行**，每步开始时拉取待处理意见注入上下文。
2. **消费意见不改意见状态**（design §2.3.3 / EDGE-14）：消费只发
   ``opinion.consumed`` 事件；意见状态**不**自动变成 ``ADDRESSED``。
   平台只产出带 ``addressed_by_heuristic = true`` 的**建议值**。
3. **返修开新 round，不新建工单**（INV-3）：本模块**不写工单**，
   只在迭代结束时产出产物（commit / diff / artifacts）并发出
   ``task.artifact_ready`` 事件，由上层决定是否开下一轮。

事件出口：``task.progress``（每步）与 ``task.artifact_ready``（迭代结束）。
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from forgepilot.common.observability.logging import log_event
from forgepilot.domain.events.publisher import (
    TASK_ARTIFACT_READY,
    TASK_PROGRESS,
    EventPublisher,
)
from forgepilot.host.agent.opinion_consumer import OpinionConsumer
from forgepilot.host.agent.steps import (
    STEP_FIX_VERIFY,
    STEP_LOCATE,
    STEP_MODIFY,
    STEP_RESCAN,
    STEP_SEQUENCE,
    StepContext,
    StepOutcome,
    StepRunner,
)
from forgepilot.host.plugins.protocols import TaskContext

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AgentArtifact:
    """本轮迭代产出的一件产物。"""

    kind: str
    object_key: str
    sha256: str = ""
    size: int = 0
    produced_by_run_id: str | None = None

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "kind": self.kind,
            "object_key": self.object_key,
            "sha256": self.sha256,
            "size": self.size,
        }
        if self.produced_by_run_id:
            payload["produced_by_run_id"] = self.produced_by_run_id
        return payload


@dataclass(frozen=True)
class LoopResult:
    """一次迭代的结果。"""

    ticket_id: uuid.UUID
    round_no: int
    ok: bool
    commit_sha: str | None = None
    diff_ref: str | None = None
    artifacts: tuple[AgentArtifact, ...] = ()
    steps: tuple[StepOutcome, ...] = ()
    stopped_step: str | None = None
    #: 本轮消费到的意见条数
    consumed_opinions: int = 0
    #: 启发式判定产出的建议值
    suggestions: tuple[dict[str, Any], ...] = field(default_factory=tuple)

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ticket_id": str(self.ticket_id),
            "round": self.round_no,
            "ok": self.ok,
            "steps": [step.to_payload() for step in self.steps],
            "consumed_opinions": self.consumed_opinions,
            "suggestions": [dict(item) for item in self.suggestions],
        }
        if self.commit_sha is not None:
            payload["commit_sha"] = self.commit_sha
        if self.diff_ref is not None:
            payload["diff_ref"] = self.diff_ref
        if self.artifacts:
            payload["artifacts"] = [item.to_payload() for item in self.artifacts]
        if self.stopped_step is not None:
            payload["stopped_step"] = self.stopped_step
        return payload


class AgentLoop:
    """Agent Loop 主循环。

    三条边界：

    - **只经插件触达外部** —— 四步的动作都走 :class:`TaskContext`。
    - **不写工单状态** —— 返修开新 round 由上层做（INV-3）。
    - **不写意见状态** —— 见 :mod:`forgepilot.host.agent.opinion_consumer`。
    """

    def __init__(
        self,
        session: AsyncSession,
        context: TaskContext,
        *,
        publisher: EventPublisher | None = None,
        opinion_consumer: OpinionConsumer | None = None,
        step_runner: StepRunner | None = None,
    ) -> None:
        self._session = session
        self._context = context
        self._publisher = publisher or EventPublisher(session)
        self._consumer = opinion_consumer or OpinionConsumer(session, publisher=self._publisher)
        self._runner = step_runner or StepRunner(context)

    async def run(
        self,
        *,
        ticket_id: uuid.UUID,
        ticket_no: str,
        round_no: int,
        task_id: uuid.UUID | None = None,
        step_context: StepContext | None = None,
        commit_sha: str | None = None,
        diff_ref: str | None = None,
        artifacts: tuple[AgentArtifact, ...] = (),
    ) -> LoopResult:
        """跑一轮完整的四步。

        返回 :class:`LoopResult`；**不抛异常** —— 步骤失败被折算成
        ``ok=False`` 与 ``stopped_step``，由上层决定任务状态。
        """
        base = step_context or StepContext(ticket_no=ticket_no, round_no=round_no)
        outcomes: list[StepOutcome] = []
        suggestions: list[dict[str, Any]] = []
        consumed_count = 0
        stopped_step: str | None = None

        for index, step_name in enumerate(STEP_SEQUENCE):
            # 每步开始时拉取待处理意见并注入上下文 —— 意见是「上一轮收到、
            # 这一轮消费」，因此每一步都要能看得到。
            consumption = await self._consumer.consume(
                ticket_id=ticket_id,
                round_no=round_no,
                changed_signatures=_signatures_so_far(outcomes),
            )
            consumed_count += len(consumption.consumed)
            suggestions.extend(consumption.suggestions)
            step_ctx = _with_extra_context(base, consumption.context_text)

            await self._emit_progress(
                ticket_id=ticket_id,
                task_id=task_id,
                round_no=round_no,
                step=step_name,
                step_state="started",
                summary=f"开始{step_name}",
            )

            outcome = await self._run_step(step_name, step_ctx)
            outcomes.append(outcome)

            await self._emit_progress(
                ticket_id=ticket_id,
                task_id=task_id,
                round_no=round_no,
                step=step_name,
                step_state="finished" if outcome.ok else "failed",
                summary=outcome.summary,
            )

            if not outcome.ok:
                # 某步失败即停本轮 —— 后续步骤在已知失败的前提下没有信息量。
                stopped_step = step_name
                log_event(
                    logger,
                    "agent_loop.step_failed",
                    level=logging.WARNING,
                    ticket_no=ticket_no,
                    round_no=round_no,
                    task_id=str(task_id) if task_id else None,
                    module="host.agent",
                    error_code="TASK_FAILED",
                )
                break
            if index == len(STEP_SEQUENCE) - 1:
                stopped_step = None

        ok = stopped_step is None
        result = LoopResult(
            ticket_id=ticket_id,
            round_no=round_no,
            ok=ok,
            commit_sha=commit_sha,
            diff_ref=diff_ref,
            artifacts=artifacts,
            steps=tuple(outcomes),
            stopped_step=stopped_step,
            consumed_opinions=consumed_count,
            suggestions=tuple(suggestions),
        )

        await self._emit_artifact_ready(
            ticket_id=ticket_id,
            task_id=task_id,
            round_no=round_no,
            result=result,
        )
        return result

    # -- 内部 ----------------------------------------------------------------
    async def _run_step(self, step_name: str, ctx: StepContext) -> StepOutcome:
        """执行一步。四步与 :data:`STEP_SEQUENCE` 一一对应。"""
        if step_name == STEP_LOCATE:
            return await self._runner.locate(ctx)
        if step_name == STEP_MODIFY:
            return await self._runner.modify(ctx)
        if step_name == STEP_FIX_VERIFY:
            return await self._runner.fix_verify(ctx)
        if step_name == STEP_RESCAN:
            return await self._runner.rescan(ctx)
        raise ValueError(f"未知步骤 {step_name}")

    async def _emit_progress(
        self,
        *,
        ticket_id: uuid.UUID,
        task_id: uuid.UUID | None,
        round_no: int,
        step: str,
        step_state: str,
        summary: str,
    ) -> None:
        """发 ``task.progress`` 事件。

        同时经插件边界 ``emit_progress`` 报一次 —— 事件给下游消费，
        进度回调给沙箱/前端，两条路都要走。
        """
        await self._context.emit_progress(step, summary)
        await self._publisher.publish(
            event_type=TASK_PROGRESS,
            aggregate_type="task",
            aggregate_id=task_id or ticket_id,
            payload={
                "task_id": str(task_id) if task_id else str(ticket_id),
                "ticket_id": str(ticket_id),
                "round": round_no,
                "step": step,
                "step_state": step_state,
                "summary": summary,
            },
        )

    async def _emit_artifact_ready(
        self,
        *,
        ticket_id: uuid.UUID,
        task_id: uuid.UUID | None,
        round_no: int,
        result: LoopResult,
    ) -> None:
        """迭代结束发 ``task.artifact_ready`` 事件。

        载荷带 ``commit_sha`` / ``diff_ref`` / ``artifacts`` —— 下游（M6 验证、
        M7 证据包）据此定位本轮的改动。
        """
        payload: dict[str, Any] = {
            "task_id": str(task_id) if task_id else str(ticket_id),
            "ticket_id": str(ticket_id),
            "round": round_no,
            "ok": result.ok,
            "artifacts": [item.to_payload() for item in result.artifacts],
        }
        if result.commit_sha is not None:
            payload["commit_sha"] = result.commit_sha
        if result.diff_ref is not None:
            payload["diff_ref"] = result.diff_ref
        await self._publisher.publish(
            event_type=TASK_ARTIFACT_READY,
            aggregate_type="task",
            aggregate_id=task_id or ticket_id,
            payload=payload,
        )


def _signatures_so_far(outcomes: list[StepOutcome]) -> tuple[str, ...]:
    """到目前为止已触及的函数签名集合。"""
    signatures: list[str] = []
    for outcome in outcomes:
        for signature in outcome.changed_signatures:
            if signature not in signatures:
                signatures.append(signature)
    return tuple(signatures)


def _with_extra_context(base: StepContext, extra: str) -> StepContext:
    """把意见注入的上下文并进步骤上下文。"""
    if not extra:
        return base
    merged = f"{base.extra_context}\n\n{extra}".strip() if base.extra_context else extra
    return StepContext(
        ticket_no=base.ticket_no,
        round_no=base.round_no,
        task_id=base.task_id,
        task_description=base.task_description,
        base_commit=base.base_commit,
        must_pass_commands=base.must_pass_commands,
        regression_commands=base.regression_commands,
        reproduce_command=base.reproduce_command,
        search_query=base.search_query,
        detail_commands=base.detail_commands,
        extra_context=merged,
    )


__all__ = [
    "AgentArtifact",
    "AgentLoop",
    "LoopResult",
]
