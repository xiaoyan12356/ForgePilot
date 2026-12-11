"""端到端链路检查：TAPD 同步 → 初筛 → 工单状态流转。

用真实的 SyncService / OutboxDispatcher / TriageConsumer / 状态机，
只把 TAPD 与模型换成假的。

用法：
    DATABASE_URL=postgresql+asyncpg://user:pass@host:5432/db python scripts/check_chain.py
"""

from __future__ import annotations

import asyncio
import os
import sys
import uuid
from typing import Any

from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from forgepilot.adapters.db.models import OutboxEvent, Principal, Ticket
from forgepilot.domain.tickets.consumers import CONSUMER_NAME as M2
from forgepilot.domain.tickets.consumers import handle_ticket_triaged
from forgepilot.orchestration.sync.service import SyncService
from forgepilot.orchestration.triage.consumer import CONSUMER_NAME as M3
from forgepilot.orchestration.triage.consumer import TriageConsumer
from forgepilot.workers.outbox_dispatcher import OutboxDispatcher, Subscription


class StubTapd:
    def __init__(self, issues: list[dict[str, Any]]) -> None:
        self._issues = issues

    async def fetch_changed_issues(self, **kwargs: Any) -> Any:
        return type("R", (), {"body": {"data": self._issues}})()

    async def update_issue_status(self, **kwargs: Any) -> Any:
        return type("R", (), {"body": {"ok": True}})()


class StubModel:
    async def complete_structured(self, messages: Any, schema: Any) -> Any:
        return schema.model_validate(
            {
                "repairable": True,
                "affected_version": "2.1.0",
                "reproduce_condition": "连续点击三次重试后偶现失败",
                "expected_behavior": "重试成功后不再报错",
                "target_branch": "main",
            }
        )


async def main() -> int:
    url = os.environ.get("DATABASE_URL")
    if not url:
        print("未设置 DATABASE_URL", file=sys.stderr)
        return 2
    engine = create_async_engine(url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    dispatcher = OutboxDispatcher(
        factory,
        subscriptions=[
            Subscription(
                name=M3,
                event_types=("ticket.synced",),
                handler=TriageConsumer(StubModel()),  # type: ignore[arg-type]
            ),
            Subscription(name=M2, event_types=("ticket.triaged",), handler=handle_ticket_triaged),
        ],
    )

    try:
        async with engine.begin() as conn:
            await conn.execute(
                insert(Principal).values(
                    id=uuid.uuid4(),
                    external_id="emp-1",
                    name="张三",
                    groups=[],
                    active=True,
                )
            )

        async with factory() as session, session.begin():
            report = await SyncService(
                session,
                StubTapd(  # type: ignore[arg-type]
                    [
                        {
                            "id": "FP-9001",
                            "ticket_no": "FP-9001",
                            "title": "重试偶发失败",
                            "module": "交易",
                            "status": "新建",
                            "owner": "emp-1",
                            "workspace_id": "ws-1",
                        }
                    ]
                ),
                workspace_id="ws-1",
            ).sync()
            print(
                f"[同步] updated={report.updated} skipped={report.skipped} "
                f"failures={report.failures}"
            )

        for round_no in (1, 2):
            dispatch = await dispatcher.dispatch_once()
            print(
                f"[投递 第{round_no}轮] claimed={dispatch.claimed} delivered={dispatch.delivered}"
            )

        async with factory() as session:
            ticket = (
                await session.execute(
                    select(
                        Ticket.id,
                        Ticket.ticket_no,
                        Ticket.status,
                        Ticket.triage_state,
                        Ticket.triage_gaps,
                    ).where(Ticket.ticket_no == "FP-9001")
                )
            ).one()
            print(f"[结果] 工单={ticket.ticket_no} 状态={ticket.status} 初筛={ticket.triage_state}")
            events = (
                (
                    await session.execute(
                        select(OutboxEvent.type)
                        .where(OutboxEvent.aggregate_id == str(ticket.id))
                        .order_by(OutboxEvent.created_at, OutboxEvent.id)
                    )
                )
                .scalars()
                .all()
            )
            print(f"[事件流] {' → '.join(events)}")

            ok = ticket.status == "待修复·已就绪" and ticket.triage_state == "ready"
            print("链路结果：", "通过" if ok else "未通过")
            return 0 if ok else 1
    finally:
        await engine.dispose()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
