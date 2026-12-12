"""状态机执行器验收：唯一写入口、409 语义、乐观锁与事务原子性。"""

from __future__ import annotations

import re
import uuid
from pathlib import Path
from typing import Any, cast

import pytest
from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, create_async_engine

from forgepilot.adapters.db.models import OutboxEvent, Principal, Ticket, TicketRound
from forgepilot.domain.errors import (
    InvalidCommandError,
    TicketNotFoundError,
    TicketStateInvalidError,
    TicketVersionConflictError,
)
from forgepilot.domain.tickets.state_machine import (
    COMMAND_EVENT_PREFIX,
    STATUS_CHANGED_EVENT,
    TicketStateMachine,
)

SRC = Path(__file__).resolve().parents[2] / "src"


async def _make_ticket(
    connection: AsyncConnection,
    *,
    status: str = "待修复·已就绪",
    version: int = 1,
    current_round: int = 0,
) -> uuid.UUID:
    principal_id = uuid.uuid4()
    ticket_id = uuid.uuid4()
    await connection.execute(
        insert(Principal).values(
            id=principal_id,
            external_id=f"ext-{principal_id}",
            name="测试用户",
            groups=[],
            active=True,
            created_at=func.now(),
            updated_at=func.now(),
        )
    )
    await connection.execute(
        insert(Ticket).values(
            id=ticket_id,
            ticket_no=f"FP-{ticket_id.hex[:8]}",
            title="测试工单",
            module="模块",
            status=status,
            owner_principal_id=principal_id,
            triage_state="ready",
            triage_gaps=[],
            current_round=current_round,
            auto_fix_eligible=False,
            external_closed=False,
            external_merged=False,
            version=version,
            created_at=func.now(),
            updated_at=func.now(),
        )
    )
    return ticket_id


class RacingSession:
    """在状态机「读完工单」与「写状态」之间注入一次并发写。

    真实并发里，两个请求几乎不可能同时读到同一个 version；确定性复现的办法
    是在这个窗口里把版本推高，使状态机的 ``WHERE version = <读到的值>`` 落空。
    """

    def __init__(self, session: AsyncSession, ticket_id: uuid.UUID) -> None:
        self._session = session
        self._ticket_id = ticket_id
        self.calls = 0

    def in_transaction(self) -> bool:
        return self._session.in_transaction()

    def begin(self) -> Any:
        return self._session.begin()

    async def execute(self, *args: Any, **kwargs: Any) -> Any:
        self.calls += 1
        if self.calls == 2:
            # 即将执行状态写入之前，另一个请求把版本推进了
            await self._session.execute(
                update(Ticket).where(Ticket.id == self._ticket_id).values(version=99)
            )
        return await self._session.execute(*args, **kwargs)


class FailingSession:
    """在第 N 次 execute 时抛错的 session 包装，用来验证事务原子性。"""

    def __init__(self, session: AsyncSession, fail_on: int) -> None:
        self._session = session
        self._fail_on = fail_on
        self.calls = 0

    def in_transaction(self) -> bool:
        return self._session.in_transaction()

    def begin(self) -> Any:
        return self._session.begin()

    async def execute(self, *args: Any, **kwargs: Any) -> Any:
        self.calls += 1
        if self.calls == self._fail_on:
            raise RuntimeError("模拟写入失败")
        return await self._session.execute(*args, **kwargs)


# ---------------------------------------------------------------------------
# 非法命令与非法组合
# ---------------------------------------------------------------------------
async def test_unknown_command_is_rejected(db_connection: AsyncConnection) -> None:
    machine = TicketStateMachine(cast(AsyncSession, db_connection))
    ticket_id = await _make_ticket(db_connection)

    with pytest.raises(InvalidCommandError) as exc_info:
        await machine.execute(ticket_id=ticket_id, command="force_merge")

    assert exc_info.value.error_code == "INVALID_COMMAND"
    assert exc_info.value.http_status == 400


async def test_illegal_combination_returns_409_with_allowed_commands(
    db_connection: AsyncConnection,
) -> None:
    machine = TicketStateMachine(cast(AsyncSession, db_connection))
    ticket_id = await _make_ticket(db_connection, status="待评审")

    with pytest.raises(TicketStateInvalidError) as exc_info:
        await machine.execute(ticket_id=ticket_id, command="start_repair")

    error = exc_info.value
    assert error.error_code == "TICKET_STATE_INVALID"
    assert error.http_status == 409
    assert error.details["current_status"] == "待评审"
    assert error.details["allowed_commands"] == ["request_changes", "merge"]


