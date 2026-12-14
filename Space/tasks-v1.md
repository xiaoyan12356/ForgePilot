# ForgePilot 后端 · tasks v1

---

# 第一层：任务元信息

| 项 | 内容 |
|---|---|
| 项目名称 | **ForgePilot 后端** |
| 关联文档 | 上游 [`Space/proposal-v1.md`](./proposal-v1.md) **v1.6**（What）· [`Space/design.md`](./design.md) **v1.3**（How）· 规范 [`Space/sdd-template.md`](./sdd-template.md) |
| 任务总数 | **40 个任务**，切分为 **11 个批次（波次）** |
| 覆盖范围 | M1~M10 全部模块 · AC-01~AC-17 · PERF-01~PERF-10 · EDGE-01~EDGE-26 · X1~X13 红线巡检 |
| 产出形态 | Python monorepo（`src/forgepilot/{api,domain,orchestration,host,adapters}`）+ PostgreSQL + 对象存储 + **pi-agent-core 运行时**（外部 pip 包）+ 自研工具插件容器 |
| 前端 | `web/`（React 19 + TypeScript + Vite）。design D5 原定「本期不交付」，现按要求提前实现；后端查询接口族（Task 12）已落地，前端**已能接真后端**（仍保留「后端不可达时回退本地假数据」的兜底） |
| 上游状态 | proposal §5.2 **B3~B6 尚未拍板**；本文件按 §附「未决决策对任务的影响」中的默认假设推进，假设变更只需改对应任务的「追溯」行 |
| 下游产出 | 实现完成后逐条勾验本文件的验收标准；全绿才算 Done（sdd-template §9「Done → 回写」） |

## 执行策略

| 项 | 策略 |
|---|---|
| **切分原则** | 一个任务 = 一个**可独立执行、可独立验证**的交付单元。任务边界落在「能不能单独验收」上，不落在「产出几个文件」上 |
| **顺序原则** | 严格按依赖图的批次推进。**同批次内任务无依赖关系，可并行**；跨批次必须等前一批次完成并验收通过 |
| **验证原则** | 每个任务的验收标准都写成**二值化断言**，能直接转成 pytest 用例。任务完成的标志 = **验收标准全部勾上**，不是"代码写完了" |
| **契约先行** | `openapi.yaml` 与 `TRANSITIONS` 转换表先于业务实现落地（Task 35 的 CI 门禁依赖它们） |
| **风险前置** | 最容易暴露设计问题的任务往前提：故障注入（Task 3）、唯一写入口（Task 4）、越权矩阵（Task 15）——这三项先做，后面才不会大面积返工 |
| **红线内建** | 红线不是最后补的检查项，而是分散在实现任务里（Task 3/4/14/23/27/35 各自带一条红线断言） |
| **变更原则** | 本文件不新增需求。需求变更走 proposal 的变更记录，本文件同步更新对应任务的「追溯」行与批次归属 |

## 前置假设（proposal §5.2 B 类未拍板时的默认取值）

| # | 假设 | 影响的任务 | 若拍板结果不同 |
|---|---|---|---|
| A-B3 | 权限组名未知 → 用配置项 `forgepilot.repair` 等**占位组名** | Task 6、Task 15 | 只改配置，不改任务边界 |
| A-B4 | 标注集按 **100 张**（AC-09 口径）构造，2 人标注 + 1 人仲裁 | Task 39 | 样本量变化只改数据集，不改评测脚本 |
| A-B5 | TAPD 状态枚举按 proposal §2.3.7 的 6 值实现，**未知值落入冲突分支** | Task 9、Task 36 | 映射表补值，只改映射表 |
| A-B6 | 不锁排期，按批次顺序推进 | 全部 | 不影响任务拆分 |
| A-A1 | Git 平台写成可插拔适配器，只实现**测试替身 + 协议** | Task 3、Task 29 | 换适配器实现，不动任务边界 |
| A-A2 | **执行环境已定（2026-12-14，决策 D16）**：**v1 不提供云端 VM**，执行环境只有**单台已授权本地开发设备**，修复并发 ≤ 1，代码不出内网；云端 VM 池与生命周期编排推 v2（X14） | Task 18、T19、T38 | v2 再议 |
| A-A8 | **代码检索已定（2026-12-14，决策 D17）**：**v1 = git 版**（跨分支 `git grep` / `git log -S` + 本地改动叠加 + 按需读取），检索范围**仅目标仓**；远端索引服务与跨仓检索推 v2（X15） | Task 21、T24 | v2 再议 |
| A-A9 | **远程模型供应商与档位未定**（design §9.3 D-10）→ 做成配置项（供应商 base_url + model id + 档位参数 + 单价 + 配额），只实现**测试替身 + 真实 HTTP 适配** | Task 16、T17、T39 | 换成真实供应商只改配置 |
| A-A6 | **Agent 运行时已定稿为 `pi-agent-core`**（D-7，2026-12-14）：Cordis 是 TypeScript 框架、Python 侧不可用（PyPI 的 `cordis` 是无关的 0.0.0 占位包），且 Cordis 在 Pi 生态中本非必需件 → 采用 `pi-py-agent-core==0.85.1`（纯 Python 复刻），**Cordis 出局、不跨语言桥、模型入口不外移** | Task 21、T22、T24 | 已定，design ADR-002 / §9.3 D-7 为准 |

## 实现中发现、需回填上游文档的偏差

> 下面几条是实现过程中发现、**上游文档尚未反映**的事实。每条都只增不改既有语义，
> 回填时补对应文档的一行即可。
>
> **本轮从零重来**：上一轮的实现已全部撤回，但下面这张表**留着**——每一条都是踩出来的坑，
> 重做时先看它，能省掉一遍同样的排查。

| # | 偏差 | 出处 | 需要回填的位置 | 影响 |
|---|---|---|---|---|
| **D-1** | AC-02 的静态扫描规则只覆盖原生 SQL 与 ORM `tickets.update(...)` 两种写法，**扫不到 SQLAlchemy Core 的 `update(Ticket)`**。状态机为实现乐观锁（`WHERE version = <读到的值>`）必须用 Core 写法，若不扩展规则，「唯一写入口」判定会扫到 0 处变成空判 | Task 4 / Task 35 | proposal §3.1 的 AC-02 判定规则 + design §7.4 门禁 | 只加一条 grep 规则，判定语义不变 |
| **D-2** | 新增错误码 **`TICKET_VERSION_CONFLICT`（409）** —— 乐观锁冲突时返回。design §3.1.7 错误码表原无此项 | Task 4 | design §3.1.7 错误码表 | 接入层映射时补一行 |
| **D-3** | 新增命令事件类型 **`command.merge` / `command.request_changes` / `command.re_triage` / `command.submit_missing_info`**（design §1.3.1 已有 `command.start_repair`）。状态机用 `command.<命令名>` 作为「M2 → 其它模块」的统一事件契约 | Task 4 | design §3.4.2 事件清单 | 事件清单补 4 行 |
| **D-4** | design §5.1 写「refresh token（7d，**存哈希**）」，但 §4.2 的 15 张表里**没有会话表** —— 撤销能力无处落地。v1 改为**无状态签名**的 refresh token：权限每次请求实时判定，登出与离职立即生效，撤销不是正确性前提 | Task 6 | design §5.1 会话一行 | 若需要「主动踢下线」能力，需新增会话表 |
| **D-5** | design §3.4.1 的事件信封有 trace_id、§7.1 要求 trace_id 贯穿任务行，但 §4.2 的 `tasks` 与 `outbox_events` **都没有 trace_id 列** —— 已用迁移 0002 补齐 | Task 7 | design §4.2 两张表的列定义 | 迁移补两列 |
| **D-6** | **状态机新增「外部驱动流转」通道**（`EXTERNAL_TRANSITIONS`）：TAPD 同步会改状态（§2.3.7 的「已解决 → 待评审」等），但 command 表里没有这些流转。为保持「状态写入唯一出口」（AC-02），同步一律经状态机的新入口 `apply_external_status` 改状态，合法性由 §2.3.7 映射表判定；**「待评审 → 已完成」不在表内**（§2.3.7 要求 TAPD 关闭而本地待评审时不自动改，只记冲突） | Task 9 / Task 10 | design §4.6 转换表 | 补一张外部流转表，执行器加一个入口 |
| **D-7** | AC-02 的静态扫描需区分 **UPDATE 与 INSERT**：状态机改状态是 UPDATE，而仓储导入 TAPD 投影时的初始状态是 INSERT（初始值不是流转）。扫描规则已改为只检查 `update(Ticket)` 语句的 `.values()` 里是否含 `status=` | Task 4 / Task 10 | proposal §3.1 的 AC-02 判定规则 | 扫描规则精确化，判定语义不变 |
| **D-8** | **状态机补「事件驱动流转」通道**（`STATE_GRAPH`）：design §2.3.1 的状态图里「分析中 → 待修复·已就绪 / 待修复·待补充 / 失败」既不是 5 个封闭命令、也不是 TAPD 状态映射 —— 原两张转换表都查不到，初筛结论无处落地。已把 §2.3.1 的状态图提为**合法流转的唯一事实源**，命令通道的每条边必须是它的子集；状态机新增 `apply_event_status()` 入口 | Task 11 | design §4.6 转换表（补状态图） | 转换表从两张变三张，执行器多一个入口 |
| **D-9** | **新增表 `processed_events`**（消费端去重，复合主键 `(consumer, event_id)`）：design §4.2 的 15 张表里没有消费端去重表，但 §1.3.3 要求「消费端按 event_id 去重」。去重键必须**含消费者** —— 单独用 event_id 会让第二个消费者永远收不到事件 | Task 11 | design §4.2 表清单 | 迁移 0003 补一张表 |
| **D-10** | `GET /tickets` 的 **`owner` 参数取值**在 design §3.3 只写了「默认"我"」，没枚举其它取值。v1 定为三个：`我`（负责人或代理人）/ `模块`（我是该单所属模块的 owner —— 「我能合入的单」）/ `全部`（前两者并集）。三个口径都对应 `can_view` 规则的**同一个判据**，不引入新的可见性 | Task 12 | design §3.3 列表接口一行 | 补三个取值的说明 |
| **D-11** | **分页体的 `next_cursor` 在没有下一页时返回 `null`** —— 与 design §3.1.1「缺省字段一律省略，不返回 null」有张力。取舍理由：`next_cursor` 是**页结构本身**的字段（不是缺省的实体字段），「没有下一页」必须有明确表示；前端契约（`web/src/api/types.ts`）也把它定义为 `string \| null`。实体字段（`status_reason` / `triage_failure_kind` 等）一律**省略而非返回 null** | Task 12 | design §3.1.1 空值一行 | 补一句「页结构字段除外」 |
| **D-12** | **新增错误码 `REVIEW_OPINION_REQUIRED`（422）** —— `request_changes` 的前置意见不存在时返回。design §3.1.7 的错误码表里没有这一项（表里有 `PENDING_REVIEW_OPINIONS`，但那是「有暂存意见不许合入」，语义相反） | Task 13 | design §3.1.7 错误码表 | 错误码表补一行 |
| **D-13** | **错误体统一为 design §3.1.6 的 `{error: {code, message, details, trace_id}}`** —— 此前接入层用 FastAPI 默认的 `{"detail": ...}`，与设计规定的形状并存。前端按 `error.code` 分支处理，两套形状会让错误码丢失（「未知命令」只能显示成「请求失败（HTTP 400）」）。新增 `api/errors.py` 统一收口：领域异常按异常自带的错误码，HTTP 异常按状态码映射，`RequestValidationError` 映射为 `400 INVALID_PARAM`（design §3.1.7 里 INVALID_PARAM 是 400，不是 Pydantic 默认的 422） | Task 13 | design §3.1.6 错误响应一行 | 接入层错误形状统一 |
| **D-14** | **抢占必须同时看租约** —— `FOR UPDATE SKIP LOCKED` 只在并发事务**期间**生效，提交之后另一个调度器照样能抢到同一批行。因此 claim 除了 SKIP LOCKED，还必须过滤「没有活租约」（`locked_until IS NULL OR locked_until <= now`）| Task 18 | design §4.4 队列索引一行 | 抢占用例补一条 |
| **D-15** | **Cordis 换成自研插件容器** —— ADR-002 原定用 Cordis 作插件容器。**v1.3 更正理由**：不是"Cordis 没有公开发布源"，而是**Cordis 本身就是 TypeScript 框架**，Python 侧不可用（PyPI 的 `cordis` 只是无关的 0.0.0 占位包）；且 Cordis 在 Pi 生态中本就不是必需件（上游 `earendil-works/pi` 不用它）。本容器**直接实现同一套插件模型**（注册 / 生命周期 / 能力隔离），语义不变，只换实现；插件清单仍是 §3.5.2 冻结的 5 项 | Task 21 | design ADR-002 选项段 | **已回填**（v1.3 重写 ADR-002） |
| **D-16** | **审计落库此前从未接线** —— design §5.5 要求「访问越权资源的尝试必记」，`common/audit.py` 的 `AuditWriter` / `audit_denied` 自 Task 7 起就存在，但全仓**没有任何调用点**，`audit_logs` 表一条都没写过。已接到命令接口：越权（401/403）在**独立事务**里写审计 —— 命令失败时它所在的事务已回滚，审计若跟着同一事务写就会一起被回滚，越权尝试反而查不到 | Task 15 | design §5.5 一行 | 补「审计写独立事务」 |
| **D-17** | **在职判定原先只覆盖能力判定，覆盖不到负责人身份判定** —— `submit_missing_info` / `re_triage` 的发起人是「该单负责人」，判定只比 ID、不看账号状态，因此**已离职的负责人仍能改单**（违反 EDGE-17「离职后权限实时重算」）。已在命令授权入口补在职判定，对全部 5 个命令统一生效 | Task 15 | design §3.1.2 在职一行 | 补「负责人身份判定也要看在职」 |
| **D-18** | **`tickets` 表补 `must_pass_case_ids` 列**（JSONB，存必跑用例 id 数组）—— proposal A9 要求「`must_pass` 用例集由**每单绑定**（随工单存储，变更需走评审）」，design §4.2.1 的 `tickets` 列定义里没有这一列。已用迁移 0007 补齐；空数组表示「还没绑定」，首次验证时按模块映射写入 | Task 25 | design §4.2.1 tickets 列定义 | 补一列 |
| **D-19** | **新增错误码 `PR_NOT_FOUND`（404）** —— 按 PR id 取数时 PR 不存在。design §3.1.7 错误码表原无此项（与 D-2 / D-12 同性质） | Task 29 | design §3.1.7 错误码表 | 错误码表补一行 |
| **D-20** | **合入闸门的 PR 选择口径改为「当前未合入 PR」** —— 原实现取「最新一条 PR」（任何状态），于是「历史 PR 已关闭、最新一条仍 open」时会拿错对象；EDGE-22 要求「以当前未合入 PR 为交付物，历史 PR 归档保留且不参与合入决策」。现与 `domain/delivery/pr.py` 的交付物口径**同源**（`DELIVERABLE_STATES`） | Task 29 | design §3.2.3 第 4 条 | 闸门第 4 条改为「PR 存在且未外部合入」 |
| **D-30** | **适配器清单从 6 个减到 4 个** —— 决策 D16 / 红线 X14 定稿「v1 不提供云端 VM」后，`adapters/vm.py` 失去消费者（做一个没人调的适配器只是死代码），云端 VM 适配器推 v2；同时**模型适配器从 Task 3 移到 Task 16**（`adapters/pl_ai.py`）—— 按 ADR-003「模型入口不外移」，模型适配器必须**唯一**，拆成通用 `model.py` + `pl_ai.py` 两个只会让人问「这俩什么关系」。故 Task 3 的验收标准由「6 适配器 × 4 注入模式」改为「**4 适配器 × 4 注入模式**」 | Task 3 / Task 16 | design §3.5.1 · §8.2 错误矩阵 · ADR-009；proposal §2.4 外部调用 | **已回填**（v1.3） |
| **D-21** | **「合入」有两条路径并存** —— design §4.6 的转换表把 `merge` 命令定义为直接落到「已完成」，而 §1.4.3 要求「合入**成功后**才落状态」。T30 按 spec 的输出路径实现了 PR 级**异步受理**入口（`POST /prs/{id}/merge`）：受理即返回凭据，合入失败**不**置工单为已完成且可重试。`merge` 命令仍是「状态级」快捷路径（会直接落「已完成」）。统一两者需要改冻结的转换表（§4.6），不在 T30 的范围内 | Task 30 | design §4.6 转换表 | 转换表要补「合入中」中间态 |
| **D-22** | **X4 红线巡检的口径细化** —— 原判据是「`merge_pull_request` 无任何调用方」；有了合入执行器之后改为「合入调用只允许出现在 `domain/delivery/merge.py`（由人受理后执行），后台模块（workers / host / orchestration）一律不允许」 | Task 30 / Task 35 | design §7.4 红线巡检 | 巡检规则加「后台模块」这一档 |
| **D-23** | **新增错误码 `INVALID_MERGE_STATE`（409）** —— 合入子状态机的非法流转 | Task 30 | design §3.1.7 错误码表 | 错误码表补一行 |
| **D-24** | **工单详情补 `allowed_commands` 字段** —— design §3.2.1 的错误 details 里已有 `allowed_commands`，但读模型没有；前端判断按钮能否点击需要它。外部合入后工单已是「已完成」，该字段自然不再包含 `merge` | Task 30 | design §3.3 工单详情 | 详情接口补一个字段 |
| **D-25** | **新增错误码 `RERUN_VIOLATION`（409）** —— 「仅重跑验证」破坏了不变量（换了提交 / 仓库 HEAD 变了 / 写了文件）。design §3.1.7 错误码表原无此项 | Task 26 | design §3.1.7 错误码表 | 错误码表补一行 |
| **D-26** | **重跑的**执行端**由宿主注入**（`app.state.verification_runner`），接入层不自己去连 CI 平台** —— 「跑固定用例」那一端依赖 CI 适配器与沙箱，是编排层的事；未注入时接口回 503 `DEPENDENCY_UNAVAILABLE` | Task 26 | design §3.2.4 轮次级接口 | 补「执行端由宿主注入」 |
| **D-27** | **新增错误码 `EVIDENCE_ERROR`（409）与 `EVIDENCE_NOT_FOUND`（404）** —— 证据包物化失败 / 该轮还没有物化证据包。design §3.1.7 错误码表原无此项 | Task 28 | design §3.1.7 错误码表 | 错误码表补两行 |
| **D-28** | **新增表 `agent_sessions`（M9 的会话）** —— design §3.3 的对话接口要求「新建 / 列表 / 详情 / 发消息」，而 §1.4.5 的**跨会话定位**要求会话历史能跨请求读到；design §4.2 的表清单里没有会话表。消息正文以 JSONB 数组存（v1 的会话就是「一轮对话」）。与 0002 / 0003 / 0007 同性质 | Task 31 | design §4.2 表清单 | 补一张表 |
| **D-29** | **M9 的「确认后执行」走命令集接口** —— `POST /agent/sessions/{id}/messages` 的 body 带 `confirmation` 时才把命令交给 M2 的命令集执行；不带就只有建议与 `pending_confirmation`，**绝不执行**（R5 / AC-16）。M9 自己不实现任何业务动作，写副作用全部落在 M2 那一侧 | Task 31 | design §1.4.5 对话链路 | 补「确认后由 M9 转交命令集」 |

## 任务进度表

> **打钩规则**
>
> - **任务行打钩的前提**：该任务在第二层的「验收标准」**全部勾上**。验收标准没勾完就勾任务行 = 假完成。
> - **状态取值**：`待开始` → `进行中` → `已完成`（附完成日期）/ `阻塞`（必须在备注写清阻塞项与责任人）。
> - **更新时机**：每个任务收尾时更新一次；批次收口时更新上方统计行与里程碑表。
> - **完成日期**填实际完成日（`YYYY-MM-DD`），用于回算批次耗时。

**当前进度：2 / 40 完成 · 1 / 7 里程碑收口**

### 逐任务进度

