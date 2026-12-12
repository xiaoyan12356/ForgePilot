"""OpenAPI 契约的破坏性变更检测（design §7.4「契约检查」，ADR-010）。

**破坏性变更阻断合并**：接口删了、字段必填了、枚举收窄了、类型改了 —— 这些会让
在跑的客户端立刻挂掉，必须先发新版本。

非破坏性变更（新增路径 / 新增可选字段 / 新增响应码）不阻断。

用法::

    python scripts/ci/check_contract.py                 # 与基线比对
    python scripts/ci/check_contract.py --update-baseline  # 有意变更时更新基线
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

if __package__ in (None, ""):  # pragma: no cover —— 直接当脚本跑时的引导
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.ci.gatelib import Violation, repo_root

#: 契约基线文件
BASELINE_PATH = "docs/openapi-baseline.json"

HTTP_METHODS = ("get", "post", "put", "patch", "delete")

RULE_BREAKING = "CONTRACT-breaking-change"


def current_spec() -> dict[str, Any]:
    """从应用工厂生成当前 OpenAPI 描述。"""
    from forgepilot.api.app import create_app

    app = create_app()
    return app.openapi()


def diff_specs(
    baseline: Mapping[str, Any],
    current: Mapping[str, Any],
) -> list[Violation]:
    """找出相对基线的破坏性变更。"""
    violations: list[Violation] = []
    base_paths = baseline.get("paths", {}) or {}
    curr_paths = current.get("paths", {}) or {}

    for path in sorted(set(base_paths) - set(curr_paths)):
        violations.append(Violation(RULE_BREAKING, path, "路径被删除 —— 客户端会 404"))

    for path in sorted(set(base_paths) & set(curr_paths)):
        base_ops = base_paths[path] or {}
        curr_ops = curr_paths[path] or {}
        for method in HTTP_METHODS:
            if method in base_ops and method not in curr_ops:
                violations.append(
                    Violation(RULE_BREAKING, f"{path} {method.upper()}", "操作被删除")
                )
                continue
            if method in base_ops and method in curr_ops:
                violations += _diff_operation(path, method, base_ops[method], curr_ops[method])

    base_components = (baseline.get("components", {}) or {}).get("schemas", {}) or {}
    curr_components = (current.get("components", {}) or {}).get("schemas", {}) or {}
    for name in sorted(set(base_components) - set(curr_components)):
        violations.append(Violation(RULE_BREAKING, f"components.schemas.{name}", "schema 被删除"))

    return violations


def _diff_operation(
    path: str,
    method: str,
    base_op: Mapping[str, Any],
    curr_op: Mapping[str, Any],
) -> list[Violation]:
    violations: list[Violation] = []
    where = f"{path} {method.upper()}"

    base_codes = set((base_op.get("responses", {}) or {}).keys())
    curr_codes = set((curr_op.get("responses", {}) or {}).keys())
    for code in sorted(base_codes - curr_codes):
        violations.append(
            Violation(RULE_BREAKING, where, f"响应码 {code} 被删除 —— 客户端会落到未定义分支")
        )

    base_params = {(p.get("name"), p.get("in")): p for p in (base_op.get("parameters", []) or [])}
    curr_params = {(p.get("name"), p.get("in")): p for p in (curr_op.get("parameters", []) or [])}
    for key in sorted(set(base_params) - set(curr_params), key=str):
        violations.append(Violation(RULE_BREAKING, where, f"参数 {key[0]} 被删除"))
    for key in sorted(set(curr_params) - set(base_params), key=str):
        if curr_params[key].get("required"):
            violations.append(
                Violation(RULE_BREAKING, where, f"新增必填参数 {key[0]} —— 老客户端不会带")
            )

    base_props = _body_properties(base_op)
    curr_props = _body_properties(curr_op)
    for name in sorted(set(base_props) - set(curr_props)):
        violations.append(Violation(RULE_BREAKING, where, f"请求体字段 {name} 被删除"))
    for name in sorted(set(curr_props) - set(base_props)):
        if curr_props[name].get("required"):
            violations.append(Violation(RULE_BREAKING, where, f"请求体字段 {name} 变成必填"))
    for name in sorted(set(base_props) & set(curr_props)):
        violations += _diff_schema(where, name, base_props[name], curr_props[name])

    return violations


def _body_properties(operation: Mapping[str, Any]) -> dict[str, Any]:
    body = operation.get("requestBody", {}) or {}
    content = body.get("content", {}) or {}
    schema = (content.get("application/json", {}) or {}).get("schema", {}) or {}
    if "$ref" in schema:
        return {}
    return schema.get("properties", {}) or {}


def _diff_schema(
    where: str,
    name: str,
    base_prop: Mapping[str, Any],
    curr_prop: Mapping[str, Any],
) -> list[Violation]:
    violations: list[Violation] = []
    base_type = base_prop.get("type")
    curr_type = curr_prop.get("type")
    if base_type and curr_type and base_type != curr_type:
        violations.append(
            Violation(RULE_BREAKING, where, f"字段 {name} 类型从 {base_type} 改成 {curr_type}")
        )
    base_enum = set(base_prop.get("enum", []) or [])
    curr_enum = set(curr_prop.get("enum", []) or [])
    if base_enum and curr_enum:
        for value in sorted(base_enum - curr_enum):
            violations.append(
                Violation(RULE_BREAKING, where, f"字段 {name} 的枚举收窄：去掉了 {value}")
            )
    return violations


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="OpenAPI 破坏性变更检测")
    parser.add_argument("--update-baseline", action="store_true", help="用当前契约覆盖基线")
    parser.add_argument("--baseline", default=BASELINE_PATH, help="基线文件路径（相对仓库根）")
    args = parser.parse_args(argv)

    root = repo_root()
    baseline_path = root / args.baseline
    current = current_spec()

    if args.update_baseline:
        baseline_path.parent.mkdir(parents=True, exist_ok=True)
        baseline_path.write_text(
            json.dumps(current, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        print(f"契约基线已更新：{args.baseline}")
        return 0

    if not baseline_path.is_file():
        print(
            f"找不到契约基线 {args.baseline} —— 先跑一次 --update-baseline 生成",
            file=sys.stderr,
        )
        return 1

    baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
    violations = diff_specs(baseline, current)
    for violation in violations:
        print(violation.render())
    if violations:
        print(f"\n契约检查：{len(violations)} 处破坏性变更", file=sys.stderr)
        return 1
    print("契约检查：通过")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
