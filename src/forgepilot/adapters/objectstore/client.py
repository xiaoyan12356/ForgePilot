"""对象存储客户端。

协议 + 两个实现：S3 兼容（生产）与文件系统（本地开发 / 测试）。

**不降级**是硬要求（design §8.2 的对象存储行：降级列为「**不降级**」）——
存储不可用时必须让任务失败并告警，绝不能「没有证据也照样交付」。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Protocol


class ObjectStoreUnavailableError(RuntimeError):
    """对象存储不可用。

    单独一个类型，是为了让上层**明确地**把它当成「任务失败 + 告警」，
    而不是当成可以降级处理的普通异常。
    """


class ObjectStore(Protocol):
    """对象存储的统一接口。"""

    async def put(self, key: str, data: bytes, *, content_type: str) -> None: ...

    async def get(self, key: str) -> bytes: ...

    async def exists(self, key: str) -> bool: ...

    async def delete(self, key: str) -> None: ...


class FileSystemObjectStore:
    """把对象写到本地目录。

    用于本地开发与测试；生产用 ``S3ObjectStore``。
    """

    def __init__(self, root: str | Path) -> None:
        self._root = Path(root)

    @property
    def root(self) -> Path:
        return self._root

    def _path(self, key: str) -> Path:
        return self._root / key

    async def put(self, key: str, data: bytes, *, content_type: str) -> None:
        path = self._path(key)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            # 内容寻址：同一 key 写两次是同一份内容，覆盖即可
            path.write_bytes(data)
        except OSError as exc:
            raise ObjectStoreUnavailableError(f"写入对象失败：{key}") from exc

    async def get(self, key: str) -> bytes:
        path = self._path(key)
        try:
            return path.read_bytes()
        except OSError as exc:
            raise ObjectStoreUnavailableError(f"读取对象失败：{key}") from exc

    async def exists(self, key: str) -> bool:
        return self._path(key).is_file()

    async def delete(self, key: str) -> None:
        path = self._path(key)
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            raise ObjectStoreUnavailableError(f"删除对象失败：{key}") from exc

    def local_path(self, key: str) -> Path:
        """本地路径（仅文件系统实现有）。"""
        return self._path(key)


class S3ObjectStore:
    """S3 兼容对象存储。

    boto3 是同步客户端，这里用 ``asyncio.to_thread`` 挪到线程池，避免阻塞事件循环。
    """

    def __init__(self, bucket: str, client: Any) -> None:
        self._bucket = bucket
        self._client = client

    async def put(self, key: str, data: bytes, *, content_type: str) -> None:
        try:
            await asyncio.to_thread(
                self._client.put_object,
                Bucket=self._bucket,
                Key=key,
                Body=data,
                ContentType=content_type,
            )
        except Exception as exc:
            raise ObjectStoreUnavailableError(f"写入对象失败：{key}") from exc

    async def get(self, key: str) -> bytes:
        try:
            response = await asyncio.to_thread(
                self._client.get_object, Bucket=self._bucket, Key=key
            )
            body = await asyncio.to_thread(response["Body"].read)
        except Exception as exc:
            raise ObjectStoreUnavailableError(f"读取对象失败：{key}") from exc
        return body  # type: ignore[no-any-return]

    async def exists(self, key: str) -> bool:
        try:
            await asyncio.to_thread(self._client.head_object, Bucket=self._bucket, Key=key)
        except Exception as exc:
            raise ObjectStoreUnavailableError(f"检查对象失败：{key}") from exc
        return True

    async def delete(self, key: str) -> None:
        try:
            await asyncio.to_thread(self._client.delete_object, Bucket=self._bucket, Key=key)
        except Exception as exc:
            raise ObjectStoreUnavailableError(f"删除对象失败：{key}") from exc