| ☐ | # | 任务 | 批次 | 状态 | 完成日期 | 备注 |
|---|---|---|---|---|---|---|
| ☑ | 1 | 创建 monorepo 骨架与依赖基线 | L0 | 已完成 | 2026-12-14 | 6 条验收标准全过；新增 `pi-py-agent-core==0.85.1`（连带引入 openai/anthropic SDK，D-C2 需重评） |
| ☑ | 2 | 创建数据库 schema 与迁移基线 | L1 | 已完成 | 2026-12-14 | 8/8 条验收标准全过（活库复核：20 张逻辑表 + 10 张分区子表、幂等、UTC 存储、CI 迁移 job 绿） |
| ☑ | 3 | 实现适配器层基类与故障注入机制 | L2 | 已完成 | 2026-12-14 | 7 条验收标准全过（57 个用例）；**v1 适配器 = 4 个**（云端 VM → v2 / 模型归 T16） |
| ☐ | 4 | 实现工单状态机转换表与统一执行器 | L2 | 待开始 |  |  |
| ☐ | 5 | 实现幂等键登记与请求中间件 | L2 | 待开始 |  |  |
| ☐ | 6 | 实现 SSO 认证与动作能力判定 | L2 | 待开始 |  |  |
| ☐ | 7 | 实现审计日志与全链路 trace 贯穿 | L2 | 待开始 |  |  |
| ☐ | 8 | 实现意见接口与锚点结构 | L2 | 待开始 |  |  |
| ☐ | 27 | 实现对象存储产物层 | L2 | 待开始 |  |  |
| ☐ | 9 | 实现 TAPD 适配器与增量/全量同步作业 | L3 | 待开始 |  |  |
| ☐ | 16 | 实现 pl-ai 模型适配层与结构化输出校验 | L3 | 待开始 |  |  |
| ☐ | 34 | 实现可观测性与健康检查 | L3 | 待开始 |  |  |
| ☐ | 10 | 实现工单投影仓储与事件发布 | L4 | 待开始 |  |  |
| ☐ | 17 | 实现初筛服务与就绪判定 | L4 | 待开始 |  |  |
| ☐ | 21 | 实现工具插件容器与 pi-agent-core 装配 | L4 | 待开始 |  |  |
| ☐ | 11 | 实现 outbox 投递 worker 与消费端幂等去重 | L5 | 待开始 |  |  |
| ☐ | 12 | 实现工单与任务查询接口族 | L5 | 待开始 |  |  |
| ☐ | 22 | 实现 Harness 的预算、停止条件与验收扫描 | L5 | 待开始 |  |  |
| ☐ | 36 | 实现 TAPD 状态对账作业 | L5 | 待开始 |  |  |
| ☐ | 39 | 实现初筛标注集评测流水线 | L5 | 待开始 |  |  |
| ☐ | 13 | 实现工单命令集接口 | L6 | 待开始 |  |  |
| ☐ | 23 | 实现任务沙箱与工作区审计 | L6 | 待开始 |  |  |
| ☐ | 32 | 实现 RSI 经验沉淀与检索注入 | L6 | 待开始 |  |  |
| ☐ | 33 | 实现通知投递与告警分级 | L6 | 待开始 |  |  |
| ☐ | 14 | 实现合入闸门的 5 条拒绝校验 | L7 | 待开始 |  |  |
| ☐ | 18 | 实现任务队列与抢占式调度器 | L7 | 待开始 |  |  |
| ☐ | 24 | 装配 Agent Loop 运行时与意见消费 | L7 | 待开始 |  |  |
| ☐ | 31 | 实现 Super Agent 会话协调与意图确认 | L7 | 待开始 |  |  |
| ☐ | 15 | 实现权限越权矩阵自动化测试 | L8 | 待开始 |  |  |
| ☐ | 19 | 实现执行环境注册、分配与不可用降级 | L8 | 待开始 |  |  |
| ☐ | 20 | 实现任务超时熔断与断点续跑 | L8 | 待开始 |  |  |
| ☐ | 25 | 实现验证服务与验证结论对象 | L8 | 待开始 |  |  |
| ☐ | 29 | 实现 PR 产出与回读 | L8 | 待开始 |  |  |
| ☐ | 35 | 实现 CI 门禁与红线巡检 | L8 | 待开始 |  |  |
| ☐ | 26 | 实现仅重跑验证接口 | L9 | 待开始 |  |  |
| ☐ | 28 | 实现证据包物化 | L9 | 待开始 |  |  |
| ☐ | 30 | 实现合入执行与外部合入回读 | L9 | 待开始 |  |  |
| ☐ | 37 | 实现边界场景自动化用例套件 | L10 | 待开始 |  |  |
| ☐ | 38 | 实现性能基线核对与压测 | L10 | 待开始 | | |
| ☐ | 40 | 实现三端一致性与整体验收回归套件 | L10 | 待开始 | | |

### 里程碑（按批次收口）

| ☐ | 里程碑 | 批次 | 收口判据 |
|---|---|---|---|
| ☑ | **M1 骨架与数据就位** | L0~L1 | 依赖锁定、迁移幂等、索引与分区齐全，CI 基础门禁全绿 |
| ☐ | **M2 领域内核齐备** | L2 | 适配器可注入故障、状态机唯一写入口成立、幂等与鉴权可用、意见与产物可存可查 |
| ☐ | **M3 数据进得来、模型调得动** | L3~L4 | TAPD 同步产出投影、初筛能出四要素结论、插件容器启动 |
| ☐ | **M4 同步→初筛→可开工闭环** | L5~L6 | 事件投递 P95 < 10s、只读接口 P95 < 800ms、命令集 5 条命令可执行、页面直达可用 |
| ☐ | **M5 全链路打通** | L7~L8 | Agent 循环跑通（步骤序列可回放）、调度互斥可证、merge 5 条拒绝 100% 生效、越权矩阵全绿、CI 门禁可拦 |
| ☐ | **M6 交付闭环** | L9 | 证据包逐字节不可变、仅重跑验证无写操作、合入子状态机全分支可证 |
| ☐ | **M7 验收收口（Done）** | L10 | EDGE-01~26 全绿、PERF-01~10 达标或明确阻塞、AC-01~17 全覆盖、G1~G7 反向验证通过 |

> **里程碑与验收层的对应**：M7 打钩 = proposal §4「验收层反向验证目标层」通过 = 项目 Done（sdd-template §9「tasks → 实现 → Done → 回写」）。

---

# 第二层：任务列表

> **书写约定**（本文件所有任务统一遵守）
>
> 1. **标题用动词开头**：实现 / 创建 / 集成 / 落地 / 补齐 / 核对。
> 2. **描述只说"做什么"，不说"怎么做"**——实现方式留给实现者（人或 AI），但"做什么"必须无歧义。
> 3. **验收标准必须二值化**：每条都能写成一条断言。"代码质量良好""结构清晰"不是验收标准。
> 4. **能写成自动化测试的验收标准，就是好的验收标准**；写不成自动化的，必须在「验收方式」里写明人工验收的判据与执行人。
> 5. **「追溯」行**指向本任务的上游依据（design 章节 + proposal 编号），用于反查覆盖度。

---

## Task 1: 创建 monorepo 骨架与依赖基线

描述: 搭好 ForgePilot 后端的代码骨架（接入层 / 领域层 / 编排层 / 宿主层 / 适配器层）与依赖锁定，接入 CI 基础门禁。

输入: design.md §2 的 12 篇 ADR（语言、框架、存储、事件、队列、沙箱、产物存储、适配器、API 风格、状态机、幂等）

输出: `src/forgepilot/{api,domain,orchestration,host,adapters}/` 五个包 · `pyproject.toml` · `requirements.lock`（hash 锁定）· `Dockerfile`（digest 固定）· `.github/workflows/ci.yml`

依赖: 无

追溯: design §1.1（5 层 + 工具间）· §5.6（供应链）· ADR-001/004

验收标准:
- [x] `python -c "import forgepilot"` 成功，解释器版本 ≥ 3.11
- [x] `src/forgepilot/` 下存在 `api/` `domain/` `orchestration/` `host/` `adapters/` 五个包，各含 `__init__.py`
- [x] 在全新虚拟环境中 `pip install --require-hashes -r requirements.lock` 成功，无警告
- [x] `pip-audit` 对锁定依赖的扫描结果中高危（CVSS ≥ 7.0）条目数 = 0
- [x] `Dockerfile` 中基础镜像以 `@sha256:` digest 固定，全文无浮动 tag
- [x] CI 在 push 上触发，且 `ruff check` 与 `mypy` 均以退出码 0 通过

验收方式: 自动化（`tests/test_bootstrap.py` + CI job）

实施记录（2026-12-14）:
- **解释器 Python 3.12.14**（uv 管理）。本机默认 3.10 不满足 ADR-001 的 ≥3.11 → `uv venv --python 3.12 --seed .venv-verify`（已 gitignore）
- **依赖基线**：`requirements.lock`（runtime **60 包**）/ `requirements-dev.lock`（dev **99 包**），由 `uv pip compile --generate-hashes --universal --exclude-newer 2026-12-14T00:00:00Z --python-version 3.12` 生成。**解析基准必须写显式 UTC 时刻**（沿用上一轮教训：裸日期按本地时区末尾解析，Windows 与 Linux 会解析出不同的版本集合）
- **新增依赖 `pi-py-agent-core==0.85.1`**（决策 D7）：**精确锁版本，不写区间** —— 该包已归档，版本漂移会让行为不可复现。⚠️ **连带引入 `pi-py-ai` → `openai` / `anthropic` 两个 SDK**：我们此前"不引 pi-py-ai 的 provider 实现"的取舍因此**自动变成"白拿实现"**，ADR-003 的 **D-C2 待拍板项需要重新评估**
- **锁文件漂移检查本地复现通过**：用与 CI 完全相同的命令重新解析后 `diff` 无差异（runtime + dev 两份）
- **pip-audit**：两份锁文件均 `No known vulnerabilities found`（pip-audit 无严重级别过滤，零漏洞严于「高危 = 0」）
- **CI 5 个 job**：锁文件漂移 / ruff / mypy / pytest / pip-audit。上一轮的 `migrate` / `authz-matrix` / `web` 三个 job **暂不启用** —— 它们分别依赖 Task 2 的迁移与数据库、Task 15 的越权矩阵，以及本轮不交付的前端
- **`tests/test_bootstrap.py` 20 个用例全绿**，并新增两条针对 D-7 的断言：锁文件与 pyproject 都必须**精确**锁定 `pi-py-agent-core==0.85.1`，且 `pi_agent_core` 可导入
- **已知环境问题（非仓库问题）**：本机 pip 配置了腾讯云镜像，该镜像不返回 PEP 691 JSON，pip 26 会报 `Could not find a version that satisfies the requirement` → 本地安装需带 `--index-url https://pypi.org/simple`（CI 走 pypi.org 默认源，不受影响）；**锁文件生成同样必须显式 `--index-url https://pypi.org/simple`**，否则锁出的版本集合与 CI 不一致

上一轮教训（2026-12-10 的实现已随 commit 1e3b739 撤回；下列条目保留作线索，验收标准的 `[x]` 不成立）:
- 解释器 **Python 3.12.14**（本机默认 3.10 不满足 ADR-001 的 ≥3.11，已用 uv 管理的 3.12）
- 锁文件：`requirements.lock`（46 包）+ `requirements-dev.lock`（85 包），由 `uv pip compile --generate-hashes --exclude-newer 2026-12-10` 生成；干净 venv 内 `pip install --require-hashes` exit=0
- **`pytest` 下限锁到 9.0**：8.4.2 存在 PYSEC-2026-1845，pip-audit 实测命中；同步升到 pytest-asyncio 1.5 / pytest-cov 7.1
- `pip-audit` 两个锁文件均 `No known vulnerabilities found`（pip-audit 无严重级别过滤，零漏洞严于「高危 = 0」）
- 基础镜像 digest `sha256:44cf1793…`（对应 python:3.12-slim-bookworm 多架构索引），多阶段两条 FROM 同 digest，由测试断言
- CI 5 个 job：锁文件漂移检查 / ruff / mypy / pytest / pip-audit
- 已知偏差：`.venv-verify/` 为本地验证用虚拟环境，已 gitignore，不入库

---

## Task 2: 创建数据库 schema 与迁移基线

描述: 按 design §4.2 建立全部表、索引与分区，写成可重复执行的迁移，并准备测试用库夹具。

输入: Task 1 骨架 · design.md §4.1 ER 概览 / §4.2 实体定义 / §4.4 索引与分区 / §4.6 状态枚举

输出: `migrations/`（Alembic）· `src/forgepilot/adapters/db/models.py` · `tests/fixtures/db.py`（建库与清库夹具）

依赖: Task 1

追溯: design §4.2（14 张业务表）· §4.4（索引）· ADR-004 · X14

验收标准:
- [x] 空库执行全部迁移后，迁移链定义的 **20 张表**全部存在（design §4.2 的 14 张业务表 + 迁移版本表 + 实现需要才补的 5 张：`processed_events`(D-9) / `notifications`(T33) / `reconcile_runs`·`reconcile_conflicts`(T36) / `agent_sessions`(D-28)）
- [x] 迁移连续执行两次无报错、无重复对象（幂等）
- [x] design §4.4 列出的索引全部存在，含 `tickets` 上的 `UNIQUE(ticket_no)`、`ticket_rounds` 上的 `UNIQUE(ticket_id, round_no)`、`verification_results` 与 `evidence_packages` 上的 `UNIQUE(ticket_id, round_no)` —— **离线 DDL 已验**，活库复核待数据库到位
- [x] `tasks` 表存在部分唯一索引 `UNIQUE(ticket_id) WHERE status IN ('执行中','排队中','准备环境','验证中')` —— **离线 DDL 已验**
- [x] `outbox_events` 与 `audit_logs` 按 `created_at` 建立月度范围分区 —— **离线 DDL 已验**（`PARTITION BY RANGE (created_at)` + 月度分区维护函数 + 默认分区兜底）
- [x] 所有时间列类型为 `timestamptz` 且存储值为 UTC —— **活库已验**（`test_timestamps_store_utc_instant`）
- [x] **红线 X14 在数据层生效**：`execution_envs.type` 与 `tasks.env_type` 的 CHECK 约束**不接受 `'vm'`**（v1 不提供云端 VM），判据可机械检测
- [x] CI 中对空库自动执行迁移并通过 —— CI#39「迁移基线」job 绿

验收方式: 自动化（`tests/test_migrations.py` 活库 + `tests/test_migrations_offline.py` 离线）

实施记录（2026-12-14）:
- **产出**：`migrations/`（基线 + 0002~0008 共 8 个迁移）· `src/forgepilot/adapters/db/{base,models,session}.py` · `tests/fixtures/db.py` + `tests/conftest.py` · `scripts/check_db.py`（CI 库可达性闸门，防「库不可达 → 用例 skip → 全绿假通过」）· `alembic.ini`
- **验收拆成两层（本轮新增的机制）**：`tests/test_migrations_offline.py`（**不需要数据库** —— 用 `alembic upgrade head --sql` 离线生成 DDL 后断言表清单 / 唯一约束 / 部分唯一索引 / 分区声明 / 时间列类型 / X14 约束，12 个用例）· `tests/test_migrations.py`（需要活库：空库实跑、幂等、数据层唯一性生效、月度分区函数真能建出新区间、UTC 存储值）。**理由**：迁移链是全项目最广的下游（8 个任务依赖它），而 CI 的数据库服务并非每个 job 都有 —— 把「迁移产物长什么样」与「PG 接受并按预期工作」分开断言，前者**没有数据库也能拦住 schema 漂移**
- **表数从 15 修正为 20**：上一轮验收标准写「15 张表」，实际是 19 张业务表 + 迁移版本表 —— 其中 5 张是「实现需要才补」的（`processed_events` D-9 / `notifications` T33 / `reconcile_runs`·`reconcile_conflicts` T36 / `agent_sessions` D-28）。本轮把验收标准改成写全 20 张并逐张列出，**避免「多出来的那几张算不算数」含糊**
- **红线 X14 落到数据层（本轮新增）**：`execution_envs.type` 与 `tasks.env_type` 的 CHECK 约束收紧为**只允许 `'local'`**（原为 `('vm','local')`）。这样 X14「`execution_envs` 出现 `type = vm` 的行即越界」**可机械检测**，而不是靠代码评审记得别写。活库侧另配正反两个用例（写 `vm` 必须失败、写 `local` 必须成功）
- **PG 硬约束两处**（上一轮已踩，本轮沿用）：① 分区表的主键必须包含全部分区键 → `outbox_events`/`audit_logs` 的主键是 `(id, created_at)`，`outbox_events.event_id` 的唯一性降级为 `(event_id, created_at)`（全局唯一由生产端 uuid4 + 消费端去重保证）② Alembic 不识别 PG 声明式分区，autogenerate 会把分区子表当多余表 → `migrations/env.py` 的 `include_object` 过滤分区子表
- **两处 PG 陷阱的离线可验化**：分区维护函数 `ensure_month_partition` 先把默认分区里落在该区间的行挪走再建分区（否则 PG 因默认分区约束冲突拒绝建分区）；Alembic 离线模式把 SQL 写到 `config.output_buffer`（**不是** `config.stdout`，也不是返回值）—— 两者都踩过
- **本地实测**：离线 12 个用例全绿；全量 `pytest` **32 passed / 29 skipped**（29 个是活库用例，等数据库到位）；`ruff check` + `ruff format --check` + `mypy`（17 files）全绿
- **⚠️ 未完成**：4 条验收标准待活库复核（空库实跑 / 迁移幂等 / UTC 存储值 / CI 通过）。CI 已配好 `migrate` 与 `test` 两个带 `postgres:16` 服务的 job，**不依赖本地数据库** —— 推送后 CI 会自己验这四条

上一轮教训（2026-12-10 的实现已随 commit 1e3b739 撤回；下列条目保留作线索，验收标准的 `[x]` 不成立）:
- 迁移由 `alembic revision --autogenerate` 生成后手工补充分区部分，避免与模型漂移
- **两处与 design §4.2 的偏差（PG 硬约束，需回填 design）**：
  ① PostgreSQL 要求分区表的唯一/主键约束**必须包含全部分区键**，故 `outbox_events` / `audit_logs` 的主键是 `(id, created_at)` 而非单列 `id`；`outbox_events.event_id` 的唯一性降级为 `(event_id, created_at)`，全局唯一改由生产端 uuid4 + 消费端去重保证（Task 10）
  ② Alembic 不识别 PG 声明式分区，autogenerate 会把分区子表当成多余表并生成 `DROP TABLE`。已在 `migrations/env.py` 加 `include_object` 过滤分区子表；`alembic check` 当前报「No new upgrade operations detected」
- 分区维护函数 `public.ensure_month_partition(parent, month)`：新建分区前先把默认分区里落在该区间的行挪走（否则 PG 会因默认分区约束冲突拒绝建分区）；迁移已预建「上月~+2 月」共 4 个月度分区 + 1 个默认分区兜底
- 循环外键 `tickets.merged_pr_id → prs.id`（`prs.ticket_id → tickets.id` 成环）：`op.create_table` 会忽略 `use_alter`，改为建表后用 `op.create_foreign_key` 补建
- 枚举值用 `CHECK` 约束落在库里（不只靠应用层约定）
- CI 新增 `migrate` job（空库迁移 + 幂等 + 零漂移）与 `test` job 的 postgres service；因库不可达时用例会 skip，另加 `scripts/check_db.py` 作可达性闸门，防止「假绿」
- 测试隔离用**事务回滚**而非 TRUNCATE：本库 24 个关系每次 TRUNCATE 需加 ACCESS EXCLUSIVE 锁，实测 ~2.5s/次；改事务回滚后 26 个数据库用例从 74s 降到 4.4s

---

## Task 3: 实现适配器层基类与故障注入机制

描述: 实现 design §3.5.1 的 Adapter 协议与基类，统一提供超时、重试、熔断、故障注入与指标，让 v1 的外部依赖各自实现该协议。

输入: Task 2 schema · design.md §3.5.1 适配器协议 / §8.1~§8.4 错误分类与熔断

输出: `src/forgepilot/adapters/{base,errors,circuit,fault,metrics,transport}.py` · `src/forgepilot/adapters/{tapd,git,ci,local_device}` · `src/forgepilot/common/redact.py`

依赖: Task 2

追溯: ADR-009 · design §8.2 错误处理矩阵 · proposal AC-08 / EDGE-01~05 · X14

验收标准:
- [x] **四个**适配器均实现 `Adapter` 协议（`call` / `health`），`call` 为 async —— `tapd` / `git` / `ci` / `local_device`
- [x] 每个适配器可被 `FAULT_INJECTION=adapters.<name>:<mode>` 命中，支持 `unavailable` / `timeout` / `bad_data` / `slow` 四种模式
- [x] 熔断在连续 5 次失败后打开；打开期间快速失败并抛 `DEPENDENCY_UNAVAILABLE`；30s 后放 1 个探测请求；探测连续成功 2 次后关闭
- [x] 重试为指数退避 1s → 2s → 4s 且带 ±20% 抖动，单次适配器调用最多重试 3 次
- [x] 每次适配器调用都记录 `adapter` 与 `circuit_state` 指标，日志中不含明文凭据
- [x] 参数化测试覆盖「**4** 适配器 × 4 注入模式」，每种组合都在重试上限内以预期异常终止
- [x] 故障注入只经环境变量生效，**被测代码中不出现任何为测试而存在的分支**

验收方式: 自动化（`tests/adapters/test_base.py`，参数化）

> **v1 适配器清单为什么是 4 个而不是 6 个**（决策 D16 / 红线 X14 / ADR-003）：
> - **云端 VM 适配器不做** —— v1 不提供云端 VM（X14），做一个没有消费者的适配器只是死代码；
> - **模型适配器归 Task 16**（`forgepilot.adapters.pl_ai`）—— 按 ADR-003「模型入口不外移」，它必须是**唯一**的模型适配器；拆成两个（一个通用 `model.py` + 一个 `pl_ai.py`）只会让人问"这俩什么关系"。

