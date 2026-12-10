"""转换表验收：7 状态 × 5 命令 = 35 种组合逐条对照 design §4.6。"""

from __future__ import annotations

import pytest

from forgepilot.adapters.db.models import TICKET_STATUS
from forgepilot.domain.tickets.transitions import (
    COMMAND_SPECS,
    COMMANDS,
    TRANSITIONS,
    allowed_commands,
    lookup,
)

#: design §4.6 的转换表：合法组合 → 目标状态。
#: 注意 design 原表里 ("分析中", "submit_missing_info", None) 是一条
#: **显式标记为非合法**的条目，因此合法组合是 6 条而不是 7 条。
DESIGN_LEGAL_TRANSITIONS: dict[tuple[str, str], str] = {
    ("待修复·待补充", "submit_missing_info"): "分析中",
    ("待修复·已就绪", "start_repair"): "修复中",
    ("待评审", "request_changes"): "修复中",
    ("待评审", "merge"): "已完成",
    ("分析中", "re_triage"): "分析中",
    ("失败", "re_triage"): "分析中",
}

#: design §4.6 里被显式标记为非合法的组合
DESIGN_EXPLICIT_ILLEGAL = ("分析中", "submit_missing_info")

ALL_COMBINATIONS = [(status, command) for status in TICKET_STATUS for command in COMMANDS]


def test_table_covers_all_35_combinations() -> None:
    assert len(TICKET_STATUS) == 7
    assert len(COMMANDS) == 5
    assert len(ALL_COMBINATIONS) == 35
    assert len(TRANSITIONS) == 35


@pytest.mark.parametrize(("status", "command"), ALL_COMBINATIONS)
def test_every_combination_matches_design(status: str, command: str) -> None:
    """逐条比对：命中集合与 design §4.6 转换表完全一致。"""
    transition = TRANSITIONS[(status, command)]
    expected = DESIGN_LEGAL_TRANSITIONS.get((status, command))
    assert transition.is_legal is (expected is not None), (
        f"({status}, {command}) 合法性与 design §4.6 不一致"
    )
    if expected is not None:
        assert transition.to_status == expected


def test_design_explicit_illegal_entry_is_marked() -> None:
    """design §4.6 显式标记为非合法的组合，表里也必须是非法。"""
    transition = TRANSITIONS[DESIGN_EXPLICIT_ILLEGAL]
    assert transition.is_legal is False
    assert transition.to_status is None


def test_illegal_transitions_are_not_silently_absent() -> None:
    """非法组合也必须在表里显式存在，而不是查不到。"""
    for status, command in ALL_COMBINATIONS:
        assert (status, command) in TRANSITIONS


def test_lookup_returns_none_for_unknown_command() -> None:
    assert lookup("待评审", "not_a_command") is None


def test_allowed_commands_derivation() -> None:
    assert allowed_commands("待修复·已就绪") == ("start_repair",)
    assert allowed_commands("待修复·待补充") == ("submit_missing_info",)
    assert allowed_commands("待评审") == ("request_changes", "merge")
    assert allowed_commands("分析中") == ("re_triage",)
    assert allowed_commands("失败") == ("re_triage",)
    # 这两个状态没有任何命令可执行
    assert allowed_commands("修复中") == ()
    assert allowed_commands("已完成") == ()


def test_command_specs_cover_all_commands() -> None:
    assert set(COMMAND_SPECS) == set(COMMANDS)
    for name, spec in COMMAND_SPECS.items():
        assert spec.name == name
        assert spec.allowed_actor
        assert spec.description


def test_command_set_is_closed() -> None:
    """D12：客户端只能发这 5 个命名命令。"""
    assert set(COMMANDS) == {
        "start_repair",
        "submit_missing_info",
        "re_triage",
        "request_changes",
        "merge",
    }
