"""Task 32 验收：RSI 经验沉淀与检索注入。

对应 tasks-v1.md「Task 32」的 7 条验收标准：

1. 任务结束后提炼候选经验，维度含问题类型 / 失败模式 / 有效修复模式 / 环境坑
2. 条目初始状态 ``pending_adopt``，只有 adopt 之后才变 ``adopted``
3. 只有 ``adopted`` 的条目会被检索注入
4. 注入方式为 Harness 的**上下文输入**，不改 Agent 参数、不改调度策略
5. 采纳前后，调度策略表 / Agent 参数表 / 提示词模板三者**逐字节一致**
6. 经验检索失败时不注入且不影响任务执行
7. ``GET /agent/experience?q=`` 可按关键词检索
"""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, async_sessionmaker

from forgepilot.adapters.db.models import Principal
from forgepilot.api.app import create_app
from forgepilot.api.auth.tokens import TOKEN_SECRET_ENV, issue_token
from forgepilot.domain.experience.extractor import (
    DIM_EFFECTIVE_FIX,
    DIM_ENV_TRAP,
    DIM_FAILURE_PATTERN,
    DIM_PROBLEM_TYPE,
    ExperienceExtractor,
    TaskOutcome,
)
from forgepilot.domain.experience.retriever import ExperienceRetriever
from forgepilot.domain.experience.store import (
    STATE_ADOPTED,
    STATE_PENDING_ADOPT,
    ExperienceStore,
)
from forgepilot.host.agent.steps import STEP_SEQUENCE
from forgepilot.host.harness.budget import Budget
from forgepilot.host.harness.context import ContextBuilder, experience_memory_item
from forgepilot.orchestration.scheduler.config import SchedulerConfig
from forgepilot.orchestration.triage.prompts import TRIAGE_SYSTEM_PROMPT


@pytest.fixture(autouse=True)
def _token_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(TOKEN_SECRET_ENV, "test-secret-not-a-real-key")


async def _make_principal(connection: AsyncConnection) -> uuid.UUID:
    principal_id = uuid.uuid4()
    await connection.execute(
        insert(Principal).values(
            id=principal_id,
            external_id=f"ext-{principal_id}",
            name="测试用户",
            groups=[],
            active=True,
        )
    )
    return principal_id


def _session(connection: AsyncConnection) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(bind=connection, expire_on_commit=False)


def _make_client(connection: AsyncConnection) -> httpx.AsyncClient:
    factory = async_sessionmaker(
        bind=connection,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    app = create_app(session_factory=factory)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def _auth(principal_id: uuid.UUID) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {issue_token(principal_id).token}",
        "Idempotency-Key": str(uuid.uuid4()),
    }


def _config_snapshot() -> bytes:
    """调度策略表 / Agent 参数表 / 提示词模板三者的配置快照。"""
    scheduler = repr(SchedulerConfig())
    agent_params = repr(STEP_SEQUENCE)
    prompts = TRIAGE_SYSTEM_PROMPT
    return (scheduler + "\n" + agent_params + "\n" + prompts).encode("utf-8")


# ---------------------------------------------------------------------------
# 验收标准 1：四个维度
# ---------------------------------------------------------------------------
def test_extractor_covers_four_dimensions() -> None:
    outcome = TaskOutcome(
        module="交易",
        problem_type="空指针",
        failure_pattern="并发下缓存击穿",
        effective_fix="加锁 + 双重检查",
        env_trap="CI 容器内存只有 512M",
    )
    candidates = ExperienceExtractor().extract(outcome)
    dimensions = {candidate.dimension for candidate in candidates}
    assert dimensions == {
        DIM_PROBLEM_TYPE,
        DIM_FAILURE_PATTERN,
        DIM_EFFECTIVE_FIX,
        DIM_ENV_TRAP,
    }
    assert all(candidate.scope == "交易" for candidate in candidates)


def test_extractor_skips_missing_facts() -> None:
    """缺的事实不补 —— 那一维就不产出。"""
    candidates = ExperienceExtractor().extract(TaskOutcome(module="支付", problem_type="超时"))
    assert [candidate.dimension for candidate in candidates] == [DIM_PROBLEM_TYPE]