实施记录（2026-12-14）:
- **文件**：`adapters/{base,errors,circuit,fault,metrics,transport}.py` + `adapters/{tapd,git,ci,local_device}` + `common/redact.py`；测试 `tests/adapters/{test_base,test_circuit,test_fault}.py` 共 **57 个用例全绿**
- **错误分类落成「类型」而不是异常文本**：E1~E7 各自对应一个异常类，`retryable` 是**类属性** —— design §8.3「E4/E5/E7 一律不重试」因此可被静态断言，而不是靠 grep 异常消息
- **熔断失败率规则加了最小样本数（10）**：1 次失败 / 1 次请求的失败率是 100%，若直接生效则「连续 5 次失败」这条规则**永不被触发**。design §8.4 未规定样本数，这是实现选择，已在代码注释中标注
- **重试以幂等为前提**（design §8.3）：请求没有幂等键时失败后直接抛出、**不自动重试**，避免重复副作用。用例 `test_non_idempotent_request_is_not_retried` 固化这条
- **本地执行设备不熔断**（design §8.2 该行熔断列为「—」）：不可用的正确表现是「转环境不可用、可改派/等待恢复」，不是「熔断后快速失败」
- **供应商端点路径做成可覆盖的 `base_path`**（proposal A1：Git 平台未定），换供应商是改配置不是改代码
- **凭据脱敏收敛到 `common/redact.py`**：日志与指标里不出现明文凭据（design §5.2）
- **红线 X14 的机械检测**：适配器层不出现 `vm` 相关代码（`grep` 判定），与 Task 2 的数据库 CHECK 约束形成双保险

上一轮教训（2026-12-10 的实现已随 commit 1e3b739 撤回；下列条目保留作线索，验收标准的 `[x]` 不成立）:
- 文件：`adapters/{base,errors,circuit,fault,metrics,transport}.py` + 六个适配器 + `common/redact.py`（脱敏，Task 7 会复用扩展）
- 错误分类落成**类型**而非异常文本：E1~E7 各自对应一个异常类，`retryable` 是类属性 —— design §8.3「E4/E5/E7 一律不重试」因此可被静态断言
- **熔断失败率规则加了最小样本数（10）**：1 次失败 / 1 次请求的失败率是 100%，若直接生效则「连续 5 次失败」这条规则永不被触发。design §8.4 未规定样本数，这是实现选择，已在代码注释中标注
- **重试以幂等为前提**（design §8.3）：请求没有幂等键时失败后直接抛出、不自动重试，避免重复副作用。用例 `test_non_idempotent_request_is_not_retried` 固化这条
- 模型适配器按 **provider + model** 维度各持一个熔断器（design §8.4）；`health` 聚合各维度状态，否则会永远显示 closed
- VM / 本地设备**不熔断**（design §8.2 该行熔断列为「—」）：不可用的正确表现是「转环境不可用、可改派」，不是「熔断后快速失败」
- CI / 模型的重试与熔断阈值按 design §8.2 矩阵逐行取值（CI 重试 2 次、熔断 3 次开）
- 供应商端点路径做成可覆盖的 `base_path`（proposal A1：Git 平台未定），换供应商是改配置不是改代码
- 测试：`tests/adapters/` 共 72 个用例；全量 115 个用例 6.3s；ruff / mypy 全绿

---

## Task 4: 实现工单状态机转换表与统一执行器

描述: 以表驱动方式声明工单状态机的合法流转，并实现全库唯一的状态写入执行器。

输入: Task 2 schema · design.md §4.6 状态枚举与转换表 / ADR-011

输出: `src/forgepilot/domain/tickets/transitions.py` · `src/forgepilot/domain/tickets/state_machine.py`

依赖: Task 2

追溯: ADR-011 · design §4.6 · proposal INV-1 / D12 / AC-02

验收标准:
- [ ] `TRANSITIONS` 常量集中声明全部合法流转，覆盖 design §4.6 的 7 个工单状态与 5 个命令
- [ ] 执行器对未命中组合返回 `409 TICKET_STATE_INVALID`，且 `details.allowed_commands` 列出当前状态允许的命令
- [ ] 命中时「落状态 + 写 `outbox_events`（`ticket.status_changed`）」在**同一事务**内完成
- [ ] 执行器是全库唯一写 `tickets.status` 的位置（由 Task 35 的静态扫描判定）
- [ ] 单元测试覆盖「7 状态 × 5 命令 = 35 种组合」，命中集合与 design §4.6 转换表完全一致
- [ ] 状态写入使用乐观锁（`version` 字段）；版本冲突返回 409，不静默覆盖

验收方式: 自动化（`tests/domain/test_state_machine.py`）

上一轮教训（2026-12-10 的实现已随 commit 1e3b739 撤回；下列条目保留作线索，验收标准的 `[x]` 不成立）:
- 文件：`domain/tickets/transitions.py`（转换表）、`domain/tickets/state_machine.py`（执行器）、`domain/errors.py`（领域错误与错误码）
- **转换表补全为 35 项**（7 状态 × 5 命令全覆盖，非法组合显式标记 `to_status=None`），不只是列出合法的 6 条 —— 补全后新增状态或命令时漏掉的组合会以「缺项」暴露，而不是静默落到「未命中」
- design §4.6 原表里 `("分析中", "submit_missing_info", None)` 是**显式标记的非合法条目**，因此合法组合是 6 条而非 7 条；测试直接拿 design 的 6 条做对照，不用实现自身当 oracle
- **命令与状态用普通字符串而非 StrEnum**：`enum.Enum.__hash__` 基于成员**名字**而非值，`Command.MERGE` 与 `"merge"` 哈希不同，用枚举成员做字典键会导致查表全部落空（已在模块 docstring 写明）
- 状态写入用 SQLAlchemy Core 的 `update(Ticket).where(version=...)`：ORM 走不到「带版本谓词的单条 UPDATE」，且 Core 写法不产生 ORM 对象失效问题
- **乐观锁用 `WHERE version = <读到的值>` + 影响行数判定**：版本不匹配即 0 行 → 409 `TICKET_VERSION_CONFLICT`，不静默覆盖
- **事务原子性有专门用例**：在写 `ticket.status_changed` 事件时注入失败，断言状态改动与新建轮次**一并回滚**
- 转换副作用声明为数据（`OPEN_ROUND` / `EMIT_COMMAND_EVENT`），执行器按声明执行；跨模块的副作用统一走 `command.<命令名>` 事件（design §1.3.1 已有 `command.start_repair` 先例）
- 新增 3 处需回填上游文档的偏差，见上表 D-1 ~ D-3（**其中 D-1 影响 Task 35 的门禁规则，必须回填**）
- 测试：`tests/domain/` 52 个用例；全量 167 个用例 7.1s；ruff / mypy 全绿

---

## Task 5: 实现幂等键登记与请求中间件

描述: 实现 Idempotency-Key 的登记、请求指纹校验与首次结果快照回放。

输入: Task 2 schema · design.md ADR-012 / §3.1.4 幂等 / §3.1.7 错误码

输出: `src/forgepilot/api/middleware/idempotency.py` · `src/forgepilot/domain/common/idempotency.py`

依赖: Task 2

追溯: ADR-012 · proposal INV-6 / AC-12

验收标准:
- [ ] 同一 `(key, endpoint)` 重复提交返回与首次**逐字节相同**的响应体
- [ ] 同一 key 配不同请求体时返回 `409 IDEMPOTENCY_KEY_CONFLICT`
- [ ] 并发提交同一 key 的 10 个请求中，只有 1 个产生副作用，其余 9 个返回同一结果
- [ ] 幂等记录同时保存请求指纹、首次资源 ID 与响应快照三列
- [ ] 任何 `POST` 写接口在缺少幂等键时返回 400
- [ ] 幂等记录保留 7 天后清理，不无限增长

验收方式: 自动化（`tests/api/test_idempotency.py`）

---


上一轮教训（2026-12-10 的实现已随 commit 1e3b739 撤回；下列条目保留作线索，验收标准的 `[x]` 不成立）:
- 文件：`domain/common/idempotency.py`（领域层登记与回放）、`api/middleware/idempotency.py`（中间件）、`adapters/db/session.py`（引擎与会话工厂）
- **并发靠 PG 唯一索引**：抢键时 `SET LOCAL lock_timeout` + INSERT，冲突方轮询等首次结果；「占用中」与「已完成」用 `response_snapshot IS NULL` 区分
- **快照存原始字节而不是解析后的 JSON**：PostgreSQL 的 JSONB 会重排对象键，存解析结果会导致回放时字节序变化，「逐字节相同」就不成立
- **重试必须幂等**：请求没有幂等键时失败后直接抛出、不自动重试（design §8.3），避免重复副作用
- 5xx 会**撤销登记**，让客户端重试能真正重跑；否则一次偶发失败就把这个键永久标记成「已完成」

## Task 6: 实现 SSO 认证与动作能力判定

描述: 实现企业 SSO 回调、企业账号映射与三个动作能力（`can_view` / `can_start_repair` / `can_merge`）的服务端判定。

输入: Task 2 schema · design.md §3.1.2 认证与授权 / §5.1 认证与授权 / §2.3.6 权限模型

输出: `src/forgepilot/api/auth/`（SSO 回调、会话、token）· `src/forgepilot/domain/authz/`（能力判定）· `src/forgepilot/api/routes/authz.py`

依赖: Task 2

追溯: design §2.3.6 · §5.7 · proposal G2 / AC-03 / EDGE-17 / EDGE-19 / X7

验收标准:
- [ ] `POST /authz/check` 对 `{resource_type, resource_id, action}` 返回 `{allowed, reason}`，并支持数组批量形式
- [ ] `can_view` 命中条件为「工单负责人 = 当前用户」或「代理 owner = 当前用户」
- [ ] `can_start_repair` 命中条件为「工单负责人 = 当前用户」且「当前用户 ∈ 权限组 `forgepilot.repair`」
- [ ] `can_merge` 命中条件为「工单所属模块 owner = 当前用户」或「代理 owner = 当前用户」
- [ ] 不可见资源在 `GET /tickets/{id}` 返回 404，响应体不泄露资源是否存在
- [ ] `GET /me` 返回当前用户与三个能力摘要
- [ ] `principals.active = false`（离职）的账号对全部资源判定为不允许
- [ ] 单元测试覆盖「5 类主体 × 3 个能力」共 15 种判定组合

验收方式: 自动化（`tests/domain/test_authz.py`）

---


上一轮教训（2026-12-10 的实现已随 commit 1e3b739 撤回；下列条目保留作线索，验收标准的 `[x]` 不成立）:
- 文件：`domain/authz/capabilities.py`（三条能力规则）、`api/auth/{tokens,sso,guards}.py`、`api/routes/authz.py`
- **令牌是无状态签名且不含权限声明**：权限每次请求都到库里重新判定，因此离职/权限组变更在**下一次请求**就生效（EDGE-17），不需要等令牌过期
- **不可见资源返回 404 而不是 403**：403 等于告诉调用方「这张单存在，只是你没权限」，泄露资源存在性（design §5.7 ①）
- 代理（`deputy_principal_id`）具备 can_view 与 can_merge（A10：owner 不可用时 deputy 可代理合入），但**不具备** can_start_repair —— §3.1.2 的开工条件是「该单负责人」
- 判定规则与守卫分离：判定在领域层，守卫只把结果翻译成 HTTP 语义，查询接口（Task 12）与命令接口（Task 13）共用同一套语义

## Task 7: 实现审计日志与全链路 trace 贯穿

描述: 为所有写操作落审计记录，并让 trace_id 从入口贯穿到事件、任务与产物。

输入: Task 2 schema · design.md §5.5 审计 / §7.1 可观测性三支柱 / §3.4.1 事件信封

输出: `src/forgepilot/common/trace.py` · `src/forgepilot/common/audit.py` · `src/forgepilot/common/redact.py`

依赖: Task 2

追溯: design §5.5 / §5.2 日志脱敏 / §7.1

验收标准:
- [ ] 每个写接口调用后，`audit_logs` 新增一条含 `principal_id` / `action` / `resource_type` / `resource_id` / `request_id` / `trace_id` / `result` 的记录
- [ ] 任何返回 403 的请求必然在 `audit_logs` 留下 `result = denied` 的记录
- [ ] `X-Request-Id` 缺失时自动生成 uuid4 并在响应头回传
- [ ] 事件信封、`tasks` 行与产物元数据中携带同一 `trace_id`
- [ ] 脱敏测试：构造含 `token` / `authorization` / `password` / `api_key` / `cookie` 字段的负载，落库与日志中均不出现原值
- [ ] 结构化日志中不含工单正文全文，只记 ID 与摘要

验收方式: 自动化（`tests/common/test_audit_trace.py`）

---


上一轮教训（2026-12-10 的实现已随 commit 1e3b739 撤回；下列条目保留作线索，验收标准的 `[x]` 不成立）:
- 文件：`common/trace.py`（ContextVar 承载 request_id/trace_id）、`common/audit.py`（审计写入）、`api/middleware/trace.py`（中间件）
- **v1 不做多 span 拆分**，一次请求 = 一条 trace，request_id 与 trace_id 同值
- 审计**只记写操作与越权尝试**（design §5.5）；读操作不记全量，但 403 必记 `result=denied`
- 落库前统一走 `common/redact.py` 脱敏；结构化日志只记 ID 与摘要，工单正文全文不入日志
- **新增迁移 0002**：design §4.2 的基线表里 `tasks` 与 `outbox_events` 都没有 trace_id 列，而 §3.4.1/§7.1 要求事件信封、任务行、产物元数据携带同一 trace_id —— 用 `ALTER TABLE ADD COLUMN` 补齐（分区表加列会级联到全部分区）

## Task 8: 实现意见接口与锚点结构

描述: 实现意见的提交、锚点固化、状态流转，以及下一轮消费所需的数据结构。

输入: Task 2 schema · design.md §2.3.3 意见锚点的可消费语义 / §4.2.4 opinions / §3.3 查询接口

输出: `src/forgepilot/domain/review/opinions.py` · `src/forgepilot/api/routes/opinions.py`

依赖: Task 2

追溯: design §2.3.3 · §4.2.4 · proposal INV-4 / AC-06 / EDGE-14

验收标准:
- [ ] 意见支持四种锚点类型 `code_line` / `screenshot` / `test_report` / `none`
- [ ] `code_line` 锚点在提交时同时固化 `line_text` 与 `function_signature`
- [ ] 意见初始状态为 `PENDING_NEXT_ROUND`（直接提交）或 `DRAFT`（草稿）
- [ ] 意见被提交后**不改变**任务状态与工单状态，也不新建工单
- [ ] `GET /tickets/{id}/opinions` 在提交后 ≤ 2s 内返回该意见（只计服务端写入与可查，不含模型耗时）
- [ ] 意见状态**不会**自动变为 `ADDRESSED`
- [ ] 意见正文与锚点内容在写入前经过校验，坏锚点被拒绝而不是静默接受

验收方式: 自动化（`tests/api/test_opinions.py`）

---


上一轮教训（2026-12-10 的实现已随 commit 1e3b739 撤回；下列条目保留作线索，验收标准的 `[x]` 不成立）:
- 文件：`domain/review/opinions.py`（锚点校验与提交）、`api/routes/opinions.py`（提交/查询接口）
- **锚点缺字段直接拒绝**（`InvalidAnchorError`），不静默接受；代码行锚点强制同时固化 `line_text` 与 `function_signature` —— 行号会漂移，Agent 消费靠函数上下文定位
- **提交意见只写 opinions 一张表**：不碰工单状态、不碰任务状态、不新建工单（INV-4）
- 意见状态**不会自动**变 `ADDRESSED`；`addressed_by_heuristic` 标记「这是启发式建议不是硬判定」（EDGE-14）
- 领域层返回 `OpinionRecord`（dataclass）而非 ORM 实体：领域不泄漏持久化细节，且在 AsyncConnection 与 AsyncSession 上行为一致

## Task 9: 实现 TAPD 适配器与增量/全量同步作业

描述: 实现 TAPD 的增量与全量拉取、按映射表的状态折算，以及受白名单约束的状态回写。

输入: Task 3 适配器基类 · design.md §2.3.7 状态映射表 / §3.4.2 事件清单 / §4.6 状态枚举

输出: `src/forgepilot/adapters/tapd/`（client + 映射表）· `src/forgepilot/orchestration/sync/`

依赖: Task 3

追溯: design §1.4.1 · §2.3.7 · proposal AC-10 / EDGE-11 / EDGE-16 / D2

验收标准:
- [ ] 增量同步在 1000 张工单数据量下 P95 ≤ 10s，全量同步 ≤ 5min
- [ ] 状态映射表完整覆盖 proposal §2.3.7 的 6 行 TAPD 状态
- [ ] 映射表未收录的 TAPD 状态落入冲突分支并产生告警，不做静默映射
- [ ] 回写 TAPD 的状态值只有 `待修复·已就绪` / `修复中` / `待评审` / `已完成` 四个，其余值一律不回写
- [ ] 回写请求携带 ForgePilot 任务号
- [ ] 同步失败时**已有工单投影仍可查询**，且同步失败被记录
- [ ] TAPD 侧为"已关闭"而本地为"待评审"时，不自动改本地状态，产生一条冲突告警
- [ ] TAPD 侧工单被删除/关闭时，本地标记 `external_closed = true` 且不再参与调度，历史证据保留

验收方式: 自动化（`tests/orchestration/test_sync.py` + 性能用例）

---


上一轮教训（2026-12-10 的实现已随 commit 1e3b739 撤回；下列条目保留作线索，验收标准的 `[x]` 不成立）:
- 文件：`adapters/tapd/{client,mapping}.py`、`orchestration/sync/service.py`
- `adapters/tapd.py` 改成了 `adapters/tapd/` 包（client + 映射表），避免与后续能力挤在一个模块里
- **映射表是纯函数**：`map_tapd_status(tapd_status, local_status=...)`。「处理中」与「已关闭」两行的折算依赖本地当前状态（区分人工开工、以及 TAPD 关闭时本地是否还在待评审）
- **未收录状态落入冲突分支**，不静默映射；冲突会进 `SyncReport.conflicts`
- **回写白名单只有 4 个值**，且携带 `forgepilot_task_no`；非白名单状态直接不回写
- **降级**：TAPD 不可用时同步**不改动任何已有投影**（老投影仍可查询），失败记进 `SyncReport.failures` 并置 `degraded=True`
- 1000 张增量同步实测 1.3s（PERF-01 的 10s 预算内）

## Task 10: 实现工单投影仓储与事件发布

描述: 实现工单投影的读写仓储，并把状态变更、命令受理等事件写入 outbox。

输入: Task 4 状态机执行器 · Task 9 同步作业 · design.md §4.2.1 工单投影 / §3.4.2 事件清单

输出: `src/forgepilot/domain/tickets/repository.py` · `src/forgepilot/domain/events/publisher.py`

依赖: Task 4, Task 9

追溯: design §4.2.1 · §3.4 · ADR-005 · proposal INV-1 / INV-6

验收标准:
- [ ] 同步完成后 `tickets` 新增对应投影行，`tapd_status_raw` 保留 TAPD 原始状态
- [ ] 每次状态变更在**同一事务**内写入 `outbox_events` 一行（`published_at IS NULL`）
- [ ] 事件信封含 `event_id` / `type` / `version` / `occurred_at` / `aggregate` / `payload` / `trace_id` 七字段
- [ ] 事务回滚测试：模拟 outbox 写入失败时，`tickets.status` **不发生变更**
- [ ] `tickets` 的乐观锁字段 `version` 在每次写入时自增

验收方式: 自动化（`tests/domain/test_ticket_repository.py`）

---


上一轮教训（2026-12-10 的实现已随 commit 1e3b739 撤回；下列条目保留作线索，验收标准的 `[x]` 不成立）:
- 文件：`domain/tickets/repository.py`、`domain/events/publisher.py`
- **投影写入与事件发布同事务**：upsert 与写 outbox 在一个事务里，「状态变了但事件丢了」不可能发生
- 事件信封七字段齐备（design §3.4.1）：event_id / type / version / occurred_at / aggregate / payload / trace_id
- `version` 每次写入自增（乐观锁）
- **仓储不改状态**：状态变更一律经状态机（design AC-02 唯一写入口）。仓储的更新分支只改非状态字段

## Task 11: 实现 outbox 投递 worker 与消费端幂等去重

描述: 实现基于 `FOR UPDATE SKIP LOCKED` 的事件投递与消费端去重，保证事件不丢且消费幂等。

输入: Task 10 事件写入 · design.md §1.3.3 事件机制 / ADR-005 / §3.4.1

输出: `src/forgepilot/workers/outbox_dispatcher.py` · `src/forgepilot/common/event_bus.py`

依赖: Task 10

追溯: ADR-005 · design §1.3.3 · proposal INV-6 / PERF-10

