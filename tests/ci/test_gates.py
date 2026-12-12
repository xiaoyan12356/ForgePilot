"""Task 35 验收：CI 门禁脚本自身的单元测试。

两条要求：

1. **门禁脚本自身有单元测试**（自测覆盖率 ≥ 80%）
2. **含「检出违规样例」的正向用例** —— 只测「干净的仓库不报警」是不够的，
   门禁必须能抓住真违规，否则它只是一盏永远绿灯的灯。

每个门禁都按同一形状测：喂一份「文件路径 → 内容」的假仓库进去，断言它报警；
再喂一份干净的进去，断言它不报警。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from scripts.ci import (
    check_contract,
    check_redlines,
    check_state_writes,
    check_transitions,
    gatelib,
)

REPO_ROOT = gatelib.repo_root()


def _rules(violations: list[gatelib.Violation]) -> set[str]:
    return {violation.rule for violation in violations}


# ---------------------------------------------------------------------------
# 红线巡检：每条规则都要能抓住对应的违规样例
# ---------------------------------------------------------------------------
def test_redlines_detect_ci_pipeline_definition() -> None:
    files = {"Jenkinsfile": "pipeline { agent any }\n"}
    violations = check_redlines.check(files)
    assert check_redlines.RULE_CI_PIPELINE in _rules(violations)


def test_redlines_allow_own_github_workflows() -> None:
    """项目自身的 CI 定义要豁免 —— 门禁就住在那里（design §7.4）。"""
    files = {".github/workflows/ci.yml": "name: CI\n"}
    assert check_redlines.check(files) == []


def test_redlines_detect_training_script() -> None:
    files = {"scripts/train_model.py": "def train(): ...\n"}
    violations = check_redlines.check(files)
    assert check_redlines.RULE_TRAINING in _rules(violations)


def test_redlines_detect_weight_file() -> None:
    files = {"models/model.pt": "binary"}
    violations = check_redlines.check(files)
    assert check_redlines.RULE_TRAINING in _rules(violations)


def test_redlines_detect_training_dependency() -> None:
    files = {"pyproject.toml": '[project]\ndependencies = ["torch>=2.0"]\n'}
    violations = check_redlines.check(files)
    assert check_redlines.RULE_TRAINING in _rules(violations)
    assert any("torch" in violation.message for violation in violations)


def test_redlines_detect_role_table() -> None:
    files = {
        "src/forgepilot/adapters/db/models.py": ('class Role(Base):\n    __tablename__ = "roles"\n')
    }
    violations = check_redlines.check(files)
    assert check_redlines.RULE_ROLE_TABLE in _rules(violations)


def test_redlines_detect_role_table_in_migration() -> None:
    files = {"migrations/versions/0009_add_roles.py": 'op.execute("CREATE TABLE roles (id int)")'}
    violations = check_redlines.check(files)
    assert check_redlines.RULE_ROLE_TABLE in _rules(violations)


def test_redlines_detect_background_merge() -> None:
    files = {
        "src/forgepilot/workers/auto_merge.py": (
            "async def run():\n    await git.merge_pull_request(1)\n"
        )
    }
    violations = check_redlines.check(files)
    assert check_redlines.RULE_BACKGROUND_MERGE in _rules(violations)


def test_redlines_allow_merge_call_in_git_adapter() -> None:
    files = {
        "src/forgepilot/adapters/git.py": ("async def merge_pull_request(self, pr_id):\n    ...\n")
    }
    violations = check_redlines.check(files)
    assert check_redlines.RULE_BACKGROUND_MERGE not in _rules(violations)


def test_redlines_detect_plugin_importing_domain_layer() -> None:
    files = {
        "src/forgepilot/host/plugins/model.py": (
            "from forgepilot.domain.tickets.commands import CommandService\n"
        )
    }
    violations = check_redlines.check(files)
    assert check_redlines.RULE_PLUGIN_LAYER in _rules(violations)


def test_redlines_pass_on_clean_sample() -> None:
    files = {
        "src/forgepilot/host/plugins/model.py": (
            "from forgepilot.host.plugins.protocols import ModelProvider\n"
        ),
        "pyproject.toml": '[project]\ndependencies = ["fastapi>=0.115"]\n',
    }
    assert check_redlines.check(files) == []


def test_redlines_ignore_violation_samples_in_tests() -> None:
    """测试目录不在产品范围内 —— 门禁的单元测试必须能放违规样例。

    否则门禁会把自己的测试当成越界报出来，永远红着。
    """
    files = {
        "tests/ci/test_gates.py": 'class Role(Base):\n    __tablename__ = "roles"\n',
        "tests/fixtures/train_sample.py": "def train(): ...\n",
    }
    assert check_redlines.check(files) == []


# ---------------------------------------------------------------------------
# AC-02 状态写入扫描
# ---------------------------------------------------------------------------
def test_state_writes_detect_native_sql() -> None:
    files = {"src/forgepilot/x.py": "UPDATE tickets SET status = '已完成' WHERE id = 1"}
    violations = check_state_writes.check(files)
    assert check_state_writes.RULE_AC02 in _rules(violations)


def test_state_writes_detect_core_update() -> None:
    files = {
        "src/forgepilot/x.py": (
            "await session.execute(\n"
            "    update(Ticket).where(Ticket.id == tid).values(status='已完成')\n"
            ")\n"
        )
    }
    violations = check_state_writes.check(files)
    assert check_state_writes.RULE_AC02 in _rules(violations)


def test_state_writes_detect_legacy_orm() -> None:
    files = {"src/forgepilot/x.py": "tickets.update(status='已完成')"}
    violations = check_state_writes.check(files)
    assert check_state_writes.RULE_AC02 in _rules(violations)


def test_state_writes_ignore_insert() -> None:
    """INSERT 的初始状态不是流转（D-7）。"""
    files = {
        "src/forgepilot/x.py": (
            "await session.execute(insert(Ticket).values(status='分析中', title='t'))\n"
        )
    }
    assert check_state_writes.check(files) == []


def test_state_writes_ignore_updates_without_status() -> None:
    """只改 triage_state 的更新不是状态写入。"""
    files = {
        "src/forgepilot/x.py": (
            "await session.execute(\n"
            "    update(Ticket).where(Ticket.id == tid).values(triage_state='pending')\n"
            ")\n"
        )
    }
    assert check_state_writes.check(files) == []


def test_state_writes_ignore_unrelated_status_field() -> None:
    """``tapd_status_raw`` 不是 ``status`` —— 词边界要生效。"""
    files = {
        "src/forgepilot/x.py": (
            "await session.execute(\n"
            "    update(Ticket).where(Ticket.id == tid).values(tapd_status_raw='已解决')\n"
            ")\n"
        )
    }
    assert check_state_writes.check(files) == []


def test_state_writes_single_writer_on_real_repo() -> None:
    """真实仓库里写状态的位置数 = 1，且是状态机（AC-02）。"""
    files = gatelib.collect_files(REPO_ROOT, include=("src/",), suffixes=(".py",))
    writers = check_state_writes.writers(files)
    assert writers == {check_state_writes.ALLOWED_FILE}, f"多出状态写入点：{writers}"


# ---------------------------------------------------------------------------
# 转换表覆盖标记
# ---------------------------------------------------------------------------
def test_transitions_detect_missing_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    legal = check_transitions.legal_transitions()
    key = sorted(legal)[0]
    monkeypatch.setattr(
        check_transitions,
        "COVERAGE",
        {k: v for k, v in check_transitions.COVERAGE.items() if k != key},
    )
    violations = check_transitions.check("AC-01 EDGE-01")
    assert check_transitions.RULE_COVERAGE in _rules(violations)


def test_transitions_detect_unknown_marker_id(monkeypatch: pytest.MonkeyPatch) -> None:
    legal = check_transitions.legal_transitions()
    key = sorted(legal)[0]
    monkeypatch.setattr(
        check_transitions,
        "COVERAGE",
        {**check_transitions.COVERAGE, key: ("AC-99",)},
    )
    violations = check_transitions.check("AC-01 EDGE-01")
    assert check_transitions.RULE_UNKNOWN_ID in _rules(violations)


def test_transitions_detect_stale_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        check_transitions,
        "COVERAGE",
        {**check_transitions.COVERAGE, ("已完成", "merge"): ("AC-01",)},
    )
    violations = check_transitions.check("AC-01 EDGE-01")
    assert check_transitions.RULE_STALE_MARKER in _rules(violations)


def test_transitions_pass_on_real_proposal() -> None:
    proposal = (REPO_ROOT / "Space" / "proposal-v1.md").read_text(encoding="utf-8")
    assert check_transitions.check(proposal) == []


def test_transitions_cover_every_legal_transition() -> None:
    legal = check_transitions.legal_transitions()
    assert set(check_transitions.COVERAGE) == set(legal)


# ---------------------------------------------------------------------------
# 契约破坏性变更
# ---------------------------------------------------------------------------
def _spec(paths: dict[str, Any]) -> dict[str, Any]:
    return {"paths": paths, "components": {"schemas": {}}}


def test_contract_detect_removed_path() -> None:
    baseline = _spec({"/api/v1/tickets": {"get": {"responses": {"200": {}}}}})
    current = _spec({})
    violations = check_contract.diff_specs(baseline, current)
    assert check_contract.RULE_BREAKING in _rules(violations)


def test_contract_detect_removed_operation() -> None:
    baseline = _spec({"/api/v1/tickets": {"get": {"responses": {"200": {}}}, "post": {}}})
    current = _spec({"/api/v1/tickets": {"get": {"responses": {"200": {}}}}})
    violations = check_contract.diff_specs(baseline, current)
    assert any("操作被删除" in violation.message for violation in violations)


def test_contract_detect_removed_response_code() -> None:
    baseline = _spec({"/x": {"get": {"responses": {"200": {}, "404": {}}}}})
    current = _spec({"/x": {"get": {"responses": {"200": {}}}}})
    violations = check_contract.diff_specs(baseline, current)
    assert any("404" in violation.message for violation in violations)


def test_contract_detect_new_required_body_field() -> None:
    baseline = _spec(
        {
            "/x": {
                "post": {
                    "responses": {"200": {}},
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {"properties": {"a": {"type": "string"}}}
                            }
                        }
                    },
                }
            }
        }
    )
    current = _spec(
        {
            "/x": {
                "post": {
                    "responses": {"200": {}},
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {
                                    "properties": {
                                        "a": {"type": "string"},
                                        "b": {"type": "string", "required": True},
                                    }
                                }
                            }
                        }
                    },
                }
            }
        }
    )
    violations = check_contract.diff_specs(baseline, current)
    assert any("变成必填" in violation.message for violation in violations)


def test_contract_detect_removed_body_field() -> None:
    baseline = _spec(
        {
            "/x": {
                "post": {
                    "responses": {"200": {}},
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {"properties": {"a": {"type": "string"}}}
                            }
                        }
                    },
                }
            }
        }
    )
    current = _spec({"/x": {"post": {"responses": {"200": {}}}}})
    violations = check_contract.diff_specs(baseline, current)
    assert any("被删除" in violation.message for violation in violations)


def test_contract_detect_enum_narrowing() -> None:
    baseline = _spec(
        {
            "/x": {
                "post": {
                    "responses": {"200": {}},
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {
                                    "properties": {"a": {"type": "string", "enum": ["x", "y"]}}
                                }
                            }
                        }
                    },
                }
            }
        }
    )
    current = _spec(
        {
            "/x": {
                "post": {
                    "responses": {"200": {}},
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {"properties": {"a": {"type": "string", "enum": ["x"]}}}
                            }
                        }
                    },
                }
            }
        }
    )
    violations = check_contract.diff_specs(baseline, current)
    assert any("枚举收窄" in violation.message for violation in violations)


def test_contract_detect_type_change() -> None:
    baseline = _spec(
        {
            "/x": {
                "post": {
                    "responses": {"200": {}},
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {"properties": {"a": {"type": "string"}}}
                            }
                        }
                    },
                }
            }
        }
    )
    current = _spec(
        {
            "/x": {
                "post": {
                    "responses": {"200": {}},
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {"properties": {"a": {"type": "integer"}}}
                            }
                        }
                    },
                }
            }
        }
    )
    violations = check_contract.diff_specs(baseline, current)
    assert any("类型从" in violation.message for violation in violations)


def test_contract_detect_new_required_parameter() -> None:
    baseline = _spec({"/x": {"post": {"responses": {"200": {}}, "parameters": []}}})
    current = _spec(
        {
            "/x": {
                "post": {
                    "responses": {"200": {}},
                    "parameters": [{"name": "trace", "in": "query", "required": True}],
                }
            }
        }
    )
    violations = check_contract.diff_specs(baseline, current)
    assert any("必填参数" in violation.message for violation in violations)


def test_contract_ignores_additions() -> None:
    """新增路径 / 新增可选字段 / 新增响应码都不是破坏性变更。"""
    baseline = _spec({"/x": {"post": {"responses": {"200": {}}}}})
    current = _spec(
        {
            "/x": {"post": {"responses": {"200": {}, "201": {}}}},
            "/y": {"get": {"responses": {"200": {}}}},
        }
    )
    assert check_contract.diff_specs(baseline, current) == []


def test_contract_real_repo_has_no_breaking_change() -> None:
    """仓库当前的契约与基线一致。"""
    baseline = json.loads((REPO_ROOT / check_contract.BASELINE_PATH).read_text(encoding="utf-8"))
    assert check_contract.diff_specs(baseline, check_contract.current_spec()) == []


# ---------------------------------------------------------------------------
# 共用工具
# ---------------------------------------------------------------------------
def test_collect_files_skips_build_dirs(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "b.py").write_text("y = 2\n", encoding="utf-8")
    files = gatelib.collect_files(tmp_path)
    assert "src/a.py" in files
    assert not any("node_modules" in path for path in files)


def test_collect_files_filters_by_suffix_and_prefix(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "src" / "b.txt").write_text("hi\n", encoding="utf-8")
    files = gatelib.collect_files(tmp_path, include=("src/",), suffixes=(".py",))
    assert set(files) == {"src/a.py"}


def test_line_of_counts_lines() -> None:
    assert gatelib.line_of("a\nb\nc", 0) == 1
    assert gatelib.line_of("a\nb\nc", 2) == 2
    assert gatelib.line_of("a\nb\nc", 4) == 3


def test_report_returns_1_on_violation(capsys: pytest.CaptureFixture[str]) -> None:
    code = gatelib.report([gatelib.Violation("R", "p", "m")], title="测试")
    assert code == 1
    assert "R" in capsys.readouterr().out


def test_report_returns_0_when_clean(capsys: pytest.CaptureFixture[str]) -> None:
    code = gatelib.report([], title="测试")
    assert code == 0


def test_repo_root_finds_pyproject() -> None:
    assert (gatelib.repo_root() / "pyproject.toml").is_file()


def test_read_mapping(tmp_path: Path) -> None:
    path = tmp_path / "m.json"
    path.write_text(json.dumps({"a": "b"}), encoding="utf-8")
    assert gatelib.read_mapping(path) == {"a": "b"}


# ---------------------------------------------------------------------------
# 命令行入口：真实仓库必须通过
# ---------------------------------------------------------------------------
def test_redlines_main_passes_on_real_repo() -> None:
    assert check_redlines.main([]) == 0


def test_state_writes_main_passes_on_real_repo() -> None:
    assert check_state_writes.main([]) == 0


def test_transitions_main_passes_on_real_repo() -> None:
    assert check_transitions.main([]) == 0


def test_contract_main_passes_on_real_repo() -> None:
    assert check_contract.main([]) == 0


def test_contract_main_reports_missing_baseline(tmp_path: Path) -> None:
    assert check_contract.main(["--baseline", str(tmp_path / "nope.json")]) == 1


def test_contract_main_can_update_baseline(tmp_path: Path) -> None:
    target = tmp_path / "baseline.json"
    assert check_contract.main(["--baseline", str(target), "--update-baseline"]) == 0
    written = json.loads(target.read_text(encoding="utf-8"))
    assert written["paths"]
    # 更新后基线与当前契约一致，再比对应当通过
    assert check_contract.diff_specs(written, check_contract.current_spec()) == []


def test_redlines_main_reports_violation(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """仓库里真有违规时，命令行入口必须返回非零。"""
    monkeypatch.setattr(check_redlines, "repo_root", lambda: tmp_path)
    (tmp_path / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    (tmp_path / "Jenkinsfile").write_text("pipeline {}\n", encoding="utf-8")
    assert check_redlines.main([]) == 1
