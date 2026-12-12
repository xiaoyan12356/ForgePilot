"""门禁脚本共用的小工具。

门禁的**判定逻辑**必须能被单测直接调用，所以核心逻辑都写成纯函数
（输入「相对路径 → 文件内容」的映射，输出越界清单），文件遍历只发生在
``main`` 里。
"""

from __future__ import annotations

import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Violation:
    """一处越界。"""

    rule: str
    path: str
    message: str
    line: int | None = None

    def render(self) -> str:
        location = f"{self.path}:{self.line}" if self.line is not None else self.path
        return f"[{self.rule}] {location} —— {self.message}"


def repo_root(start: Path | None = None) -> Path:
    """仓库根目录（含 ``pyproject.toml`` 的那一层）。"""
    here = (start or Path(__file__).resolve()).resolve()
    for candidate in (here, *here.parents):
        if (candidate / "pyproject.toml").is_file():
            return candidate
    raise RuntimeError("找不到仓库根目录（没有 pyproject.toml）")


#: 默认排除的目录名（构建产物、依赖、缓存 —— 都不是被巡检的对象）
DEFAULT_EXCLUDE_DIRS = frozenset(
    {
        ".git",
        ".venv",
        ".superpowers",
        "__pycache__",
        "node_modules",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "dist",
        "build",
        ".eggs",
    }
)


def collect_files(
    root: Path,
    *,
    include: Iterable[str] = (),
    exclude: Iterable[str] = (),
    suffixes: Iterable[str] | None = None,
    exclude_dirs: Iterable[str] = DEFAULT_EXCLUDE_DIRS,
) -> dict[str, str]:
    """收集仓库文件，返回「相对路径（正斜杠）→ 文本内容」。

    ``include`` 为空表示全仓库；非空时只收这些前缀下的文件。
    ``exclude`` 是前缀黑名单。``suffixes`` 为空表示不限后缀。
    ``exclude_dirs`` 按**目录名**排除（比前缀黑名单更抗漏）。
    """
    include = tuple(include)
    exclude = tuple(exclude)
    wanted = tuple(suffixes) if suffixes else None
    skipped = set(exclude_dirs)

    out: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(root)
        if any(part in skipped for part in relative.parts[:-1]):
            continue
        relative_posix = relative.as_posix()
        if include and not any(relative_posix.startswith(prefix) for prefix in include):
            continue
        if any(relative_posix.startswith(prefix) for prefix in exclude):
            continue
        if wanted and not relative_posix.endswith(wanted):
            continue
        out[relative_posix] = path.read_text(encoding="utf-8", errors="replace")
    return out


def line_of(text: str, index: int) -> int:
    """字符下标 → 行号（1 起）。"""
    return text.count("\n", 0, index) + 1


def report(violations: list[Violation], *, title: str) -> int:
    """打印越界清单；有任何越界返回 1。"""
    for violation in violations:
        print(violation.render())
    if violations:
        print(f"\n{title}：{len(violations)} 处越界", file=sys.stderr)
        return 1
    print(f"{title}：通过")
    return 0


def read_mapping(path: Path) -> Mapping[str, str]:
    """读一个「相对路径 → 内容」映射的 JSON 文件。"""
    import json

    raw = path.read_text(encoding="utf-8")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError(f"{path} 不是「路径 → 内容」的映射")
    return {str(key): str(value) for key, value in data.items()}


__all__ = [
    "Violation",
    "collect_files",
    "line_of",
    "read_mapping",
    "repo_root",
    "report",
]