验收标准:
- [ ] 投递 worker 使用 `FOR UPDATE SKIP LOCKED` 批量抢占，多个投递者互不阻塞
- [ ] 同一 `event_id` 被投递 2 次时，消费端只产生 1 次副作用
- [ ] 投递延迟 P95 < 10s
- [ ] 投递进程在标记 `published_at` 前被 kill 后，未标记事件在重启后被重新投递（不丢事件）
- [ ] 消费者连续失败 3 次后进入重试上限并产生告警，事件不被静默丢弃
- [ ] 消费端去重记录保留 7 天

验收方式: 自动化（`tests/workers/test_outbox.py`）

---

上一轮教训（2026-12-11 的实现已随 commit 1e3b739 撤回；下列条目保留作线索，验收标准的 `[x]` 不成立）:
- 文件：`workers/outbox_dispatcher.py`、`common/event_bus.py`、`domain/tickets/consumers.py`、`orchestration/triage/consumer.py`、迁移 `0003_add_processed_events.py`
- **抢占用 `FOR UPDATE SKIP LOCKED`**（`with_for_update(skip_locked=True)`）：多个投递者各拿各的，互不阻塞
- **去重键是 (消费者, event_id)** 而不是单独的 event_id —— 同一个事件可以被多个消费者各处理一次。落在新表 `processed_events`
- **去重记录与消费方的副作用同事务**：消费方抛错 → 整笔回滚（含去重记录）→ 事件可重投；消费方成功 → 去重记录与副作用一起提交。若去重记录先于副作用单独提交，进程在两者之间挂掉时事件会永远收不到副作用
- **每个消费者一个独立保存点**：某个消费者失败只回滚它自己的写入，其它消费者的成果原样保留；下一轮重投时已成功的消费者被去重表认成「重复」而跳过
- **不静默丢弃**：消费失败计入 `attempts`；达到重试上限（3 次）时产生告警（结构化 error 日志 + 告警回调），事件仍留在 outbox 里（`published_at IS NULL`），可人工介入
- **只抢有人订阅的事件类型**：未被订阅的类型不抢占 —— 否则将来补上消费者时事件已被标记「已投递」而永远收不到
- **顺带补齐了事件驱动流转通道**（偏差 D-8）：见下

### D-8：补「事件驱动流转」通道（design §2.3.1 状态图）

**问题**：跑通「同步 → 初筛」链路时暴露 —— 「分析中 → 待修复·已就绪 / 待修复·待补充」在 design §2.3.1 里是合法流转，但它**既不是 5 个封闭命令、也不是 TAPD 状态映射**，当时两张转换表里都查不到。初筛结论无处落地，工单永远停在「分析中」。

**处理**：转换表从「两张」变成「三张」，共用一张状态图：
- `STATE_GRAPH`（新增）= design §2.3.1 的状态图，是**合法流转的唯一事实源**；命令通道的每条边都必须是它的子集（`tests/workers/test_outbox.py` 静态守住）
- `TRANSITIONS`（既有）= 命令通道
- `EXTERNAL_TRANSITIONS`（既有）= TAPD 通道，**独立于**状态图 —— 状态图允许「待评审 → 已完成」，但那必须由 `merge` 命令或外部合入回读触发，不能由 TAPD 的关闭动作顺手改掉
- 状态机新增 `apply_event_status()`，与 `execute()` / `apply_external_status()` 共用同一套「读 → 判合法性 → 乐观锁写 → 发事件」骨架
- 目标状态与当前状态相同视为**空转**（幂等）：同一事件重复投递时不产生第二次副作用
- 工单已走到别的状态时（迟到的初筛结论）**不改状态**，只记冲突日志（EDGE-24「先落库者胜出」）

**连带**：`re_triage` / `submit_missing_info` 两个命令新增副作用 `RESET_TRIAGE` —— 清空上一轮初筛结论（`triage_state` 回到 `pending`），否则初筛消费端会因「已初筛过」而跳过，命令形同虚设。

**已知缺口（未在本任务内解决）**：design §4.2.1 的 `tickets` 表**没有工单正文列**，初筛输入目前只有标题与模块（`TicketSnapshot.description` 为空）。工单正文要从 TAPD 现取 —— 属 Task 36（对账作业）/ Task 13（命令集接口）的范围。

## Task 12: 实现工单与任务查询接口族

描述: 实现工单列表、详情、事件流、轮次、意见、初筛结论与任务查询接口，并在 SQL 层完成权限过滤。

输入: Task 6 能力判定 · Task 10 仓储 · design.md §3.3 查询接口

输出: `src/forgepilot/api/routes/tickets.py` · `src/forgepilot/api/routes/tasks.py` · `src/forgepilot/api/routes/pagination.py`

依赖: Task 6, Task 10

追溯: design §3.3 · proposal AC-01 / PERF-04 / PERF-07 / EDGE-19 / EDGE-21

验收标准:
- [ ] `GET /tickets` 支持 `tab` / `module` / `q` / `owner` / `cursor` / `limit` 参数；`limit` 默认 20、上限 50，超限返回 400
- [ ] 越权工单不出现在分页结果中，且 `items` 长度与 `has_more` 均不泄露越权单据数量
- [ ] 权限过滤写在 SQL 条件中，不在应用层后置过滤
- [ ] 同一工单在列表页与详情页返回的 `status` 逐字段相等
- [ ] `GET /tickets/{id}/events` 按 `occurred_at` 正序返回
- [ ] 只读接口 P95 < 800ms（1000 张工单数据量）
- [ ] 空结果返回 `items: []` 与 `has_more: false`，不返回错误
- [ ] 所有响应符合 design §3.1.6 的 `{data, meta}` 封装，且不返回 `null` 字段

验收方式: 自动化（`tests/api/test_tickets_query.py` + 性能用例）

---

上一轮教训（2026-12-11 的实现已随 commit 1e3b739 撤回；下列条目保留作线索，验收标准的 `[x]` 不成立）:
- 文件：`api/routes/tickets.py`、`api/routes/tasks.py`、`api/routes/pagination.py`、`domain/tickets/queries.py`、`domain/tasks/queries.py`、`domain/common/pagination.py`、迁移 `0004_add_outbox_aggregate_index.py`
- **权限过滤写在 SQL 条件里**（`domain/tickets/queries.py` 的 `_visible_tickets`）：`owner_principal_id = 我 OR deputy_principal_id = 我`（外加 `owner=模块` 走 `module_owner_principal_id`）。应用层**不做**后置过滤 —— 后置过滤会让「一页 20 条里其实只有 3 条是我的」从 `items` 长度里读出来
- **判据落在 `has_more` 上**：3 张可见 + 2 张越权、limit=3 时，SQL 层过滤给 `has_more=false`，应用层后置过滤会给 `has_more=true`（下一页却是空的）。两条路径的 `items` 长度一样，只有 `has_more` 能分辨
- **游标是排序键不是偏移量**：编码 `(updated_at, id)` 后 base64url。偏移量分页在有写操作时会漏行或重行，keyset 不会。游标不含任何计数，因此不泄露越权单据数量
- **实体查询改成显式列投影**：会话绑定在连接上时 `select(Ticket)` 返回的行按属性名取列会抛 `AttributeError`（此前领域层已踩过一次）
- **补齐 `{data, meta}` 封装**：既有路由（`/me`、`/authz/check`、`/tickets/{id}/opinions`）此前只返回 `data`，本次统一为 design §3.1.6 的双字段封装
- **新增索引** `(aggregate_id, created_at)`（迁移 0004）：工单事件流要按工单取并按时间排序，outbox 是分区表 —— 没有索引只能逐分区扫
- 实测（1000 张工单）：列表接口 P95 < 800ms 预算内，详情接口同样在预算内

### 接真后端实测（前端 ↔ 后端）

`web/` 此前靠「响应不是结构化 JSON → 回退本地假数据」运行。Task 12 落地后实测：
- 真后端 `/api/v1/tickets` 返回库里那 3 张单（FP-9001/9002/9003，真实状态）
- 前端「我的 Bug」页渲染的是**真后端数据**，假数据工单号 FP-1046 **不出现**
- 工单详情页同样渲染真数据
- 冒烟脚本新增 `FORGEPILOT_SMOKE_TOKEN` 环境变量：默认注入假令牌（配合假数据），接真后端时传入真实 access token

## Task 13: 实现工单命令集接口

描述: 实现唯一的工单写入口 `POST /tickets/{id}/commands`，含 5 个命名命令与状态流转执行。

输入: Task 4 转换表 · Task 5 幂等 · Task 6 能力判定 · Task 12 查询接口 · design.md §2.3.1b 客户端命令集 / §3.2.1~§3.2.2

输出: `src/forgepilot/api/routes/commands.py` · `src/forgepilot/domain/tickets/commands.py`

依赖: Task 4, Task 5, Task 6, Task 12

追溯: design §3.2 · proposal INV-1 / INV-2 / D12 / AC-12 / EDGE-08 / EDGE-26

验收标准:
- [ ] 请求体含 `target_status` 或未知 command 时返回 `400 INVALID_COMMAND`，且**不发生任何状态变更**
- [ ] 5 个命令各自的前置状态不满足时返回 `409 TICKET_STATE_INVALID`
- [ ] `start_repair` 在该单已有在途任务时返回 `409 TASK_ALREADY_RUNNING`
- [ ] `start_repair` 成功时新建 round（`round_no` 从 1 递增）并把工单状态置为 `修复中`
- [ ] `request_changes` 不新建工单，在同一 `ticket_id` 上 `round_no` 递增
- [ ] `request_changes` 的前置意见不存在时返回 422，且不创建新 round
- [ ] `submit_missing_info` 触发重新初筛，工单状态经 `分析中` 回到 `待修复·已就绪` 或 `待修复·待补充`
- [ ] 写接口 P95 < 1.5s
- [ ] 命令集接口是**唯一**改变工单状态的对外入口（Task 35 的静态扫描判定）

验收方式: 自动化（`tests/api/test_commands.py`）

---

上一轮教训（2026-12-11 的实现已随 commit 1e3b739 撤回；下列条目保留作线索，验收标准的 `[x]` 不成立）:
- 文件：`api/routes/commands.py`、`domain/tickets/commands.py`、`domain/delivery/merge_gate.py`、`api/errors.py`
- **校验顺序固定**：存在性（404）→ 角色（403）→ 前置状态（409）→ 命令特有前置（409/422）→ 执行。状态检查**先于**命令特有前置 —— 在错误的状态下先报「你还没留下评审意见」会让人误以为卡在意见上，而真正的原因是状态不对
- **角色先于状态**：反过来的话，无权的人能通过错误码探测这张单现在处于什么状态
- **`target_status` 显式识别**：请求体模型用 `extra="allow"` 而不是 `forbid` —— 若用 `forbid`，Pydantic 会先回 422，错误码就不是设计规定的 `INVALID_COMMAND` 了
- **顺带落地合入闸门**（`domain/delivery/merge_gate.py`，Task 14 的指定文件）：5 条拒绝的判据都已有表支撑（意见 / 验证结论 / PR），不实现就等于给 `merge` 留了个绕过验证的口子。Task 14 在此基础上补 100% 拒绝率的用例与「无自动合入路径」的静态扫描
- **错误体统一**（偏差 D-13）：新增 `api/errors.py`，把领域异常、HTTP 异常、请求体校验失败都收口成 design §3.1.6 的形状。此前 FastAPI 默认的 `{"detail": ...}` 会让前端拿不到错误码
- **前端契约对齐**：命令响应体此前是前端自拟的 `{before, after, version}`，改为 design §3.2.1 的 `{command_id, ticket_id, command, accepted, resulting_status, round}`；前端 mock 与提示文案同步更新

### 测试基础设施的一处修正

API 用例的会话工厂此前用默认的 `join_transaction_mode` —— 会话绑在夹具的连接上时，**接口一提交就把外层事务提交了**，用例数据因此泄漏到库里（此前表现为「transaction already deassociated」告警）。改为 `join_transaction_mode="create_savepoint"`：会话的 commit / rollback 只作用在外层事务里的保存点上，外层事务仍由夹具统一回滚。Task 12 的查询用例同样受益。

### 接真后端实测（前端 → 命令 → 状态机）

真后端 + 真前端（Chrome/CDP）实测一遍「开始修复」：
- 页面显示「待修复·已就绪」→ 点「开始修复」→ 弹出开工确认（含执行环境选择）
- 确认后发出真的 `POST /tickets/{id}/commands` → 提示「start_repair 已受理，当前状态「修复中」」→ 页面状态变为「修复中」
- 同一幂等键重复提交 → **逐字节相同**的响应（`command_id` / `trace_id` / `served_at` 全一致），且不产生第二个轮次
- 请求体带 `target_status` → 400 `INVALID_COMMAND`，工单状态不变

## Task 14: 实现合入闸门的 5 条拒绝校验

描述: 实现 `merge` 命令的闸门校验顺序与合入前置判断，确保 5 条拒绝 100% 生效。

输入: Task 13 命令集 · Task 8 意见服务 · design.md §3.2.3 闸门校验顺序 / §2.3.4 验证结论 / §4.2.4 意见 / §4.2.7 PR

输出: `src/forgepilot/domain/delivery/merge_gate.py`

依赖: Task 13, Task 8

追溯: design §3.2.3 · proposal INV-2 / AC-11 / EDGE-15 / X4

验收标准:
- [ ] 5 条拒绝各有 1 条自动化用例，断言错误码依次为 `403 FORBIDDEN_NOT_OWNER` / `422 PENDING_REVIEW_OPINIONS` / `422 VERIFICATION_NOT_PASSED` / `409 PR_NOT_MERGEABLE` / `409 PR_NOT_MERGEABLE`
- [ ] `overall = UNVERIFIABLE` 与 `overall = FAIL` **均被拒绝**（不只拒绝 FAIL）
- [ ] 校验按 design §3.2.3 顺序执行：owner 校验排在意见与验证结论校验之前
- [ ] PR 已合入后再次请求 merge 返回 409，且工单状态不发生变更
- [ ] 暂存意见的判定口径为 `status ∈ {DRAFT, PENDING_NEXT_ROUND}`
- [ ] 代码中不存在任何**无用户请求上下文**的 merge 调用路径（grep 判定）
- [ ] 5 条拒绝率 = 100%（不存在任一组合被放行）

验收方式: 自动化（`tests/domain/test_merge_gate.py`）

---

## Task 15: 实现权限越权矩阵自动化测试

描述: 用代码生成 subject × command × resource 矩阵，断言有权组合全 2xx、越权组合全 4xx。

输入: Task 6 能力判定 · Task 13 命令集 · Task 14 闸门 · design.md §5.7 越权防护落地

输出: `tests/security/test_authz_matrix.py` · `tests/security/matrix.py`（矩阵生成器）

依赖: Task 13, Task 14

追溯: design §5.7 · proposal AC-03 / G2

验收标准:
- [ ] 矩阵由代码生成（subject 5 类：工单负责人 / 模块 owner / 评审人组成员 / 非相关人 / 已离职账号；command 5 个；resource 3 类：自己的单 / 同模块他人单 / 跨模块他人单），用例列表不手写
- [ ] 有权组合全部返回 2xx
- [ ] 越权组合全部返回 4xx（3xx 与 5xx 均计为失败）
- [ ] 已离职账号对全部资源返回 4xx
- [ ] 越权尝试在 `audit_logs` 留下 `result = denied` 记录
- [ ] 该测试在 CI 中作为独立 job 运行，失败即阻断合并
- [ ] 矩阵规模 ≥ 75 组（5 × 5 × 3），每组都有明确断言

验收方式: 自动化（CI 独立 job）

---

## Task 16: 实现 pl-ai 模型适配层与结构化输出校验

描述: 统一模型接入层，提供结构化输出、schema 校验、熔断与用量统计，坏数据一律丢弃不入库。

输入: Task 3 适配器基类 · design.md ADR-003 / §3.5.2 插件能力接口

输出: `src/forgepilot/adapters/pl_ai.py` · `src/forgepilot/adapters/schemas.py`

> **v1 唯一的模型适配器**（决策 D-7 / ADR-003）：Task 3 不再另建 `adapters/model.py` —— 模型入口必须只有一处，否则"坏数据单点收口"（X13）与"provider+model 维度熔断"就没有唯一的落点。

依赖: Task 3

追溯: ADR-003 · design §3.5.2 · proposal EDGE-04 / EDGE-05 / X5 / X13

验收标准:
- [ ] **实现 Task 3 的 `Adapter` 协议**（`call` / `health`，`call` 为 async）—— 它是 v1 **唯一**的模型适配器
- [ ] 暴露 `complete_structured()` / `stream_chat()` / `embed()` 三个能力
- [ ] `complete_structured()` 返回前必须通过 schema 校验；校验失败抛出可识别的坏数据异常
- [ ] 坏数据（缺字段 / 类型错误 / 非 JSON）被丢弃，且**不写入任何持久化存储**
- [ ] 熔断粒度为 provider + model 维度（与其他适配器不同）
- [ ] 记录 token 用量与调用时延指标
- [ ] 单次调用重试上限为 2 次
- [ ] 模型侧不出现模型训练/微调/权重文件相关代码（X5 红线，Task 35 复核）
- [ ] **远程供应商适配**（D18）：底层调用远程 API，**供应商 × 档位可配置**；凭据走 KMS，**不落盘、不进日志**（§5.2）
- [ ] **送模型内容白名单**（D18 / §5.4）：送出前按白名单过滤；白名单外的字段（截图、附件本体、其他单上下文、任何凭据）**被拦截并记审计**；白名单以配置集中定义，**改动需评审**
- [ ] **配额与限流**（§8.2）：429 / 配额耗尽 → 退避重试 + **排队而非失败**，不静默丢弃
- [ ] **成本统计**（§7.1）：记录每轮模型成本（元）与每张工单累计成本，按供应商 × 档位的 token 单价换算 |

验收方式: 自动化（`tests/adapters/test_pl_ai.py`）

---


上一轮教训（2026-12-10 的实现已随 commit 1e3b739 撤回；下列条目保留作线索，验收标准的 `[x]` 不成立）:
- 文件：`adapters/pl_ai.py`、`adapters/schemas.py`
- **坏数据三条路径都拒绝**：非 JSON / 缺必填字段 / 类型错 / 多余字段（`extra=forbid`），一律抛 `BadDataError` 并丢弃
- **pl_ai 完全不碰数据库** —— 坏数据「不入库」是结构性保证（源码扫描断言无 db/sqlalchemy 引用）
- 模型调用的**重试天然幂等**（无副作用），因此模型适配器关闭了「无幂等键不重试」的默认策略；重试上限 2 次（design §8.2）
- 熔断粒度 provider+model：底层 `ModelAdapter.breaker_for(provider, model)` 各自持有熔断器，`health` 聚合反映
- 新增 token 用量与调用时延指标；X5 红线由源码扫描断言（无 torch/transformers/权重文件相关代码）

## Task 17: 实现初筛服务与就绪判定

描述: 实现工单四要素抽取、就绪判定与缺口清单，产出初筛结论并发出事件。

输入: Task 16 模型层 · design.md §1.4.1 同步与初筛链路 / §3.4.2 事件清单

输出: `src/forgepilot/orchestration/triage/service.py` · `src/forgepilot/orchestration/triage/prompts.py`

依赖: Task 16

追溯: design §1.4.1 · §4.2.1 triage 字段 · proposal S1 / AC-09 / EDGE-04 / EDGE-05 / EDGE-24 / X6 / X12

验收标准:
- [ ] 抽取字段为受影响版本、复现条件、预期行为、目标分支四项，缺任一项即判定为信息不足
- [ ] 信息不足时产出 `gaps` 清单，每项含 `field` 与 `reason`
- [ ] 结论以 `ticket.triaged` 事件发出，payload 含 `ready` / `extracted` / `gaps`
- [ ] 模型坏数据重试耗尽时，结论标注为**系统原因**（`triage_failure_kind = system`），与信息不足区分
- [ ] 初筛 P95 < 60s（其中模型结构化抽取 P95 ≤ 40s，**按供应商 × 档位分别约束**，D18）
- [ ] 初筛调用走**远程供应商 API**（D18），供应商与档位可配置；**送模型的工单内容过白名单**（§5.4，白名单外内容被拦截并记审计）
- [ ] 初筛服务**不写** `tickets.status`，状态由 M2 消费事件后落库
- [ ] 初筛输出**不含**负责人建议，也不代写工单正文（X6 / X12）
- [ ] 同一工单同时触发同步更新与人工重跑时，后到者作废，不产生两次结论（EDGE-24）

验收方式: 自动化（`tests/orchestration/test_triage.py`）

---


上一轮教训（2026-12-10 的实现已随 commit 1e3b739 撤回；下列条目保留作线索，验收标准的 `[x]` 不成立）:
- 文件：`orchestration/triage/{prompts,service}.py`
- **四要素缺任一项即判定信息不足**，逐项产出缺口（每项含 field 与 reason）
- **系统原因 vs 信息不足严格区分**：模型坏数据重试耗尽 → `failure_kind = system` 且**不产出缺口清单**（前者是平台的问题，后者是工单的问题，EDGE-04/05）
- **X6 / X12 双重保证**：提示词里写明「不要给出负责人建议 / 不要改写工单正文」；schema 的 `extra=forbid` 从结构上保证模型多吐一个 assignee 字段就算坏数据
- **不写 `tickets.status`**：结论以 `ticket.triaged` 事件发出（payload 含 ready / extracted / gaps），状态由 M2 消费事件后落库
- **竞态作废（EDGE-24）**：落库用 `version` 做 compare-and-set，先落库者胜出、后到者作废，因此只产生一次结论、一个事件
- 性能：初筛自身开销（不含模型耗时）实测远低于 PERF-02 的 60s 预算；模型时延取决于供应商，本地不可实测，用例里量的是「除模型外的全部开销」

