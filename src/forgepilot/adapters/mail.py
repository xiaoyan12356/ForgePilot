"""邮件通道适配器（M8）。

邮件是**告警通道之一**（design §7.3：P1 企微 + 邮件、P2 邮件），
不是业务通道 —— 因此它只有「发一封信」这一件事，不发业务指令。

三条设计取舍：

1. **幂等键 = 事件 ID**。邮件是外部副作用，重复发信比漏发更糟
   （值班的人会被重复轰炸）。因此每次发送都带上 ``Idempotency-Key``，
   由下游邮件网关去重 —— 这与 design §8.3「所有重试必须在幂等前提下进行」
   一致。
2. **正文按收件人身份决定脱敏**。收件人「有权限看内部结构」时给完整诊断
   信息（错误码、trace_id、内部定位），否则给脱敏后的用户文案。
   脱敏逻辑在领域层（:mod:`forgepilot.domain.notify.rules`），本模块只负责
   搬运。
3. **没有传输层就明确失败**。未配置 SMTP 网关时抛
   :class:`DependencyUnavailableError` 而不是静默丢弃 —— 静默丢弃会让
   告警消失，而告警消失比告警失败严重得多。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from forgepilot.adapters.errors import DependencyUnavailableError
from forgepilot.adapters.transport import HttpTransport, raise_for_status

logger = logging.getLogger(__name__)

#: 通道名 —— 与 design §7.3 的通道口径一致
CHANNEL_EMAIL = "email"


@dataclass(frozen=True)
class MailMessage:
    """一封待发的邮件。"""

    #: 收件人地址
    to: str
    #: 主题
    subject: str
    #: 正文（纯文本）
    body: str
    #: 幂等键 —— 同一个事件重复投递不会重复发信
    idempotency_key: str = ""
    #: 附加头
    headers: dict[str, str] = field(default_factory=dict)

    def to_payload(self) -> dict[str, Any]:
        """邮件网关的请求体。"""
        return {
            "to": self.to,
            "subject": self.subject,
            "body": self.body,
            "headers": dict(self.headers),
        }


class MailAdapter:
    """邮件通道。

    通过 HTTP 邮件网关发送（与其它外部依赖一致，design §3.5.1），
    而不直接走 SMTP —— 这样重试、超时、熔断都能复用基类的那套机制。
    """

    name = "mail"

    def __init__(
        self,
        *,
        base_url: str,
        transport: HttpTransport | None = None,
        path: str = "/send",
        auth_token: str | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._transport = transport
        self._path = path
        self._auth_token = auth_token

    async def send(self, message: MailMessage) -> None:
        """发一封信。失败抛适配器层错误（由调用方决定重投）。"""
        if self._transport is None:
            raise DependencyUnavailableError("邮件通道未配置传输层", adapter=self.name)
        headers = dict(message.headers)
        if self._auth_token:
            headers["Authorization"] = self._auth_token
        if message.idempotency_key:
            headers["Idempotency-Key"] = message.idempotency_key

        response = await self._transport.request(
            "POST",
            f"{self._base_url}{self._path}",
            json=message.to_payload(),
            headers=headers,
        )
        raise_for_status(response, self.name)

    async def send_many(self, messages: list[MailMessage]) -> None:
        """依次发信。

        **逐封发送而不是批量** —— 一封失败不该让其余的也不发；
        调用方会按事件重投未送达的那些。
        """
        for message in messages:
            await self.send(message)


__all__ = ["CHANNEL_EMAIL", "MailAdapter", "MailMessage"]
