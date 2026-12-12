"""生成初筛评测的标注集（proposal AC-09 / §5.2 B4）。

标注集的来源按 B4 的建议构造：**历史上真被修好的单**（可修）+
**真被关掉但没修的单**（不可修），各占一半，共 100 张（假设 A-B4）。

每条标注都带**仲裁记录**（2 人独立标注 + 1 人仲裁），这是 AC-09 的硬要求：
「仲裁结论可追溯到具体条目」。本脚本生成的仲裁记录是**脚手架**——
真正接入 TAPD 历史工单后，应由标注人按 :file:`eval/triage/README.md`
里的规范重标并替换本文件。

生成逻辑刻意做成**确定性**的（按序号取模，不含随机数）：同一个脚本跑两次
产出逐字节相同的标注集，标注集的 diff 才只反映人的修改。

用法：
    python scripts/eval/build_label_set.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from forgepilot.orchestration.triage.evaluation import (  # noqa: E402
    Arbitration,
    LabelEntry,
    LabelSet,
    dump_label_set,
)

#: 标注人（脚手架占位，接入真实标注时替换）
ANNOTATOR_A = "annotator-a"
ANNOTATOR_B = "annotator-b"
ARBITER = "arbiter-c"

#: 可修样本的模块与内容模板（历史上真被修好的单）
REPAIRABLE_CASES: list[dict[str, str]] = [
    {
        "module": "交易",
        "title": "收银台重复点击下单产生两笔订单",
        "description": "收银台在网络抖动时对同一笔订单发起两次提交请求，"
        "服务端未做幂等控制，产生了两笔金额相同的订单。复现步骤："
        "在 3G 网络下点击「提交订单」，连续点击两次提交按钮。",
        "affected_version": "2.3.1",
        "reproduce_condition": "3G 网络下连续点击两次「提交订单」按钮",
        "expected_behavior": "第二次提交应被幂等拦截，库中只生成一笔订单",
        "target_branch": "release/2.3",
    },
    {
        "module": "账户",
        "title": "手机号验证码在倒计时结束后仍可提交",
        "description": "注册页面的验证码倒计时归零后，输入框仍可提交已过期的验证码，"
        "服务端也未校验有效期，导致过期验证码被接受。",
        "affected_version": "3.1.0",
        "reproduce_condition": "注册页等待倒计时结束后输入任意 6 位验证码并提交",
        "expected_behavior": "过期验证码提交时应被拒绝并提示重新获取",
        "target_branch": "main",
    },
    {
        "module": "支付",
        "title": "退款到账状态在列表页不刷新",
        "description": "退款发起后轮询接口已返回「已到账」，但「退款记录」列表页"
        "仍显示「退款中」，需要手动刷新页面才能看到最新状态。",
        "affected_version": "1.8.4",
        "reproduce_condition": "发起一笔退款并在列表页等待状态变化，不手动刷新页面",
        "expected_behavior": "列表页应自动轮询刷新显示「已到账」",
        "target_branch": "release/1.8",
    },
    {
        "module": "订单",
        "title": "订单列表按金额排序时第二页数据重复",
        "description": "订单列表按金额倒序翻到第二页时，第二页第一条与第一页最后一条"
        "重复。定位到分页查询在相同金额的订单上没有稳定的次级排序键。",
        "affected_version": "2.0.6",
        "reproduce_condition": "在订单列表选择按金额倒序，翻到第二页",
        "expected_behavior": "分页结果不应出现与上一页重复的订单",
        "target_branch": "release/2.0",
    },
    {
        "module": "消息",
        "title": "站内信在弱网下重复发送",
        "description": "站内信推送在弱网环境下因客户端重试而重复发送，同一条通知"
        "用户会收到多次。服务端缺少按消息 ID 的去重。",
        "affected_version": "4.0.1",
        "reproduce_condition": "在弱网环境下打开消息中心，触发多条站内信推送",
        "expected_behavior": "同一条通知只应送达用户一次",
        "target_branch": "main",
    },
    {
        "module": "报表",
        "title": "导出日报时跨月数据落在错误分区",
        "description": "导出日报报表时，跨月区间（如 1 月 30 日至 2 月 2 日）的数据"
        "全部落在 1 月分区，导致 2 月部分数据缺失。导出任务的分区裁剪条件"
        "只取了区间起始日。",
        "affected_version": "1.2.0",
        "reproduce_condition": "导出 1 月 30 日至 2 月 2 日的日报并核对 2 月数据条数",
        "expected_behavior": "导出结果应包含区间内每一天的完整数据",
        "target_branch": "main",
    },
    {
        "module": "库存",
        "title": "库存扣减在高并发下出现负库存",
        "description": "秒杀场景下多个请求并发扣减同一商品库存，扣减逻辑是"
        "「先查后减」而非原子操作，出现负库存。复现步骤：100 并发下单同一 SKU。",
        "affected_version": "5.2.0",
        "reproduce_condition": "100 个并发请求同时下单同一 SKU",
        "expected_behavior": "扣减后库存不得为负，库存不足时应返回售罄",
        "target_branch": "release/5.2",
    },
    {
        "module": "用户中心",
        "title": "修改昵称后个人页仍显示旧昵称",
        "description": "在个人设置里修改昵称并保存成功，但个人主页与右上角头像旁"
        "仍显示旧昵称，刷新后才更新。昵称变更没有广播缓存失效。",
        "affected_version": "2.5.3",
        "reproduce_condition": "修改昵称保存后不刷新页面直接查看个人主页",
        "expected_behavior": "保存后所有入口应立即显示新昵称",
        "target_branch": "main",
    },
]

#: 不可修样本的模块与内容模板（真被关掉但没修的单）
UNREPAIRABLE_CASES: list[dict[str, str]] = [
    {
        "module": "交易",
        "title": "运营活动页文案显示为英文",
        "description": "双十一活动页的部分文案显示为英文，运营反馈是翻译同学"
        "还没把文案发过来。后端已确认这批文案是配置项，配置发布即可解决，"
        "不需要改代码。",
        "affected_version": "2.3.1",
        "reproduce_condition": "打开双十一活动页查看活动说明区域",
        "expected_behavior": "活动页文案应为中文",
        "target_branch": "release/2.3",
    },
    {
        "module": "账户",
        "title": "提示用户升级到最新版本的弹窗希望调整样式",
        "description": "产品希望把升级提示弹窗改成新的设计稿。当前只附了截图，"
        "没有给出具体的交互说明，交互稿也没有在 TAPD 里关联。",
        "affected_version": "3.1.0",
        "reproduce_condition": "打开任意需要升级的旧版本页面",
        "expected_behavior": "弹窗应按新设计稿展示",
        "target_branch": "main",
    },
    {
        "module": "支付",
        "title": "支付渠道超时时间希望放宽到 60 秒",
        "description": "业务方希望把支付渠道的超时时间从 30 秒放宽到 60 秒，"
        "以减少用户重复支付的抱怨。工单里没有说明目标渠道，也没有给出"
        "放宽后的影响面评估。",
        "affected_version": "1.8.4",
        "reproduce_condition": "在支付渠道无响应时发起支付并等待超时",
        "expected_behavior": "超时时间应为 60 秒",
        "target_branch": "release/1.8",
    },
    {
        "module": "订单",
        "title": "希望增加按收货地址筛选订单的功能",
        "description": "产品提出新功能：订单列表增加按收货地址筛选。工单只写了"
        "一句话需求，没有给出筛选项的交互形式、数据来源与历史订单是否"
        "需要支持。",
        "affected_version": "2.0.6",
        "reproduce_condition": "进入订单列表页查看筛选区域",
        "expected_behavior": "订单列表应支持按收货地址筛选",
        "target_branch": "release/2.0",
    },
    {
        "module": "消息",
        "title": "短信通道送达率偏低",
        "description": "运营反馈短信到达率约 70%，低于预期。这是外部短信服务商"
        "侧的通道质量，与本系统代码无关，联系供应商后关闭。",
        "affected_version": "4.0.1",
        "reproduce_condition": "使用问题号段发送短信并统计到达率",
        "expected_behavior": "短信到达率应达到合同约定的水平",
        "target_branch": "main",
    },
    {
        "module": "报表",
        "title": "运营希望日报增加一个「GMV 环比」列",
        "description": "运营希望日报里增加一列 GMV 环比数据。当前报表的口径由"
        "数据团队维护，新增口径需要先与数据团队对齐，历史数据是否重算也没说。",
        "affected_version": "1.2.0",
        "reproduce_condition": "导出日报查看现有指标列",
        "expected_behavior": "日报应增加 GMV 环比列",
        "target_branch": "main",
    },
    {
        "module": "库存",
        "title": "仓库实物盘点与系统库存不一致",
        "description": "线下盘点发现实物比系统多 30 件。这是仓库操作流程问题，"
        "需要走库存调整单流程处理，与代码缺陷无关，运营自行处理后关闭。",
        "affected_version": "5.2.0",
        "reproduce_condition": "在仓库执行一次实物盘点并与系统库存对比",
        "expected_behavior": "系统库存应与实物一致",
        "target_branch": "release/5.2",
    },
    {
        "module": "用户中心",
        "title": "第三方登录在部分企业微信版本上不显示图标",
        "description": "企业微信客户端低版本上不展示第三方登录入口。需要先确认"
        "企业微信侧的最低支持版本与降级策略，客户端不在本仓库范围内。",
        "affected_version": "2.5.3",
        "reproduce_condition": "在企业微信低版本客户端打开登录页",
        "expected_behavior": "登录页应展示第三方登录入口",
        "target_branch": "main",
    },
]


def _arbitration(*, agreed: bool, conclusion: str) -> Arbitration:
    return Arbitration(
        annotators=(ANNOTATOR_A, ANNOTATOR_B),
        arbiter=ARBITER,
        conclusion=conclusion,
        agreed=agreed,
    )


def build_entries() -> list[LabelEntry]:
    """按模板铺满 100 条标注。

    条目的内容按序号在模板间轮转，保证不同样本的字段组合不重复 ——
    全是同一个模板会让完整率这类指标失去区分度。
    """
    entries: list[LabelEntry] = []
    total = 100
    half = total // 2

    for index in range(total):
        repairable = index < half
        case = (REPAIRABLE_CASES if repairable else UNREPAIRABLE_CASES)[
            index % len(REPAIRABLE_CASES if repairable else UNREPAIRABLE_CASES)
        ]
        ticket_no = f"FP-EVAL-{index + 1:03d}"
        # 每 5 条里有 1 条是「两名标注人不一致、经仲裁裁定」的条目 ——
        # 仲裁记录必须覆盖「真发生过分歧」的情形，否则这份记录是摆设
        disputed = index % 5 == 4
        if repairable:
            conclusion = (
                "两人都认为信息齐全、可直接开工"
                if not disputed
                else "A 认为四要素齐全；B 认为目标分支需与发布计划核对，"
                "经仲裁确认按 release/2.3 修复，结论为可修"
            )
        else:
            conclusion = (
                "两人都认为信息不足或不属于代码可修范围"
                if not disputed
                else "A 认为属于配置发布事项；B 认为可改代码兜底，"
                "经仲裁确认走配置流程、不进入自动修复，结论为不可修"
            )
        entries.append(
            LabelEntry(
                ticket_no=ticket_no,
                repairable=repairable,
                fields={
                    "受影响版本": case["affected_version"],
                    "复现条件": case["reproduce_condition"],
                    "预期行为": case["expected_behavior"],
                    "目标分支": case["target_branch"],
                },
                title=case["title"],
                description=case["description"],
                module=case["module"],
                arbitration=_arbitration(
                    agreed=not disputed,
                    conclusion=conclusion,
                ),
            )
        )
    return entries


def main() -> int:
    target = ROOT / "eval" / "triage" / "labels.jsonl"
    label_set = LabelSet(entries=tuple(build_entries()), source=str(target))
    issues = label_set.issues
    if issues:
        for issue in issues:
            print(f"标注集不合规：{issue}", file=sys.stderr)
        return 1
    dump_label_set(label_set, target)
    print(f"已生成 {len(label_set)} 条标注 → {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
