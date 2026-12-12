"""外部合入回读作业（proposal EDGE-13 / design §1.4.3）。

PR 可能在**人**直接在 Git 平台侧合入（绕过本平台）。本作业定期把 PR 在平台侧的
状态读回来，发现「平台已合入、本地还没合入」就回写并把工单置为已完成。

**只读，绝不发起合入**（X4 红线）：本作业调的是 ``get_pull_request``，
**不调** ``merge_pull_request``。合入只能由人点「同意合入」发起
（``POST /prs/{id}/merge``）。红线巡检（``scripts/ci/check_redlines.py``）会静态
把这条守住。
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from forgepilot.adapters.db.models import Pr
from forgepilot.common.observability.logging import log_event
from forgepilot.domain.delivery.merge import MergeOutcome, MergeService
from forgepilot.domain.delivery.merge_state import MERGE_MERGING
from forgepilot.domain.delivery.pr import DELIVERABLE_STATES

logger = logging.getLogger(__name__)

#: 轮询间隔（design §1.4.3：webhook 或 5 分钟轮询）
SYNC_INTERVAL_SECONDS = 300

#: 需要回读状态的状态：未合入未关闭的 PR，以及正在合入中的 PR
#: （合入中也可能在平台侧被人抢先合入）。
SYNCABLE_STATES = DELIVERABLE_STATES
SYNCABLE_MERGE_STATES = (MERGE_MERGING,)


async def list_syncable_prs(session: AsyncSession) -> list[Pr]:
    """需要回读平台状态的 PR。"""
    rows = (
        await session.execute(
            select(Pr)
            .where(
                Pr.state.in_(SYNCABLE_STATES),
                Pr.merge_state.in_(SYNCABLE_MERGE_STATES),
            )
            .order_by(Pr.created_at)
        )
    ).scalars()
    return list(rows.all())


async def sync_once(session: AsyncSession, git: Any) -> list[MergeOutcome]:
    """回读一轮。

    单个 PR 的回读失败**不影响其它 PR** —— 一个 PR 读不到就跳过并记日志。
    """
    outcomes: list[MergeOutcome] = []
    for pr in await list_syncable_prs(session):
        try:
            response = await git.get_pull_request(project=pr.repo, pr_no=pr.pr_no)
        except Exception as exc:  # 平台侧抖动不该中断整轮
            logger.warning("回读 PR %s 失败：%s", pr.pr_no, exc)
            continue
        body = getattr(response, "body", None) or {}
        state = str(body.get("state") or pr.state)
        merged_by = _as_uuid(body.get("merged_by"))
        outcome = await MergeService(session).sync_external(
            pr_id=pr.id,
            state=state,
            merged_by=merged_by,
        )
        outcomes.append(outcome)
        if outcome.succeeded:
            log_event(
                logger,
                "merge.external_detected",
                pr_id=str(pr.id),
                ticket_id=str(pr.ticket_id),
            )
    return outcomes


def _as_uuid(value: Any) -> uuid.UUID | None:
    if value is None:
        return None
    try:
        return uuid.UUID(str(value))
    except (ValueError, AttributeError, TypeError):
        return None


async def run_forever(
    session_factory: async_sessionmaker[AsyncSession],
    git: Any,
    *,
    interval_seconds: int = SYNC_INTERVAL_SECONDS,
) -> None:
    """轮询循环。"""
    while True:
        async with session_factory() as session:
            await sync_once(session, git)
        await asyncio.sleep(interval_seconds)


__all__ = [
    "SYNCABLE_MERGE_STATES",
    "SYNCABLE_STATES",
    "SYNC_INTERVAL_SECONDS",
    "list_syncable_prs",
    "run_forever",
    "sync_once",
]
