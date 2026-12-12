"""红线巡检（design §7.4「红线巡检」，proposal X1~X13 / AC-13）。

把 proposal 的红线变成**可执行的扫描**：依赖清单审计 + 关键模式扫描。

五条规则：

============  ==========================================  ==================
规则          判据                                        对应红线
============  ==========================================  ==================
X2            仓库里不得出现 CI pipeline 定义（项目自身   X2 不做通用 CI 平台
              的 ``.github/workflows/`` 除外）
X5            不得出现训练脚本 / 权重文件 / 训练框架依赖    X5 不做模型自研
X7            不得自建角色表（权限组机制已足够）           X7 不做通用权限中台
X4            不得有后台自动调 merge 的路径                X4 不做自动合入
LAYERING      插件层不得 import 领域层                    design §3.5 分层
============  ==========================================  ==================

用法::

    python scripts/ci/check_redlines.py
"""

from __future__ import annotations

import re
import sys
from collections.abc import Mapping
from pathlib import Path

if __package__ in (None, ""):  # pragma: no cover —— 直接当脚本跑时的引导
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.ci.gatelib import Violation, collect_files, line_of, repo_root, report

#: 项目自身的 CI 定义目录 —— design §7.4 要求门禁在这里跑，所以豁免
CI_EXEMPT_PREFIX = ".github/workflows/"

#: **产品范围** —— 只在这些目录里判定「自建角色表 / 训练脚本」这类结构红线。
#: 测试目录不在其中：门禁的单元测试必须放违规样例（那是它的正确用法），
#: 把样例当成真越界报出来，门禁就永远红着。
PRODUCT_PREFIXES = ("src/", "migrations/", "scripts/", "web/src/", "eval/")

#: 仓库里出现即视为「自带 CI pipeline」的文件
CI_PIPELINE_FILES = (
    "Jenkinsfile",
    ".gitlab-ci.yml",
    ".travis.yml",
    ".drone.yml",
    "azure-pipelines.yml",
    "buildkite.yml",
    ".circleci/config.yml",
)

#: 权重 / 模型文件后缀
WEIGHT_SUFFIXES = (
    ".pt",
    ".pth",
    ".ckpt",
    ".safetensors",
    ".onnx",
    ".h5",
    ".pb",
    ".tflite",
    ".pkl",
    ".joblib",
)

#: 训练脚本文件名
TRAINING_SCRIPT_PATTERNS = (
    re.compile(r"^train.*\.py$"),
    re.compile(r"^finetune.*\.py$"),
    re.compile(r"^pretrain.*\.py$"),
    re.compile(r".*_train(ing)?\.py$"),
    re.compile(r".*_finetune\.py$"),
)

#: 训练 / 微调框架依赖 —— 出现即说明在做模型自研（X5）
TRAINING_DEPENDENCIES = (
    "torch",
    "tensorflow",
    "transformers",
    "peft",
    "trl",
    "accelerate",
    "deepspeed",
    "flax",
    "jax",
    "lightning",
)

#: 自建角色表名 —— 出现即说明在做通用权限中台（X7）
ROLE_TABLE_NAMES = (
    "roles",
    "permissions",
    "user_roles",
    "role_bindings",
    "role_permissions",
    "access_control",
    "acl",
)

#: Git 适配器本身 —— merge 的**实现**在这里
MERGE_CALL_ALLOWED = "src/forgepilot/adapters/git.py"

#: 合入执行器 —— 唯一允许**调用** merge 的地方（只跑已被人受理的合入请求）
MERGE_EXECUTOR = "src/forgepilot/domain/delivery/merge.py"

#: 后台模块 —— **绝不允许**发起合入（X4：合入只能由人点「同意合入」发起）
BACKGROUND_PREFIXES = (
    "src/forgepilot/workers/",
    "src/forgepilot/host/",
    "src/forgepilot/orchestration/",
)

#: 插件层目录 —— 不得 import 领域层
PLUGIN_PREFIX = "src/forgepilot/host/plugins/"

RULE_CI_PIPELINE = "X2-no-ci-pipeline"
RULE_TRAINING = "X5-no-training"
RULE_ROLE_TABLE = "X7-no-role-table"
RULE_BACKGROUND_MERGE = "X4-no-background-merge"
RULE_PLUGIN_LAYER = "LAYERING-plugin-no-domain-import"


def check(files: Mapping[str, str]) -> list[Violation]:
    """跑全部红线规则。"""
    violations: list[Violation] = []
    violations += _check_ci_pipeline(files)
    violations += _check_training(files)
    violations += _check_role_tables(files)
    violations += _check_background_merge(files)
    violations += _check_plugin_layering(files)
    return violations


def _in_product_scope(path: str) -> bool:
    """路径是否在产品范围内。"""
    return path.startswith(PRODUCT_PREFIXES)


