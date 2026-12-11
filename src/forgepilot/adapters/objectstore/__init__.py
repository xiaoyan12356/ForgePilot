"""对象存储产物层（design ADR-008 / §4.5）。"""

from forgepilot.adapters.objectstore.artifacts import Artifact, ArtifactWriter
from forgepilot.adapters.objectstore.client import (
    FileSystemObjectStore,
    ObjectStore,
    ObjectStoreUnavailableError,
    S3ObjectStore,
)

__all__ = [
    "Artifact",
    "ArtifactWriter",
    "FileSystemObjectStore",
    "ObjectStore",
    "ObjectStoreUnavailableError",
    "S3ObjectStore",
]
