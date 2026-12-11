"""Task 27 验收：内容寻址的产物读写。"""

from __future__ import annotations

from pathlib import Path

import pytest

from forgepilot.adapters.objectstore.artifacts import (
    WORKSPACE_RETENTION_DAYS,
    Artifact,
    ArtifactWriter,
    MissingRunIdError,
    assert_enters_evidence_package,
)
from forgepilot.adapters.objectstore.client import (
    FileSystemObjectStore,
    ObjectStoreUnavailableError,
)


@pytest.fixture
def store(tmp_path: Path) -> FileSystemObjectStore:
    return FileSystemObjectStore(tmp_path)


@pytest.fixture
def writer(store: FileSystemObjectStore) -> ArtifactWriter:
    return ArtifactWriter(store, env="prod")


# ---------------------------------------------------------------------------
# 验收标准 1：路径为 {env}/{ticket_no}/round-{N}/{sha256}.{ext}
# ---------------------------------------------------------------------------
async def test_object_key_layout(writer: ArtifactWriter) -> None:
    artifact = await writer.write(
        ticket_no="FP-1048",
        round_no=2,
        kind="diff",
        content=b"--- a\n+++ b\n",
        produced_by_run_id="run-1",
    )
    parts = artifact.object_key.split("/")
    assert parts[0] == "prod"
    assert parts[1] == "FP-1048"
    assert parts[2] == "round-2"
    assert parts[3].endswith(".diff")
    assert artifact.sha256 in parts[3]


async def test_workspace_and_report_suffixes(writer: ArtifactWriter) -> None:
    workspace = await writer.write(
        ticket_no="FP-1",
        round_no=1,
        kind="workspace",
        content=b"tar",
        produced_by_run_id="run-1",
    )
    report = await writer.write(
        ticket_no="FP-1",
        round_no=1,
        kind="report",
        content=b"{}",
        produced_by_run_id="run-1",
    )
    assert workspace.object_key.endswith(".workspace.tar.gz")
    assert report.object_key.endswith(".report.json")


# ---------------------------------------------------------------------------
# 验收标准 2：文件名为内容 sha256；相同内容写两次只占一份存储
# ---------------------------------------------------------------------------
async def test_same_content_is_stored_once(
    writer: ArtifactWriter, store: FileSystemObjectStore
) -> None:
    payload = b"identical bytes"
    first = await writer.write(
        ticket_no="FP-1",
        round_no=1,
        kind="report",
        content=payload,
        produced_by_run_id="run-1",
    )
    second = await writer.write(
        ticket_no="FP-1",
        round_no=1,
        kind="report",
        content=payload,
        produced_by_run_id="run-2",
    )
    assert first.object_key == second.object_key
    assert first.sha256 == second.sha256

    files = [p for p in store.root.rglob("*") if p.is_file()]
    assert len(files) == 1, f"相同内容应只占一份存储，实际 {len(files)} 份"


async def test_different_content_gets_different_key(writer: ArtifactWriter) -> None:
    first = await writer.write(
        ticket_no="FP-1",
        round_no=1,
        kind="report",
        content=b"a",
        produced_by_run_id="run-1",
    )
    second = await writer.write(
        ticket_no="FP-1",
        round_no=1,
        kind="report",
        content=b"b",
        produced_by_run_id="run-1",
    )
    assert first.object_key != second.object_key
    assert first.sha256 != second.sha256


# ---------------------------------------------------------------------------
# 验收标准 3：数据库只存元数据与指针，不存二进制
# ---------------------------------------------------------------------------
async def test_metadata_contains_no_binary(writer: ArtifactWriter) -> None:
    artifact = await writer.write(
        ticket_no="FP-1",
        round_no=1,
        kind="screenshot",
        content=b"\x89PNG binary payload",
        produced_by_run_id="run-1",
    )
    metadata = artifact.to_metadata()
    assert set(metadata) == {
        "object_key",
        "sha256",
        "size",
        "content_type",
        "produced_by_run_id",
        "expires_at",
        "trace_id",
    }
    assert all(isinstance(value, (str, int, type(None))) for value in metadata.values())
    assert metadata["size"] == len(b"\x89PNG binary payload")
    assert not any(isinstance(value, bytes) for value in metadata.values()), (
        "元数据里不得出现二进制"
    )


# ---------------------------------------------------------------------------
# 验收标准 4：produced_by_run_id 为空的产物被拒绝
# ---------------------------------------------------------------------------
async def test_missing_run_id_is_rejected(writer: ArtifactWriter) -> None:
    with pytest.raises(MissingRunIdError):
        await writer.write(
            ticket_no="FP-1",
            round_no=1,
            kind="diff",
            content=b"x",
            produced_by_run_id="",
        )


def test_artifact_without_run_id_cannot_enter_evidence_package() -> None:
    artifact = Artifact(
        object_key="prod/FP-1/round-1/abc.diff",
        sha256="abc",
        size=1,
        content_type="text/x-diff",
        produced_by_run_id="",
    )
    with pytest.raises(MissingRunIdError):
        assert_enters_evidence_package(artifact)


def test_artifact_with_run_id_can_enter_evidence_package() -> None:
    artifact = Artifact(
        object_key="prod/FP-1/round-1/abc.diff",
        sha256="abc",
        size=1,
        content_type="text/x-diff",
        produced_by_run_id="run-1",
    )
    assert_enters_evidence_package(artifact)


# ---------------------------------------------------------------------------
# 验收标准 5：workspace 类产物 7 天过期，其余长期保留
# ---------------------------------------------------------------------------
async def test_workspace_expires_in_7_days(writer: ArtifactWriter) -> None:
    from datetime import UTC, datetime

    workspace = await writer.write(
        ticket_no="FP-1",
        round_no=1,
        kind="workspace",
        content=b"tar",
        produced_by_run_id="run-1",
    )
    assert workspace.expires_at is not None
    ttl = (workspace.expires_at - datetime.now(UTC)).days
    assert ttl in (6, 7), f"workspace 保留期应为 7 天，实际 {ttl}"
    assert WORKSPACE_RETENTION_DAYS == 7


async def test_other_artifacts_do_not_expire(writer: ArtifactWriter) -> None:
    diff = await writer.write(
        ticket_no="FP-1",
        round_no=1,
        kind="diff",
        content=b"x",
        produced_by_run_id="run-1",
    )
    assert diff.expires_at is None


# ---------------------------------------------------------------------------
# 验收标准 6：对象存储不可用时不降级
# ---------------------------------------------------------------------------
async def test_store_failure_is_not_swallowed(
    writer: ArtifactWriter, store: FileSystemObjectStore
) -> None:
    async def _boom(*args: object, **kwargs: object) -> None:
        raise ObjectStoreUnavailableError("存储不可用")

    store.put = _boom  # type: ignore[method-assign]
    with pytest.raises(ObjectStoreUnavailableError):
        await writer.write(
            ticket_no="FP-1",
            round_no=1,
            kind="diff",
            content=b"x",
            produced_by_run_id="run-1",
        )


async def test_read_returns_the_same_bytes(
    writer: ArtifactWriter, store: FileSystemObjectStore
) -> None:
    payload = b"round trip"
    artifact = await writer.write(
        ticket_no="FP-1",
        round_no=1,
        kind="log",
        content=payload,
        produced_by_run_id="run-1",
    )
    assert await writer.read(artifact) == payload
    assert await store.exists(artifact.object_key) is True