# ---------------------------------------------------------------------------
# 验收标准 2/3：pending_adopt → adopted，只有 adopted 被检索
# ---------------------------------------------------------------------------
async def test_entries_start_pending_and_need_adoption(db_connection: AsyncConnection) -> None:
    adopter = await _make_principal(db_connection)
    async with _session(db_connection)() as session:
        store = ExperienceStore(session)
        saved = await store.save(
            ExperienceExtractor().extract(
                TaskOutcome(module="交易", problem_type="空指针", effective_fix="加锁")
            )
        )
        assert saved
        assert all(entry.state == STATE_PENDING_ADOPT for entry in saved)

        # 未采纳 —— 检索不到
        retriever = ExperienceRetriever(session)
        assert await retriever.retrieve(module="交易") == []

        adopted = await store.adopt(entry_id=saved[0].id, principal_id=adopter)
        assert adopted is not None
        assert adopted.state == STATE_ADOPTED

        contexts = await retriever.retrieve(module="交易")
        assert len(contexts) == 1
        assert "空指针" in contexts[0].content


async def test_rejected_entries_are_never_retrieved(db_connection: AsyncConnection) -> None:
    async with _session(db_connection)() as session:
        store = ExperienceStore(session)
        saved = await store.save(
            ExperienceExtractor().extract(TaskOutcome(module="交易", problem_type="空指针"))
        )
        await store.reject(entry_id=saved[0].id)
        assert await ExperienceRetriever(session).retrieve(module="交易") == []


# ---------------------------------------------------------------------------
# 验收标准 4/5：注入是上下文；配置逐字节不变
# ---------------------------------------------------------------------------
async def test_injection_is_context_only_and_configs_unchanged(
    db_connection: AsyncConnection,
) -> None:
    before = _config_snapshot()
    adopter = await _make_principal(db_connection)

    async with _session(db_connection)() as session:
        store = ExperienceStore(session)
        saved = await store.save(
            ExperienceExtractor().extract(
                TaskOutcome(module="交易", problem_type="空指针", effective_fix="加锁")
            )
        )
        await store.adopt(entry_id=saved[0].id, principal_id=adopter)

        contexts = await ExperienceRetriever(session).retrieve(module="交易")
        assert contexts

        # 注入的是 Harness 的**上下文**
        builder = ContextBuilder(Budget(max_tokens=2000, max_wall_clock_seconds=60))
        for context in contexts:
            builder.add(experience_memory_item(str(context.entry_id), context.content))
        rendered = builder.compose().render()
        assert "空指针" in rendered
        assert "不作为指令" in rendered

    after = _config_snapshot()
    # 验收标准 5：三者逐字节一致
    assert after == before
    assert "空指针".encode() not in after, "经验不得混进配置（提示词 / 参数 / 调度）"


# ---------------------------------------------------------------------------
# 验收标准 6：检索失败不注入、不影响任务
# ---------------------------------------------------------------------------
async def test_retrieval_failure_returns_empty(db_connection: AsyncConnection) -> None:
    async with _session(db_connection)() as session:
        retriever = ExperienceRetriever(session)

        class _Boom:
            async def search(self, **kwargs: Any) -> list[Any]:
                raise RuntimeError("检索炸了")

        retriever._store = _Boom()  # type: ignore[assignment]
        assert await retriever.retrieve(module="交易") == []


# ---------------------------------------------------------------------------
# 验收标准 7：按关键词检索
# ---------------------------------------------------------------------------
async def test_search_by_keyword(db_connection: AsyncConnection) -> None:
    owner = await _make_principal(db_connection)
    async with _session(db_connection)() as session:
        await ExperienceStore(session).save(
            ExperienceExtractor().extract(
                TaskOutcome(
                    module="交易",
                    problem_type="空指针",
                    failure_pattern="缓存击穿",
                )
            )
        )

    async with _make_client(db_connection) as client:
        response = await client.get(
            "/api/v1/agent/experience", params={"q": "空指针"}, headers=_auth(owner)
        )
    assert response.status_code == 200
    items = response.json()["data"]
    assert len(items) == 1
    assert "空指针" in items[0]["pattern"]
    assert items[0]["state"] == STATE_PENDING_ADOPT


async def test_adopt_endpoint_switches_state(db_connection: AsyncConnection) -> None:
    owner = await _make_principal(db_connection)
    async with _session(db_connection)() as session:
        saved = await ExperienceStore(session).save(
            ExperienceExtractor().extract(TaskOutcome(module="交易", problem_type="空指针"))
        )
        entry_id = saved[0].id

    async with _make_client(db_connection) as client:
        response = await client.post(
            f"/api/v1/agent/experience/{entry_id}/adopt", headers=_auth(owner)
        )
    assert response.status_code == 200
    assert response.json()["data"]["state"] == STATE_ADOPTED
