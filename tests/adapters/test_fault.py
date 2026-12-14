"""故障注入解析与日志脱敏测试。"""

from __future__ import annotations

import logging

import pytest

from forgepilot.adapters.fault import (
    FAULT_INJECTION_ENV,
    FaultInjector,
    FaultMode,
    parse_fault_specs,
)
from forgepilot.common.redact import REDACTED, is_sensitive, redact


def test_parse_single_spec() -> None:
    specs = parse_fault_specs("adapters.git:unavailable")
    assert specs["git"].mode is FaultMode.UNAVAILABLE


def test_parse_multiple_specs() -> None:
    specs = parse_fault_specs("adapters.git:unavailable,adapters.ci:timeout")
    assert specs["git"].mode is FaultMode.UNAVAILABLE
    assert specs["ci"].mode is FaultMode.TIMEOUT


def test_parse_accepts_without_namespace_prefix() -> None:
    specs = parse_fault_specs("git:bad_data")
    assert specs["git"].mode is FaultMode.BAD_DATA


def test_parse_ignores_malformed_entries() -> None:
    """注入开关配错不该让服务起不来。"""
    specs = parse_fault_specs("adapters.git:not-a-mode,adapters.ci:timeout,garbage")
    assert set(specs) == {"ci"}


def test_parse_empty() -> None:
    assert parse_fault_specs(None) == {}
    assert parse_fault_specs("") == {}


def test_injector_reacts_to_env_change() -> None:
    """注入规则按环境变量实时生效，测试可在同一进程内切换。"""
    env = {FAULT_INJECTION_ENV: "adapters.git:unavailable"}
    injector = FaultInjector(env=env)
    assert injector.spec_for("git") is not None

    env[FAULT_INJECTION_ENV] = "adapters.ci:timeout"
    assert injector.spec_for("git") is None
    assert injector.spec_for("ci") is not None


# ---------------------------------------------------------------------------
# 脱敏
# ---------------------------------------------------------------------------
def test_is_sensitive_matches_key_variants() -> None:
    assert is_sensitive("token")
    assert is_sensitive("Access_Token")
    assert is_sensitive("api-key")
    assert not is_sensitive("ticket_no")


def test_redact_masks_nested_credentials() -> None:
    payload = {
        "token": "secret-token",
        "nested": {"password": "secret-pass", "keep": 1},
        "list": [{"api_key": "secret-key"}],
        "ticket_no": "FP-1048",
    }
    cleaned = redact(payload)
    assert cleaned["token"] == REDACTED
    assert cleaned["nested"]["password"] == REDACTED
    assert cleaned["nested"]["keep"] == 1
    assert cleaned["list"][0]["api_key"] == REDACTED
    assert cleaned["ticket_no"] == "FP-1048"


def test_redact_does_not_mutate_input() -> None:
    payload = {"token": "secret"}
    redact(payload)
    assert payload["token"] == "secret"


async def test_adapter_logs_contain_no_credentials(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """适配器调用日志不得出现明文凭据（design §5.2）。"""
    from forgepilot.adapters.base import AdapterPolicy, RestAdapter, RestRequest
    from tests.adapters.conftest import FakeTransport, RecordingSleep

    class EchoAdapter(RestAdapter):
        name = "echo"

    secret = "super-secret-token-value"
    transport = FakeTransport()
    adapter = EchoAdapter(
        base_url="http://adapter.test",
        transport=transport,
        sleep=RecordingSleep(),
        policy=AdapterPolicy(max_retries=0, timeout_seconds=0.05),
    )
    with caplog.at_level(logging.INFO, logger="forgepilot.adapters"):
        await adapter.call(
            RestRequest(
                "GET",
                "/ping",
                headers={"Authorization": f"Bearer {secret}"},
                idempotency_key="idem-1",
            )
        )
    assert secret not in caplog.text
    records = [r for r in caplog.records if r.message == "adapter_call"]
    assert records, "未记录 adapter_call 日志"
    # 结构化字段挂在 LogRecord.__dict__ 上（extra= 传入）
    assert vars(records[0])["adapter"] == "echo"
