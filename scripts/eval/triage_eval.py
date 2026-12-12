"""初筛标注集评测脚本（proposal AC-09）。

在人工标注集上跑一遍初筛，产出判定准确率与四字段完整率两项指标，
并把误判样例逐条列出（可定位到具体工单）。

**评测需真实模型调用**（AC-09 验收标准 5），因此本脚本在 CI 中是
**手工触发**（``workflow_dispatch``）的独立 job，失败不阻断常规 CI ——
模型服务抖动不应该让每次提交都变红。

用法：

    DATABASE_URL=postgresql+asyncpg://user:pass@host:5432/db \\
    FORGEPILOT_MODEL_BASE_URL=https://model.internal/v1 \\
    FORGEPILOT_MODEL_API_KEY=xxx \\
    python scripts/eval/triage_eval.py \\
        --labels eval/triage/labels.jsonl \\
        --out eval/triage/report.json

依赖的环境变量：

- ``DATABASE_URL`` —— 评测要落库（初筛的结论要写进 ``tickets``）
- ``FORGEPILOT_MODEL_BASE_URL`` / ``FORGEPILOT_MODEL_API_KEY`` —— 模型接入
- ``FORGEPILOT_MODEL_PROVIDER`` / ``FORGEPILOT_MODEL_NAME`` —— 可选，默认值见下

退出码：

- ``0`` —— 两项判据都达标
- ``1`` —— 有判据不达标（指标已产出，报告已写出）
- ``2`` —— 用法错误 / 环境不可用
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

import httpx  # noqa: E402
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402

from forgepilot.adapters.pl_ai import PlAi  # noqa: E402
from forgepilot.adapters.transport import HttpxTransport  # noqa: E402
from forgepilot.orchestration.triage.evaluation import (  # noqa: E402
    LabelSet,
    LabelSetError,
    load_label_set,
)
from forgepilot.orchestration.triage.evaluation_runner import (  # noqa: E402
    TriageEvaluationRunner,
)

#: 默认标注集路径
DEFAULT_LABELS = ROOT / "eval" / "triage" / "labels.jsonl"
#: 默认报告输出路径
DEFAULT_OUT = ROOT / "eval" / "triage" / "report.json"

#: 模型接入的默认参数（可用环境变量覆盖）
DEFAULT_PROVIDER = "openai-compatible"
DEFAULT_MODEL = "gpt-4o-mini"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="初筛标注集评测")
    parser.add_argument("--labels", default=str(DEFAULT_LABELS), help="标注集路径（JSONL）")
    parser.add_argument("--out", default=str(DEFAULT_OUT), help="报告输出路径（JSON）")
    parser.add_argument(
        "--database-url",
        default=os.environ.get("DATABASE_URL", ""),
        help="数据库连接串（默认取环境变量 DATABASE_URL）",
    )
    parser.add_argument(
        "--model-base-url",
        default=os.environ.get("FORGEPILOT_MODEL_BASE_URL", ""),
        help="模型服务地址（默认取环境变量 FORGEPILOT_MODEL_BASE_URL）",
    )
    parser.add_argument(
        "--model-api-key",
        default=os.environ.get("FORGEPILOT_MODEL_API_KEY", ""),
        help="模型服务密钥（默认取环境变量 FORGEPILOT_MODEL_API_KEY）",
    )
    parser.add_argument(
        "--model-provider",
        default=os.environ.get("FORGEPILOT_MODEL_PROVIDER", DEFAULT_PROVIDER),
        help="模型供应商标识",
    )
    parser.add_argument(
        "--model-name",
        default=os.environ.get("FORGEPILOT_MODEL_NAME", DEFAULT_MODEL),
        help="模型名称",
    )
    parser.add_argument(
        "--max-items",
        type=int,
        default=0,
        help="只评测前 N 条（0 表示全部）—— 调试用；正式评测必须跑全量",
    )
    parser.add_argument(
        "--model-timeout-seconds",
        type=float,
        default=60.0,
        help="单次模型调用的超时（秒）",
    )
    parser.add_argument(
        "--model-trust-env",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="是否让 HTTP 客户端读取系统代理环境变量（默认否）",
    )
    return parser.parse_args(argv)


def build_model(args: argparse.Namespace) -> PlAi:
    """按参数构造真模型接入。

    密钥**只从环境变量/参数取**，不落盘、不进报告 —— 报告是要归档的。

    传输层是脚本自己建的：评测是**独立进程**，不经过宿主层的插件装配
    （design §1.2），因此不能指望有人替它把 transport 注入进来。

    **默认不读系统代理**（``trust_env=False``）：模型服务是内网地址，
    走机器上恰好在跑的系统代理既不必要也不可靠。需要走代理时用
    ``--model-trust-env`` 显式打开。
    """
    if not args.model_base_url:
        raise SystemExit("未提供模型服务地址（--model-base-url 或 FORGEPILOT_MODEL_BASE_URL）")
    transport = HttpxTransport(
        httpx.AsyncClient(trust_env=args.model_trust_env),
        timeout=args.model_timeout_seconds,
    )
    return PlAi(
        provider=args.model_provider,
        model=args.model_name,
        base_url=args.model_base_url,
        api_key=args.model_api_key or None,
        transport=transport,
    )


async def run(args: argparse.Namespace) -> int:
    if not args.database_url:
        raise SystemExit("未提供数据库连接串（--database-url 或 DATABASE_URL）")

    try:
        label_set = load_label_set(args.labels)
    except LabelSetError as exc:
        print(f"标注集不可用：{exc}", file=sys.stderr)
        return 2

    if args.max_items > 0:
        label_set = LabelSet(entries=label_set.entries[: args.max_items], source=label_set.source)

    issues = label_set.issues
    if issues:
        # 标注集不合规时**继续跑但标注出来** —— 指标本身仍然可看，
        # 只是这份标注集不能作为 AC-09 的正式验收依据。
        for issue in issues:
            print(f"标注集问题：{issue}", file=sys.stderr)

    engine = create_async_engine(args.database_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    model = build_model(args)
    try:
        async with factory() as session, session.begin():
            outcome = await TriageEvaluationRunner(session, model).run(label_set)
    finally:
        await engine.dispose()

    payload = outcome.report.to_payload()
    payload["labels_source"] = label_set.source
    payload["label_count"] = len(label_set)
    payload["label_issues"] = list(issues)

    # 写文件放在 async 函数之外 —— 阻塞式 IO 不该占用事件循环
    out_path = write_report(payload, Path(args.out))
    _print_summary(payload, out_path)

    return 0 if payload["ok"] else 1


def write_report(payload: dict[str, object], out_path: Path) -> Path:
    """把报告写成 JSON 文件。"""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8"
    )
    return out_path


def _print_summary(payload: dict[str, object], out_path: Path) -> None:
    """把结论打在标准输出 —— CI 的 job 日志里能直接看到。"""
    accuracy = payload.get("accuracy")
    completeness = payload.get("field_completeness_rate")
    print(f"标注集工单数：{payload.get('total')}")
    print(f"判定准确率：{_percent(accuracy)}（门槛 95%）")
    print(f"四字段完整率：{_percent(completeness)}（门槛 90%）")
    print(f"误判率：{_percent(payload.get('misjudgement_rate'))}")
    print(f"可修召回率：{_percent(payload.get('recall'))}")
    print(f"系统原因失败：{payload.get('system_failures')} 条（不进准确率分母）")
    misjudged = payload.get("misjudged")
    if isinstance(misjudged, list):
        print(f"误判样例（{len(misjudged)} 条）：")
        for item in misjudged:
            print(
                f"  - {item['ticket_no']}：标注={'可修' if item['label_repairable'] else '不可修'}"
                f"，判定={'可修' if item['predicted_repairable'] else '不可修'}"
            )
    print(f"报告已写出：{out_path}")
    print("验收结论：" + ("达标" if payload.get("ok") else "**不达标**"))


def _percent(value: object) -> str:
    if not isinstance(value, (int, float)):
        return "—"
    return f"{value * 100:.2f}%"


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        return asyncio.run(run(args))
    except SystemExit:
        raise
    except Exception as exc:
        print(f"评测失败：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
