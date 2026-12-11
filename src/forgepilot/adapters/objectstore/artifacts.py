"""内容寻址的产物写入（design ADR-008 / §4.5，X13）。

四条硬规则：

1. **路径固定**：``{env}/{ticket_no}/round-{N}/{sha256}.{ext}`` —— 路径必含工单号与
   轮次号，产物天然按工单与轮次分区（INV-5）。
2. **文件名是内容 sha256** —— 同内容自动去重，同 key 同内容，物理上不可篡改。
3. **数据库只存元数据与指针**：``object_key`` / ``sha256`` / ``size`` /
   ``content_type`` / ``produced_by_run_id``，**不存二进制**。
4. **没有 run_id 的产物不得进入证据包**（X13）：产物必须能回溯到具体一次运行，
   否则「这是谁生成的」就说不清。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from forgepilot.adapters.objectstore.client import ObjectStore
from forgepilot.common.trace import current_trace_id

#: 产物类型 → (文件后缀, content_type)
ARTIFACT_KINDS: dict[str, tuple[str, str]] = {
    "diff": ("diff", "text/x-diff"),
    "report": ("report.json", "application/json"),
    "screenshot": ("screenshot.png", "image/png"),
    "log": ("log.gz", "application/gzip"),
    "workspace": ("workspace.tar.gz", "application/gzip"),
}

#: 沙箱工作区归档的保留天数（design §4.5：7 天过期，其余长期保留）
WORKSPACE_RETENTION_DAYS = 7


class MissingRunIdError(ValueError):
    """产物缺少 ``produced_by_run_id`` —— 不允许进入证据包。"""


@dataclass(frozen=True)
class Artifact:
    """一个产物的元数据（**不含二进制**）。"""

    object_key: str
    sha256: str
    size: int
    content_type: str
    produced_by_run_id: str
    expires_at: datetime | None = None
    trace_id: str | None = None

    def to_metadata(self) -> dict[str, str | int | None]:
        """落库的元数据（design §4.3 的 provenance 用）。"""
        return {
            "object_key": self.object_key,
            "sha256": self.sha256,
            "size": self.size,
            "content_type": self.content_type,
            "produced_by_run_id": self.produced_by_run_id,
            "expires_at": self.expires_at.isoformat() if self.expires_at else None,
            "trace_id": self.trace_id,
        }


def assert_enters_evidence_package(artifact: Artifact) -> None:
    """X13 的可检测判据：没有 run_id 的产物**不得**进入证据包。"""
    if not artifact.produced_by_run_id:
        raise MissingRunIdError(
            f"产物 {artifact.object_key} 缺少 produced_by_run_id，不得进入证据包"
        )


class ArtifactWriter:
    """把产物写入对象存储，返回可落库的元数据。"""

    def __init__(self, store: ObjectStore, *, env: str = "prod") -> None:
        self._store = store
        self._env = env

    async def write(
        self,
        *,
        ticket_no: str,
        round_no: int,
        kind: str,
        content: bytes,
        produced_by_run_id: str,
    ) -> Artifact:
        """写入一个产物。

        存储不可用时**直接抛错**，不降级 —— 无证据不得交付（design §8.2）。
        """
        if kind not in ARTIFACT_KINDS:
            raise ValueError(f"未知产物类型 {kind}")
        if not produced_by_run_id:
            raise MissingRunIdError("产物必须携带 produced_by_run_id")

        extension, content_type = ARTIFACT_KINDS[kind]
        digest = hashlib.sha256(content).hexdigest()
        key = f"{self._env}/{ticket_no}/round-{round_no}/{digest}.{extension}"

        # 存储不可用会抛 ObjectStoreUnavailableError —— 这里刻意不捕获
        await self._store.put(key, content, content_type=content_type)

        expires_at = None
        if kind == "workspace":
            expires_at = datetime.now(UTC) + timedelta(days=WORKSPACE_RETENTION_DAYS)

        return Artifact(
            object_key=key,
            sha256=digest,
            size=len(content),
            content_type=content_type,
            produced_by_run_id=produced_by_run_id,
            expires_at=expires_at,
            trace_id=current_trace_id(),
        )

    async def read(self, artifact: Artifact) -> bytes:
        """按元数据取回产物内容（用于证据包下载直链之外的场景）。"""
        return await self._store.get(artifact.object_key)