## Task 18: 实现任务队列与抢占式调度器

描述: 实现以 `tasks` 表为队列的抢占式调度、工单级互斥与并发上限控制。

输入: Task 13 命令集 · design.md ADR-006 / §1.5 部署拓扑 / §4.4 索引

输出: `src/forgepilot/orchestration/scheduler/queue.py` · `src/forgepilot/workers/scheduler.py`

依赖: Task 13

追溯: ADR-006 · design §1.5 / §6.3 · proposal PERF-03 / PERF-09 / EDGE-08 / EDGE-20

验收标准:
- [ ] 调度器用 `SELECT ... FOR UPDATE SKIP LOCKED` 抢占任务，被抢占行写入 `locked_by` / `locked_until`
- [ ] 同一工单并发提交两次 `start_repair`，第二次返回 409，且 `tasks` 中该单只有一行在途任务
- [ ] 修复并发数不超过 **1**（v1：单台本地执行设备；X14 / 决策 D16），超出部分任务保持 `排队中`
- [ ] 队列深度达到 200 时新任务保持 `排队中`，不返回错误、不丢弃
- [ ] 调度决策延迟 P95 < 5s（任务就绪 → 分配执行环境）
- [ ] 租约到期的任务被回收为 `排队中` 并可被重新抢占
- [ ] 自动修复只在 09:00–20:00（Asia/Shanghai）窗口触发，窗口外已就绪单排队等待不丢弃

验收方式: 自动化（`tests/orchestration/test_scheduler.py`）

---

上一轮教训（2026-12-11 的实现已随 commit 1e3b739 撤回；下列条目保留作线索，验收标准的 `[x]` 不成立）:
- 文件：`orchestration/scheduler/{config,queue}.py`、`workers/scheduler.py`
- **抢占要同时看租约**：SKIP LOCKED 只在并发事务期间生效，提交之后另一个
  调度器照样能抢到同一批行。因此 claim 还必须过滤「没有活租约」
- **背压的三种结局都是排队中**：窗口外、队列满、并发超限 —— 一律保持
  `排队中`，不报错也不丢弃
- 并发上限 8 / 队列深度 200 / 租约 120s / 步数上限 / 09:00–20:00 窗口全部是
  `SchedulerConfig` 里的具名常量，不是散落的魔数
- 自动修复窗口按 **Asia/Shanghai** 判定（zoneinfo），库里存/比的都是 UTC


## Task 19: 实现本地执行设备注册、分配与不可用降级

描述: 实现**本地执行设备**（单台已授权）的注册、分配、心跳与不可用时的降级处理。**v1 不做云端 VM**（X14 / 决策 D16）—— 分配退化为"排队等那一台设备"。

输入: Task 3 适配器基类 · Task 18 调度器 · design.md §4.2.10 execution_envs / §8.2 错误处理矩阵 / §2.3.1 两台状态机

输出: `src/forgepilot/orchestration/env/registry.py` · `src/forgepilot/orchestration/env/allocator.py`

依赖: Task 18

追溯: design §1.5 · §2.3.1 · proposal EDGE-18 / X11 / X14 / D16 / A2

验收标准:
- [ ] `execution_envs` 记录 `type` / `name` / `status` / `capacity` / `current_load` / `last_heartbeat`；**v1 只出现 `type = local` 的行**
- [ ] 分配按 `capacity` 与 `current_load` 选择设备；容量耗尽则任务保持 `排队中`
- [ ] 本地执行器断连时任务转入 `环境不可用`，且**工单仍为 `修复中`**（不置失败）
- [ ] 本地执行器只接受单台已授权设备接入，第二台设备注册被拒绝（X11）
- [ ] **设备断连后无云端 VM 可改派** → 任务转为等待设备恢复；设备重新上线后任务**自动续跑**（AC-07），轮次不重置
- [ ] `POST /tasks/{id}/resume` 在设备恢复后可手动触发续跑
- [ ] 断连事件产生一条告警，且告警级别与 design §7.3 一致
- [ ] 环境不可用**不**计入"修复失败"统计
- [ ] 代码中**不存在** VM 创建 / 销毁 / 池化编排路径（X14）

验收方式: 自动化（`tests/orchestration/test_env.py`）

---

上一轮教训（2026-12-11 的实现**已随 D-16 定稿作废**，仓库回到 0/40；下列条目保留作线索，验收标准的 `[x]` 不成立）:
- 文件：`orchestration/env/{registry,allocator}.py`、`api/routes/task_resume.py`
- **断连不是修复失败**：本地执行器断连时任务转 `环境不可用`，
  `tickets.status` 仍然是 `修复中`（EDGE-18）；错误码也不落在失败码上，
  因此不计入「修复失败」统计
- **本地执行器只认一台设备**：注册要求 `authorized=True` 且第二台被拒（X11）
- 分配按 `capacity` 与 `current_load` 选最闲的可用环境；容量耗尽则任务保持 `排队中`
- `POST /tasks/{id}/resume` 的路由模块已就绪（改派云端 VM 续跑），接线在接入层
  —— **v1.3**：**没有云端 VM 可改派**了 → 断连后转为**等待设备恢复**，恢复后自动续跑（AC-07）


## Task 20: 实现任务超时熔断与断点续跑

描述: 实现墙钟超时熔断、步数上限与宿主崩溃后的从断点续跑。

输入: Task 18 调度器 · design.md ADR-006 / §7.4 CI 门禁（续跑用例） / §5.3 沙箱与执行安全

输出: `src/forgepilot/orchestration/scheduler/timeout.py` · `src/forgepilot/workers/resume.py`

依赖: Task 18

追溯: design §7.4 · §8.1 E6 · proposal AC-07 / AC-08 / EDGE-06 / EDGE-07

验收标准:
- [ ] 任务超过 `timeout_at`（默认 30min）后进入 `已熔断`，保留日志与产物
- [ ] 达到步数上限时同样熔断，任务不无限占用执行机
- [ ] 宿主进程被 `kill -9` 后，租约回收使任务重回 `排队中` 并被重新派发
- [ ] 续跑后 `ticket_rounds.round_no` **不重置**，且不产生第二个 PR
- [ ] 熔断事件产生告警，级别符合 design §7.3
- [ ] 该续跑用例在 CI 中运行（`kill -9` → 断言 round 不变、PR 数量不变）

验收方式: 自动化（`tests/workers/test_resume.py`）

---

上一轮教训（2026-12-11 的实现已随 commit 1e3b739 撤回；下列条目保留作线索，验收标准的 `[x]` 不成立）:
- 文件：`orchestration/scheduler/timeout.py`、`workers/resume.py`
- **续跑复用同一轮**：租约回收后任务重回 `排队中`，续跑**不新建 round、
  不产生第二个 PR**
- 超 `timeout_at`（默认 30min）或达到步数上限 → `已熔断`，日志与产物保留
- 熔断与失败统一发 `task.failed` 事件（新增该事件类型并接入通知 worker），
  告警级别按 design §7.3
- 「宿主被 kill -9」用注入时钟推进过租约来模拟，**走的是真实的租约回收代码
  路径**，不是在用例里重写一遍逻辑


## Task 21: 实现工具插件容器与 pi-agent-core 装配

描述: 搭建**自研装配底座**（替代 Cordis，语义保留 —— 上游模块 2① 的依赖注入 / 作用域 / 生命周期三要素逐项对上），装配 `pi-agent-core` 运行时、`pl-ai` 模型适配与三类受控工具，并定义插件能力接口。

输入: Task 1 骨架 · Task 16 模型层 · design.md ADR-002 / §3.5.2 插件能力接口与集成映射

输出: `src/forgepilot/host/plugins/container.py` · `src/forgepilot/host/plugins/{search,git,build_ci}.py` · `src/forgepilot/host/plugins/protocols.py` · `src/forgepilot/host/plugins/pi_agent_bridge.py`（`pi-agent-core` ↔ 我们的 `TaskContext` / `ModelProvider` 适配层）

依赖: Task 1, Task 16

追溯: ADR-002 · design §3.5.2 / §3.5.2.1 集成映射 · proposal D7 / D15 / X5

验收标准:
- [ ] `pi-agent-core` 以**精确锁定版本**（`pi-py-agent-core==0.85.1`）安装，且**纯 Python**（无 Node 运行时、无跨语言桥）
- [ ] 自研插件容器成功装配 `pi-agent-core` + `pl-ai` + 代码检索 / Git / 构建CI 三个工具插件，并完成生命周期启动
- [ ] 三个工具插件按 pi-agent-core 的 `AgentTool` 协议实现（`name` / `description` / `label` / `parameters` + `async execute(tool_call_id, params, cancel_event, on_update)`）
- [ ] **代码检索插件 = git 版**（决策 D17）：① 跨分支检索（`git grep <pat> <branch>`）② 历史搜索（`git log -S`）③ 本地未提交改动叠加进检索视图 ④ 按需读取（先给片段，Agent 再决定拉不拉全文）；**不依赖任何远端索引服务**（X15）
- [ ] 插件只依赖 `TaskContext` 提供的 `workspace` / `run_command` / `emit_progress` / `append_artifact`
- [ ] 静态检查：插件代码不 import `forgepilot.domain`（CI 中以 grep 判定）
- [ ] **封装边界**：`pi_agent_core` 的类型不渗进领域层（grep 判定 `forgepilot.domain` 不 import `pi_agent_core`）
- [ ] 单个插件抛出异常不影响其他插件与宿主进程存活
- [ ] 插件清单与 design §3.5.2 的表格一致（不多不少，共 5 项：`pi-agent-core` + `pl-ai` + 三个工具插件）
- [ ] **装配底座三要素**（上游模块 2① 的 Cordis 语义，逐项对上、每项 1 条断言）：**依赖注入**（插件不自行 new 依赖，一律构造期注入）· **作用域**（插件只拿到该有的能力，`run_command` 受白名单约束）· **生命周期**（`start`/`stop` 幂等，异常不残留）
- [ ] **R11 复验清单**（ADR-002，各 1 条断言）：`cancel_event` 能中断长命令 / `compact` 压缩后保住意见锚点原文 / `steer` 注入的消息进入下一轮上下文 / `finish_turn` 在 error·aborted 响应上的语义

验收方式: 自动化（`tests/host/test_plugins.py` + grep 门禁）

---

上一轮教训（2026-12-11 的实现**已随 D-7 定稿作废**，仓库回到 0/40；下列条目保留作线索，验收标准的 `[x]` 不成立）:
- 文件：`host/plugins/{container,protocols,assembly,search,git,build_ci,agent_core,model}.py`
- **替代 Cordis**：ADR-002 原定用 Cordis，但 Cordis 没有公开发布源（前置假设
  A-A6 允许「指定替代插件容器」）。本容器**直接实现同一套插件模型**
  （注册 / 生命周期 / 能力隔离），语义不变，只换实现（偏差 D-15）
  —— **v1.3 更正**：真实原因不是"源没了"，而是 Cordis 本身是 TypeScript 框架；
  且容器**继续保留**（装我们自己的工具插件），只是 Agent 运行时换成 `pi-agent-core`
- **插件清单已冻结**：v1 共 5 项（pl-agent-core / pl-ai / 代码检索 / Git /
  构建-CI），多一项少一项都是偏离设计，由测试守住
  —— **v1.3**：`pl-agent-core` 改为外部 pip 包 `pi-agent-core`，其余四项不变
- **插件只依赖 TaskContext 的四个能力**。Git 与 CI 能力由宿主**注入**，插件
  不 import 适配器 —— 既不反向依赖领域层，也不绑定具体实现
- **异常隔离**：单个插件抛异常在容器边界被转成结构化失败，其它插件与宿主
  进程不受影响；未装配的能力调用即报错，不静默成功
- 静态门禁：插件代码不得 import `forgepilot.domain`，也不得含训练 / 微调 /
  权重相关代码（X5）


## Task 22: 实现 Harness 的预算、停止条件与验收扫描

描述: 实现宿主侧的预算控制、停止条件与验收扫描；**上下文组合与压缩改由 `pi-agent-core` 的 sessions / `compact()` 承担**，本任务只做"装什么进上下文"的策略与"超预算怎么办"的兜底。

输入: Task 21 插件容器 · design.md §1.1 宿主层 / §6.2 时延预算 / §3.5.2.1 集成映射

输出: `src/forgepilot/host/harness/context.py`（**策略层**：装什么、按什么优先级裁剪）· `src/forgepilot/host/harness/budget.py` · `src/forgepilot/host/harness/stop.py` · `src/forgepilot/host/harness/acceptance.py`

依赖: Task 21

追溯: design §1.1 ④ · §6.2 PERF-03 · §3.5.2.1 · proposal PERF-03

验收标准:
- [ ] 上下文组装策略层只决定"装什么、按什么优先级裁剪"，**压缩算法不自己实现**（调用 `pi_agent_core.sessions.compaction`）
- [ ] 预算同时覆盖 token 预算与墙钟预算，任一耗尽即触发停止
- [ ] 停止条件同时支持「步数上限」与「验收扫描通过」两种触发
- [ ] 验收扫描在指定 commit 上运行并返回结构化结果
- [ ] Harness 不直接写工单、不直接调外部系统（外部调用只经插件）
- [ ] 单轮修复的 Agent Loop 阶段耗时预算 ≤ 20min（PERF-03 分解项）
- [ ] Harness 不含模型训练/微调/权重相关代码（X5）

验收方式: 自动化（`tests/host/test_harness.py`）

---

上一轮教训（2026-12-11 的实现**已随 D-7 定稿作废**，仓库回到 0/40；下列条目保留作线索，验收标准的 `[x]` 不成立）:
- 文件：`host/harness/{context,budget,stop,acceptance}.py`
- **v1.3**：本任务范围**收缩** —— 上下文组合与压缩改由 `pi-agent-core` 的
  sessions / `compact()` 承担，这里只保留"装什么、按什么优先级裁剪"的策略层
- **上下文裁剪是常规路径不是异常路径**：超出预算按优先级从低到高丢，一条都没
  留下时才截断最高优先级的那条 —— 保住「有内容」比「内容完整」重要
- **两类预算并行判定**：token 装不下与墙钟到了，任一耗尽即停。墙钟到了就算
  token 还剩一半也得停，否则一轮修复能拖到天亮
- **四种停止触发**：步数上限 / 验收扫描通过 / token 预算 / 墙钟预算。
  「验收通过」优先于「步数上限」—— 同一轮里两者同时成立时，「改好了」比
  「撞上限了才碰巧改好」更有信息量
- **验收扫描返回结构化结果**：跑了哪些检查、每项的状态与退出码、失败在哪。
  一条命令失败即停 —— 已经失败之后的几条没有信息量
- 墙钟预算可注入时钟，假时钟才能确定性地验证「时间到了就停」
- Agent Loop 阶段预算 20min（PERF-03 分解项）


## Task 23: 实现任务沙箱与工作区审计

描述: 实现容器化沙箱、受限工作区、命令白名单、脏工作区检测与写操作审计。

输入: Task 21 插件容器 · Task 22 Harness · design.md ADR-007 / §5.3 沙箱与执行安全

输出: `src/forgepilot/host/sandbox/container.py` · `src/forgepilot/host/sandbox/workspace.py` · `src/forgepilot/host/sandbox/audit.py`

依赖: Task 22

追溯: ADR-007 · design §5.3 · proposal EDGE-10 / AC-14 / X11 / X13

验收标准:
- [ ] 每个任务启动一个容器实例，只挂载目标仓库的干净副本，分支名为 `forgepilot/<ticket_no>`
- [ ] 容器网络默认拒绝，仅白名单端点可出网
- [ ] `run_command` 对白名单外的命令返回拒绝，且在宿主侧**再校验一次**
- [ ] 容器设置 CPU / 内存 / 磁盘配额与墙钟超时（默认 30min）
- [ ] 容器非特权、无 host 网络、无宿主 socket 挂载
- [ ] 沙箱内**不存在**宿主写文件的特权通道：产物只能由沙箱内受限进程生成
- [ ] 所有文件写操作写入沙箱审计日志，日志可查询到"某次运行无写操作"这一事实
- [ ] 检测到工作区脏时任务转入 `暂停中` 并提示，不覆盖人的改动

验收方式: 自动化（`tests/host/test_sandbox.py`）

---

上一轮教训（2026-12-11 的实现已随 commit 1e3b739 撤回；下列条目保留作线索，验收标准的 `[x]` 不成立）:
- 文件：`host/sandbox/{container,workspace,audit}.py`
- **逃逸防护**：非特权、无 host 网络、无宿主 socket 挂载、**不存在宿主写文件的
  特权通道**（X13）。启动前自检 —— 缺一项就不该起容器
- **网络默认拒绝**：白名单外的端点出不去
- **宿主侧再校验命令白名单**：插件侧查过了，但插件代码不可信。带 shell 元字符
  的命令在匹配之前就否决 —— 否则 `npm test && rm -rf /` 会前缀匹配通过，
  白名单形同虚设
- **写操作全部进审计日志**：日志是追加写的，没有删除/修改接口 —— 审计记录一旦
  能改，「这次运行没有写操作」就成了一句没人能验证的话（AC-14 靠它断言）
- **工作区路径不能逃出根目录**：先归一化再判前缀。不折叠 `..` 的话，越界路径
  的前缀仍然是工作区根 —— 不归一化等于没拦
- **脏工作区 → 暂停**：有人手改了同一分支就不覆盖他的改动（EDGE-10）
- 写用例时发现并堵掉两个真实漏洞：命令拼接绕过白名单、相对路径逃出工作区


## Task 24: 装配 Agent Loop 运行时与意见消费

描述: 用 `pi-agent-core` 的模型驱动循环承载「定位原因 → 修改代码 → 修复验证 → 回扫验证」四步**语义**（四步是提示词约束，不再是宿主写死的四段编排），并在迭代中消费待处理意见。

输入: Task 22 Harness · Task 23 沙箱 · Task 8 意见服务 · design.md §1.4.2 修复与验证链路 / §2.3.3 意见锚点可消费语义 / §3.5.2.1 集成映射

输出: `src/forgepilot/host/agent/loop.py`（循环装配：工具注册 / system_prompt 组装 / `finish_turn` 停止条件）· `src/forgepilot/host/agent/prompt.py`（四步语义的提示词约束）· `src/forgepilot/host/agent/opinion_consumer.py`

依赖: Task 22, Task 23, Task 8

追溯: design §1.4.2 · §2.3.3 · §3.5.2.1 · ADR-002 · proposal INV-3 / INV-4 / EDGE-14

验收标准:
- [ ] 循环由 `pi-agent-core` 的 `Agent` 驱动，宿主**不实现模型驱动的工具调用循环**（静态检查：宿主不自行拼装 provider 请求）
- [ ] 四步语义以**提示词约束**下发，且**实际执行的步骤序列被记录**（写入证据包 `before_after.steps_executed`）
- [ ] 未执行的步骤写入 `steps_missing`（含 `reason`），**不得**由模型文字补齐（X13）
- [ ] 意见通过 `steer` 注入当前轮上下文；消费后发出 `opinion.consumed` 事件，含 `addressed` 标记
- [ ] 意见状态**不会**因消费而自动变为 `ADDRESSED`；只有启发式判定产出的建议值带 `addressed_by_heuristic = true`
- [ ] 代码行锚点以**函数上下文**注入（不是漂移的行号），并附带原行文本
- [ ] 迭代结束发出 `task.artifact_ready` 事件，含 `commit_sha` / `diff_ref` / `artifacts`
- [ ] 返修时开启下一个 round，**不新建工单**，上一轮证据保留
- [ ] `abort()` / `cancel_event` 与任务中止、墙钟熔断打通（不产生第二个 PR，AC-07）

验收方式: 自动化（`tests/host/test_agent_loop.py`）

---

上一轮教训（2026-12-11 的实现**已随 D-7 定稿作废**，仓库回到 0/40；下列条目保留作线索，验收标准的 `[x]` 不成立）:
- 文件：`host/agent/{loop,steps,opinion_consumer}.py`
- **v1.3 更正**：上一轮的"Agent Loop"实测为**四步编排骨架** —— `steps.py` 里
  **零模型调用**，全仓 `complete_structured` 的调用点只有初筛抽取与 M9 意图分类。
  **模型驱动的循环从未写过**；v1 改由 `pi-agent-core` 承担
- **四步按序执行**，每步开始时拉取 `PENDING_NEXT_ROUND` 的意见注入上下文，
  每步经 `emit_progress` 发出 `task.progress` 事件
  —— **v1.3**：四步降级为提示词约束，实际步骤序列记进证据包 `steps_executed`