async def test_missing_ticket(db_connection: AsyncConnection) -> None:
    machine = TicketStateMachine(cast(AsyncSession, db_connection))
    with pytest.raises(TicketNotFoundError):
        await machine.execute(ticket_id=uuid.uuid4(), command="start_repair")


# ---------------------------------------------------------------------------
# 合法转换：落状态 + 写事件（同事务）
# ---------------------------------------------------------------------------
async def test_legal_transition_updates_status_and_writes_events(
    db_connection: AsyncConnection,
) -> None:
    machine = TicketStateMachine(cast(AsyncSession, db_connection))
    ticket_id = await _make_ticket(db_connection, status="待修复·已就绪")

    outcome = await machine.execute(
        ticket_id=ticket_id, command="start_repair", params={"env": "vm"}
    )

    assert outcome.from_status == "待修复·已就绪"
    assert outcome.to_status == "修复中"
    assert outcome.round_no == 1

    status_row = (
        await db_connection.execute(
            select(Ticket.status, Ticket.version, Ticket.current_round).where(
                Ticket.id == ticket_id
            )
        )
    ).one()
    assert status_row.status == "修复中"
    assert status_row.version == 2
    assert status_row.current_round == 1

    events = (
        await db_connection.execute(
            select(OutboxEvent.type, OutboxEvent.payload)
            .where(OutboxEvent.aggregate_id == str(ticket_id))
            .order_by(OutboxEvent.created_at, OutboxEvent.id)
        )
    ).all()
    types = [row.type for row in events]
    assert STATUS_CHANGED_EVENT in types
    assert f"{COMMAND_EVENT_PREFIX}start_repair" in types
    status_payload = next(row.payload for row in events if row.type == STATUS_CHANGED_EVENT)
    assert status_payload["from"] == "待修复·已就绪"
    assert status_payload["to"] == "修复中"


async def test_start_repair_opens_a_round(db_connection: AsyncConnection) -> None:
    machine = TicketStateMachine(cast(AsyncSession, db_connection))
    ticket_id = await _make_ticket(db_connection, status="待修复·已就绪")

    await machine.execute(ticket_id=ticket_id, command="start_repair", params={"env": "vm"})

    rounds = (
        await db_connection.execute(
            select(TicketRound.round_no, TicketRound.state, TicketRound.branch).where(
                TicketRound.ticket_id == ticket_id
            )
        )
    ).all()
    assert len(rounds) == 1
    assert rounds[0].round_no == 1
    assert rounds[0].state == "running"
    assert rounds[0].branch.startswith("forgepilot/FP-")


async def test_request_changes_opens_next_round(db_connection: AsyncConnection) -> None:
    """返修不新建单：在同一张单上开下一轮（INV-3）。"""
    machine = TicketStateMachine(cast(AsyncSession, db_connection))
    ticket_id = await _make_ticket(db_connection, status="待评审", current_round=1)

    outcome = await machine.execute(ticket_id=ticket_id, command="request_changes")

    assert outcome.to_status == "修复中"
    assert outcome.round_no == 2
    rounds = (
        await db_connection.execute(
            select(TicketRound.round_no).where(TicketRound.ticket_id == ticket_id)
        )
    ).all()
    assert [row.round_no for row in rounds] == [2]


async def test_merge_transition_does_not_open_round(
    db_connection: AsyncConnection,
) -> None:
    machine = TicketStateMachine(cast(AsyncSession, db_connection))
    ticket_id = await _make_ticket(db_connection, status="待评审", current_round=1)

    outcome = await machine.execute(ticket_id=ticket_id, command="merge")

    assert outcome.to_status == "已完成"
    assert outcome.round_no == 1
    rounds = (
        await db_connection.execute(
            select(TicketRound.round_no).where(TicketRound.ticket_id == ticket_id)
        )
    ).all()
    assert rounds == []


# ---------------------------------------------------------------------------
# 乐观锁
# ---------------------------------------------------------------------------
async def test_version_conflict_returns_409(db_connection: AsyncConnection) -> None:
    """并发修改导致版本不匹配 → 409，不静默覆盖（AC-02）。"""
    ticket_id = await _make_ticket(db_connection, status="待修复·已就绪", version=1)

    racing = RacingSession(cast(AsyncSession, db_connection), ticket_id)
    machine = TicketStateMachine(cast(AsyncSession, racing))
    with pytest.raises(TicketVersionConflictError) as exc_info:
        await machine.execute(ticket_id=ticket_id, command="start_repair")

    assert exc_info.value.http_status == 409
    assert exc_info.value.error_code == "TICKET_VERSION_CONFLICT"
    # 状态没有被静默覆盖
    status_row = (
        await db_connection.execute(
            select(Ticket.status, Ticket.version).where(Ticket.id == ticket_id)
        )
    ).one()
    assert status_row.status == "待修复·已就绪"
    assert status_row.version == 99


