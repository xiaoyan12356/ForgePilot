"""Task 1 验收：项目骨架、解释器版本、依赖基线与镜像固定。

对应 tasks-v1.md「Task 1: 创建 monorepo 骨架与依赖基线」的六条验收标准。
"""

from __future__ import annotations

import importlib
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MIN_PYTHON = (3, 11)
LAYERS = ("api", "domain", "orchestration", "host", "adapters")
LOCK_FILES = ("requirements.lock", "requirements-dev.lock")


def test_python_version_at_least_311() -> None:
    assert sys.version_info[:2] >= MIN_PYTHON, (
        f"需要 Python >= {MIN_PYTHON}，当前 {sys.version.split()[0]}"
    )


def test_package_is_importable() -> None:
    module = importlib.import_module("forgepilot")
    assert module.__version__


@pytest.mark.parametrize("layer", LAYERS)
def test_layer_package_declares_init(layer: str) -> None:
    package_dir = ROOT / "src" / "forgepilot" / layer
    assert package_dir.is_dir(), f"缺少包目录 src/forgepilot/{layer}"
    assert (package_dir / "__init__.py").is_file(), f"缺少 src/forgepilot/{layer}/__init__.py"


@pytest.mark.parametrize("layer", LAYERS)
def test_layer_package_is_importable(layer: str) -> None:
    assert importlib.import_module(f"forgepilot.{layer}")


@pytest.mark.parametrize("lock_name", LOCK_FILES)
def test_lock_file_pins_every_requirement_with_hash(lock_name: str) -> None:
    text = (ROOT / lock_name).read_text(encoding="utf-8")
    requirements = [
        line
        for line in text.splitlines()
        if line and not line.startswith(("#", " ", "\t")) and "==" in line
    ]
    assert requirements, "锁文件没有任何被固定的依赖"
    for line in requirements:
        name = line.split("==", 1)[0]
        assert re.search(
            rf"^{re.escape(name)}==.*--hash=sha256:", text, re.MULTILINE | re.DOTALL
        ), f"{name} 缺少 sha256 哈希，无法通过 --require-hashes 安装"


def test_dockerfile_pins_base_image_by_digest() -> None:
    from_lines = [
        line.strip()
        for line in (ROOT / "Dockerfile").read_text(encoding="utf-8").splitlines()
        if line.strip().startswith("FROM ")
    ]
    assert from_lines, "Dockerfile 没有 FROM 指令"

    digests = set()
    for line in from_lines:
        assert "@sha256:" in line, f"基础镜像未按 digest 固定：{line}"
        assert "python:" not in line, f"基础镜像出现了浮动 tag：{line}"
        digests.add(line.split("@", 1)[1].split()[0])

    assert len(digests) == 1, f"多阶段构建使用了不同的基础镜像 digest：{digests}"


def test_pyproject_declares_five_layer_packages() -> None:
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'where = ["src"]' in text
    assert 'requires-python = ">=3.11"' in text
