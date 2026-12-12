"""通知规则：告警分级、用户可见文案、内部信息脱敏。

对应 design §7.3（告警分级）与 §8.5（用户可见文案原则）。

三条设计取舍：

1. **分级只由「事实」决定，不由「谁来收」决定**。P0 的两条触发条件
   （闸门失效 / 状态机写入越权）是系统级异常，与收件人无关 —— 否则
   「只发给有权限的人」会让 P0 变成 P3，静默降级。分级结果因此是
   **事件 + 载荷**的纯函数（:func:`classify_event`）。
2. **告警与用户通知是两件事**。告警走值班通道（电话/企微/邮件/看板），
   用户通知走站内消息。文案规则对两者是同一套，但**告警文案可以带内部信息**
   （收件人是运维），**用户可见文案必须脱敏**（收件人可能是无权限者）。
   因此脱敏做成独立的 :func:`redact_internal`，由调用方按收件人身份决定
   用不用 —— 规则层不替调用方猜「谁有权限」。
3. **文案区分「系统原因」与「信息不足」**（design §8.5 第 2 条）。
   初筛的 ``failure_kind`` 决定措辞：系统原因说「我们这边的问题」，
   信息不足则**列出缺什么**（EDGE-04）。两者混为一谈会让用户误以为是自己
   的信息有问题而反复补充。
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

# ---------------------------------------------------------------------------
# 告警分级（design §7.3）
# ---------------------------------------------------------------------------


class AlertLevel(StrEnum):
    """告警级别。

    级别越高响应越快：P0 立即（电话 + 企微），P3 只上看板。
    """

    P0 = "P0"
    P1 = "P1"
    P2 = "P2"
    P3 = "P3"


#: 级别从高到低 —— 比较用 ``LEVEL_ORDER`` 的下标，越小越严重
ALERT_LEVELS: tuple[AlertLevel, ...] = (
    AlertLevel.P0,
    AlertLevel.P1,
    AlertLevel.P2,
    AlertLevel.P3,
)

#: 各级别对应的**值班通道**（design §7.3 的「通知」列）
#:
#: - P0：电话 + 企微 —— 立即响应
#: - P1：企微 + 邮件 —— 1 小时内
#: - P2：邮件 —— 当日
#: - P3：看板 —— 观察
LEVEL_CHANNELS: dict[AlertLevel, tuple[str, ...]] = {
    AlertLevel.P0: ("phone", "wecom"),
    AlertLevel.P1: ("wecom", "email"),
    AlertLevel.P2: ("email",),
    AlertLevel.P3: ("dashboard",),
}

#: P0 条件（design §7.3「合入闸门失效 / 状态机写入越权」）
#:
#: 用**错误码**而不是事件类型判定 —— 闸门失效可能由多种事件触发
#: （pr.merge_failed / verification.completed 非 PASS），而错误码是
#: design §3.1.7 里稳定的东西。
P0_ERROR_CODES: frozenset[str] = frozenset(
    {
        # 合入闸门失效：闸门本该拦住却没拦住，或闸门自身判定失效
        "MERGE_GATE_BROKEN",
        "MERGE_GATE_INVALID",
        "PENDING_REVIEW_OPINIONS",
        "VERIFICATION_NOT_PASSED",
        "PR_NOT_MERGEABLE",
        # 状态机写入越权（AC-02 巡检失败）：有人在状态机之外写了状态
        "FORBIDDEN_NOT_OWNER",
        "STATE_WRITE_UNAUTHORIZED",
        "TICKET_STATE_INVALID",
    }
)

#: P1 条件（design §7.3「状态写入路径异常、任务大面积失败、熔断持续」）
P1_ERROR_CODES: frozenset[str] = frozenset(
    {
        "TICKET_VERSION_CONFLICT",
        "TASK_ALREADY_RUNNING",
        "DEPENDENCY_UNAVAILABLE",
        "DEPENDENCY_TIMEOUT",
        "OBJECT_STORE_UNAVAILABLE",
        "KMS_UNAVAILABLE",
    }
)

#: P2 条件（design §7.3「单任务失败、依赖熔断打开、队列深度 > 150」）
P2_ERROR_CODES: frozenset[str] = frozenset(
    {
        "TASK_FAILED",
        "TASK_TIMEOUT",
        "DEPENDENCY_BAD_DATA",
        "DEPENDENCY_UNRECOVERABLE",
        "ENVIRONMENT_UNAVAILABLE",
        "DEPENDENCY_EXTERNAL_CONFLICT",
        "OUTBOX_DELIVERY_FAILED",
    }
)

#: P3 条件（design §7.3「单依赖降级、单次初筛重试」）
P3_ERROR_CODES: frozenset[str] = frozenset(
    {
        "DEPENDENCY_DEGRADED",
        "TRIAGE_RETRY",
        "TRIAGE_RETRY_EXHAUSTED",
        "NOTIFICATION_DELIVERY_FAILED",
    }
)


def level_of_error_code(error_code: str | None) -> AlertLevel:
    """由错误码推出告警级别；未知错误码按 P2 处理。

    默认 P2 而不是 P3 —— 未知错误码意味着「我们还没给它定级」，
    宁可多看一眼也不要静默（design §7.3 的 P2 是「当日处理」）。
    """
    if not error_code:
        return AlertLevel.P3
    if error_code in P0_ERROR_CODES:
        return AlertLevel.P0
    if error_code in P1_ERROR_CODES:
        return AlertLevel.P1
    if error_code in P2_ERROR_CODES:
        return AlertLevel.P2
    if error_code in P3_ERROR_CODES:
        return AlertLevel.P3
    return AlertLevel.P2


def channels_for(level: AlertLevel) -> tuple[str, ...]:
    """该级别应触发的通道。"""
    return LEVEL_CHANNELS[level]


def is_more_severe(left: AlertLevel, right: AlertLevel) -> bool:
    """``left`` 是否比 ``right`` 更严重。"""
    return ALERT_LEVELS.index(left) < ALERT_LEVELS.index(right)


# ---------------------------------------------------------------------------
# 站内消息的用户可见文案（design §8.5）
# ---------------------------------------------------------------------------

#: 「系统原因」的统一措辞前缀 —— design §8.5 要求用户能分辨是**我们**的问题
SYSTEM_CAUSE_MARKER = "系统原因"

#: 「信息不足」的统一措辞前缀
INSUFFICIENT_INFO_MARKER = "信息不足"

#: 内部信息关键字 —— 出现在**用户可见文案**里即为泄露（design §8.5 第 4 条）
#:
#: 匹配方式用「整词边界」而不是子串：``main`` 这类短词做子串匹配会误伤
#: ``domain``、``remain`` 之类的正常词。
INTERNAL_KEYWORDS: tuple[str, ...] = (
    "repo",
    "repository",
    "branch",
    "service",
    "internal",
    "gitlab",
    "github",
    "gitea",
    "forgepilot",
    "tapd",
)

_INTERNAL_PATTERN = re.compile(
    r"(?<![A-Za-z0-9_-])("
    + "|".join(re.escape(word) for word in INTERNAL_KEYWORDS)
    + r")(?![A-Za-z0-9_-])",
    re.IGNORECASE,
)

#: 脱敏后的占位符
REDACTED_PLACEHOLDER = "内部信息"

#: 疑似仓库/分支/服务名的形态：``owner/name``、``name.git``、``name.svc``
#:
#: 这类形态本身就是内部结构的特征 —— 即使不含上表关键字也要脱敏，
#: 因为「owner/name」几乎一定是仓库路径。
REPO_PATH_PATTERN = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
GIT_SUFFIX_PATTERN = re.compile(r"[A-Za-z0-9_.-]+\.(?:git|svc|service|internal)\b", re.IGNORECASE)

#: **连字符标识符**：``ci-runner``、``tapd-adapter``、``outbox-dispatcher``
#:
#: 关键字清单永远不可能穷举 —— 一个新起的内部服务名不会自动出现在清单里。
#: 但「小写单词 + 连字符 + 小写单词」是内部服务命名的稳定形态，
#: 因此把它作为**结构性特征**脱敏。
#:
#: 例外：``ticket-status`` 这类由通用词拼成的词也不该出现在用户文案里，
#: 脱敏掉没有代价；而 ``well-known`` 这类固定术语极少出现在本系统的文案里，
#: 误伤的风险可以接受 —— 宁可多脱一点，不可泄露一点。
HYPHEN_IDENTIFIER_PATTERN = re.compile(
    r"(?<![A-Za-z0-9_-])[a-z][a-z0-9]*(?:-[a-z0-9]+)+(?![A-Za-z0-9_-])"
)


def redact_internal(text: str) -> str:
    """从**用户可见文案**里去掉内部结构。

    三类脱敏：

    1. 命中 :data:`INTERNAL_KEYWORDS` 的关键字 → 换成占位符
    2. 形如 ``owner/name`` / ``x.git`` / ``x.svc`` 的路径 → 换成占位符
    3. 形如 ``ci-runner`` 的连字符标识符 → 换成占位符

    第 2、3 条是兜底：关键字清单永远不可能穷举，但「斜杠两段」「点后缀」
    「连字符」是内部结构的稳定特征。占位符是固定词，因此脱敏后的句子仍然可读。
    """
    redacted = REPO_PATH_PATTERN.sub(REDACTED_PLACEHOLDER, text)
    redacted = GIT_SUFFIX_PATTERN.sub(REDACTED_PLACEHOLDER, redacted)
    redacted = HYPHEN_IDENTIFIER_PATTERN.sub(REDACTED_PLACEHOLDER, redacted)
    redacted = _INTERNAL_PATTERN.sub(REDACTED_PLACEHOLDER, redacted)
    return redacted


def contains_internal(text: str) -> bool:
    """文案里是否残留内部信息（测试与巡检用）。"""
    return redact_internal(text) != text


# ---------------------------------------------------------------------------
# 文案生成
# ---------------------------------------------------------------------------

#: 事件类型 → 用户可见的标题模板
#:
#: 只写**人话**，不写内部流程名 —— 用户看到的是「这张单到哪一步了」，
#: 不是「事件流里的第几个类型」。
_EVENT_TITLES: dict[str, str] = {
    "ticket.status_changed": "工单状态已更新",
    "ticket.ready_for_review": "修复已完成，待评审",
    "verification.completed": "验证已完成",
    "pr.merged": "改动已合入",
    "pr.merge_failed": "合入未成功",
    "ticket.triaged": "工单分析完成",
    "ticket.synced": "工单信息已同步",
    "task.created": "已开始处理",
    "task.progress": "处理进行中",
    "task.artifact_ready": "已产出改动",
    "task.failed": "处理未完成",
    "evidence.materialized": "证据已归档",
    "opinion.created": "收到一条评审意见",
    "opinion.consumed": "评审意见已处理",
    "environment.unavailable": "处理环境暂不可用",
    "dependency.degraded": "部分功能暂不可用",
    "pr.merge_failed.gate": "合入闸门失效",
}

#: 事件类型 → 默认告警级别（没有错误码时用）
#:
#: 常规流转事件默认 P3 —— 它们是**看板级**的日常信息；
#: 失败类事件默认 P2（design §7.3「单任务失败」）。
_EVENT_DEFAULT_LEVEL: dict[str, AlertLevel] = {
    "ticket.status_changed": AlertLevel.P3,
    "ticket.ready_for_review": AlertLevel.P3,
    "verification.completed": AlertLevel.P3,
    "pr.merged": AlertLevel.P3,
    "pr.merge_failed": AlertLevel.P2,
    "ticket.triaged": AlertLevel.P3,
    "ticket.synced": AlertLevel.P3,
    "task.created": AlertLevel.P3,
    "task.progress": AlertLevel.P3,
    "task.artifact_ready": AlertLevel.P3,
    "task.failed": AlertLevel.P2,
    "evidence.materialized": AlertLevel.P3,
    "opinion.created": AlertLevel.P3,
    "opinion.consumed": AlertLevel.P3,
    "environment.unavailable": AlertLevel.P2,
    "dependency.degraded": AlertLevel.P3,
}


@dataclass(frozen=True)
class NotificationRule:
    """一条通知的规则判定结果。"""

    #: 事件类型
    event_type: str
    #: 告警级别
    level: AlertLevel
    #: 标题（用户可见）
    title: str
    #: 正文（用户可见，已脱敏）
    body: str
    #: 建议动作链接（相对路径）
    action_url: str | None = None
    #: 动作提示（用户可见）
    action_label: str = ""
    #: 错误码（告警必带，design §7.3）
    error_code: str | None = None
    #: 关联工单号
    ticket_no: str | None = None
    #: 全链路追踪 ID
    trace_id: str | None = None
    #: 是否属于「系统原因」（与「信息不足」相对）
    system_cause: bool = False
    #: 缺失信息清单（仅「信息不足」时有值）
    missing: tuple[str, ...] = ()

    @property
    def channels(self) -> tuple[str, ...]:
        """该通知应走的通道。"""
        return channels_for(self.level)

    @property
    def actionable(self) -> bool:
        """是否带建议动作链接。"""
        return bool(self.action_url)


def classify_event(
    *,
    event_type: str,
    payload: dict[str, Any],
    ticket_no: str | None = None,
    trace_id: str | None = None,
) -> NotificationRule:
    """把一条领域事件判成一条通知规则。

    **纯函数**：不查库、不发消息 —— 因此判定逻辑可以在 worker 之外复用，
    也能用单元测试直接覆盖。

    分级顺序：**先看错误码**（P0/P1/P2/P3 的硬条件在错误码里），
    没有错误码才看事件类型的默认值。
    """
    error_code = _extract_error_code(payload)
    level = level_of_error_code(error_code)
    if error_code is None:
        level = _EVENT_DEFAULT_LEVEL.get(event_type, AlertLevel.P3)

    title = _EVENT_TITLES.get(event_type, "工单有新进展")
    body, system_cause, missing = _build_body(event_type, payload, level)
    action_url, action_label = _build_action(event_type, payload)

    return NotificationRule(
        event_type=event_type,
        level=level,
        title=title,
        body=body,
        action_url=action_url,
        action_label=action_label,
        error_code=error_code,
        ticket_no=ticket_no,
        trace_id=trace_id,
        system_cause=system_cause,
        missing=missing,
    )


def _extract_error_code(payload: dict[str, Any]) -> str | None:
    """从载荷里取错误码。

    事件载荷的错误码位置不统一（``error_code`` / ``error.code`` /
    ``failure_reason``），因此按优先级依次尝试。
    """
    for key in ("error_code", "code"):
        raw = payload.get(key)
        if isinstance(raw, str) and raw:
            return raw
    error = payload.get("error")
    if isinstance(error, dict):
        code = error.get("code")
        if isinstance(code, str) and code:
            return code
    return None


def _build_body(
    event_type: str,
    payload: dict[str, Any],
    level: AlertLevel,
) -> tuple[str, bool, tuple[str, ...]]:
    """生成用户可见正文。

    返回 ``(正文, 是否系统原因, 缺失信息清单)``。

    **系统原因与信息不足必须能分辨**（design §8.5 第 2 条）：

    - 系统原因：措辞说清是**我们**的问题，并说明「改动已保留 / 会自动重试」
    - 信息不足：列出**缺什么**（EDGE-04），不说成系统故障
    """
    failure_kind = payload.get("failure_kind")
    gaps = payload.get("gaps")

    if failure_kind == "system":
        # 系统原因 —— 不是用户信息的问题
        reason = str(payload.get("failure_reason") or "自动分析暂时不可用")
        body = f"{SYSTEM_CAUSE_MARKER}：{reason}。你的工单没有丢，恢复后会自动重试。"
        return redact_internal(body), True, ()

    if isinstance(gaps, list) and gaps:
        missing = _missing_labels(gaps)
        body = (
            f"{INSUFFICIENT_INFO_MARKER}：还缺 {len(missing)} 项信息才能开工："
            + "、".join(missing)
            + "。补上之后我会重新分析。"
        )
        return redact_internal(body), False, missing

    return redact_internal(_plain_body(event_type, payload, level)), False, ()


#: 缺口字段 → 用户看得懂的名称（design §8.5 的示例口径）
_GAP_LABELS: dict[str, str] = {
    "affected_version": "受影响版本",
    "reproduce_condition": "复现步骤",
    "expected_behavior": "预期结果",
    "title": "标题",
    "module": "所属模块",
    "target_branch": "目标分支",
}


def _missing_labels(gaps: list[Any]) -> tuple[str, ...]:
    """把缺口清单翻译成用户看得懂的说法。

    缺口可能带 ``field``（字段名）或只有 ``reason``（人话描述），
    两种都翻译；都没有时用通用措辞，避免给用户一个空条目。
    """
    labels: list[str] = []
    for gap in gaps:
        if isinstance(gap, dict):
            field_name = str(gap.get("field") or "")
            label = _GAP_LABELS.get(field_name, field_name)
            if not label:
                label = str(gap.get("reason") or "补充说明")
            labels.append(label)
        elif isinstance(gap, str) and gap:
            labels.append(_GAP_LABELS.get(gap, gap))
        else:
            labels.append("补充说明")
    return tuple(labels)


def _plain_body(event_type: str, payload: dict[str, Any], level: AlertLevel) -> str:
    """常规事件的正文。"""
    if event_type == "ticket.status_changed":
        to_status = payload.get("to")
        reason = payload.get("reason")
        text = f"工单状态更新为「{to_status}」。" if to_status else "工单状态已更新。"
        if isinstance(reason, str) and reason:
            text += f"说明：{reason}。"
        return text

    if event_type == "ticket.ready_for_review":
        return "修复改动已就绪，请评审确认。"

    if event_type == "verification.completed":
        overall = str(payload.get("overall") or "")
        if overall == "PASS":
            return "验证已通过，改动可以进入合入环节。"
        if overall == "UNVERIFIABLE":
            return (
                f"{SYSTEM_CAUSE_MARKER}：暂时无法运行验证，因此这次不能合入。"
                "修复改动已保留，恢复后会自动重试。"
            )
        return "验证未通过，请查看未覆盖的检查项。"

    if event_type == "pr.merged":
        merged_by = payload.get("merged_by")
        if merged_by:
            return "改动已合入。"
        return "改动已合入。"

    if event_type == "pr.merge_failed":
        return "这次合入没有成功，改动已保留，可以重试。"

    if event_type == "environment.unavailable":
        return f"{SYSTEM_CAUSE_MARKER}：处理环境暂不可用，改动未丢失，环境恢复后会重新安排。"

    if event_type == "task.failed":
        # 熔断 / 失败：改动保留在沙箱里，可以改派环境续跑
        return "这次处理没有跑完，已产出的改动保留，可以重新安排执行环境后续跑。"

    if event_type == "dependency.degraded":
        return "部分依赖暂时不可用，相关功能可能会延后。"

    if level is AlertLevel.P0:
        return "系统检测到严重异常，需要立即处理。"

    return "工单有新进展，详情请查看工单页。"


def _build_action(event_type: str, payload: dict[str, Any]) -> tuple[str | None, str]:
    """建议动作链接（design §7.3「告警必须带建议动作链接」）。

    链接是**站内相对路径**且只带工单号 —— 不带仓库名、分支名，
    因此即使被无权限者看到链接本身也不泄露内部结构（能否打开由接口的
    权限守卫决定）。
    """
    ticket_id = payload.get("ticket_id")
    if event_type in ("pr.merge_failed",) or str(payload.get("error_code") or "") in P0_ERROR_CODES:
        return (f"/tickets/{ticket_id}" if ticket_id else None), "查看工单"
    if event_type == "ticket.triaged":
        return (f"/tickets/{ticket_id}" if ticket_id else None), "补充信息"
    if event_type in ("ticket.status_changed", "ticket.ready_for_review", "pr.merged"):
        return (f"/tickets/{ticket_id}" if ticket_id else None), "查看工单"
    if event_type == "verification.completed":
        return (f"/tickets/{ticket_id}" if ticket_id else None), "查看验证结论"
    return None, ""


# ---------------------------------------------------------------------------
# 收件人
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Recipient:
    """一个收件人。

    ``principal_id`` 是站内消息收件人；``email`` 是邮件通道收件人。
    ``privileged`` 标记这个人**是否有权看到内部结构**（模块 owner /
    值班人员）—— 用户可见文案对它脱敏，对它不脱敏。
    """

    principal_id: uuid.UUID
    email: str | None = None
    privileged: bool = False


@dataclass(frozen=True)
class NotificationDraft:
    """待投递的一条通知（worker 内部流转用）。"""

    event_id: uuid.UUID
    rule: NotificationRule
    recipients: tuple[Recipient, ...] = field(default_factory=tuple)
    ticket_id: str | None = None