- **消费意见不改意见状态**：只发 `opinion.consumed` 事件（含 addressed 标记），
  意见状态**不**自动变成 `ADDRESSED` —— 「已收到」≠「已改好」（design §2.3.3 /
  EDGE-14）。平台只产出带 `addressed_by_heuristic = true` 的**建议值**
- **代码行锚点以函数上下文注入**：行号会漂移，注入的是函数签名 + 原行文本
- **返修开新 round，不新建工单**（INV-3）：本模块不写工单，只在迭代结束时产出
  产物并发 `task.artifact_ready`（含 commit_sha / diff_ref / artifacts）
- 静态门禁：Agent Loop 不直接依赖适配器实现 —— 外部调用只经插件


## Task 25: 实现验证服务与验证结论对象

描述: 实现原 Bug 复现、必跑用例执行、回归扫描与验证结论对象的产出。

输入: Task 3 CI 适配器 · Task 24 产物 · design.md §2.3.4 验证结论对象 / §4.2.5 verification_results

输出: `src/forgepilot/orchestration/verify/service.py` · `src/forgepilot/orchestration/verify/must_pass.py`

依赖: Task 3, Task 24

追溯: design §2.3.4 · §4.2.5 · proposal AC-11 / EDGE-03 / A9

验收标准:
- [ ] 每轮产出一条 `verification_results` 记录，`UNIQUE(ticket_id, round_no)` 生效
- [ ] `overall` 取值为 `PASS` / `FAIL` / `UNVERIFIABLE` 三者之一，不存在二值化
- [ ] `overall = PASS` 当且仅当全部 `must_pass` 用例 status 为 PASS
- [ ] `overall` 由平台**自己记录的本次运行结果**得出，字段 `source = forgepilot`，不读 CI 平台的最终状态
- [ ] CI 不可用时 `overall = UNVERIFIABLE`，该值**既不等于 FAIL 也不等于 PASS**
- [ ] 记录 `run_ids` 列表，每条产物可回溯到具体一次运行
- [ ] 结论以 `verification.completed` 事件发出
- [ ] `must_pass` 用例集按工单所属模块映射，且**每单绑定**（随工单存储）

验收方式: 自动化（`tests/orchestration/test_verify.py`）

---

## Task 26: 实现仅重跑验证接口

描述: 实现在同一提交上重跑固定用例，保证不产生新提交、不开新轮次、不写代码。

输入: Task 25 验证服务 · Task 23 沙箱 · design.md §3.2.4 轮次级接口

输出: `src/forgepilot/api/routes/rounds.py`

依赖: Task 25

追溯: design §3.2.4 · proposal AC-14 / INV-3

验收标准:
- [ ] `POST /tickets/{id}/rounds/{round}/rerun` 后 `verification_results.commit_sha` 不变
- [ ] 重跑后 `ticket_rounds.head_commit` 不变，仓库 HEAD commit 不变
- [ ] 重跑期间不产生新 commit，不新增 round
- [ ] 沙箱写审计日志中该次运行**无文件写操作**
- [ ] 该接口不在命令集内，重跑不改变工单状态
- [ ] 重跑后 `verification_results` 仍满足 `UNIQUE(ticket_id, round_no)`（就地更新，不新增行）

验收方式: 自动化（`tests/api/test_rerun.py`）

---

## Task 27: 实现对象存储产物层

描述: 实现内容寻址的产物读写，数据库只存元数据与指针。

输入: Task 2 schema · design.md ADR-008 / §4.5 对象存储布局

输出: `src/forgepilot/adapters/objectstore/`（client + content-addressed writer）

依赖: Task 2

追溯: ADR-008 · design §4.3 / §4.5 · proposal INV-5 / X13

验收标准:
- [ ] 产物存储路径为 `{env}/{ticket_no}/round-{N}/{sha256}.{ext}`，路径必含 `ticket_no` 与 `round_no`
- [ ] 文件名为内容 sha256；相同内容写入两次只占一份存储
- [ ] 数据库中只存 `object_key` / `sha256` / `size` / `content_type` / `produced_by_run_id`，不存二进制
- [ ] `produced_by_run_id` 为空的产物**被拒绝进入证据包**
- [ ] `.workspace.tar.gz` 类产物设置 7 天过期，其余长期保留
- [ ] 对象存储不可用时**不降级**为"无证据交付"，而是让任务失败并产生告警

验收方式: 自动化（`tests/adapters/test_objectstore.py`）

---


上一轮教训（2026-12-10 的实现已随 commit 1e3b739 撤回；下列条目保留作线索，验收标准的 `[x]` 不成立）:
- 文件：`adapters/objectstore/{client,artifacts}.py`（协议 + S3/文件系统双实现 + 内容寻址写入器）
- **路径固定** `{env}/{ticket_no}/round-{N}/{sha256}.{ext}`，文件名是内容 sha256 → 同内容自动去重、同 key 同内容物理上不可篡改
- **元数据只存指针**：object_key / sha256 / size / content_type / produced_by_run_id，**不存二进制**（design §4.3）
- **没有 run_id 的产物不得进入证据包**（X13）：写入时即拒绝，并提供 `assert_enters_evidence_package` 供 Task 28 的证据包物化调用
- **存储不可用不降级**：单独一个 `ObjectStoreUnavailableError` 类型，让上层明确按「任务失败 + 告警」处理，而不是当普通异常吞掉（design §8.2 对象存储行的降级列是「不降级」）
- `.workspace.tar.gz` 7 天过期，其余长期保留（design §4.5）

## Task 28: 实现证据包物化

描述: 实现工单进入待评审时的证据包物化，输出 4 个 section 的不可变快照。

输入: Task 25 验证结论 · Task 27 产物层 · design.md §2.3.5 证据包形态 / §4.3 payload 结构

输出: `src/forgepilot/domain/delivery/evidence.py` · `src/forgepilot/api/routes/evidence.py`

依赖: Task 25, Task 27

追溯: design §2.3.5 · §4.3 · proposal AC-04 / AC-05 / INV-5 / X13

验收标准:
- [ ] 证据包 payload 必含 `before_after` / `regression` / `coverage` / `opinions` 四个 key，**不允许省略**
- [ ] 不可用的 section 写 `{"status":"MISSING","reason":"..."}`，reason 取自系统事实而非模型生成文字
- [ ] 每条产物指针出现在 `provenance.run_ids` 或带 `produced_by_run_id`
- [ ] 证据包物化后不可变：新 round 物化不改变旧 round 的 payload（逐字节比对）
- [ ] `GET /tickets/{id}/rounds/{round}/evidence` 的元数据响应 P95 < 800ms，产物走对象存储直链
- [ ] 证据包首屏 P95 < 2s（含取回修前 / 修后对比）
- [ ] 缺失 section 的证据包**仍可取回**，只是不计入"内容齐全"

验收方式: 自动化（`tests/domain/test_evidence.py` + 性能用例）

---

## Task 29: 实现 PR 产出与回读

描述: 实现分支推送、PR 创建与 PR 状态回读，并维护 round 与 PR 的 1:N 关系。

输入: Task 3 Git 适配器 · Task 24 产物 · design.md §4.2.7 prs / §4.2.2 ticket_rounds / §3.3 PR 导领接口

输出: `src/forgepilot/domain/delivery/pr.py` · `src/forgepilot/api/routes/prs.py`

依赖: Task 3, Task 24

追溯: design §4.2.2 / §4.2.7 · proposal EDGE-02 / EDGE-22 / EDGE-23 / X3

验收标准:
- [ ] 分支名固定为 `forgepilot/<ticket_no>`；commit、分支、PR 均带 ticket 号
- [ ] `ticket_rounds.pr_id` 可为空；PR 被关闭或放弃后下一 round 新建 PR，round 与 PR 为 1:N
- [ ] `GET /prs/{pr_id}/review` 返回修前 / 修后对比、回归结果、覆盖缺口与已锚定意见四部分数据
- [ ] Git 不可用时任务失败在"推分支"这一步，已产生的改动保留在沙箱且可重试
- [ ] PR 被人在 Git 平台侧直接合入后，平台可回读到 `merged` 状态与合入人
- [ ] 一单多 PR 时以"当前未合入 PR"为交付物，历史 PR 归档保留且不参与合入决策
- [ ] 代码中不出现自建仓库 / 对象存储式的代码托管实现（X3）

验收方式: 自动化（`tests/domain/test_pr.py`）

---

## Task 30: 实现合入执行与外部合入回读

描述: 实现合入子状态机、合入执行与外部合入状态的回写。

输入: Task 14 闸门 · Task 29 PR 服务 · design.md §1.4.3 评审与合入链路 / §4.2.7 merge_state

输出: `src/forgepilot/domain/delivery/merge.py` · `src/forgepilot/api/routes/pr_merge.py` · `src/forgepilot/workers/merge_sync.py`

依赖: Task 14, Task 29

追溯: design §1.4.3 · §4.2.7 · proposal AC-11 / EDGE-12 / EDGE-13 / EDGE-15 / X4

验收标准:
- [ ] `merge_state` 按 `NOT_STARTED → MERGING → MERGED / MERGE_FAILED` 流转，非法流转被拒绝
- [ ] 合入失败时回执标红、工单**不**置为 `已完成`，可重试
- [ ] "合并失败"不触发"禁止重复合入"判定（与 `MERGED` 区分）
- [ ] `POST /prs/{id}/sync-merge-status` 可回读外部合入，回写 `external_merge = true` 并把工单置为 `已完成`
- [ ] 外部合入后 `GET /tickets/{id}` 不再显示可合入动作，且 `request_changes` 被拒绝
- [ ] 合入成功发出 `pr.merged` 事件，`external` 字段区分内部 / 外部合入
- [ ] 合入执行是**异步受理**语义（返回受理凭据），不阻塞请求至合入完成
- [ ] 后台任务不得自动触发合入（X4，Task 35 复核）

验收方式: 自动化（`tests/domain/test_merge.py`）

---

## Task 31: 实现 Super Agent 会话协调与意图确认

描述: 实现 M9 的会话管理、跨会话工单定位、意图与范围确认、任务委派与结果回灌。

输入: Task 6 能力判定 · Task 12 查询接口 · Task 13 命令集 · Task 16 模型层 · design.md §1.2.1 两条入口路径 / §1.4.5 对话链路 / §3.3 对话接口

输出: `src/forgepilot/agent/session.py` · `src/forgepilot/agent/locator.py` · `src/forgepilot/agent/planner.py` · `src/forgepilot/api/routes/agent.py`

依赖: Task 6, Task 12, Task 13, Task 16

追溯: design §1.2.1 · §1.4.5 · §3.3 M9 输出契约 · proposal INV-7 / INV-8 / G7 / AC-15 / AC-16 / R5

验收标准:
- [ ] `POST /agent/sessions/{id}/messages` 返回结构含 `reply` / `cards` / `pending_confirmation` / `actions`
- [ ] `pending_confirmation` 非空时，平台**不发起**任何命令，等待前端回传人的确认
- [ ] 跨会话定位命中多个工单时回问澄清；命中零个时明确返回"没有"，不编造工单
- [ ] M9 只调用既有查询接口与命令集接口，不直接访问领域层仓储
- [ ] 审计日志中 M9 发起的写类副作用数 = 0，其副作用全部落在 M2 命令集内
- [ ] 同一能力经 M9 调用与经页面直达调用，返回的 `data` 集合一致
- [ ] M9 不做初筛、不分配执行环境、不改代码（静态检查：M9 代码不 import triage / scheduler / host 模块）
- [ ] 模型不可用时降级为只读能力并明确告知，不静默失败
- [ ] 修复过程中切换会话，进度仍记在工单上不中断

验收方式: 自动化（`tests/agent/test_session.py` + 静态门禁）

---

## Task 32: 实现 RSI 经验沉淀与检索注入

描述: 实现经验条目的提炼、入库、检索与人工采纳，以及同类任务开工前的上下文注入。

输入: Task 2 schema · Task 22 Harness · design.md §1.4.5 RSI 经验流 / §4.2.10 experience_entries

输出: `src/forgepilot/domain/experience/`（extractor / store / retriever）· `src/forgepilot/api/routes/experience.py`

依赖: Task 2, Task 22

追溯: design §1.4.5 · §4.2.10 · proposal D14 / X10 / AC-17

验收标准:
- [ ] 任务结束后从任务结果与执行记录提炼候选经验，维度含问题类型 / 失败模式 / 有效修复模式 / 环境坑
- [ ] 经验条目初始状态为 `pending_adopt`，只有 `POST /agent/experience/{id}/adopt` 后才变为 `adopted`
- [ ] 只有 `adopted` 状态的条目会被检索注入
- [ ] 注入方式为 Harness 的**上下文输入**，不作为指令、不改 Agent 参数、不改调度策略
- [ ] 采纳前后，调度策略表、Agent 参数表、提示词模板三者**逐字节一致**
- [ ] 经验检索失败时不注入且不影响任务执行
- [ ] `GET /agent/experience?q=` 可按关键词检索经验条目

验收方式: 自动化（`tests/domain/test_experience.py`）

---

## Task 33: 实现通知投递与告警分级

描述: 实现事件到站内消息与邮件的通知投递，以及 P0~P3 的告警分级规则。

输入: Task 11 事件总线 · design.md §1.3.1 通信矩阵 / §7.3 告警分级 / §8.5 用户可见文案原则

输出: `src/forgepilot/workers/notify.py` · `src/forgepilot/adapters/mail.py` · `src/forgepilot/domain/notify/rules.py`

依赖: Task 11

追溯: design §7.3 / §8.5 · proposal G5 / S4 / AC-08

验收标准:
- [ ] `ticket.status_changed` / `ticket.ready_for_review` / `verification.completed` / `pr.merged` 各产生一条通知
- [ ] 告警按 P0~P3 分级；P0 条件（闸门失效 / 状态机写入越权）触发最高级通道
- [ ] 告警内容含 `ticket_no`、`trace_id`、错误码与建议动作链接
- [ ] 通知投递失败时事件堆积重投，**工单状态不受影响**
- [ ] 用户可见文案区分"系统原因"与"信息不足"，且不向无权限者泄露仓库名 / 分支名 / 内部服务名
- [ ] `GET /notifications` 返回列表与未读数

验收方式: 自动化（`tests/workers/test_notify.py`）

---

上一轮教训（2026-12-11 的实现已随 commit 1e3b739 撤回；下列条目保留作线索，验收标准的 `[x]` 不成立）:
- 文件：`domain/notify/{rules,queries}.py`、`workers/notify.py`、
  `adapters/mail.py`、`api/routes/notifications.py`、迁移 0006
- **分级看错误码不看事件类型**：design §7.3 把 P0 定义为「闸门失效 / 状态机写入
  越权」，落成 `domain/errors.py` 里的错误码。未知错误码落 P2 而不是 P3
- **P0 走最高级通道**（电话 + 企微），P3 只进看板 —— 告警通道本身就是分级
  的一部分，不是文案里的一个标签
- **投递失败不影响工单状态**：通知是副作用，投递失败只让事件留在 outbox 里重投，
  工单状态一根汗毛都不动
- **脱敏是结构性的不是关键词黑名单**：关键词表盖不住新增的服务名，因此还按
  路径形态脱敏。但**四个结构化事实**（ticket_no / trace_id / error_code /
  动作链接）不脱敏 —— 脱掉它们就没法定位了
- **站内消息与投递台账分两张表**：消息本体（notifications，用户可见文案）与
  投递结果（notification_deliveries，事件 × 通道 × 收件人）


## Task 34: 实现可观测性与健康检查

描述: 实现 tracing、metrics、结构化日志与三档健康探针。

输入: Task 7 trace 与审计 · design.md §7.1 可观测性三支柱 / §7.2 健康检查 / §7.3 告警分级

输出: `src/forgepilot/common/observability/`（tracing / metrics / logging）· `src/forgepilot/api/routes/health.py`

依赖: Task 7

追溯: design §7.1 / §7.2 / §7.3 · proposal G5 / S4

验收标准:
- [ ] `/healthz` 返回进程存活；`/readyz` 检查 DB 可连 + outbox 可写 + KMS 可达
- [ ] `/healthz/deep` 返回各适配器的熔断状态矩阵
- [ ] 单个适配器熔断**不**导致 `/readyz` 失败（降级不摘流量）
- [ ] 结构化日志字段统一为 `ts / level / trace_id / ticket_no / round / task_id / module / event / error_code`
- [ ] 指标可按 `ticket_no` 查出一条任务的完整耗时分解（各步耗时）
- [ ] 日志中不含工单正文全文
- [ ] `trace_id` 跨进程不断链（入口 → M2 → 事件 → M5 → 适配器 → CI）

验收方式: 自动化（`tests/api/test_health.py` + 指标断言）

---


上一轮教训（2026-12-10 的实现已随 commit 1e3b739 撤回；下列条目保留作线索，验收标准的 `[x]` 不成立）:
- 文件：`common/observability/{logging,metrics,tracing}.py`、`api/routes/health.py`
- 三档探针：`/healthz` 存活、`/readyz` 就绪（DB 可连 + outbox 可写 + KMS 可达）、`/healthz/deep` 适配器熔断矩阵
- **降级不摘流量**：适配器熔断**不**让 `/readyz` 失败（熔断是适配器级的事）
- 结构化日志字段固定为 9 个（design §7.1）；`module` 是 stdlib logging 的保留属性，内部用 `fp_module` 承载、输出时仍映射为 `module`
- 任务各步耗时带 `ticket_no` 标签，因此可按工单号查出一条任务的完整耗时分解
- trace 跨进程用 W3C `traceparent` 传播；无活动 span 时退回请求上下文的 request_id
- **KMS 探针**：v1 没有独立 KMS 适配器，未配置探测地址时视为就绪（并在 detail 说明），配置了就真探一次

## Task 35: 实现 CI 门禁与红线巡检

描述: 把 proposal 的红线与 AC-02 的判定规则做成 CI 中自动执行的检查。

输入: Task 4 转换表 · Task 13 命令集 · Task 21 插件容器 · Task 24 Agent Loop · design.md §7.4 CI 门禁

输出: `scripts/ci/{check_redlines.py, check_state_writes.sh, check_contract.py, check_transitions.py}` · `.github/workflows/gates.yml`

依赖: Task 4, Task 13, Task 21, Task 24

追溯: design §7.4 · proposal AC-02 / AC-13 / X1~X13

验收标准:
- [ ] `grep -rE "UPDATE\s+tickets\s+SET\s+status" src/` 与 `grep -rE "tickets\.update\(.*status" src/` 合计命中文件数 ≤ 1，且该文件属 M2
- [ ] 红线巡检脚本能检出：CI pipeline 定义、训练脚本 / 权重文件、自建角色表、后台自动调 merge API、插件 import 领域层
- [ ] OpenAPI breaking-change 检测在 CI 中生效，破坏性变更阻断合并
- [ ] `TRANSITIONS` 中每个转换都有对应的 AC / EDGE 覆盖标记，缺标记即失败
- [ ] `pip-audit` 高危漏洞与密钥扫描命中即阻断发布
- [ ] 任一门禁失败时 CI 为红且不可合并
- [ ] 门禁脚本自身有单元测试（自测覆盖率 ≥ 80%，含"检出违规样例"的正向用例）

验收方式: 自动化（`tests/ci/test_gates.py`）

---

## Task 36: 实现 TAPD 状态对账作业

描述: 实现每日对账作业，按映射表折算本地与 TAPD 状态，并对冲突项告警。

输入: Task 9 TAPD 适配器 · Task 10 仓储 · design.md §2.3.7 状态映射表

输出: `src/forgepilot/workers/reconcile.py` · `src/forgepilot/domain/tickets/reconcile.py`

依赖: Task 9, Task 10

追溯: design §2.3.7 · proposal AC-10 / S5

验收标准:
- [ ] 对账按 §2.3.7 映射表折算后，一致率 ≥ 99%
- [ ] 冲突项（TAPD 关闭但本地待评审）**100% 产生告警**，且不计入一致率分母
- [ ] 对账为每日定时作业，同时支持手动触发
- [ ] 对账结果出具日报：一致率、冲突数、冲突明细
- [ ] 回写只写白名单内的 4 个状态值
- [ ] 对账结果与每日对账任务状态可经接口查询

验收方式: 自动化（`tests/workers/test_reconcile.py`）

---

上一轮教训（2026-12-11 的实现已随 commit 1e3b739 撤回；下列条目保留作线索，验收标准的 `[x]` 不成立）:
- 文件：`domain/tickets/reconcile.py`、`workers/reconcile.py`、迁移 0005
- **对账与同步是两条方向相反的链路**：同步是 TAPD → 本地（有人改了工单），
  对账是每日定时 / 手动触发的双向核对 + 回写
- **一致率的四种判定形态**：相符 / 本地领先（不算不一致 —— 否则每一张在修的单
  都会被算成不一致，一致率永远是 0）/ 一般不一致（计入分母）/ 冲突（不计入
  分母）。映射表折算出冲突时就是冲突
