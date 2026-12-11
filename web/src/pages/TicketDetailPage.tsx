/** 工单详情：六种状态各有不同的面板与可执行动作。

design §3.3 查询接口族 + §3.2 命令集。可执行动作都走命令集（`start_repair` /
`request_changes` / `merge` / `submit_missing_info` / `re_triage`），
**不可执行的状态只展示、不给按钮**。
 */

import { useCallback, useEffect, useState } from 'react'
import { useNavigate, useParams } from 'react-router-dom'

import { api } from '../api'
import type { Opinion, TicketDetail, TicketEvent, TicketRound } from '../api/types'
import { Modal } from '../components/Modal'
import { StatusTag } from '../components/StatusTag'
import { useToast } from '../state/useToast'

type Dialog = 'start' | 'merge' | 'changes' | 'opinion' | null

const ENVS = [
  { key: 'vm', title: '云端 VM（公司托管）', desc: '公司 VM · 关闭电脑仍能运行。' },
  { key: 'local', title: '我的电脑（本地执行器）', desc: 'WIN-DEV-07 已连接 · 适合本地真机。' },
]

export function TicketDetailPage() {
  const { ticketId = '' } = useParams()
  const navigate = useNavigate()
  const { show } = useToast()

  const [ticket, setTicket] = useState<TicketDetail | null>(null)
  const [rounds, setRounds] = useState<TicketRound[]>([])
  const [events, setEvents] = useState<TicketEvent[]>([])
  const [opinions, setOpinions] = useState<Opinion[]>([])
  const [dialog, setDialog] = useState<Dialog>(null)
  const [env, setEnv] = useState('vm')
  const [comment, setComment] = useState('')
  const [busy, setBusy] = useState(false)

  const reload = useCallback(async () => {
    try {
      const [detail, roundList, eventList, opinionList] = await Promise.all([
        api.getTicket(ticketId),
        api.listTicketRounds(ticketId),
        api.listTicketEvents(ticketId),
        api.listTicketOpinions(ticketId),
      ])
      setTicket(detail)
      setRounds(roundList)
      setEvents(eventList)
      setOpinions(opinionList)
    } catch (error) {
      show(error instanceof Error ? error.message : String(error), 'err')
    }
  }, [ticketId, show])

  useEffect(() => {
    void reload()
  }, [reload])

  const run = useCallback(
    async (command: string, params: Record<string, unknown> = {}) => {
      setBusy(true)
      try {
        const result = await api.submitCommand(ticketId, command, params)
        show(`${command} 已受理：${result.before} → ${result.after}`)
        setDialog(null)
        setComment('')
        await reload()
      } catch (error) {
        show(error instanceof Error ? error.message : String(error), 'err')
      } finally {
        setBusy(false)
      }
    },
    [ticketId, show, reload],
  )

  if (!ticket) {
    return (
      <div className="detail-wrap">
        <div className="empty">加载中…</div>
      </div>
    )
  }

  const round = rounds.find((item) => item.round_no === ticket.current_round) ?? null

  return (
    <div className="detail-wrap">
      <div className="crumb-line">
        <span className="back" onClick={() => navigate('/bugs')}>
          ← 我的 Bug
        </span>
        <span>/</span>
        <span className="mono">{ticket.ticket_no}</span>
      </div>

      <div className="tk-head">
        <div className="row">
          <StatusTag status={ticket.status} />
          <span className="small muted">{ticket.module}</span>
        </div>
        <h1>{ticket.title}</h1>
        <div className="tk-meta">
          <span className="m">
            负责人 <span className="mono">{ticket.owner_principal_id.slice(0, 8)}</span>
          </span>
          <span className="m">
            目标分支 <span className="mono">{ticket.target_branch ?? '—'}</span>
          </span>
          <span className="m">第 {ticket.current_round} 轮</span>
          {ticket.status_reason ? <span className="m">{ticket.status_reason}</span> : null}
        </div>
      </div>

      <div className="two-col">
        <div>
          <StatePanel
            ticket={ticket}
            rounds={rounds}
            onStart={() => setDialog('start')}
            onMissing={() => setDialog('changes')}
            onMerge={() => setDialog('merge')}
            onRetriage={() => void run('re_triage')}
          />
          {opinions.length > 0 ? (
            <div className="panel">
              <div className="panel-h">
                <span className="panel-title">意见</span>
                <span className="small muted">{opinions.length} 条</span>
              </div>
              {opinions.map((opinion) => (
                <div key={opinion.id} style={{ padding: '10px 0', borderBottom: '1px solid var(--border)' }}>
                  <div style={{ fontSize: 13.5 }}>{opinion.body}</div>
                  <div className="small muted" style={{ marginTop: 4 }}>
                    <span className={`tag ${opinion.status === 'PENDING_NEXT_ROUND' ? 'tag-amber' : 'tag-green'}`}>
                      {opinion.status === 'PENDING_NEXT_ROUND' ? '待下一轮处理' : '已处理'}
                    </span>
                    {opinion.anchor?.file_path ? (
                      <span className="mono" style={{ marginLeft: 8 }}>
                        {String(opinion.anchor.file_path)}:{String(opinion.anchor.line_no ?? '')}
                      </span>
                    ) : null}
                  </div>
                </div>
              ))}
            </div>
          ) : null}
        </div>

        <div>
          <div className="panel">
            <div className="panel-h">
              <span className="panel-title">工单信息</span>
            </div>
            <div className="kv">
              <span className="k">工单编号</span>
              <span className="v mono">{ticket.ticket_no}</span>
            </div>
            <div className="kv">
              <span className="k">所属模块</span>
              <span className="v">{ticket.module}</span>
            </div>
            <div className="kv">
              <span className="k">受影响版本</span>
              <span className="v">{ticket.affected_version ?? '—'}</span>
            </div>
            <div className="kv">
              <span className="k">目标分支</span>
              <span className="v mono">{ticket.target_branch ?? '—'}</span>
            </div>
            <div className="kv">
              <span className="k">预期行为</span>
              <span className="v">{ticket.expected_behavior ?? '—'}</span>
            </div>
            {ticket.triage_gaps.length > 0 ? (
              <div className="kv" style={{ alignItems: 'flex-start' }}>
                <span className="k">待补充</span>
                <span className="v">
                  {ticket.triage_gaps.map((gap) => (
                    <div key={gap.field} style={{ marginBottom: 4 }}>
                      <span className="tag tag-amber">{gap.field}</span>
                      <div className="small muted" style={{ marginTop: 3 }}>
                        {gap.reason}
                      </div>
                    </div>
                  ))}
                </span>
              </div>
            ) : null}
            {round ? (
              <>
                <div className="kv">
                  <span className="k">基线 commit</span>
                  <span className="v mono">{round.base_commit ?? '—'}</span>
                </div>
                <div className="kv">
                  <span className="k">产出 commit</span>
                  <span className="v mono">{round.head_commit ?? '进行中'}</span>
                </div>
              </>
            ) : null}
          </div>

          <div className="panel">
            <div className="panel-h">
              <span className="panel-title">状态流转</span>
              <span className="panel-kicker">design §4.6</span>
            </div>
            {events.length === 0 ? (
              <div className="small muted">暂无事件。</div>
            ) : (
              <div className="steps">
                {events.map((event) => (
                  <div key={event.event_id} className="step done">
                    <span className="step-dot">✓</span>
                    <div>
                      <div className="step-t">{event.type}</div>
                      <div className="step-s">{new Date(event.occurred_at).toLocaleString('zh-CN')}</div>
                    </div>
                  </div>
                ))}
              </div>
            )}
          </div>
        </div>
      </div>

      {dialog === 'start' ? (
        <Modal
          title="确认开工"
          subtitle="开工前请确认执行环境。环境不可用时可以改派，不会算作修复失败。"
          onClose={() => setDialog(null)}
          actions={
            <>
              <button type="button" className="btn btn-default" onClick={() => setDialog(null)}>
                取消
              </button>
              <button
                type="button"
                className="btn btn-primary"
                disabled={busy}
                onClick={() => void run('start_repair', { env })}
              >
                确认开工
              </button>
            </>
          }
        >
          {ENVS.map((item) => (
            <button
              key={item.key}
              type="button"
              className={item.key === env ? 'choice on' : 'choice'}
              onClick={() => setEnv(item.key)}
            >
              <div>
                <div className="t">{item.title}</div>
                <div className="d">{item.desc}</div>
              </div>
            </button>
          ))}
        </Modal>
      ) : null}

      {dialog === 'merge' ? (
        <Modal
          title="确认合入"
          subtitle="合入前会校验：验证结论为通过、无待处理意见、PR 未合入、你是该模块 owner。"
          onClose={() => setDialog(null)}
          actions={
            <>
              <button type="button" className="btn btn-default" onClick={() => setDialog(null)}>
                取消
              </button>
              <button
                type="button"
                className="btn btn-success"
                disabled={busy}
                onClick={() => void run('merge')}
              >
                同意合入
              </button>
            </>
          }
        >
          <div className="callout">
            合入是不可逆动作。合入失败时工单不会标记为已完成，可以重试。
          </div>
        </Modal>
      ) : null}

      {dialog === 'changes' ? (
        <Modal
          title="补充信息 / 要求返修"
          subtitle="工单内容不会被改写，这里只补充说明。"
          onClose={() => setDialog(null)}
          actions={
            <>
              <button type="button" className="btn btn-default" onClick={() => setDialog(null)}>
                取消
              </button>
              <button
                type="button"
                className="btn btn-primary"
                disabled={busy || !comment.trim()}
                onClick={() => void run('submit_missing_info', { content: comment })}
              >
                提交
              </button>
            </>
          }
        >
          <div className="field">
            <label htmlFor="missing-comment">补充说明</label>
            <textarea
              id="missing-comment"
              value={comment}
              placeholder="补充复现步骤、机型或预期行为"
              onChange={(event) => setComment(event.target.value)}
            />
            <div className="hint">提交后工单回到「分析中」重新初筛。</div>
          </div>
        </Modal>
      ) : null}

      {dialog === 'opinion' ? (
        <Modal
          title="对代码行提出意见"
          subtitle="意见会进入下一轮修复的处理清单，不阻塞当前任务。"
          onClose={() => setDialog(null)}
          actions={
            <>
              <button type="button" className="btn btn-default" onClick={() => setDialog(null)}>
                取消
              </button>
              <button
                type="button"
                className="btn btn-primary"
                disabled={busy || !comment.trim()}
                onClick={async () => {
                  setBusy(true)
                  try {
                    await api.submitOpinion(ticketId, {
                      body: comment,
                      anchor_type: 'none',
                      anchor: null,
                    })
                    show('意见已提交，将在下一轮处理')
                    setDialog(null)
                    setComment('')
                    await reload()
                  } catch (error) {
                    show(error instanceof Error ? error.message : String(error), 'err')
                  } finally {
                    setBusy(false)
                  }
                }}
              >
                提交意见
              </button>
            </>
          }
        >
          <div className="field">
            <label htmlFor="opinion-body">意见内容</label>
            <textarea
              id="opinion-body"
              value={comment}
              placeholder="例如：这里的重试上限建议提成配置项"
              onChange={(event) => setComment(event.target.value)}
            />
          </div>
        </Modal>
      ) : null}
    </div>
  )
}

