"""转换表覆盖标记检查（design §7.4「转换表一致性」，ADR-011）。

**防止转换表长出无人验证的分支**：``TRANSITIONS`` 里每一条**合法**转换都必须
挂上一个 AC / EDGE 编号，且该编号必须在 proposal 里真实存在。

非法转换（``to_status is None``）不需要标记 —— 它们由转换表本身显式声明为
「非合法」，不存在「无人验证的分支」。

用法::

    python scripts/ci/check_transitions.py
"""

from __future__ import annotations

import re
import sys
from collections.abc import Mapping
from pathlib import Path

if __package__ in (None, ""):  # pragma: no cover —— 直接当脚本跑时的引导
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.ci.gatelib import Violation, repo_root, report

#: 合法转换 → 覆盖它的 AC / EDGE 编号
COVERAGE: Mapping[tuple[str, str], tuple[str, ...]] = {
    ("待修复·已就绪", "start_repair"): ("AC-02", "AC-12", "EDGE-08"),
    ("待修复·待补充", "submit_missing_info"): ("AC-02", "EDGE-04", "EDGE-11"),
    ("分析中", "re_triage"): ("AC-02", "AC-09", "EDGE-24"),
    ("失败", "re_triage"): ("AC-08", "AC-05", "EDGE-24"),
    ("待评审", "request_changes"): ("AC-05", "AC-06", "EDGE-14", "EDGE-15"),
    ("待评审", "merge"): ("AC-11", "EDGE-03", "EDGE-12", "EDGE-13"),
}

#: proposal 里 AC / EDGE / PERF 编号的写法
_ID_PATTERN = re.compile(r"\b(?:AC|EDGE|PERF)-\d{2}\b")

RULE_COVERAGE = "TRANSITIONS-coverage-marker"
RULE_UNKNOWN_ID = "TRANSITIONS-unknown-marker-id"
RULE_STALE_MARKER = "TRANSITIONS-stale-marker"


def proposal_ids(proposal_text: str) -> set[str]:
    """proposal 里出现的全部 AC / EDGE / PERF 编号。"""
    return set(_ID_PATTERN.findall(proposal_text))


def legal_transitions() -> dict[tuple[str, str], str]:
    """状态机转换表里全部合法转换（不含非法组合）。"""
    from forgepilot.domain.tickets.transitions import TRANSITIONS

    return {
        (status, command): transition.to_status
        for (status, command), transition in TRANSITIONS.items()
        if transition.is_legal and transition.to_status is not None
    }


def check(proposal_text: str) -> list[Violation]:
    """检查覆盖标记的完整性。"""
    violations: list[Violation] = []
    legal = legal_transitions()
    known_ids = proposal_ids(proposal_text)

    for key in sorted(legal):
        if key not in COVERAGE:
            violations.append(
                Violation(
                    RULE_COVERAGE,
                    "forgepilot.domain.tickets.transitions",
                    f"转换 {key[0]} --{key[1]}--> {legal[key]} 没有 AC / EDGE 覆盖标记",
                )
            )

    for key, ids in sorted(COVERAGE.items()):
        if key not in legal:
            violations.append(
                Violation(
                    RULE_STALE_MARKER,
                    "forgepilot.domain.tickets.transitions",
                    f"覆盖标记指向的转换 {key[0]} --{key[1]}--> 不是合法转换",
                )
            )
        for identifier in ids:
            if identifier not in known_ids:
                violations.append(
                    Violation(
                        RULE_UNKNOWN_ID,
                        "forgepilot.domain.tickets.transitions",
                        f"覆盖标记引用了 proposal 里不存在的编号 {identifier}",
                    )
                )
    return violations


def main(argv: list[str] | None = None) -> int:
    root = repo_root()
    proposal = (root / "Space" / "proposal-v1.md").read_text(encoding="utf-8")
    return report(check(proposal), title="转换表覆盖检查")


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
