"""验证服务（design M6 / §2.3.4）。"""

from forgepilot.orchestration.verify.must_pass import (
    DEFAULT_MUST_PASS,
    MODULE_MUST_PASS,
    bind_must_pass,
    module_must_pass,
)
from forgepilot.orchestration.verify.service import (
    CASE_FAIL,
    CASE_MISSING,
    CASE_PASS,
    CASE_SKIPPED,
    OVERALL_FAIL,
    OVERALL_PASS,
    OVERALL_UNVERIFIABLE,
    RecordedCase,
    RecordedRun,
    VerificationOutcome,
    VerificationService,
)

__all__ = [
    "CASE_FAIL",
    "CASE_MISSING",
    "CASE_PASS",
    "CASE_SKIPPED",
    "DEFAULT_MUST_PASS",
    "MODULE_MUST_PASS",
    "OVERALL_FAIL",
    "OVERALL_PASS",
    "OVERALL_UNVERIFIABLE",
    "RecordedCase",
    "RecordedRun",
    "VerificationOutcome",
    "VerificationService",
    "bind_must_pass",
    "module_must_pass",
]
