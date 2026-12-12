"""AC-02 静态状态写入扫描（proposal AC-02 / design §7.4「静态状态写入扫描」）。

判据：**全代码库中执行「更新 tickets.status」的位置数 = 1**，且那一个属于 M2
（领域状态机）。三种写法都要覆盖：

1. 原生 SQL：``UPDATE tickets SET ... status = ...``
2. 旧式 ORM：``tickets.update(... status=...)``
3. SQLAlchemy Core：``update(Ticket).values(... status=...)``（D-1：JSON Schema
   扫不到这一种，但 GitHub 与人都看得到）

**INSERT 不算**：状态机改状态是 UPDATE，而仓储导入 TAPD 投影时的初始状态是
INSERT —— 初始值不是流转（D-7）。

用法::

    python scripts/ci/check_state_writes.py
"""

from __future__ import annotations

import re
import sys
from collections.abc import Mapping
from pathlib import Path

if __package__ in (None, ""):  # pragma: no cover —— 直接当脚本跑时的引导
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.ci.gatelib import Violation, collect_files, line_of, repo_root, report

#: 唯一允许写状态的文件（M2 领域状态机）
ALLOWED_FILE = "src/forgepilot/domain/tickets/state_machine.py"

#: 只看源码目录
SCOPE_PREFIX = "src/"

#: 匹配到语句起点后，向后看多少字符找 ``status =``
WINDOW = 400

#: 原生 SQL
_NATIVE_SQL = re.compile(r"UPDATE\s+tickets\s+SET", re.IGNORECASE)
#: 旧式 ORM
_LEGACY_ORM = re.compile(r"tickets\.update\s*\(")
#: SQLAlchemy Core
_CORE_ORM = re.compile(r"\bupdate\s*\(\s*Ticket\s*\)")
#: ``status =`` / ``status=``，前面不能是别的标识符字符
_STATUS_ASSIGN = re.compile(r"\bstatus\s*=")

RULE_AC02 = "AC02-single-state-writer"


def check(files: Mapping[str, str]) -> list[Violation]:
    """找出所有写 ``tickets.status`` 的位置（允许文件除外）。"""
    violations: list[Violation] = []
    for path, content in files.items():
        if not path.startswith(SCOPE_PREFIX) or not path.endswith(".py"):
            continue
        if path == ALLOWED_FILE:
            continue
        for pattern in (_NATIVE_SQL, _LEGACY_ORM, _CORE_ORM):
            for match in pattern.finditer(content):
                window = content[match.start() : match.start() + WINDOW]
                status = _STATUS_ASSIGN.search(window)
                if status is None:
                    continue
                violations.append(
                    Violation(
                        RULE_AC02,
                        path,
                        "工单状态只能由状态机写（AC-02 唯一写入口）",
                        line=line_of(content, match.start()),
                    )
                )
                break
    return violations


def writers(files: Mapping[str, str]) -> set[str]:
    """返回所有写状态的文件集合（含允许文件）。"""
    found = {ALLOWED_FILE}
    for path, content in files.items():
        if not path.startswith(SCOPE_PREFIX) or not path.endswith(".py"):
            continue
        for pattern in (_NATIVE_SQL, _LEGACY_ORM, _CORE_ORM):
            for match in pattern.finditer(content):
                window = content[match.start() : match.start() + WINDOW]
                if _STATUS_ASSIGN.search(window) is not None:
                    found.add(path)
                    break
    return found


def main(argv: list[str] | None = None) -> int:
    root = repo_root()
    files = collect_files(root, include=(SCOPE_PREFIX,), suffixes=(".py",))
    return report(check(files), title="状态写入扫描（AC-02）")


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
