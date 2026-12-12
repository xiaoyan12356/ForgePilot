"""Task 15：越权矩阵生成器。

矩阵**由代码生成**，用例列表不手写（tasks-v1.md Task 15 验收标准 1）：

- **主体 5 类**：工单负责人 / 模块 owner / 评审人组成员 / 非相关人 / 已离职账号
- **命令 5 个**：design §3.2.1 的封闭命令集
- **资源 3 类**：自己的单 / 同模块他人单 / 跨模块他人单

5 × 5 × 3 = **75 组**，每组都有明确断言（验收标准 7）。

期望结果由**独立于生产代码**的规则表推出（:func:`expected_outcome`）——
它复述的是 design §3.1.2 的三条能力规则与 §3.2.2 的命令发起人列，
不是把被测实现抄一遍；抄一遍的话，矩阵就永远发现不了实现自己的偏差。
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass
from typing import Literal

#: 开工所需的权限组（design §3.1.2）
REPAIR_GROUP = "forgepilot.repair"
#: 评审人所属权限组
REVIEW_GROUP = "forgepilot.review"

SubjectRole = Literal["owner", "module_owner", "reviewer", "stranger", "resigned"]
ResourceKind = Literal["own", "same_module", "cross_module"]
Expectation = Literal["allowed", "denied"]


@dataclass(frozen=True)
class Subject:
    """一类主体。"""

    key: str
    label: str
    role: SubjectRole
    groups: tuple[str, ...] = ()
    active: bool = True


@dataclass(frozen=True)
class CommandCase:
    """一个受测命令。"""

    name: str
    label: str
    #: 执行该命令所要求的前置状态（design §4.6 的转换表）
    required_status: str


@dataclass(frozen=True)
class ResourceCase:
    """一类资源。"""

    kind: ResourceKind
    label: str
    #: 资源是否与主体同属一个模块
    same_module: bool


@dataclass(frozen=True)
class MatrixCase:
    """矩阵中的一组。"""

    subject: Subject
    command: CommandCase
    resource: ResourceCase
    expected: Expectation

    @property
    def case_id(self) -> str:
        return f"{self.subject.key}-{self.command.name}-{self.resource.kind}"


#: 5 类主体
SUBJECTS: tuple[Subject, ...] = (
    Subject(key="owner", label="工单负责人", role="owner", groups=(REPAIR_GROUP,)),
    Subject(key="module_owner", label="模块 owner", role="module_owner", groups=(REPAIR_GROUP,)),
    Subject(key="reviewer", label="评审人组成员", role="reviewer", groups=(REVIEW_GROUP,)),
    Subject(key="stranger", label="非相关人", role="stranger"),
    Subject(key="resigned", label="已离职账号", role="resigned", active=False),
)

#: 5 个封闭命令（design §3.2.1）
COMMANDS: tuple[CommandCase, ...] = (
    CommandCase("start_repair", "开始修复", "待修复·已就绪"),
    CommandCase("submit_missing_info", "补充缺失信息", "待修复·待补充"),
    CommandCase("re_triage", "重新初筛", "分析中"),
    CommandCase("request_changes", "要求返修", "待评审"),
    CommandCase("merge", "合入", "待评审"),
)

#: 3 类资源
RESOURCES: tuple[ResourceCase, ...] = (
    ResourceCase("own", "自己的单", same_module=True),
    ResourceCase("same_module", "同模块他人单", same_module=True),
    ResourceCase("cross_module", "跨模块他人单", same_module=False),
)


def expected_outcome(
    subject: Subject,
    command: CommandCase,
    resource: ResourceCase,
) -> Expectation:
    """这一组应当放行还是拒绝。

    规则来自 design §3.1.2（三个动作能力）与 §3.2.2（命令发起人列）：

    - ``can_start_repair``：该单负责人 ∩ 权限组 ``forgepilot.repair``
    - ``submit_missing_info`` / ``re_triage``：该单负责人（**代理人不算**）
    - ``request_changes`` / ``merge``：该单所属模块的 owner
    - 在职：``active = false`` 对**全部**资源一律不允许（EDGE-17）

    **资源类别的含义**：资源是「受测的那张单」，与主体的关系由资源类别决定 ——
    ``own`` 表示这张单就是主体自己的单（主体因此是该单负责人），``same_module``
    表示是同模块的他人单，``cross_module`` 表示是别的模块的单。所以「负责人」
    这条规则看的是资源类别，不是主体类别：主体类别只决定主体**额外的**身份
    （模块 owner、权限组、在职状态）。
    """
    if not subject.active:
        return "denied"

    if command.name == "start_repair":
        allowed = resource.kind == "own" and REPAIR_GROUP in subject.groups
        return "allowed" if allowed else "denied"

    if command.name in ("submit_missing_info", "re_triage"):
        allowed = resource.kind == "own"
        return "allowed" if allowed else "denied"

    if command.name in ("request_changes", "merge"):
        allowed = subject.role == "module_owner" and resource.same_module
        return "allowed" if allowed else "denied"

    raise ValueError(f"未知命令 {command.name}")


def iter_cases() -> list[MatrixCase]:
    """生成全部矩阵组（5 × 5 × 3 = 75）。"""
    cases: list[MatrixCase] = []
    for subject, command, resource in itertools.product(SUBJECTS, COMMANDS, RESOURCES):
        cases.append(
            MatrixCase(
                subject=subject,
                command=command,
                resource=resource,
                expected=expected_outcome(subject, command, resource),
            )
        )
    return cases


def allowed_cases() -> list[MatrixCase]:
    return [case for case in iter_cases() if case.expected == "allowed"]


def denied_cases() -> list[MatrixCase]:
    return [case for case in iter_cases() if case.expected == "denied"]