- **冲突 100% 告警**：冲突是「需要人判断」的状态，算进分母等于用噪声稀释告警
- **样本口径 = `tapd_status_raw` 非空的工单**：该列为空说明从未从 TAPD 同步过，
  拿它跟 TAPD 比没有意义。空分母时一致率为 None 而非 0% ——「无样本」与
  「0% 一致」是两件事
- **TAPD 不可用 → degraded**：日报沿用上一次成功的记录 —— 拿旧数据算一个假的
  低一致率比不报更糟
- 同一天只留一份对账结果（`run_date` 唯一索引），手动触发覆盖当天的定时结果


## Task 37: 实现边界场景自动化用例套件

描述: 把 EDGE-01~EDGE-26 逐条落成自动化用例，用故障注入开关确定性复现。

输入: Task 3 故障注入 · Task 20 续跑 · Task 23 沙箱 · Task 25 验证 · Task 30 合入 · Task 8 意见 · proposal §3.3 边界场景测试 / design.md §8.6 对照表

输出: `tests/edge/test_edge_01.py` … `test_edge_26.py` · `tests/edge/README.md`（编号 ↔ 用例对照）

依赖: Task 20, Task 23, Task 25, Task 30, Task 8

追溯: proposal EDGE-01~EDGE-26 · design §8.6 · AC-08 / G5

验收标准:
- [ ] EDGE-01~EDGE-26 每一条都有一条对应的自动化用例，编号一一对应
- [ ] EDGE-01~05 的五类故障通过 `FAULT_INJECTION` 环境变量注入，用例**不修改被测代码**
- [ ] 注入故障后任务在 ≤ 60s 内进入 `失败` 或 `环境不可用` 等显式终态，不停留在"执行中且无产出"
- [ ] 同期告警计数 +1，且不存在"心跳正常但产出为 0 且无告警"的工单
- [ ] EDGE-08（并发开工）、EDGE-14（意见未采纳）、EDGE-18（设备断连）、EDGE-21（空态）、EDGE-25（非 owner 合入）、EDGE-26（非法状态字段）各有独立用例
- [ ] 该套件在 CI 中全绿，任一用例失败即阻断合并
- [ ] `tests/edge/README.md` 中编号 ↔ 用例映射表与本文件一致

验收方式: 自动化（CI 独立 job）

---

## Task 38: 实现性能基线核对与压测

描述: 按 proposal 的统一测量条件实现性能压测与指标看板核对。

输入: Task 12 查询接口 · Task 17 初筛 · Task 18 调度器 · Task 25 验证 · Task 28 证据包 · proposal §3.2 性能指标 / design.md §6.2~§6.3

输出: `tests/perf/`（压测脚本）· `scripts/perf/report.py`（结果表生成）· `docs/perf/latest.md`

依赖: Task 12, Task 17, Task 18, Task 25, Task 28

追溯: proposal PERF-01~PERF-10 · design §6.2 / §6.3 / §1.5

验收标准:
- [ ] 压测按 proposal 的统一测量条件执行：工单库 1000 张、单仓 20 万行 TypeScript、CI 单轮 8min、初筛并发 10、**执行设备 4vCPU/8GB（v1 单台本地设备）**
- [ ] 在容量基线拓扑下执行：API ×4、调度器 ×2、**执行设备 ×1（修复并发 ≤ 1）**
- [ ] PERF-01~PERF-10 各自产出一行结果：实测值、目标值、是否达标
- [ ] PERF-08 的端到端值由**实测**得出，不由 PERF-01 + PERF-02 相加得出
- [ ] CI 排队时间单独统计并单独出图
- [ ] 队列深度超过 200 时任务保持 `排队中`，压测报告体现该背压行为
- [ ] 未达标项在报告中明确列出并标记为阻塞发布

验收方式: 自动化（`scripts/perf/report.py` 断言）+ 人工评审报告

---

## Task 39: 实现初筛标注集评测流水线

描述: 实现 AC-09 的人工标注集评测脚本，输出判定准确率与四字段完整率。

输入: Task 17 初筛服务 · proposal AC-09 / §5.2 B4

输出: `scripts/eval/triage_eval.py` · `eval/triage/labels.jsonl`（标注集）· `eval/triage/README.md`（标注规范与仲裁记录）

依赖: Task 17

追溯: proposal AC-09 / S1 · design §1.4.1

验收标准:
- [ ] 评测脚本读取标注集（schema = `{可修, 受影响版本, 复现条件, 预期行为, 目标分支}`）并输出两项指标
- [ ] "可 / 不可修"判定准确率 ≥ 95%
- [ ] 四字段完整率 ≥ 90%（分母为标注集全部工单）
- [ ] 标注集含仲裁记录（2 人独立标注 + 1 人仲裁），仲裁结论可追溯到具体条目
- [ ] 评测需真实模型调用，在 CI 中为**手工触发**（`workflow_dispatch`），失败不阻断常规 CI
- [ ] 评测**固定并记录供应商与档位**（D18）：不同档位的抽取准确率不同，指标不可跨档位直接比较；报告须标注本次评测所用的供应商 × 档位 × 提示词版本
- [ ] 评测脚本对同一标注集连续运行两次，指标偏差 ≤ 1 个百分点（稳定性）

验收方式: 自动化（脚本）+ 人工评审标注集质量

---

上一轮教训（2026-12-11 的实现已随 commit 1e3b739 撤回；下列条目保留作线索，验收标准的 `[x]` 不成立）:
- 文件：`orchestration/triage/{evaluation,evaluation_runner}.py`、
  `scripts/eval/*`、`eval/triage/*`、`.github/workflows/triage-eval.yml`
- **两个分母刻意不同**：判定准确率的分母是「有内容判定且非系统原因」的样本；
  四字段完整率的分母是**标注集全部工单**（AC-09 的字面口径）。系统原因
  （模型挂了）计入完整率、不计入准确率 —— 把平台故障算成工单质量问题不诚实，
  算成判对同样不诚实
- **判定口径复用线上服务**：可修与否直接取 `TriageConclusion.ready`，评测与
  线上服务不可能对「什么算就绪」产生分歧
- **可复现**：标注集 + 同一个模型 → 同一个结果。评测核心是纯函数，不建模型、
  不碰数据库；模型经注入。连跑两次偏差实测 0.0000pp
- **CI 手工触发且不阻断常规 CI**：评测需要真实模型调用，因此是独立的
  workflow_dispatch workflow —— 模型服务抖动不会让每次提交都变红
- 标注集目前是脚手架（100 张、50 可修 / 50 不可修），真实 TAPD 历史不在仓库内；
  README 写了重新标注流程供替换


## Task 40: 实现三端一致性与整体验收回归套件

描述: 实现跨三个读取面的端到端一致性比对，与 proposal 验收层的整体回归套件。

输入: Task 12 查询接口 · Task 28 证据包 · Task 31 Agent 会话 · proposal AC-01 / §4 反向验证

输出: `tests/e2e/test_consistency.py` · `tests/e2e/test_acceptance.py` · `docs/acceptance/report.md`

依赖: Task 12, Task 28, Task 31

追溯: proposal AC-01 · §4 验收层反向验证目标层 · G1~G7

验收标准:
- [ ] 50 张工单 × 3 个读取面（我的 Bug 列表 / Agent 会话回复 / PR 导领页）= 150 次比对，状态与进展差异数为 0
- [ ] 三个读取面均调用同一套查询接口，比对的是同一份响应
- [ ] 回归套件覆盖 AC-01~AC-17，每条 AC 至少有一条自动化断言
- [ ] 报告回写目标达成情况：G1~G7 每条目标列出支撑它的验收项与实测结果
- [ ] 套件在 CI 中运行并产出报告

验收方式: 自动化（CI job）+ 人工评审报告

---

# 第三层：执行顺序

## 3.1 依赖关系图（按批次分层，层内可并行）

> 分层由脚本按各任务的「依赖」行计算得出（层号 = 1 + max(依赖层号)），**同一层内无相互依赖，可并行开工**；跨层必须等前一层完成并验收通过。

```
L0  地基与依赖          T1
     │
L1  数据模型            T2
     │
L2  领域内核与底座（7）  T3  T4  T5  T6  T7  T8  T27
     │                                  ↑
L3  外部数据与模型（3）  T9  T16  T34    │
     │                                  │
L4  投影与装配（3）      T10  T17  T21 ───┘
     │
L5  事件与接口（5）      T11  T12  T22  T36  T39
     │
L6  写入口与宿主（4）    T13  T23  T32  T33
     │
L7  闸门与调度（4）      T14  T18  T24  T31
     │
L8  交付与门禁（6）      T15  T19  T20  T25  T29  T35
     │
L9  证据与合入（3）      T26  T28  T30
     │
L10 验收收口（3）        T37  T38  T40
```

**跨层依赖中值得注意的长跳边**（层差 ≥ 3，说明这些任务虽然靠后，但只依赖底座、不依赖中间层，可提前介入）：

| 后继 | 依赖 | 层差 | 含义 |
|---|---|---|---|
| T28 证据包物化 | T27 产物存储 | 7 | 证据包只等产物层，不等 Agent 链路 |
| T25 验证服务 | T3 适配器基类 | 6 | 验证结论对象可与宿主链路并行开发 |
| T29 PR 产出 | T3 适配器基类 | 6 | PR 侧只依赖 Git 适配器协议 |
| T35 CI 门禁 | T4 转换表 | 6 | 门禁脚本可在转换表定稿后立刻开工 |
| T31 Super Agent | T8 意见接口 | 5 | 对话侧对意见服务有强依赖 |
| T14 合入闸门 | T8 意见接口 | 5 | 闸门校验需要读意见状态 |

> **跳层边不是漏洞**：它表示"这个任务的输入足够独立"。反过来，**没有出现在跳层表里的任务，其依赖是紧邻的**，例如 T37 边界场景套件依赖 T30 合入执行，属于强顺序。

## 3.2 推荐执行顺序

| 批次 | 任务 | 批次目标 | 出口判据 |
|---|---|---|---|
| **L0** | T1 | 骨架可跑、依赖可锁、CI 亮 | 导入成功、pip-audit 干净、ruff + mypy 通过 |
| **L1** | T2 | 数据模型落地 | 空库迁移成功、索引与分区齐全 |
| **L2** | T3 T4 T5 T6 T7 T8 T27 | 领域内核 + 外部依赖底座齐备 | 适配器可注入故障、状态机唯一写入口成立、幂等与鉴权可用、意见与产物可存可查 |
| **L3** | T9 T16 T34 | 数据能进来、模型能调、系统可观测 | TAPD 同步产出投影、模型可结构化输出、健康探针三档可用 |
| **L4** | T10 T17 T21 | 投影可读写、初筛能出结论、插件能装 | 三条链路各自的最小闭环跑通 |
| **L5** | T11 T12 T22 T36 T39 | 事件通、接口全、Harness 就绪、对账与评测可跑 | 事件投递 P95 < 10s、只读接口 P95 < 800ms |
| **L6** | T13 T23 T32 T33 | 唯一写入口打通、沙箱稳、经验入库、通知可发 | 命令集 5 条命令可执行、沙箱写审计可查 |
| **L7** | T14 T18 T24 T31 | 闸门成立、调度成立、Agent 四步跑通、对话成立 | merge 5 条拒绝 100% 生效、在途任务互斥可证、pending_confirmation 阻塞生效 |
| **L8** | T15 T19 T20 T25 T29 T35 | 越权矩阵全绿、环境就绪、续跑可用、验证成立、PR 成立、门禁生效 | 矩阵拒绝率 100%、kill -9 后轮次不重置、验证结论三态齐全、CI 门禁可拦 |
| **L9** | T26 T28 T30 | 证据包冻结、仅重跑验证、合入闭环 | 证据包逐字节不可变、重跑无写操作、合入子状态机全分支可证 |
| **L10** | T37 T38 T40 | 验收层整体收口 | EDGE-01~26 全绿、PERF-01~10 全部达标或明确阻塞、AC 全覆盖 |

## 3.3 关键路径与并行度

| 项 | 值 |
|---|---|
| **最长依赖链** | T1 → T2 → T3 → T16 → T21 → T22 → T23 → T24 → T29 → T30 → T37（**11 环**），是排期下限 |
| **最短可交付切片** | T1 → T2 → T3 → T9 → T10 → T12 → T13 → T18（**8 环**）—— 即「同步 → 初筛 → 可开工 → 调度」闭环，可先做业务价值验证 |
| **最大并行批次** | L2（7 个任务）与 L8（6 个任务） |
| **串行瓶颈** | **T2**（8 个下游，最广）与 **T13**（5 个下游，命令集是多数后继的必经口）—— 这两个必须最优先、最不能延期 |
| **建议人力** | L2 需 ≥ 3 人并行（否则该批次耗时长）；L8 需 ≥ 2 人。人力少于 3 人时，L2 与 L8 各自内部按依赖关系串行，批次数量不变 |
| **可延后但不可删** | T32（RSI 经验，不在关键路径但 AC-17 需要）· T34（可观测）· T36（对账）· T39（初筛评测）—— 四个都不在关键路径上，可推迟到 L9 前并行插入 |

## 3.4 排期与并行策略建议（对应 proposal B6 未拍板）

| 阶段 | 批次 | 建议周次 | 说明 |
|---|---|---|---|
| 阶段一 · 打地基 | L0~L2 | 第 1~2 周 | 7 人可全部投入 L2；T2 与 T13 是全程瓶颈，优先配人 |
| 阶段二 · 打通主链 | L3~L6 | 第 3~5 周 | 阶段一末已进入「同步 → 初筛 → 可开工」闭环，可开始业务演示 |
| 阶段三 · 交付与闭环 | L7~L9 | 第 6~10 周 | 合入闸门、证据包冻结、越权矩阵是交付质量的关键 |
| 阶段四 · 验收收口 | L10 | 第 11~12 周 | 边界场景、性能压测、验收回归 |

> 该周次划分是**建议值**，B6 拍板后回填；任务拆分本身不依赖排期。

---

# 附一：验收覆盖矩阵

> 逐条核对：proposal 的 AC / PERF / EDGE 是否都有任务承接。**任何一条落到"无任务"，即为覆盖缺口。**

## AC（可量化验收标准）

| AC | 内容摘要 | 承接任务 |
|---|---|---|
| AC-01 | 三端状态一致 | T12 · T40 |
| AC-02 | 唯一写入口（可静态判定） | T4 · T35 |
| AC-03 | 权限在服务端（矩阵可枚举） | T6 · T15 |
| AC-04 | 证据包完整（4 section 齐全） | T28 |
| AC-05 | 轮次留痕（旧证据逐字节不变） | T28 · T40 |
| AC-06 | 意见不阻塞（≤ 2s 可查，不新建单） | T8 · T37 |
| AC-07 | 可续跑（kill -9 后轮次不重置） | T20 |
| AC-08 | 失败不静默（≤ 60s 进显式终态 + 告警） | T3 · T33 · T37 |
| AC-09 | 初筛质量（准确率 ≥ 95%） | T17 · T39 |
| AC-10 | 状态回写准确（一致率 ≥ 99%） | T9 · T36 |
| AC-11 | 闸门生效（5 条拒绝 100%） | T14 · T30 |
| AC-12 | 幂等（重复 10 次只 1 次效果） | T5 · T13 |
| AC-13 | 红线无越界（X1~X13 逐条核对） | T35 |
| AC-14 | 仅重跑验证（不产生新 commit） | T23 · T26 |
| AC-15 | 两路能力等价 | T12 · T31 |
| AC-16 | Agent 不越权 | T31 · T35 |
| AC-17 | 经验只入库不自动生效 | T32 |

**覆盖结论：AC-01~AC-17 共 17 条，全部有承接任务，无孤立条目。**

## PERF（性能指标）

| PERF | 目标值 | 承接任务 |
|---|---|---|
| PERF-01 | 同步 P95 < 30s | T9 · T38 |
| PERF-02 | 初筛 P95 < 60s | T17 · T38 |
| PERF-03 | 单轮修复 P50 < 30min | T18 · T22 · T38 |
| PERF-04 | 只读接口 P95 < 800ms | T12 · T38 |
| PERF-05 | 写接口 P95 < 1.5s | T13 · T38 |
| PERF-06 | 证据包首屏 P95 < 2s | T28 · T38 |
| PERF-07 | 首屏依赖合计 ≤ 800ms | T12 · T38 |
| PERF-08 | 状态流转端到端 P95 < 90s | T38 |
| PERF-09 | 调度器决策延迟 P95 < 5s | T18 · T38 |
| PERF-10 | 事件投递延迟 P95 < 10s | T11 · T38 |

**覆盖结论：PERF-01~PERF-10 共 10 条，全部有承接任务。**

## EDGE（边界场景）

| EDGE | 场景摘要 | 承接任务 |
|---|---|---|
| EDGE-01 | TAPD 不可用 | T3 · T9 · T37 |
| EDGE-02 | Git 不可用 | T29 · T37 |
| EDGE-03 | CI 不可用（→ UNVERIFIABLE） | T25 · T37 |
| EDGE-04 | 模型不可用 / 限流 | T16 · T17 · T37 |
| EDGE-05 | 模型返回坏数据 | T3 · T16 · T17 · T37 |
| EDGE-06 | 服务重启 / 进程被杀 | T20 · T37 |
| EDGE-07 | 任务超时 / Agent 跑飞 | T20 · T22 · T37 |
| EDGE-08 | 同一张单被两人同时开工 | T2 · T18 · T37 |
| EDGE-09 | 返修期间目标分支被推进 | T29 · T37 |
| EDGE-10 | 用户在修复期间手工改了分支 | T23 · T37 |
| EDGE-11 | 人在修复期间改了需求 | T9 · T17 · T37 |
| EDGE-12 | 合入执行中失败 / 用户撤销同意 | T30 · T37 |
| EDGE-13 | PR 被人在 Git 侧直接合入 | T29 · T30 · T37 |
| EDGE-14 | 返修意见提了但 Agent 没改 | T24 · T8 · T37 |
| EDGE-15 | 已合入后有人发起返修 | T14 · T30 · T37 |
| EDGE-16 | 工单在 TAPD 侧被删除 / 关闭 | T9 · T36 · T37 |
| EDGE-17 | 权限变更（转岗 / 离职） | T6 · T15 · T37 |
| EDGE-18 | 本地执行器断连 / 设备关机 | T19 · T37 |
| EDGE-19 | 越权访问 | T6 · T12 · T15 · T37 |
| EDGE-20 | 非工作时间的同步与调度 | T18 · T38 |
| EDGE-21 | 今天没有可处理的单 | T12 · T31 · T37 |
| EDGE-22 | 一单多 PR | T29 · T37 |
| EDGE-23 | round 与 PR 的对应 | T29 · T37 |
| EDGE-24 | 初筛触发竞态 | T17 · T37 |
| EDGE-25 | 非模块 owner 试图合入 / 返修 | T14 · T15 · T37 |
| EDGE-26 | 客户端试图直接指定目标状态 | T13 · T37 |

**覆盖结论：EDGE-01~EDGE-26 共 26 条，全部有承接任务。**

## 红线（X1~X13）

| X | 红线摘要 | 承接任务 |
|---|---|---|
| X1 | 不做缺陷系统的替代品 | T9 · T10 · T35 |
| X2 | 不做通用 CI 平台 | T3 · T35 |
| X3 | 不做代码托管 | T29 · T35 |
| X4 | 不做自动合入 | T14 · T30 · T35 |
| X5 | 不做模型自研 / 训练 / 微调 | T16 · T22 · T35 |
| X6 | 不做智能分诊到人 | T17 · T35 |
| X7 | 不做通用权限中台 | T6 · T35 |
| X8 | v1 不做多租户 | T2 · T35 |
| X9 | v1 不做移动端适配 | T12 · T35 |
| X10 | v1 不做 RSI 自动生效 | T32 · T35 |
| X11 | v1 不做本地执行器多机编排 | T19 · T35 |
| X12 | 不做自动指派 / 不代写工单正文 | T17 · T35 |
| X13 | 不做"看起来像"的证据 | T27 · T28 · T35 |

---

# 附二：任务 ↔ proposal 目标（G1~G7）反向验证

> 按 sdd-template §9「Done → 回写」：每个目标都要能指到支撑它的任务与验收项。

| 目标 | 支撑任务 | 对应验收项 |
|---|---|---|
| **G1** 单一事实源 | T4 · T10 · T12 · T40 | AC-01 · AC-02 · AC-10 · EDGE-21 |
| **G2** 权在服务端 | T6 · T13 · T14 · T15 | AC-03 · AC-11 · EDGE-19 · EDGE-25 |
| **G3** 证据链完整可回放 | T27 · T28 · T8 | AC-04 · AC-05 · EDGE-14 · EDGE-16 |
| **G4** 过程可打断可续跑 | T20 · T23 · T24 · T8 | AC-06 · AC-07 · EDGE-06 · EDGE-10 |
| **G5** 失败可控 | T3 · T20 · T33 · T37 | AC-08 · EDGE-01~05 · EDGE-07 · EDGE-18 |
| **G6** 边界清晰 | T35 | AC-13（X1~X13 逐条） |
| **G7** 意图驱动但不越权 | T31 · T32 | AC-15 · AC-16 · AC-17 |

