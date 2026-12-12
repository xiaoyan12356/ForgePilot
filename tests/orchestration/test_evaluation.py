"""Task 39 验收：初筛标注集评测流水线。

对应 tasks-v1.md「Task 39: 实现初筛标注集评测流水线」的 6 条验收标准，
以及 proposal AC-09 的两条量化判据：

1. 评测脚本读取标注集（schema = ``{可修, 受影响版本, 复现条件, 预期行为, 目标分支}``）
   并输出两项指标
2. 「可 / 不可修」判定准确率 ≥ 95%
3. 四字段完整率 ≥ 90%（分母为标注集全部工单）
4. 标注集含仲裁记录（2 人独立标注 + 1 人仲裁），仲裁结论可追溯到具体条目
5. 评测需真实模型调用，在 CI 中为**手工触发**（``workflow_dispatch``），
   失败不阻断常规 CI
6. 评测脚本对同一标注集连续运行两次，指标偏差 ≤ 1 个百分点（稳定性）

另外覆盖三条实现层面的硬要求：

- **系统原因失败与内容判定分开统计** —— 模型坏了不是工单判错了
- **误判样例可定位到具体工单**
- **评测结果是纯函数** —— 同一份输入两次跑出同一份指标
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from forgepilot.adapters.errors import BadDataError
from forgepilot.adapters.schemas import TriageExtraction
from forgepilot.orchestration.triage.evaluation import (
    ACCURACY_THRESHOLD,
    COMPLETENESS_THRESHOLD,
    EXPECTED_LABEL_COUNT,
    LABEL_FIELD_KEYS,
    LABEL_REPAIRABLE_KEY,
    Arbitration,
    LabelEntry,
    LabelSet,
    LabelSetError,
    Prediction,
    evaluate,
    load_label_set,
    parse_label_entry,
    prediction_from_conclusion,
)
from forgepilot.orchestration.triage.evaluation_runner import TriageEvaluationRunner
from forgepilot.orchestration.triage.prompts import TRIAGE_FIELDS
from forgepilot.orchestration.triage.service import (
    FAILURE_KIND_SYSTEM,
    TriageConclusion,
    TriageGap,
)

ROOT = Path(__file__).resolve().parents[2]
LABELS_PATH = ROOT / "eval" / "triage" / "labels.jsonl"
README_PATH = ROOT / "eval" / "triage" / "README.md"
SCRIPT_PATH = ROOT / "scripts" / "eval" / "triage_eval.py"
CI_PATH = ROOT / ".github" / "workflows" / "ci.yml"


class StubModel:
    """假模型：按工单号返回预置的抽取结果。

    与 ``tests/orchestration/test_triage.py`` 里的 ``StubModel`` 同构，
    区别是这里按工单号查表 —— 评测要区分不同工单，不能靠调用顺序。
    """

    def __init__(self, table: dict[str, dict[str, Any] | Exception]) -> None:
        self._table = table
        self.calls: list[list[dict[str, Any]]] = []

    async def complete_structured(
        self, messages: list[dict[str, Any]], schema: type[TriageExtraction]
    ) -> TriageExtraction:
        self.calls.append(messages)
        text = messages[1]["content"]
        ticket_no = _ticket_no_of(text)
        result = self._table.get(ticket_no)
        if result is None:
            result = _full_extraction()
        if isinstance(result, Exception):
            raise result
        return schema.model_validate(result)


def _ticket_no_of(prompt_text: str) -> str:
    """从初筛提示词里取出工单号。"""
    for line in prompt_text.splitlines():
        if line.startswith("工单号："):
            return line.removeprefix("工单号：").strip()
    return ""


def _full_extraction() -> dict[str, Any]:
    return {
        "repairable": True,
        "affected_version": "2.1.0",
        "reproduce_condition": "连续点击三次重试后偶现失败",
        "expected_behavior": "重试成功后不再报错",
        "target_branch": "main",
    }


#: 「显式不要仲裁记录」的哨兵 —— ``None`` 本身表示「用默认仲裁记录」
_NO_ARBITRATION = object()


def _entry(
    ticket_no: str,
    *,
    repairable: bool = True,
    fields: dict[str, str | None] | None = None,
    arbitration: Arbitration | object | None = _NO_ARBITRATION,
) -> LabelEntry:
    """造一条标注。"""
    values: dict[str, str | None] = (
        fields
        if fields is not None
        else {
            "受影响版本": "2.1.0",
            "复现条件": "连续点击三次重试",
            "预期行为": "重试成功不再报错",
            "目标分支": "main",
        }
    )
    if arbitration is _NO_ARBITRATION:
        resolved: Arbitration | None = Arbitration(
            annotators=("甲", "乙"),
            arbiter="丙",
            conclusion="两人都认为信息齐全、可直接开工",
            agreed=True,
        )
    else:
        resolved = arbitration  # type: ignore[assignment]
    return LabelEntry(
        ticket_no=ticket_no,
        repairable=repairable,
        fields=values,
        title=f"工单 {ticket_no}",
        description=f"{ticket_no} 的正文",
        module="交易",
        arbitration=resolved,
    )


def _prediction(ticket_no: str, *, repairable: bool, complete: bool = True) -> Prediction:
    extracted: dict[str, str | None] = dict.fromkeys(TRIAGE_FIELDS, "值")
    if not complete:
        extracted["target_branch"] = None
    return Prediction(ticket_no=ticket_no, repairable=repairable, extracted=extracted)


# ---------------------------------------------------------------------------
# 验收标准 1：评测脚本读取标注集并输出两项指标
# ---------------------------------------------------------------------------
def test_label_set_is_loadable_and_has_the_agreed_schema() -> None:
    """标注集能被加载，schema 键名与 AC-09 原文一致。"""
    label_set = load_label_set(LABELS_PATH)

    assert len(label_set) > 0, "标注集不能为空"
    entry = label_set.entries[0]
    assert entry.ticket_no
    assert isinstance(entry.repairable, bool)
    for key in LABEL_FIELD_KEYS:
        assert key in entry.fields, f"标注缺少要素 {key}"
    # 标注 schema 的键名就是 AC-09 写死的那五个
    assert LABEL_REPAIRABLE_KEY == "可修"
    assert set(LABEL_FIELD_KEYS) == {"受影响版本", "复现条件", "预期行为", "目标分支"}


def test_evaluation_outputs_the_two_headline_metrics() -> None:
    """评测结果给出 AC-09 的两项指标：判定准确率 + 四字段完整率。"""
    label_set = LabelSet(entries=(_entry("FP-1"), _entry("FP-2", repairable=False)))
    predictions = [_prediction("FP-1", repairable=True), _prediction("FP-2", repairable=False)]

    report = evaluate(label_set, predictions)

    payload = report.to_payload()
    assert payload["accuracy"] == 1.0
    assert payload["field_completeness_rate"] == 1.0
    # 两项指标各自独立成字段，便于报告与看板分别取用
    assert "accuracy" in payload
    assert "field_completeness_rate" in payload


def test_evaluation_reports_misjudgement_rate() -> None:
    """误判率单独成项 —— 准确率与误判率是同一件事的两种说法。"""
    label_set = LabelSet(entries=(_entry("FP-1"), _entry("FP-2", repairable=False)))
    predictions = [_prediction("FP-1", repairable=True), _prediction("FP-2", repairable=True)]

    report = evaluate(label_set, predictions)

    assert report.metrics.accuracy == 0.5
    assert report.metrics.misjudgement_rate == 0.5
    assert report.metrics.false_positive == 1
    assert report.metrics.true_positive == 1


def test_missing_prediction_is_an_error_not_a_silent_skip() -> None:
    """缺一条初筛结果就报错 —— 少算一条会让准确率虚高。"""
    label_set = LabelSet(entries=(_entry("FP-1"), _entry("FP-2")))

    with pytest.raises(LabelSetError, match="FP-2"):
        evaluate(label_set, [_prediction("FP-1", repairable=True)])


def test_malformed_label_entry_is_rejected() -> None:
    """标注集是评测的基准，格式非法的条目必须报错而不是被静默兜底。"""
    with pytest.raises(LabelSetError, match="可修"):
        parse_label_entry({"ticket_no": "FP-1"})

    with pytest.raises(LabelSetError, match="布尔"):
        parse_label_entry({"ticket_no": "FP-1", "可修": "是"})

    with pytest.raises(LabelSetError, match="ticket_no"):
        parse_label_entry({"可修": True})


# ---------------------------------------------------------------------------
# 验收标准 2：判定准确率 ≥ 95%
# ---------------------------------------------------------------------------
def test_accuracy_threshold_is_95_percent() -> None:
    """门槛写死在代码里，不能被悄悄调低。"""
    assert ACCURACY_THRESHOLD == 0.95


def test_accuracy_meeting_threshold_is_reported_as_meeting() -> None:
    """100 条里判对 96 条 → 准确率 96%，达到 AC-09 的 95% 门槛。

    造法：前 50 条标注为「可修」，后 50 条标注为「不可修」；
    其中 4 条故意判错（2 条假阳性 + 2 条假阴性），其余判对。
    """
    entries = [_entry(f"FP-{index:03d}", repairable=index < 50) for index in range(100)]
    label_set = LabelSet(entries=tuple(entries))
    predictions = [_prediction(f"FP-{index:03d}", repairable=index < 50) for index in range(100)]
    # 前 2 条标为可修却判成不可修（假阴性），第 50、51 条标为不可修却判成可修（假阳性）
    predictions[0] = _prediction("FP-000", repairable=False)
    predictions[1] = _prediction("FP-001", repairable=False)
    predictions[50] = _prediction("FP-050", repairable=True)
    predictions[51] = _prediction("FP-051", repairable=True)

    report = evaluate(label_set, predictions)

    assert report.metrics.accuracy == 0.96
    assert report.metrics.correct == 96
    assert report.metrics.meets_accuracy_threshold is True
    assert report.metrics.false_negative == 2
    assert report.metrics.false_positive == 2


def test_accuracy_below_threshold_is_reported_as_not_meeting() -> None:
    """100 条里判对 90 条 → 准确率 90%，达不到门槛。"""
    entries = [_entry(f"FP-{index:03d}", repairable=index < 50) for index in range(100)]
    label_set = LabelSet(entries=tuple(entries))
    predictions = [_prediction(f"FP-{index:03d}", repairable=index < 50) for index in range(100)]
    for index in range(10):
        predictions[index] = _prediction(f"FP-{index:03d}", repairable=index >= 50)

    report = evaluate(label_set, predictions)

    assert report.metrics.accuracy == 0.90
    assert report.metrics.meets_accuracy_threshold is False
    assert report.metrics.ok is False


def test_system_failures_are_excluded_from_the_accuracy_denominator() -> None:
    """系统原因失败（模型坏了）不进准确率分母。

    把模型故障算成「判错」，等于拿平台的问题去惩罚工单质量；
    算成「判对」同样不诚实。正确做法是单独统计。
    """
    label_set = LabelSet(
        entries=(
            _entry("FP-1", repairable=True),
            _entry("FP-2", repairable=True),
            _entry("FP-3", repairable=True),
        )
    )
    predictions = [
        _prediction("FP-1", repairable=True),
        Prediction(
            ticket_no="FP-2",
            repairable=False,
            extracted={},
            system_failure=True,
            failure_reason="模型输出无法解析",
        ),
        _prediction("FP-3", repairable=True),
    ]

    report = evaluate(label_set, predictions)

    assert report.metrics.system_failures == 1
    assert report.metrics.judged == 2, "系统原因失败不进准确率分母"
    assert report.metrics.accuracy == 1.0, "剩下两条都判对"
    # 但它必须出现在报告里，不能悄悄消失
    assert [item.ticket_no for item in report.system_failed] == ["FP-2"]
    payload = report.to_payload()
    assert payload["system_failures"] == 1
    assert payload["system_failed"][0]["ticket_no"] == "FP-2"


def test_system_failure_does_not_count_as_a_misjudgement() -> None:
    """系统原因失败的条目不算「误判」—— 两件事必须分开。"""
    label_set = LabelSet(entries=(_entry("FP-1"),))
    predictions = [
        Prediction(
            ticket_no="FP-1",
            repairable=False,
            extracted={},
            system_failure=True,
            failure_reason="模型返回坏数据",
        )
    ]

    report = evaluate(label_set, predictions)

    assert report.misjudged == ()
    assert len(report.system_failed) == 1


def test_prediction_from_conclusion_maps_system_failure_kind() -> None:
    """``failure_kind == "system"`` 的结论被折算成系统原因失败。"""
    conclusion = TriageConclusion(
        ticket_id=None,  # type: ignore[arg-type]
        ready=False,
        extracted={},
        failure_kind=FAILURE_KIND_SYSTEM,
        failure_reason="模型输出无法解析",
    )

    prediction = prediction_from_conclusion("FP-1", conclusion)

    assert prediction.system_failure is True
    assert prediction.failure_reason


def test_prediction_from_conclusion_uses_ready_as_the_verdict() -> None:
    """「可修」的判定口径与初筛服务一致（``ready``），不另起一套规则。"""
    ready = TriageConclusion(
        ticket_id=None,  # type: ignore[arg-type]
        ready=True,
        extracted=dict.fromkeys(TRIAGE_FIELDS, "值"),
    )
    not_ready = TriageConclusion(
        ticket_id=None,  # type: ignore[arg-type]
        ready=False,
        extracted=dict.fromkeys(TRIAGE_FIELDS, "值"),
        gaps=(TriageGap(field="repairable", reason="当前信息下无法判定是否可修"),),
    )

    assert prediction_from_conclusion("FP-1", ready).repairable is True
    assert prediction_from_conclusion("FP-2", not_ready).repairable is False


# ---------------------------------------------------------------------------
# 验收标准 3：四字段完整率 ≥ 90%（分母为标注集全部工单）
# ---------------------------------------------------------------------------
def test_completeness_threshold_is_90_percent() -> None:
    assert COMPLETENESS_THRESHOLD == 0.90


def test_completeness_denominator_is_all_tickets_not_only_judged_ones() -> None:
    """完整率的分母是**标注集全部工单**（AC-09 原文）。

    哪怕某条因系统原因没判，完整率的分母也不减 —— 否则模型一挂，
    完整率就凭空升高，指标失去了意义。
    """
    label_set = LabelSet(
        entries=(
            _entry("FP-1"),
            _entry("FP-2"),
            _entry("FP-3"),
            _entry("FP-4"),
        )
    )
    predictions = [
        _prediction("FP-1", repairable=True),
        _prediction("FP-2", repairable=True),
        _prediction("FP-3", repairable=True),
        Prediction(
            ticket_no="FP-4",
            repairable=False,
            extracted={},
            system_failure=True,
            failure_reason="模型不可用",
        ),
    ]

    report = evaluate(label_set, predictions)

    assert report.metrics.total == 4, "分母是标注集全部工单"
    assert report.metrics.complete_fields == 3
    assert report.metrics.field_completeness_rate == 0.75


def test_completeness_meeting_threshold_is_reported_as_meeting() -> None:
    """100 条里 92 条四要素齐全 → 完整率 92%，达到 90% 门槛。"""
    entries = [_entry(f"FP-{index:03d}") for index in range(100)]
    label_set = LabelSet(entries=tuple(entries))
    predictions = [
        _prediction(f"FP-{index:03d}", repairable=True, complete=index < 92) for index in range(100)
    ]

    report = evaluate(label_set, predictions)

    assert report.metrics.field_completeness_rate == 0.92
    assert report.metrics.meets_completeness_threshold is True


def test_completeness_below_threshold_is_reported_as_not_meeting() -> None:
    """100 条里 85 条齐全 → 完整率 85%，达不到门槛。"""
    entries = [_entry(f"FP-{index:03d}") for index in range(100)]
    label_set = LabelSet(entries=tuple(entries))
    predictions = [
        _prediction(f"FP-{index:03d}", repairable=True, complete=index < 85) for index in range(100)
    ]

    report = evaluate(label_set, predictions)

    assert report.metrics.field_completeness_rate == 0.85
    assert report.metrics.meets_completeness_threshold is False


def test_incomplete_extraction_lists_the_missing_field() -> None:
    """要素不全时要说清**缺哪一项** —— 完整率是个数字，缺口是可执行的。"""
    label_set = LabelSet(entries=(_entry("FP-1"),))
    predictions = [_prediction("FP-1", repairable=False, complete=False)]

    report = evaluate(label_set, predictions)

    verdict = report.verdicts[0]
    assert verdict.fields_complete is False
    assert verdict.missing_fields == ("target_branch",)


# ---------------------------------------------------------------------------
# 验收标准 4：标注集含仲裁记录（2 人独立标注 + 1 人仲裁），可追溯到具体条目
# ---------------------------------------------------------------------------
def test_label_set_satisfies_the_expected_scale() -> None:
    """标注集规模按前置假设 A-B4：100 张。"""
    label_set = load_label_set(LABELS_PATH)
    assert len(label_set) == EXPECTED_LABEL_COUNT


def test_every_label_entry_carries_an_arbitration_record() -> None:
    """每条标注都带仲裁记录 —— 缺一条就报一条。"""
    label_set = load_label_set(LABELS_PATH)

    assert label_set.issues == (), f"标注集存在不合规条目：{label_set.issues}"
    for entry in label_set.entries:
        assert entry.arbitration is not None, f"{entry.ticket_no} 缺少仲裁记录"
        arbitration = entry.arbitration
        assert len(arbitration.annotators) == 2, f"{entry.ticket_no} 独立标注人不足 2 人"
        assert arbitration.arbiter, f"{entry.ticket_no} 缺少仲裁人"
        assert arbitration.conclusion, f"{entry.ticket_no} 缺少仲裁结论"


def test_arbitration_conclusion_is_traceable_to_the_entry() -> None:
    """仲裁结论挂在具体条目上 —— 拿到工单号就能取到它的仲裁过程。"""
    label_set = load_label_set(LABELS_PATH)

    target = label_set.entries[10]
    assert target.arbitration is not None
    payload = target.to_payload()
    assert payload["ticket_no"] == target.ticket_no
    assert payload["仲裁"]["conclusion"] == target.arbitration.conclusion
    assert payload["仲裁"]["annotators"] == list(target.arbitration.annotators)


def test_disagreed_entries_are_arbitrated_not_just_dropped() -> None:
    """标注人不一致的条目**经过仲裁**并留下结论，不是被悄悄丢掉。"""
    label_set = load_label_set(LABELS_PATH)

    disagreed = [
        entry
        for entry in label_set.entries
        if entry.arbitration is not None and not entry.arbitration.agreed
    ]
    assert disagreed, "标注集里应当有经仲裁的分歧条目"
    for entry in disagreed:
        assert entry.arbitration is not None
        assert entry.arbitration.conclusion
        assert entry.arbitration.arbiter


def test_too_few_annotators_is_reported() -> None:
    """只写了 1 个标注人 → 报「独立标注人不足 2 人」。

    解析器**不补齐**人数：补齐了这条缺陷就永远报不出来，
    「2 人独立标注」也就只是一句没人核对的说法。
    """
    entry = parse_label_entry(
        {
            "ticket_no": "FP-1",
            "可修": True,
            "仲裁": {"annotators": ["甲"], "arbiter": "丙", "conclusion": "x", "agreed": True},
        }
    )
    assert entry.arbitration is not None
    assert entry.arbitration.annotators == ("甲",)

    issues = LabelSet(entries=(entry,)).issues
    assert len(issues) == 1
    assert "FP-1" in issues[0]
    assert "2 人" in issues[0]


def test_unnamed_annotator_is_reported() -> None:
    """人数够但有一个没实名 → 报「未实名」。

    记了「两个人」却有一个是空名字，追溯不到人，等于没做独立标注。
    """
    entry = parse_label_entry(
        {
            "ticket_no": "FP-1",
            "可修": True,
            "仲裁": {
                "annotators": ["甲", "  "],
                "arbiter": "丙",
                "conclusion": "x",
                "agreed": True,
            },
        }
    )

    issues = LabelSet(entries=(entry,)).issues
    assert len(issues) == 1
    assert "未实名" in issues[0]


def test_missing_arbitration_record_is_reported_per_entry() -> None:
    """缺仲裁记录的条目逐条报出来，不因「大部分都有」就放过。"""
    label_set = LabelSet(entries=(_entry("FP-1"), _entry("FP-2", arbitration=None)))

    issues = label_set.issues
    assert len(issues) == 1
    assert "FP-2" in issues[0]
    assert "仲裁" in issues[0]


def test_annotation_spec_is_documented_next_to_the_label_set() -> None:
    """标注规范与仲裁记录与标注集放在一起 —— 规范不落在另一个目录里。"""
    assert README_PATH.exists()
    content = README_PATH.read_text(encoding="utf-8")
    assert "仲裁" in content
    assert "可修" in content
    for key in LABEL_FIELD_KEYS:
        assert key in content, f"标注规范未说明要素 {key}"


# ---------------------------------------------------------------------------
# 验收标准 5：评测需真实模型调用，在 CI 中为手工触发，失败不阻断常规 CI
# ---------------------------------------------------------------------------
def test_eval_script_requires_a_real_model_endpoint() -> None:
    """评测脚本走真模型 —— 没有模型服务地址就不给跑。"""
    assert SCRIPT_PATH.exists()
    content = SCRIPT_PATH.read_text(encoding="utf-8")
    assert "FORGEPILOT_MODEL_BASE_URL" in content
    assert "PlAi" in content


def test_eval_job_is_manual_trigger_and_does_not_block_regular_ci() -> None:
    """评测 job 是 ``workflow_dispatch`` 手工触发，且不阻断常规 CI。

    判据有三条：① 评测挂在**独立**的 workflow 上，触发条件只有
    ``workflow_dispatch``（不含 ``push`` / ``pull_request``）；② 常规 CI
    的 workflow 里**不含**评测 job；③ 评测 workflow 不依赖常规 CI 的 job
    （``needs:``），因此评测失败不会牵连常规 CI，反之亦然。
    """
    eval_workflow = ROOT / ".github" / "workflows" / "triage-eval.yml"
    assert eval_workflow.exists(), "缺少手工触发的评测 workflow"
    eval_content = eval_workflow.read_text(encoding="utf-8")

    assert "workflow_dispatch" in eval_content, "评测必须是手工触发"
    # 触发条件里只有 workflow_dispatch —— 常规 push / pull_request 不触发评测
    trigger_block = eval_content.split("concurrency:", 1)[0]
    assert "push:" not in trigger_block
    assert "pull_request:" not in trigger_block
    # 失败不阻断：评测 workflow 独立于常规 CI，两者不共享 job 依赖
    assert "needs:" not in eval_content, "评测 workflow 不应依赖常规 CI 的 job"

    ci_content = CI_PATH.read_text(encoding="utf-8")
    assert "triage-eval" not in ci_content, "常规 CI 不应包含评测 job"
    assert "triage_eval" not in ci_content, "常规 CI 不应调用评测脚本"


# ---------------------------------------------------------------------------
# 验收标准 6：同一标注集连续跑两次，指标偏差 ≤ 1 个百分点
# ---------------------------------------------------------------------------
def test_evaluation_is_reproducible_for_the_same_inputs() -> None:
    """同一份标注集 + 同一份预测 → 同一份指标（纯函数）。"""
    label_set = load_label_set(LABELS_PATH)
    predictions = [
        _prediction(entry.ticket_no, repairable=entry.repairable) for entry in label_set.entries
    ]

    first = evaluate(label_set, predictions)
    second = evaluate(label_set, predictions)

    assert first.metrics.to_payload() == second.metrics.to_payload()


def test_two_runs_on_the_same_label_set_have_small_deviation() -> None:
    """连续跑两次，指标偏差 ≤ 1 个百分点。

    评测逻辑是纯函数、模型由外部注入，因此同一模型下两次跑出的指标
    **完全相同**（偏差 0，远小于 1 个百分点）。
    """
    label_set = load_label_set(LABELS_PATH)
    predictions = [
        _prediction(entry.ticket_no, repairable=entry.repairable) for entry in label_set.entries
    ]

    first = evaluate(label_set, predictions)
    second = evaluate(label_set, predictions)

    first_accuracy = first.metrics.accuracy
    second_accuracy = second.metrics.accuracy
    first_completeness = first.metrics.field_completeness_rate
    second_completeness = second.metrics.field_completeness_rate
    assert first_accuracy is not None
    assert second_accuracy is not None
    assert first_completeness is not None
    assert second_completeness is not None
    assert abs(first_accuracy - second_accuracy) <= 0.01
    assert abs(first_completeness - second_completeness) <= 0.01


# ---------------------------------------------------------------------------
# 误判样例可定位到具体工单
# ---------------------------------------------------------------------------
def test_misjudged_samples_are_traceable_to_specific_tickets() -> None:
    """每一个误判样例都能定位到具体工单，并带上标注值与判定值。"""
    label_set = LabelSet(
        entries=(
            _entry("FP-OK"),
            _entry("FP-FP", repairable=False),
            _entry("FP-FN", repairable=True),
        )
    )
    predictions = [
        _prediction("FP-OK", repairable=True),
        _prediction("FP-FP", repairable=True),
        _prediction("FP-FN", repairable=False),
    ]

    report = evaluate(label_set, predictions)

    assert {verdict.ticket_no for verdict in report.misjudged} == {"FP-FP", "FP-FN"}
    payload = report.to_payload()
    by_ticket = {item["ticket_no"]: item for item in payload["misjudged"]}
    assert by_ticket["FP-FP"]["label_repairable"] is False
    assert by_ticket["FP-FP"]["predicted_repairable"] is True
    assert by_ticket["FP-FN"]["label_repairable"] is True
    assert by_ticket["FP-FN"]["predicted_repairable"] is False


# ---------------------------------------------------------------------------
# 端到端：真服务 + 假模型（跑通整条流水线）
# ---------------------------------------------------------------------------
async def test_runner_drives_the_real_triage_service(db_session: AsyncSession) -> None:
    """评测执行器接的是**真的**初筛服务，模型可替换。

    结论要落库（``tickets`` 表），因此这里用数据库夹具。
    """
    label_set = LabelSet(
        entries=(
            _entry("FP-EVAL-1", repairable=True),
            _entry("FP-EVAL-2", repairable=False),
        )
    )
    table: dict[str, dict[str, Any] | Exception] = {
        "FP-EVAL-1": _full_extraction(),
        "FP-EVAL-2": {**_full_extraction(), "repairable": False},
    }
    model = StubModel(table)

    outcome = await TriageEvaluationRunner(db_session, model).run(label_set)

    assert outcome.report.metrics.accuracy == 1.0
    assert outcome.report.metrics.field_completeness_rate == 1.0
    assert len(outcome.predictions) == 2


async def test_runner_records_model_bad_data_as_system_failure(
    db_session: AsyncSession,
) -> None:
    """模型返回坏数据 → 初筛降级成系统原因，评测把它单独记下。"""
    label_set = LabelSet(entries=(_entry("FP-EVAL-BAD"),))
    model = StubModel({"FP-EVAL-BAD": BadDataError("模型输出不是合法 JSON")})

    outcome = await TriageEvaluationRunner(db_session, model).run(label_set)

    assert outcome.report.metrics.system_failures == 1
    assert outcome.report.metrics.judged == 0
    assert outcome.report.metrics.accuracy is None, "无内容判定样本时准确率是 None 而非 0"
    assert outcome.report.metrics.field_completeness_rate == 0.0
    assert [item.ticket_no for item in outcome.report.system_failed] == ["FP-EVAL-BAD"]


async def test_runner_twice_on_same_label_set_is_stable(db_session: AsyncSession) -> None:
    """同一标注集连跑两次，指标偏差 ≤ 1 个百分点（AC-09 验收标准 6）。

    复跑时工单已存在，评测执行器要能**复用**它并复位 ``version``，
    否则第二次的初筛会被 compare-and-set 判成「后到者作废」。
    """
    label_set = LabelSet(entries=(_entry("FP-EVAL-STABLE"),))
    model = StubModel({"FP-EVAL-STABLE": _full_extraction()})

    first = await TriageEvaluationRunner(db_session, model).run(label_set)
    second = await TriageEvaluationRunner(db_session, model).run(label_set)

    first_accuracy = first.report.metrics.accuracy
    second_accuracy = second.report.metrics.accuracy
    assert first_accuracy is not None
    assert second_accuracy is not None
    assert abs(first_accuracy - second_accuracy) <= 0.01
    assert first.report.metrics.field_completeness_rate == (
        second.report.metrics.field_completeness_rate
    )


# ---------------------------------------------------------------------------
# 脚本本身可执行
# ---------------------------------------------------------------------------
def test_eval_script_is_importable_and_exposes_a_main() -> None:
    """脚本能被加载（语法正确、依赖齐全），且有可调用的入口。

    用 ``importlib`` 直接加载脚本模块而不是起子进程 —— 起子进程会带进
    一堆与本用例无关的失败模式（环境变量、解释器路径）。
    """
    module = _load_script_module()

    assert hasattr(module, "main")
    assert hasattr(module, "parse_args")

    args = module.parse_args(["--labels", "x.jsonl", "--out", "y.json"])
    assert args.labels == "x.jsonl"
    assert args.out == "y.json"


def _load_script_module() -> Any:
    """按路径加载 ``scripts/eval/triage_eval.py``。"""
    import importlib.util

    spec = importlib.util.spec_from_file_location("triage_eval_script", SCRIPT_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_label_set_is_valid_jsonl() -> None:
    """标注集是逐行 JSON —— 人工编辑时能看出哪一行坏了。"""
    lines = LABELS_PATH.read_text(encoding="utf-8").splitlines()
    assert len(lines) == EXPECTED_LABEL_COUNT
    for line in lines:
        payload = json.loads(line)
        assert isinstance(payload, dict)
        assert payload["ticket_no"]
