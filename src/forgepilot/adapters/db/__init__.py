"""数据库层：SQLAlchemy 模型、声明式基类与连接入口。

导入本包即完成全部模型的注册，``Base.metadata`` 因此总是反映完整表结构。
"""

from forgepilot.adapters.db import models
from forgepilot.adapters.db.base import Base, TimestampMixin

__all__ = ["Base", "TimestampMixin", "models"]
