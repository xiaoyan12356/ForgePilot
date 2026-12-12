"""初筛标注集评测（proposal AC-09 / §5.2 B4 / design §1.4.1）。

评测要回答的问题只有两个：

1. **「可 / 不可修」判定准确率 ≥ 95%**（AC-09 判据①）
2. **四字段完整率 ≥ 90%**（AC-09 判据②，分母 = 标注集**全部**工单）

两条口径上的关键取舍，写在这里以免以后被改错：

**系统原因不进准确率分母。** 初筛的 ``failure_kind == "system"`` 表示
**模型**坏了（EDGE-04 / EDGE-05：限流、返回坏数据），不是这张工单的问题。
把这类样本算成「判错」，等于拿平台故障去惩罚工单质量；反过来把它算成
「判对」同样不诚实。因此系统原因**单独统计**（``system_failures``），
既不进准确率分母也不进召回率分母，但**必须出现在报告里** ——
「评测结果可复现、可查询」意味着这类样本不能悄悄消失。

**四字段完整率的分母是全部工单。** AC-09 原文写死「分母 = 标注集全部工单」，
因此系统原因导致的抽取失败**也计入分母**：模型挂了导致某个字段抽不出来，
四字段就没齐，完整率理应下降。这与准确率的分母口径**故意不同** ——
准确率衡量「判得对不对」，完整率衡量「要素抽得全不全」。

**评测是纯函数。** ``evaluate()`` 只吃标注集与预测结果，不碰数据库、不碰
网络，因此同一份标注集 + 同一份预测 → 同一份指标（可复现）。
模型由调用方**注入**（构造在流水线内部会让「同一模型两次跑出不同指标」
这件事无法排查）。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from forgepilot.orchestration.triage.prompts import TRIAGE_FIELDS
from forgepilot.orchestration.triage.service import FAILURE_KIND_SYSTEM

# --------------------------------------------------------------------------
# 标注 schema（proposal AC-09 原文）
# --------------------------------------------------------------------------
#: 标注集里「可修」这一项的键名。中文键是 AC-09 写死的 schema，脚本与
#: 文档都以它为准，避免「英文字段名 + 中文文档」两套口径。
LABEL_REPAIRABLE_KEY = "可修"

#: 四个要素在标注集里的键名 → 初筛抽取结果的字段名
LABEL_FIELD_KEYS: dict[str, str] = {
    "受影响版本": "affected_version",
    "复现条件": "reproduce_condition",
    "预期行为": "expected_behavior",
    "目标分支": "target_branch",
}

#: 标注集规模基线（proposal §5.2 B4 的假设 A-B4：100 张）
EXPECTED_LABEL_COUNT = 100

#: AC-09 判据①：判定准确率门槛
ACCURACY_THRESHOLD = 0.95

#: AC-09 判据②：四字段完整率门槛
COMPLETENESS_THRESHOLD = 0.90


class LabelSetError(ValueError):
    """标注集格式非法。"""


@dataclass(frozen=True)
class Arbitration:
    """一条标注的仲裁记录。

    AC-09 要求「2 人独立标注 + 1 人仲裁」，且「仲裁结论可追溯到具体条目」。
    因此每条标注都必须带仲裁记录，否则标注集整体判为不合规。
    """

    #: 两名独立标注人。
    #: 类型是变长元组而不是定长二元组 —— 标注集是人手工维护的，
    #: 少写一个人的记录必须在**校验时**被报出来，而不是在类型上被假定不存在。
    annotators: tuple[str, ...]
    #: 仲裁人
    arbiter: str
    #: 仲裁结论（人可读）
    conclusion: str
    #: 两名标注人是否一致；False 时必须经过仲裁
    agreed: bool

    def to_payload(self) -> dict[str, Any]:
        return {
            "annotators": list(self.annotators),
            "arbiter": self.arbiter,
            "conclusion": self.conclusion,
            "agreed": self.agreed,
        }


@dataclass(frozen=True)
class LabelEntry:
    """标注集中的一条。

    ``ticket_no`` 是**工单标识**，评测结果要能定位到具体工单（AC-09 的
    「误判样例可定位」要求）。``snapshot`` 是喂给初筛的工单内容 ——
    标注集自带输入，评测才不依赖线上工单库。
    """

    ticket_no: str
    #: 「可 / 不可修」的标注结论
    repairable: bool
    #: 四个要素的标注值（缺失为 None）
    fields: dict[str, str | None]
    #: 喂给初筛的工单内容
    title: str
    description: str
    module: str = ""
    comments: tuple[str, ...] = ()
    #: 仲裁记录
    arbitration: Arbitration | None = None

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ticket_no": self.ticket_no,
            LABEL_REPAIRABLE_KEY: self.repairable,
            "title": self.title,
            "description": self.description,
            "module": self.module,
        }
        if self.comments:
            payload["comments"] = list(self.comments)
        for key in LABEL_FIELD_KEYS:
            payload[key] = self.fields.get(key)
        if self.arbitration is not None:
            payload["仲裁"] = self.arbitration.to_payload()
        return payload


@dataclass(frozen=True)
class Prediction:
    """一次初筛在一条标注上的结果。

    ``system_failure`` 为 True 表示初筛因**系统原因**失败（模型坏数据、
    限流），此时 ``repairable`` 与 ``extracted`` 都不可信，**不参与准确率
    统计**。
    """

    ticket_no: str
    #: 判定为「可修」为 True，「不可修」为 False
    repairable: bool
    #: 抽取到的四要素
    extracted: dict[str, str | None]
    #: 是否系统原因失败
    system_failure: bool = False
    #: 失败原因（人可读）
    failure_reason: str = ""


@dataclass(frozen=True)
class ItemVerdict:
    """一条标注的评测结论 —— 可定位到具体工单。"""

    ticket_no: str
    #: 标注值
    label_repairable: bool
    #: 预测值
    predicted_repairable: bool
    #: 是否判对
    correct: bool
    #: 四要素是否齐全
    fields_complete: bool
    #: 缺失的要素名
    missing_fields: tuple[str, ...] = ()
    #: 是否系统原因失败
    system_failure: bool = False
    #: 失败原因
    failure_reason: str = ""

    @property
    def is_misjudged(self) -> bool:
        """是否误判（判错且非系统原因）。"""
        return not self.correct and not self.system_failure


@dataclass(frozen=True)
class TriageMetrics:
    """一次评测的指标汇总。

    口径见模块头：**准确率的分母是「有内容判定且非系统原因」的样本**，
    **四字段完整率的分母是标注集全部工单**。
    """

    #: 标注集工单总数（四字段完整率的分母）
    total: int = 0
    #: 参与判定准确率统计的样本数
    judged: int = 0
    #: 判定正确的样本数
    correct: int = 0
    #: 系统原因失败的样本数（**不进准确率分母**）
    system_failures: int = 0
    #: 标注为「可修」的样本数
    label_repairable: int = 0
    #: 判定为「可修」的样本数
    predicted_repairable: int = 0
    #: 真正例：标注可修且判定可修
    true_positive: int = 0
    #: 假正例：标注不可修却判定可修（**假阳性**，误判的一种）
    false_positive: int = 0
    #: 真负例：标注不可修且判定不可修
    true_negative: int = 0
    #: 假负例：标注可修却判定不可修（**假阴性**，误判的一种）
    false_negative: int = 0
    #: 四要素齐全的工单数
    complete_fields: int = 0

    @property
    def accuracy(self) -> float | None:
        """判定准确率。无样本时为 ``None`` ——「无样本」不是「0% 准确」。"""
        if self.judged == 0:
            return None
        return self.correct / self.judged

    @property
    def misjudgement_rate(self) -> float | None:
        """误判率 = 1 − 准确率（只在有内容判定的样本上算）。"""
        rate = self.accuracy
        return None if rate is None else 1.0 - rate

    @property
    def field_completeness_rate(self) -> float | None:
        """四字段完整率。分母是标注集**全部**工单（AC-09 原文）。"""
        if self.total == 0:
            return None
        return self.complete_fields / self.total

    @property
    def recall(self) -> float | None:
        """「可修」的召回率 —— 被判成「不可修」而漏掉的真可修单占比。"""
        if self.label_repairable == 0:
            return None
        return self.true_positive / self.label_repairable

    @property
    def precision(self) -> float | None:
        """「可修」的精确率 —— 判成「可修」的单里确实可修的比例。"""
        if self.predicted_repairable == 0:
            return None
        return self.true_positive / self.predicted_repairable

    @property
    def meets_accuracy_threshold(self) -> bool:
        """是否达到 AC-09 判据①。无样本时**不判失败**（没有可比对的样本）。"""
        rate = self.accuracy
        return True if rate is None else rate >= ACCURACY_THRESHOLD

    @property
    def meets_completeness_threshold(self) -> bool:
        """是否达到 AC-09 判据②。"""
        rate = self.field_completeness_rate
        return True if rate is None else rate >= COMPLETENESS_THRESHOLD

    @property
    def ok(self) -> bool:
        """两项判据是否都达标。"""
        return self.meets_accuracy_threshold and self.meets_completeness_threshold

    def to_payload(self) -> dict[str, Any]:
        """报告载荷（脚本与接口层共用一份口径）。"""
        accuracy = self.accuracy
        completeness = self.field_completeness_rate
        misjudgement = self.misjudgement_rate
        recall = self.recall
        precision = self.precision
        return {
            "total": self.total,
            "judged": self.judged,
            "correct": self.correct,
            "system_failures": self.system_failures,
            "accuracy": accuracy,
            "misjudgement_rate": misjudgement,
            "field_completeness_rate": completeness,
            "recall": recall,
            "precision": precision,
            "true_positive": self.true_positive,
            "false_positive": self.false_positive,
            "true_negative": self.true_negative,
            "false_negative": self.false_negative,
            "complete_fields": self.complete_fields,
            "meets_accuracy_threshold": self.meets_accuracy_threshold,
            "meets_completeness_threshold": self.meets_completeness_threshold,
            "ok": self.ok,
        }


@dataclass(frozen=True)
class TriageEvalReport:
    """一次评测的完整结果。

    ``verdicts`` 逐条给出结论，因此「误判样例可定位到具体工单」有了载体；
    ``metrics`` 给出汇总指标。
    """

    metrics: TriageMetrics
    verdicts: tuple[ItemVerdict, ...] = ()
    #: 标注集不合规的原因（缺仲裁记录等）
    label_issues: tuple[str, ...] = ()

    @property
    def misjudged(self) -> tuple[ItemVerdict, ...]:
        """误判样例 —— 可直接定位到具体工单。"""
        return tuple(verdict for verdict in self.verdicts if verdict.is_misjudged)

    @property
    def system_failed(self) -> tuple[ItemVerdict, ...]:
        """系统原因失败的样例 —— 单独可查，不混进误判。"""
        return tuple(verdict for verdict in self.verdicts if verdict.system_failure)

    def to_payload(self) -> dict[str, Any]:
        payload = self.metrics.to_payload()
        payload["misjudged"] = [
            {
                "ticket_no": verdict.ticket_no,
                "label_repairable": verdict.label_repairable,
                "predicted_repairable": verdict.predicted_repairable,
                "missing_fields": list(verdict.missing_fields),
            }
            for verdict in self.misjudged
        ]
        payload["system_failed"] = [
            {
                "ticket_no": verdict.ticket_no,
                "failure_reason": verdict.failure_reason,
            }
            for verdict in self.system_failed
        ]
        payload["label_issues"] = list(self.label_issues)
        return payload


@dataclass(frozen=True)
class LabelSet:
    """一份标注集。"""

    entries: tuple[LabelEntry, ...] = ()
    #: 来源路径（用于报告里标注「这批数据是从哪来的」）
    source: str = ""

    def __len__(self) -> int:
        return len(self.entries)

    @property
    def issues(self) -> tuple[str, ...]:
        """标注集本身的不合规之处。

        AC-09 要求「2 人独立标注 + 1 人仲裁，仲裁结论可追溯到具体条目」。
        因此**缺仲裁记录的条目逐条报出来** —— 缺一条就报一条，
        不因为「大部分都有」就放过。
        """
        problems: list[str] = []
        seen: set[str] = set()
        for entry in self.entries:
            if entry.ticket_no in seen:
                problems.append(f"{entry.ticket_no}：工单号重复")
            seen.add(entry.ticket_no)
            if entry.arbitration is None:
                problems.append(f"{entry.ticket_no}：缺少仲裁记录")
                continue
            if len(entry.arbitration.annotators) != 2:
                problems.append(f"{entry.ticket_no}：独立标注人不足 2 人")
            elif not all(name.strip() for name in entry.arbitration.annotators):
                # 人数对但有一个是空名字 —— 记了「两个人」但其中一个人没实名，
                # 追溯不到人，等于没做独立标注
                problems.append(f"{entry.ticket_no}：独立标注人未实名")
            if not entry.arbitration.arbiter:
                problems.append(f"{entry.ticket_no}：缺少仲裁人")
            if not entry.arbitration.conclusion:
                problems.append(f"{entry.ticket_no}：缺少仲裁结论")
        return tuple(problems)


# --------------------------------------------------------------------------
# 标注集读写
# --------------------------------------------------------------------------
def parse_label_entry(payload: dict[str, Any]) -> LabelEntry:
    """把一条 JSONL 记录解析成 :class:`LabelEntry`。

    **不做"聪明"的兜底**：字段缺失就报错。标注集是评测的**基准**，基准
    里的静默默认值会让指标悄悄失真 —— 宁可让脚本炸掉，也不要产出一份
    看起来正常、实际口径错了的报告。
    """
    ticket_no = str(payload.get("ticket_no") or "").strip()
    if not ticket_no:
        raise LabelSetError("标注条目缺少 ticket_no")

    if LABEL_REPAIRABLE_KEY not in payload:
        raise LabelSetError(f"{ticket_no}：缺少「{LABEL_REPAIRABLE_KEY}」字段")
    raw_repairable = payload[LABEL_REPAIRABLE_KEY]
    if not isinstance(raw_repairable, bool):
        raise LabelSetError(f"{ticket_no}：「{LABEL_REPAIRABLE_KEY}」必须是布尔值")

    fields: dict[str, str | None] = {}
    for key in LABEL_FIELD_KEYS:
        value = payload.get(key)
        if value is not None and not isinstance(value, str):
            raise LabelSetError(f"{ticket_no}：「{key}」必须是字符串或 null")
        fields[key] = value

    comments_raw = payload.get("comments") or []
    if not isinstance(comments_raw, list) or not all(
        isinstance(item, str) for item in comments_raw
    ):
        raise LabelSetError(f"{ticket_no}：「comments」必须是字符串数组")

    arbitration = _parse_arbitration(payload.get("仲裁"), ticket_no)

    return LabelEntry(
        ticket_no=ticket_no,
        repairable=raw_repairable,
        fields=fields,
        title=str(payload.get("title") or ""),
        description=str(payload.get("description") or ""),
        module=str(payload.get("module") or ""),
        comments=tuple(comments_raw),
        arbitration=arbitration,
    )


def _parse_arbitration(payload: Any, ticket_no: str) -> Arbitration | None:
    """解析仲裁记录；缺失返回 ``None``（由 :attr:`LabelSet.issues` 报错）。"""
    if payload is None:
        return None
    if not isinstance(payload, dict):
        raise LabelSetError(f"{ticket_no}：「仲裁」必须是对象")
    annotators_raw = payload.get("annotators") or []
    if not isinstance(annotators_raw, list) or not all(
        isinstance(item, str) for item in annotators_raw
    ):
        raise LabelSetError(f"{ticket_no}：仲裁记录的 annotators 必须是字符串数组")
    arbiter = str(payload.get("arbiter") or "")
    conclusion = str(payload.get("conclusion") or "")
    agreed = payload.get("agreed")
    if not isinstance(agreed, bool):
        raise LabelSetError(f"{ticket_no}：仲裁记录的 agreed 必须是布尔值")
    return Arbitration(
        # 原样保留标注人个数 —— 补齐成 2 个会让「只标了 1 个人」这类记录
        # 看起来合规，缺陷就永远报不出来
        annotators=tuple(str(name) for name in annotators_raw),
        arbiter=arbiter,
        conclusion=conclusion,
        agreed=agreed,
    )


def load_label_set(path: str | Path) -> LabelSet:
    """从 JSONL 文件加载标注集。

    空行跳过；任何一条格式非法都直接抛 :class:`LabelSetError`。
    """
    file_path = Path(path)
    if not file_path.exists():
        raise LabelSetError(f"标注集不存在：{file_path}")
    entries: list[LabelEntry] = []
    with file_path.open("r", encoding="utf-8") as handle:
        for line_no, line in enumerate(handle, start=1):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                payload = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise LabelSetError(f"{file_path}:{line_no}：不是合法 JSON：{exc}") from exc
            if not isinstance(payload, dict):
                raise LabelSetError(f"{file_path}:{line_no}：每行必须是 JSON 对象")
            try:
                entries.append(parse_label_entry(payload))
            except LabelSetError as exc:
                raise LabelSetError(f"{file_path}:{line_no}：{exc}") from exc
    return LabelSet(entries=tuple(entries), source=str(file_path))


def dump_label_set(label_set: LabelSet, path: str | Path) -> None:
    """把标注集写回 JSONL（保持一行一条、键序稳定，便于 diff）。"""
    file_path = Path(path)
    file_path.parent.mkdir(parents=True, exist_ok=True)
    with file_path.open("w", encoding="utf-8") as handle:
        for entry in label_set.entries:
            handle.write(json.dumps(entry.to_payload(), ensure_ascii=False, sort_keys=True))
            handle.write("\n")


# --------------------------------------------------------------------------
# 评测
# --------------------------------------------------------------------------
def evaluate(label_set: LabelSet, predictions: list[Prediction]) -> TriageEvalReport:
    """在标注集上跑一次评测。

    纯函数：不碰数据库、不调模型。同一份标注集 + 同一份预测 → 同一份指标。

    口径：

    - **判定准确率**的分母是「有内容判定且非系统原因」的样本数
    - **四字段完整率**的分母是**标注集全部工单**
    - 系统原因失败的样本单独统计，不进准确率分母
    """
    by_ticket = {prediction.ticket_no: prediction for prediction in predictions}
    verdicts: list[ItemVerdict] = []
    judged = 0
    correct = 0
    system_failures = 0
    label_repairable = 0
    predicted_repairable = 0
    true_positive = 0
    false_positive = 0
    true_negative = 0
    false_negative = 0
    complete_fields = 0

    for entry in label_set.entries:
        prediction = by_ticket.get(entry.ticket_no)
        if prediction is None:
            raise LabelSetError(f"{entry.ticket_no}：缺少初筛结果，无法评测")

        missing = _missing_fields(prediction.extracted)
        fields_complete = not missing and not prediction.system_failure

        if prediction.system_failure:
            # 系统原因：模型坏了，不是这张单判错了。
            # 准确率不计入，但**完整率计入分母**（AC-09 原文）——
            # 要素没抽出来就是没抽出来，模型故障不该让完整率虚高。
            system_failures += 1
            verdicts.append(
                ItemVerdict(
                    ticket_no=entry.ticket_no,
                    label_repairable=entry.repairable,
                    predicted_repairable=False,
                    correct=False,
                    fields_complete=False,
                    missing_fields=missing,
                    system_failure=True,
                    failure_reason=prediction.failure_reason,
                )
            )
            continue

        is_correct = prediction.repairable == entry.repairable
        judged += 1
        if is_correct:
            correct += 1
        if entry.repairable:
            label_repairable += 1
        if prediction.repairable:
            predicted_repairable += 1
        if entry.repairable and prediction.repairable:
            true_positive += 1
        elif not entry.repairable and prediction.repairable:
            false_positive += 1
        elif not entry.repairable and not prediction.repairable:
            true_negative += 1
        else:
            false_negative += 1
        if fields_complete:
            complete_fields += 1

        verdicts.append(
            ItemVerdict(
                ticket_no=entry.ticket_no,
                label_repairable=entry.repairable,
                predicted_repairable=prediction.repairable,
                correct=is_correct,
                fields_complete=fields_complete,
                missing_fields=missing,
            )
        )

    metrics = TriageMetrics(
        total=len(label_set.entries),
        judged=judged,
        correct=correct,
        system_failures=system_failures,
        label_repairable=label_repairable,
        predicted_repairable=predicted_repairable,
        true_positive=true_positive,
        false_positive=false_positive,
        true_negative=true_negative,
        false_negative=false_negative,
        complete_fields=complete_fields,
    )
    return TriageEvalReport(
        metrics=metrics, verdicts=tuple(verdicts), label_issues=label_set.issues
    )


def _missing_fields(extracted: dict[str, str | None]) -> tuple[str, ...]:
    """抽取结果里缺失的要素（按 :data:`TRIAGE_FIELDS` 的固定顺序）。"""
    missing: list[str] = []
    for field_name in TRIAGE_FIELDS:
        value = extracted.get(field_name)
        if value is None or not str(value).strip():
            missing.append(field_name)
    return tuple(missing)


def prediction_from_conclusion(
    ticket_no: str,
    conclusion: Any,
) -> Prediction:
    """把 :class:`~forgepilot.orchestration.triage.service.TriageConclusion`
    转成评测用的 :class:`Prediction`。

    「可修」的判定口径：**四要素齐全且没有「不可修」缺口**才算可修 ——
    与 :func:`forgepilot.orchestration.triage.service._collect_gaps` 的
    规则一致（信息齐全且 ``repairable`` 为真）。
    """
    failure_kind = getattr(conclusion, "failure_kind", None)
    if failure_kind == FAILURE_KIND_SYSTEM:
        return Prediction(
            ticket_no=ticket_no,
            repairable=False,
            extracted={},
            system_failure=True,
            failure_reason=str(getattr(conclusion, "failure_reason", "") or "系统原因"),
        )
    extracted = dict(getattr(conclusion, "extracted", {}) or {})
    # ``ready`` 是「四要素齐全且模型认为可修」的等价表述：初筛里
    # ``ready = not gaps``，而缺口既包含要素缺失也包含「repairable 为假」。
    # 因此这里直接用 ``ready``，不重新推导一套判定规则 —— 两处口径一旦
    # 分叉，评测指标和线上行为就对不上了。
    repairable = bool(getattr(conclusion, "ready", False))
    return Prediction(ticket_no=ticket_no, repairable=repairable, extracted=extracted)


__all__ = [
    "ACCURACY_THRESHOLD",
    "COMPLETENESS_THRESHOLD",
    "EXPECTED_LABEL_COUNT",
    "LABEL_FIELD_KEYS",
    "LABEL_REPAIRABLE_KEY",
    "Arbitration",
    "ItemVerdict",
    "LabelEntry",
    "LabelSet",
    "LabelSetError",
    "Prediction",
    "TriageEvalReport",
    "TriageMetrics",
    "dump_label_set",
    "evaluate",
    "load_label_set",
    "parse_label_entry",
    "prediction_from_conclusion",
]