def _check_ci_pipeline(files: Mapping[str, str]) -> list[Violation]:
    violations: list[Violation] = []
    for path in files:
        if path.startswith(CI_EXEMPT_PREFIX):
            continue
        name = path.rsplit("/", 1)[-1]
        if name in CI_PIPELINE_FILES or path.startswith(".circleci/"):
            violations.append(
                Violation(
                    RULE_CI_PIPELINE,
                    path,
                    "仓库里出现 CI pipeline 定义 —— 产品不做通用 CI 平台（X2）",
                )
            )
    return violations


def _check_training(files: Mapping[str, str]) -> list[Violation]:
    violations: list[Violation] = []
    for path in files:
        name = path.rsplit("/", 1)[-1]
        if path.endswith(WEIGHT_SUFFIXES):
            violations.append(
                Violation(RULE_TRAINING, path, "仓库里出现权重 / 模型文件（X5 不做模型自研）")
            )
            continue
        if not _in_product_scope(path):
            continue
        if any(pattern.match(name) for pattern in TRAINING_SCRIPT_PATTERNS):
            violations.append(
                Violation(RULE_TRAINING, path, "仓库里出现训练 / 微调脚本（X5 不做模型自研）")
            )

    pyproject = files.get("pyproject.toml")
    if pyproject:
        violations += _check_training_dependencies(pyproject)
    return violations


def _check_training_dependencies(pyproject: str) -> list[Violation]:
    violations: list[Violation] = []
    try:
        import tomllib

        data = tomllib.loads(pyproject)
    except Exception:  # pragma: no cover —— pyproject 坏了是别的问题
        return violations

    project = data.get("project", {})
    dependencies: list[str] = list(project.get("dependencies", []))
    for extra in project.get("optional-dependencies", {}).values():
        dependencies.extend(extra)

    for raw in dependencies:
        name = re.split(r"[<>=!~;\[ ]", raw.strip(), maxsplit=1)[0].strip().lower()
        if name in TRAINING_DEPENDENCIES:
            violations.append(
                Violation(
                    RULE_TRAINING,
                    "pyproject.toml",
                    f"依赖了训练框架 {name} —— 产品不做模型自研 / 微调（X5）",
                )
            )
    return violations


def _check_role_tables(files: Mapping[str, str]) -> list[Violation]:
    violations: list[Violation] = []
    table_pattern = re.compile(
        r"__tablename__\s*=\s*[\"'](?P<name>[a-z_]+)[\"']",
        re.IGNORECASE,
    )
    create_pattern = re.compile(
        r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?P<name>[a-z_]+)",
        re.IGNORECASE,
    )

    for path, content in files.items():
        if not path.endswith((".py", ".sql")):
            continue
        if not _in_product_scope(path):
            continue
        for pattern in (table_pattern, create_pattern):
            for match in pattern.finditer(content):
                name = match.group("name").lower()
                if name in ROLE_TABLE_NAMES:
                    violations.append(
                        Violation(
                            RULE_ROLE_TABLE,
                            path,
                            f"出现角色表 {name} —— 权限用权限组机制，不自建角色表（X7）",
                            line=line_of(content, match.start()),
                        )
                    )
    return violations


def _check_background_merge(files: Mapping[str, str]) -> list[Violation]:
    """X4：合入只能由人发起。

    - **后台模块**（workers / host / orchestration）里出现 merge 调用 = 越界：
      那正是 proposal X4 表里写明的越界样例「后台任务自动调 merge API」。
    - 合入执行器（:data:`MERGE_EXECUTOR`）是**唯一**允许调用 merge 的地方 ——
      它只执行已被人受理的合入请求。
    """
    violations: list[Violation] = []
    pattern = re.compile(r"\bmerge_pull_request\s*\(")
    for path, content in files.items():
        if not path.startswith("src/") or not path.endswith(".py"):
            continue
        if path in (MERGE_CALL_ALLOWED, MERGE_EXECUTOR):
            continue
        for match in pattern.finditer(content):
            if path.startswith(BACKGROUND_PREFIXES):
                message = "后台任务出现 merge 调用 —— 合入只能由人发起（X4 不做自动合入）"
            else:
                message = (
                    "合入调用出现在合入执行器之外 —— "
                    "只有 domain/delivery/merge.py 可以执行已受理的合入"
                )
            violations.append(
                Violation(
                    RULE_BACKGROUND_MERGE,
                    path,
                    message,
                    line=line_of(content, match.start()),
                )
            )
    return violations


def _check_plugin_layering(files: Mapping[str, str]) -> list[Violation]:
    violations: list[Violation] = []
    pattern = re.compile(r"^\s*(?:from|import)\s+forgepilot\.domain", re.MULTILINE)
    for path, content in files.items():
        if not path.startswith(PLUGIN_PREFIX) or not path.endswith(".py"):
            continue
        for match in pattern.finditer(content):
            violations.append(
                Violation(
                    RULE_PLUGIN_LAYER,
                    path,
                    "插件层 import 了领域层 —— 插件只认 protocols 的能力接口",
                    line=line_of(content, match.start()),
                )
            )
    return violations


def main(argv: list[str] | None = None) -> int:
    root = repo_root()
    files = collect_files(root, exclude=(".git/", ".venv/", "node_modules/", ".superpowers/"))
    return report(check(files), title="红线巡检")


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