# ---------------------------------------------------------------------------
# 事务原子性：写事件失败时状态回滚
# ---------------------------------------------------------------------------
async def test_status_and_events_are_written_atomically(
    migrated_database: str,
) -> None:
    """outbox 写入失败时，状态改动必须一并回滚（同一事务）。"""
    engine = create_async_engine(migrated_database)
    try:
        async with engine.begin() as conn:
            principal_id = uuid.uuid4()
            ticket_id = uuid.uuid4()
            await conn.execute(
                insert(Principal).values(
                    id=principal_id,
                    external_id=f"ext-{principal_id}",
                    name="测试用户",
                    groups=[],
                    active=True,
                    created_at=func.now(),
                    updated_at=func.now(),
                )
            )
            await conn.execute(
                insert(Ticket).values(
                    id=ticket_id,
                    ticket_no=f"FP-{ticket_id.hex[:8]}",
                    title="测试工单",
                    module="模块",
                    status="待修复·已就绪",
                    owner_principal_id=principal_id,
                    triage_state="ready",
                    triage_gaps=[],
                    current_round=0,
                    auto_fix_eligible=False,
                    external_closed=False,
                    external_merged=False,
                    version=1,
                    created_at=func.now(),
                    updated_at=func.now(),
                )
            )

        # 第 4 次 execute 是写 ticket.status_changed 事件（1 查、2 改状态、3 建轮次、4 写事件）
        async with AsyncSession(engine) as session:
            failing = FailingSession(session, fail_on=4)
            machine = TicketStateMachine(cast(AsyncSession, failing))
            with pytest.raises(RuntimeError, match="模拟写入失败"):
                await machine.execute(ticket_id=ticket_id, command="start_repair")

        async with engine.connect() as conn:
            row = (
                await conn.execute(
                    select(Ticket.status, Ticket.version).where(Ticket.id == ticket_id)
                )
            ).one()
            assert row.status == "待修复·已就绪", "事件写入失败后状态必须回滚"
            assert row.version == 1
            rounds = (
                await conn.execute(select(TicketRound.id).where(TicketRound.ticket_id == ticket_id))
            ).all()
            assert rounds == [], "事件写入失败后轮次必须一并回滚"

            # 本用例跨事务提交过工单，必须自己清理 ——
            # 否则残留的工单会污染任何扫描全表的用例（如 Task 36 的对账作业）
            await conn.execute(delete(Ticket).where(Ticket.id == ticket_id))
            await conn.execute(delete(Principal).where(Principal.id == principal_id))
            await conn.commit()
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# 唯一写入口（AC-02）
# ---------------------------------------------------------------------------
def _values_arguments(text: str, start: int) -> str | None:
    """取出 ``start`` 之后第一个 ``.values(...)`` 的实参文本。"""
    marker = text.find(".values(", start)
    if marker == -1:
        return None
    index = marker + len(".values(")
    depth = 1
    collected: list[str] = []
    while index < len(text) and depth > 0:
        char = text[index]
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                break
        collected.append(char)
        index += 1
    return "".join(collected)


def _writes_ticket_status(text: str) -> bool:
    """判定一个文件是否**改写**了 ``tickets.status``。

    覆盖三种写法：原生 SQL、ORM 的 ``tickets.update(...)``、SQLAlchemy Core 的
    ``update(Ticket)``。**Core 写法必须一并覆盖** —— 否则「唯一写入口」的静态扫描
    会扫不到真正的写入点，AC-02 就变成空判。

    只看 ``UPDATE`` 的实参：``INSERT`` 时写入的初始状态**不是流转**，不算写入口
    （仓储导入 TAPD 投影时的初始状态就是这种情况）。
    """
    if re.search(r"UPDATE\s+tickets\s+SET\s+status", text, re.IGNORECASE):
        return True
    if re.search(r"tickets\.update\([^)]*status", text, re.IGNORECASE):
        return True
    for match in re.finditer(r"update\(\s*Ticket\s*\)", text):
        arguments = _values_arguments(text, match.end())
        if arguments and re.search(r"\bstatus\s*=", arguments):
            return True
    return False


def test_status_has_a_single_write_entry_point() -> None:
    """全库只有一处写 tickets.status，且在 M2 领域层（AC-02）。"""
    offenders = sorted(
        path.relative_to(SRC).as_posix()
        for path in SRC.rglob("*.py")
        if _writes_ticket_status(path.read_text(encoding="utf-8"))
    )
    assert offenders == ["forgepilot/domain/tickets/state_machine.py"], (
        f"工单状态的写入口必须唯一，实际发现：{offenders}"
    )
