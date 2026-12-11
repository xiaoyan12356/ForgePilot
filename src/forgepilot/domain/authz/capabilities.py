"""三个动作能力的服务端判定（design §3.1.2 / §2.3.6 / §5.7）。

设计 §3.1.2 的原始规则：

===============  ==========================================================
``can_view``     该单负责人 = 当前用户（代理时含 deputy）
``can_start_repair``  企业权限组 ``forgepilot.repair`` ∩ {该单负责人}
``can_merge``    该单所属模块 owner（或代理 owner）
===============  ==========================================================

两条补充判定：

- **在职**：``principals.active = false``（离职/停用）对**全部**资源判定为不允许。
  EDGE-17 要求转岗/离职后权限**实时重算** —— 判据就是这一列，查询时过滤，
  不需要重建任何工单的可见性。
- **代理**：``deputy_principal_id`` 是工单上的代理人（A10：owner 不可用时 deputy
  可代理合入），因此 deputy 同时具备 can_view 与 can_merge；但 ``can_start_repair``
  要求「该单负责人」且在权限组内，代理人不因代理关系获得开工权。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from forgepilot.adapters.db.models import Principal, Ticket

CAN_VIEW = "can_view"
CAN_START_REPAIR = "can_start_repair"
CAN_MERGE = "can_merge"

ACTIONS: tuple[str, ...] = (CAN_VIEW, CAN_START_REPAIR, CAN_MERGE)

#: 开工所需的权限组。proposal B3 未拍板具体组名，先用占位组（见 tasks-v1.md A-B3）
REPAIR_PERMISSION_GROUP = "forgepilot.repair"

ResourceType = Literal["ticket"]


@dataclass(frozen=True)
class CapabilityDecision:
    """一次能力判定的结果。"""

    allowed: bool
    reason: str
    action: str = ""
    resource_type: str = ""
    resource_id: str = ""

    def to_payload(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "action": self.action,
            "resource_type": self.resource_type,
            "resource_id": self.resource_id,
        }


@dataclass(frozen=True)
class PrincipalContext:
    """判定所需的最小主体信息。"""

    id: uuid.UUID
    groups: tuple[str, ...]
    active: bool

    @classmethod
    def from_model(cls, principal: Principal) -> PrincipalContext:
        return cls(
            id=principal.id,
            groups=tuple(principal.groups or ()),
            active=principal.active,
        )

    def in_group(self, group: str) -> bool:
        return group in self.groups


@dataclass(frozen=True)
class TicketAccess:
    """判定所需的最小资源信息。"""

    id: uuid.UUID
    owner_principal_id: uuid.UUID
    deputy_principal_id: uuid.UUID | None
    module_owner_principal_id: uuid.UUID | None


class CapabilityEvaluator:
    """动作能力判定器。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def check(
        self,
        *,
        principal: PrincipalContext,
        resource_type: str,
        resource_id: uuid.UUID,
        action: str,
    ) -> CapabilityDecision:
        """判定单个 (主体, 资源, 动作) 组合。"""
        if action not in ACTIONS:
            return CapabilityDecision(
                allowed=False,
                reason=f"未知动作 {action}",
                action=action,
                resource_type=resource_type,
                resource_id=str(resource_id),
            )

        if not principal.active:
            return CapabilityDecision(
                allowed=False,
                reason="账号已离职或被停用",
                action=action,
                resource_type=resource_type,
                resource_id=str(resource_id),
            )

        if resource_type != "ticket":
            return CapabilityDecision(
                allowed=False,
                reason=f"不支持的资源类型 {resource_type}",
                action=action,
                resource_type=resource_type,
                resource_id=str(resource_id),
            )

        access = await self._load_ticket_access(resource_id)
        if access is None:
            return CapabilityDecision(
                allowed=False,
                reason="资源不存在",
                action=action,
                resource_type=resource_type,
                resource_id=str(resource_id),
            )

        allowed, reason = _apply_rule(action, principal, access)
        return CapabilityDecision(
            allowed=allowed,
            reason=reason,
            action=action,
            resource_type=resource_type,
            resource_id=str(resource_id),
        )

    async def check_many(
        self,
        *,
        principal: PrincipalContext,
        resource_type: str,
        resource_ids: list[uuid.UUID],
        action: str,
    ) -> list[CapabilityDecision]:
        """批量判定（列表页逐行标灰用）。"""
        return [
            await self.check(
                principal=principal,
                resource_type=resource_type,
                resource_id=resource_id,
                action=action,
            )
            for resource_id in resource_ids
        ]

    async def summary(self, principal: PrincipalContext) -> dict[str, bool]:
        """``GET /me`` 用的三个能力摘要。

        摘要回答「这个人通常有没有这类权限」，逐资源的确切判定仍要带 resource_id 调
        ``/authz/check``。
        """
        return {
            CAN_VIEW: principal.active,
            CAN_START_REPAIR: principal.active and principal.in_group(REPAIR_PERMISSION_GROUP),
            CAN_MERGE: principal.active,
        }

    async def _load_ticket_access(self, ticket_id: uuid.UUID) -> TicketAccess | None:
        row = (
            await self._session.execute(
                select(
                    Ticket.owner_principal_id,
                    Ticket.deputy_principal_id,
                    Ticket.module_owner_principal_id,
                ).where(Ticket.id == ticket_id)
            )
        ).one_or_none()
        if row is None:
            return None
        return TicketAccess(
            id=ticket_id,
            owner_principal_id=row[0],
            deputy_principal_id=row[1],
            module_owner_principal_id=row[2],
        )


def _apply_rule(action: str, principal: PrincipalContext, access: TicketAccess) -> tuple[bool, str]:
    """design §3.1.2 的三条规则。"""
    is_owner = principal.id == access.owner_principal_id
    is_deputy = (
        access.deputy_principal_id is not None and principal.id == access.deputy_principal_id
    )
    is_module_owner = (
        access.module_owner_principal_id is not None
        and principal.id == access.module_owner_principal_id
    )

    if action == CAN_VIEW:
        if is_owner:
            return True, "是该单负责人"
        if is_deputy:
            return True, "是该单的代理负责人"
        return False, "不是该单负责人"

    if action == CAN_START_REPAIR:
        if not is_owner:
            return False, "不是该单负责人"
        if not principal.in_group(REPAIR_PERMISSION_GROUP):
            return False, f"不在权限组 {REPAIR_PERMISSION_GROUP} 内"
        return True, "是该单负责人且具备开工权限"

    if action == CAN_MERGE:
        if is_module_owner:
            return True, "是该单所属模块的 owner"
        if is_deputy:
            return True, "是该单的代理负责人"
        return False, "不是该单所属模块的 owner"

    return False, f"未知动作 {action}"