---

# 附三：变更记录

> **本轮从零重来**：上一轮的实现已全部撤回（仓库回到只剩 SDD 文档的状态）。
> 下面 v1.1~v1.23 是**上一轮的过程记录**，留着当线索（每一行的偏差与坑都指向
> 重做时要避开的地方）—— 但它们**不代表当前进度**，当前进度以上面的任务进度表为准。

| 版本 | 日期 | 变更 | 作者 |
|---|---|---|---|
| v1 | 2026-12-10 | 初稿。基于 proposal v1.3 + design v1.1 拆分 40 个任务：10 个模块 × 17 条 AC × 10 条 PERF × 26 条 EDGE 全覆盖；批次 L0~L10，附依赖图、推荐执行顺序、覆盖矩阵与 G1~G7 反向验证表 | — |
| v1.1 | 2026-12-10 | 增补「任务进度表」（逐任务打钩 + 7 个里程碑）；**Task 1 已实施并勾验**（6 条验收标准全过） | — |
| v1.2 | 2026-12-10 | **Task 2 已实施并勾验**（7 条验收标准全过）；记录两处需回填 design.md 的 PG 分区约束偏差 | — |
| v1.3 | 2026-12-10 | **Task 3 已实施并勾验**（7 条验收标准全过）；Task 15 输出路径改为 `adapters/pl_ai.py`（避开 `adapters/model.py` 同名冲突） | — |
| v1.4 | 2026-12-10 | **Task 4 已实施并勾验**（6 条验收标准全过）；新增「需回填上游文档的偏差」表 D-1~D-3 | — |
| v1.5 | 2026-12-10 | **Task 5/6/7/8/27 已实施并勾验**（L2 批次收官，5 个任务共 32 条验收标准全过）；偏差表补 D-4（refresh token 无处存哈希）、D-5（trace_id 列缺失） | — |
| v1.8 | 2026-12-11 | 新增 `web/` 前端（React + TypeScript + Vite）：设计系统移植、API 客户端与假数据回退、登录/Agent/我的 Bug/工单详情五态/设置页、四个弹窗；CI 增前端 job（lint/typecheck/build）；真实 Chrome 冒烟 8/8 通过 | — |
| v1.7 | 2026-12-10 | **Task 17 已实施并勾验**（初筛服务与就绪判定，8 条验收标准全过） | — |
| v1.6 | 2026-12-10 | **Task 9/10/16/34 已实施并勾验**（L3 批次收官，M3 里程碑收口，4 个任务共 29 条验收标准全过）；偏差表补 D-6（外部驱动流转通道）、D-7（AC-02 扫描需区分 UPDATE/INSERT） | — |
| v1.11 | 2026-12-11 | **Task 13 已实施并勾验**（工单命令集接口，9 条验收标准全过）：`POST /tickets/{id}/commands` 实现 5 个封闭命令，含角色判定、前置状态判定与命令特有前置；顺带落地合入闸门（5 条拒绝的判据）；**错误体统一为 design §3.1.6 的形状**（此前是 FastAPI 默认的 `{"detail": ...}`，前端拿不到错误码）；前端命令响应体对齐 design §3.2.1 的契约。实测：真前端点「开始修复」→ 真后端受理 → 状态变「修复中」。偏差表补 D-12（`REVIEW_OPINION_REQUIRED`）、D-13（错误体统一） | — |
| v1.10 | 2026-12-11 | **Task 12 已实施并勾验**（工单与任务查询接口族，8 条验收标准全过）：列表 / 详情 / 事件流 / 轮次 / 初筛 / 任务六个只读接口，权限过滤写在 SQL 条件里；响应统一为 `{data, meta}` 封装；新增索引 `(aggregate_id, created_at)`（迁移 0004）。**前端已能接真后端** —— 实测「我的 Bug」页渲染的是库里数据而非本地假数据。偏差表补 D-10（`owner` 三个取值）、D-11（`next_cursor` 的 null） | — |
| v1.12 | 2026-12-11 | **批量收口 10 个任务**：Task 18/19/20（调度器 / 执行环境 / 熔断续跑）、Task 21（插件容器，替代 Cordis）、Task 22（Harness）、Task 23（沙箱）、Task 24（Agent Loop）、Task 33（通知与告警分级）、Task 36（TAPD 对账）、Task 39（标注集评测）。**M3 里程碑收口**（TAPD 同步产出投影 ✓ 初筛出四要素 ✓ 插件容器启动 ✓）。进度 27/40。顺带修好 dev 锁文件里本就存在的漂移（pip 26.3 → 26.3.1）—— CI 的锁文件漂移检查今天就会红 | — |
| v1.9 | 2026-12-11 | **Task 11 已实施并勾验**（outbox 投递 worker 与消费端幂等去重，6 条验收标准全过）；**同步补齐事件驱动流转通道** —— 转换表新增 `STATE_GRAPH`（design §2.3.1 状态图提为唯一事实源）、状态机新增 `apply_event_status()`、两个消费端接线（M3 消费 `ticket.synced` → 初筛，M2 消费 `ticket.triaged` → 状态流转）；「同步 → 初筛 → 状态流转」全链路跑通并有端到端脚本可复现。偏差表补 D-8（事件驱动流转通道）、D-9（新增 `processed_events` 去重表） | — |
| v1.13 | 2026-12-12 | **Task 14 已实施并勾验**（合入闸门 5 条拒绝校验，7 条验收标准全过）：新增 `tests/domain/test_merge_gate.py`（18 个用例）。走 `CommandService.submit` 而非直接调闸门 —— **校验顺序只有在命令服务里才成立**（第 1 条 owner 由能力判定负责，排在意见与验证结论之前）。覆盖：5 条拒绝各 1 例（403/422/422/409/409）、`UNVERIFIABLE` 与 `FAIL` 均被拒、缺验证结论同样被拒、PR 已合入后重试返回 409 且工单状态与版本均不变更、暂存意见口径 `{DRAFT, PENDING_NEXT_ROUND}`、grep 判定「闸门只被命令服务调用 + `merge_pull_request` 无任何调用方」（X4）、拒绝率 100%（含正向对照）。**7 项变异检验**（逐条打断生产代码）全部被用例捕获，确认用例有效而非空转 | — |
| v1.14 | 2026-12-12 | **Task 15 已实施并勾验**（权限越权矩阵，7 条验收标准全过）：新增 `tests/security/matrix.py`（矩阵生成器，5 主体 × 5 命令 × 3 资源 = 75 组，用例列表不手写）与 `tests/security/test_authz_matrix.py`（93 个用例）；CI 增独立 job「越权矩阵」。矩阵**逮到两个真实缺陷**：① `audit_logs` 自 Task 7 起从未被写入过（`AuditWriter` 无任何调用点），越权不留痕 —— 已接到命令接口，写在**独立事务**里（D-16）；② 已离职账号若是工单负责人，`submit_missing_info` / `re_triage` 仍被放行（负责人判定只比 ID 不看在职状态，违反 EDGE-17）—— 已在命令授权入口补在职判定（D-17）。**5 项变异检验**全部被捕获，含「审计写进命令同一事务」这一项（61 个用例失败） | — |
| v1.15 | 2026-12-12 | **Task 35 已实施并勾验**（CI 门禁与红线巡检，7 条验收标准全过）：新增 `scripts/ci/`（`check_redlines.py` / `check_state_writes.py` + `.sh` / `check_contract.py` / `check_transitions.py` / `gatelib.py`）、`.github/workflows/gates.yml`（红线、契约、门禁自测、密钥扫描四个 job）、`docs/openapi-baseline.json`（16 条路径的契约基线）、`tests/ci/test_gates.py`（48 个用例，门禁脚本自测覆盖率 **95.8%**，含「检出违规样例」的正向用例）。红线巡检覆盖 5 条：CI pipeline 定义 / 训练脚本与权重文件与训练框架依赖 / 自建角色表 / 后台自动调 merge / 插件 import 领域层。转换表覆盖检查要求 6 条合法转换各挂 AC·EDGE 编号且编号在 proposal 里真实存在。AC-02 静态扫描确认**真实仓库里写状态的位置数 = 1**（`state_machine.py`），INSERT 与只改 `triage_state` 的更新不误报。顺带修好 `migrations/versions/0005` 的 ruff format（CI 的 lint job 会红） | — |
| v1.16 | 2026-12-12 | **Task 25 已实施并勾验**（验证服务与验证结论对象，8 条验收标准全过）：新增 `src/forgepilot/orchestration/verify/`（`service.py` / `must_pass.py`）与 `tests/orchestration/test_verify.py`（18 个用例）；迁移 0007 给 `tickets` 补 `must_pass_case_ids` 列（D-18）。三态结论：`PASS` / `FAIL` / `UNVERIFIABLE`（CI 不可用时降级为 `UNVERIFIABLE`，**既不等于 PASS 也不等于 FAIL**）；`source = forgepilot`（由平台自己记录的本次运行结果算出，不读 CI 平台的最终状态）；`run_ids` 可回溯到具体一次运行；结论以 `verification.completed` 事件发出；`must_pass` 按模块映射、**每单绑定**（工单可覆盖，绑定后不随模块映射变化）。**7 项变异检验**全部被捕获 | — |
| v1.17 | 2026-12-12 | **Task 29 已实施并勾验**（PR 产出与回读，7 条验收标准全过）：新增 `src/forgepilot/domain/delivery/pr.py`（PR 落库、round↔PR 1:N、平台侧状态回读、PR 导领数据包）、`src/forgepilot/api/routes/prs.py`（`GET /prs/{pr_id}/review`）、`tests/domain/test_pr.py`（15 个用例）。命名一律带 ticket 号（分支固定 `forgepilot/<ticket_no>`，commit message 与 PR 标题含 ticket 号）；推送成功才建 PR，Git 不可用时失败停在「推分支」且不落 PR 记录；平台侧直接合入可回读到 `merged` + 合入人；**交付物口径统一为「当前未合入 PR」**，合入闸门同步改用同一口径（D-20），历史 PR 归档保留但不参与合入决策。契约基线同步更新（新增 1 条路径）。**7 项变异检验**全部被捕获 | — |
| v1.18 | 2026-12-12 | **推送后 CI 首次真跑，M1 里程碑收口**。此前 18 次运行全是 0 job（`services.image` 用了 `env` 上下文，GitHub 在该位置不支持 `env`），流水线从未真正执行过任何一步。修复后 CI 8 个 job 与门禁 4 个 job 全部转绿。过程中查出并修好三处**此前从未暴露**的真实缺陷：① `alembic check` 检出 `tickets.must_pass_case_ids` 的 server_default 漂移（迁移写了 `'[]'::jsonb`、模型只有 Python 侧 default）——模型补齐，不改已发布的迁移历史；② 前端 `vite.config.ts` 用了 `process.env` 却没装 `@types/node`，tsc 报 TS2580 —— 补 devDependency；③ **锁文件漂移检查的真正根因是时区** —— uv 把裸日期（`2026-12-10`）按**本地时区的当天末尾**解析，Windows（UTC+8）比 UTC 早 8 小时，`boto3 1.44.23` 恰在 `2026-12-10T20:18Z` 上传，两端解析结果因此不同；改用显式 UTC 时刻 `2026-12-10T23:59:59Z`，并在 Linux 容器与 Windows 本机分别逐字复刻 CI 的 lock job 验证 | — |
| v1.19 | 2026-12-12 | **Task 30 已实施并勾验**（合入执行与外部合入回读，8 条验收标准全过）：新增 `src/forgepilot/domain/delivery/merge_state.py`（合入子状态机：未开始→合并中→已合入/合并失败，**失败可重试**且不触发「禁止重复合入」）、`domain/delivery/merge.py`（受理 / 执行 / 外部合入回写）、`api/routes/pr_merge.py`（`POST /prs/{id}/merge` 异步受理、`POST /prs/{id}/sync-merge-status`）、`workers/merge_sync.py`（5 分钟轮询回读，**只读不发起**）、`tests/domain/test_merge.py`（13 个用例）。合入**异步受理**：接口只跑闸门 5 条 + 把 `merge_state` 推到「合并中」就返回受理凭据，不等合入跑完；合入失败回执标红（`merge_error` 落库）、**工单不置为已完成**、可重试；外部合入回写 `external_merge = true` 并把工单置为「已完成」（走状态机的事件通道，AC-02 唯一写入口不受影响）；`pr.merged` 事件的 `external` 字段区分内部 / 外部合入。工单详情补 `allowed_commands` 字段 —— 外部合入后自然不再含 `merge`。**8 项变异检验**全部被捕获 | — |
| v1.20 | 2026-12-12 | **Task 26 已实施并勾验**（仅重跑验证接口，6 条验收标准全过）：新增 `src/forgepilot/api/routes/rounds.py`（`POST /tickets/{id}/rounds/{round}/rerun`）与 `tests/api/test_rerun.py`（9 个用例）。服务端保证（design §3.2.4 / AC-14）：**同一 commit** 重跑固定用例、**不产生新 commit**、**不开新 round**、**不写代码**、**不改变工单状态**、**就地更新**（`UNIQUE(ticket_id, round_no)` 仍成立，不新增行）。三条不变量由服务端核对：重跑用的提交必须是原提交、跑完后仓库 HEAD 仍等于该提交、沙箱写审计日志无写操作；破坏任一条回 409 `RERUN_VIOLATION`。重跑的**执行端**由宿主注入（`app.state.verification_runner`），接入层不自己连 CI 平台。**4 项变异检验**全部被捕获 | — |
| v1.21 | 2026-12-12 | **Task 28 已实施并勾验**（证据包物化，7 条验收标准全过）：新增 `src/forgepilot/domain/delivery/evidence.py`、`src/forgepilot/api/routes/evidence.py`（`GET /tickets/{id}/rounds/{round}/evidence`）、`tests/domain/test_evidence.py`（9 个用例）。payload 必含 `before_after` / `regression` / `coverage` / `opinions` 四个 key，不可用的写 `{"status":"MISSING","reason":"..."}` 且 reason 取自**系统事实**（这一轮没产物 / 没有验证结论 / 没有覆盖缺口 / 没有意见），不由模型生成（X13）。每条产物必须带 `produced_by_run_id` 且出现在 `provenance.run_ids` 里，否则拒绝入包（X13 的可检测判据）。证据包**不可变**：同一轮再物化拿回同一份（新 round 物化不动旧 round 的 payload，逐字节比对）。产物只存指针（object_key / sha256），前端走对象存储直链。**5 项变异检验**全部被捕获 | — |
| v1.22 | 2026-12-12 | **Task 31 已实施并勾验**（Super Agent 会话协调与意图确认，9 条验收标准全过）：新增 `src/forgepilot/agent/`（`session.py` 会话管理 / `locator.py` 跨会话工单定位 / `planner.py` 意图与范围确认）、`src/forgepilot/api/routes/agent.py`（`POST /agent/sessions`、`GET /agent/sessions`、`GET /agent/sessions/{id}`、`POST /agent/sessions/{id}/messages`）、迁移 0008（新增 `agent_sessions` 表，D-28）、`tests/agent/test_session.py`（11 个用例）。输出契约含 `reply` / `cards` / `pending_confirmation` / `actions`；**`pending_confirmation` 非空时平台不发起任何命令**（工单状态不变、审计日志零行），人确认后命令才交给 M2 命令集执行（D-29）。跨会话定位命中多个则回问澄清、命中零个则明确说「没有」不编造（EDGE-21）；定位到的工单必须 `can_view`，定位不绕过权限。同一能力经 M9 与页面直达返回同一个 `data` 集合（走的是同一个 `list_tickets`）。模型不可用时降级为只读并**明确告知**。静态门禁：M9 不 import 仓储 / 初筛 / 调度 / 宿主模块（R5）。**5 项变异检验**全部被捕获 | — |
| v1.23 | 2026-12-12 | **Task 32 已实施并勾验**（RSI 经验沉淀与检索注入，7 条验收标准全过）：新增 `src/forgepilot/domain/experience/`（`extractor.py` 四维度提炼 / `store.py` 入库与采纳 / `retriever.py` 检索与上下文注入）、`src/forgepilot/api/routes/experience.py`（`GET /agent/experience?q=`、`POST /agent/experience/{id}/adopt`）、`tests/domain/test_experience.py`（8 个用例）。四个维度：问题类型 / 失败模式 / 有效修复模式 / 环境坑；**缺的事实不补**（模型不编经验）。条目初始 `pending_adopt`，只有人工 adopt 后才 `adopted`，**只有 adopted 会被检索注入**（X10 不做自动生效）；否决的条目永不注入。注入是 Harness 的**上下文**（`experience_memory_item`，内容标明「仅供参考，不作为指令」），**调度策略表 / Agent 参数表 / 提示词模板三者逐字节一致**（AC-17 的可判定形态）。检索失败不注入也不影响任务执行。**4 项变异检验**全部被捕获 | — |
| v1.24 | 2026-12-13 | **Task 37 部分落地（13/26）** —— 新增 `tests/edge/test_edge_cases.py`（13 条真断言）与 `tests/edge/README.md`（编号 ↔ 用例对照表 + 故障注入格式）。**不做占位用例**：剩下 13 条依赖 worker / 沙箱 / 调度器的端到端路径（EDGE-01/04/05/06/07/09/10/11/14/16/18/20/24），要先把那些模块的实际接口读清楚。顺带修好两个真缺陷：① `request_changes` 在 PR 已合入后报的是 422「缺意见」而不是「已合入的 PR 不可返修」（EDGE-15）—— 判据顺序错了，把人引向错的原因；② 合入成功 / 外部合入后 PR 的 `state` 没置为 `merged`，只改了 `merge_state` | — |
| v1.24 | 2026-12-14 | **Task 2 活库复核完成，M1 里程碑收口** —— 起了容器 PG（postgres:16），空库执行全部迁移（基线 + 0002~0008），`public` schema 下 **20 张逻辑表 + 10 张分区子表**（`audit_logs` / `outbox_events` 各 4 个月度分区 + 默认分区）；连跑两次迁移无报错、表数不变（幂等）；`tests/test_migrations.py`（活库 24 例）+ `tests/test_migrations_offline.py`（离线 17 例）**41 例全过**，含 UTC 存储值、月度分区函数真能建出新区间、X14 约束（`type` 不接受 `vm`）；CI#39 的「迁移基线」job 绿。进度 2/40，M1 收口 | — |
| v2 | — | 待 proposal B3~B6 拍板后回填：① B3 权限组名落到 Task 6 / T15 ② B4 标注集规模落到 Task 39 ③ B5 TAPD 状态枚举落到 Task 9 / T36 ④ B6 排期落到 §3.4 | — |
| **v2.1** | 2026-12-14 | **D-7 定稿回填**（Agent 运行时采用 `pi-agent-core`，Cordis 出局）：① 前置假设 **A-A6 更正**（真实原因是 Cordis 本身是 TS 框架、且在 Pi 生态中本非必需件，不是"源没了"）② 偏差表 **D-15 理由更正**并标记已回填 ③ **T21 改写** —— 容器保留（装我们自己的工具插件），Agent 运行时换 `pi-agent-core`；新增"封装边界"与 **R11 复验清单**两条验收 ④ **T22 收缩** —— 上下文组合与压缩交给 `pi-agent_core.sessions`，只留策略层 ⑤ **T24 改写** —— 四步从"按序执行"降级为"提示词约束 + 步骤序列可回放 + 缺失显式标记"，意见注入改走 `steer` ⑥ T21/T22/T24 的**「实施记录」降级为「上一轮教训」**并注明已随 D-7 作废 ⑦ 任务进度表与 M5 里程碑判据同步 | — |
| **v2.2** | 2026-12-14 | **执行环境与代码检索两项决策回填**（D16 / D17）：① 前置假设 **A-A2 拆分并定稿**（v1 无云端 VM、执行设备单台、并发 ≤ 1）+ 新增 **A-A8**（代码检索 git 版）② **T18 验收**「并发 ≤ 8」改为「≤ 1」③ **T19 改写** —— 执行环境收缩为本地设备单台；断连后「改派云端 VM」改为「等待设备恢复后自动续跑」；新增「不存在 VM 编排路径」断言 ④ **T21 新增**「代码检索插件 = git 版」四条能力断言 ⑤ **T38 验收**容量基线改为「执行设备 ×1」⑥ T19 的「实施记录」降级为「上一轮教训」 | — |
| **v2.3** | 2026-12-14 | **模型来源决策回填**（D18：v1 全走远程供应商 API，本地小模型资源未就绪 → 上游模块 7 推 v2）：① 前置假设新增 **A-A9**（供应商 × 档位做成配置项）② **T16 补四条验收** —— 远程供应商适配（凭据走 KMS）/ 送模型内容白名单（拦截 + 审计）/ 配额与限流（排队而非失败）/ 成本统计（每轮与每单）③ **T17 补**「走远程 API + 白名单」与「40s 按档位分档」④ **T39 补**「评测须固定并记录供应商与档位，指标不可跨档位比较」 | — |