function StatePanel({
  ticket,
  rounds,
  onStart,
  onMissing,
  onMerge,
  onRetriage,
}: {
  ticket: TicketDetail
  rounds: TicketRound[]
  onStart: () => void
  onMissing: () => void
  onMerge: () => void
  onRetriage: () => void
}) {
  const round = rounds.find((item) => item.round_no === ticket.current_round) ?? null

  if (ticket.status === '分析中') {
    return (
      <div className="panel">
        <div className="panel-h">
          <span className="panel-title">正在初筛</span>
          <span className="panel-kicker">design §1.4.1</span>
        </div>
        <p className="panel-desc">
          初筛会抽取受影响版本、复现条件、预期行为与目标分支；四项齐全即判定「已就绪」。
        </p>
        <div className="steps">
          <Step done title="工单已同步" desc="从 TAPD 拉取并落投影" />
          <Step active title="正在初筛" desc="本地模型抽取四要素" />
          <Step title="等待开工" desc="信息齐全后由你确认执行环境" />
        </div>
        <div className="row" style={{ marginTop: 16 }}>
          <button type="button" className="btn btn-default btn-sm" onClick={onRetriage}>
            重新初筛
          </button>
        </div>
      </div>
    )
  }

  if (ticket.status === '待修复·待补充') {
    return (
      <div className="panel">
        <div className="panel-h">
          <span className="panel-title">信息不足</span>
          <span className="panel-kicker">design §1.4.1</span>
        </div>
        <p className="panel-desc">缺以下信息，补齐后会自动重新初筛。</p>
        {ticket.triage_gaps.map((gap) => (
          <div key={gap.field} className="callout warn" style={{ marginBottom: 9 }}>
            <div>
              <strong>{gap.field}</strong>
              <div style={{ marginTop: 2 }}>{gap.reason}</div>
            </div>
          </div>
        ))}
        <div className="row" style={{ marginTop: 14 }}>
          <button type="button" className="btn btn-primary" onClick={onMissing}>
            补充信息
          </button>
        </div>
      </div>
    )
  }

  if (ticket.status === '待修复·已就绪') {
    return (
      <div className="panel">
        <div className="panel-h">
          <span className="panel-title">可以开工</span>
          <span className="panel-kicker">design §1.4.1</span>
        </div>
        <p className="panel-desc">复现信息齐全。开工需要你确认执行环境 —— 开工是不可逆动作。</p>
        <div className="steps">
          <Step done title="初筛通过" desc="四要素齐全" />
          <Step active title="等待开工" desc="确认执行环境后进入修复" />
          <Step title="修复中" desc="Agent 定位、修改、验证、回扫" />
        </div>
        <div className="row" style={{ marginTop: 16 }}>
          <button type="button" className="btn btn-primary" onClick={onStart}>
            开始修复
          </button>
        </div>
      </div>
    )
  }

  if (ticket.status === '修复中') {
    return (
      <div className="panel">
        <div className="panel-h">
          <span className="panel-title">修复中</span>
          <span className="panel-kicker">第 {ticket.current_round} 轮</span>
        </div>
        <p className="panel-desc">
          Agent 正在按「定位原因 → 修改代码 → 修复验证 → 回扫验证」四步推进。
        </p>
        <div className="steps">
          <Step done title="定位原因" desc="检索相关代码与历史改动" />
          <Step active title="修改代码" desc="在沙箱内产生改动" />
          <Step title="修复验证" desc="原 Bug 复现 + 必跑用例" />
          <Step title="回扫验证" desc="回归扫描与覆盖缺口" />
        </div>
        {round ? (
          <div className="code-block" style={{ marginTop: 14 }}>
            分支 {round.branch ?? '—'}
            {'\n'}基线 {round.base_commit ?? '—'}
          </div>
        ) : null}
      </div>
    )
  }

  if (ticket.status === '待评审') {
    return (
      <div className="panel">
        <div className="panel-h">
          <span className="panel-title">待评审</span>
          <span className="panel-kicker">design §3.2.3</span>
        </div>
        <p className="panel-desc">
          证据包已冻结：修前 / 修后对比、回归结果、覆盖缺口与已锚定意见。
        </p>
        <div className="callout" style={{ marginBottom: 14 }}>
          合入前会校验四项：验证结论为通过、无待处理意见、PR 未合入、你是该模块 owner。
        </div>
        <div className="row">
          <button type="button" className="btn btn-success" onClick={onMerge}>
            同意合入
          </button>
          <button type="button" className="btn btn-default" onClick={onMissing}>
            要求返修
          </button>
        </div>
      </div>
    )
  }

  return (
    <div className="panel">
      <div className="panel-h">
        <span className="panel-title">已完成</span>
        <span className="panel-kicker">第 {ticket.current_round} 轮</span>
      </div>
      <p className="panel-desc">PR 已合入，工单关闭。证据包按轮次保留，可随时回看。</p>
      {ticket.external_merged ? (
        <div className="callout">该 PR 由 Git 平台侧合入，已回写合入人与时间。</div>
      ) : null}
    </div>
  )
}

function Step({
  done,
  active,
  title,
  desc,
}: {
  done?: boolean
  active?: boolean
  title: string
  desc: string
}) {
  const tone = done ? 'done' : active ? 'active' : 'pending'
  return (
    <div className={`step ${tone}`}>
      <span className="step-dot">{done ? '✓' : active ? '•' : ''}</span>
      <div>
        <div className="step-t">{title}</div>
        <div className="step-s">{desc}</div>
      </div>
    </div>
  )
}
