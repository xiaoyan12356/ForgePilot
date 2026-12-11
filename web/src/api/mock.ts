/**
 * 本地假数据 —— 后端的查询接口族（Task 12）尚未落地时的回退。
 *
 * 假数据不是「返回固定 JSON」：命令会真的改变工单状态，这样前端交互
 * （开工 / 返修 / 合入）可以在没有后端的情况下被完整验证。
 */

import type {
  AgentReply,
  Me,
  Opinion,
  Page,
  PullRequest,
  TaskView,
  TicketDetail,
  TicketEvent,
  TicketRound,
  TicketStatus,
  TicketSummary,
  TicketTab,
} from './types'

const now = Date.now()
const iso = (offsetMinutes: number) => new Date(now + offsetMinutes * 60_000).toISOString()

interface MockTicket extends TicketDetail {
  /** 修复中的进度描述（原型里的 progress 字段） */
  progress: string[]
}

const PRINCIPAL_ID = '11111111-1111-1111-1111-111111111111'

function ticket(
  id: string,
  no: string,
  title: string,
  module: string,
  status: TicketStatus,
  progress: string[],
  extra: Partial<MockTicket> = {},
): MockTicket {
  return {
    id,
    ticket_no: no,
    title,
    module,
    status,
    progress,
    current_round: 0,
    version: 1,
    owner_principal_id: PRINCIPAL_ID,
    updated_at: iso(-30),
    status_reason: null,
    tapd_status_raw: null,
    triage_state: 'pending',
    triage_gaps: [],
    triage_failure_kind: null,
    affected_version: null,
    reproduce_condition: null,
    expected_behavior: null,
    target_branch: 'release/mobile',
    target_repo: 'forge/payments',
    external_closed: false,
    external_merged: false,
    merged_pr_id: null,
    created_at: iso(-1440),
    ...extra,
  }
}

const tickets: MockTicket[] = [
  ticket('t-1046', 'FP-1046', '网络恢复后同步队列没有继续', '同步', '修复中', ['正在定位与修复中', '云端 VM'], {
    current_round: 1,
    progress: ['正在定位与修复中', '云端 VM'],
    expected_behavior: '网络恢复后，已提交的同步任务应自动继续处理。',
  }),
  ticket('t-1042', 'FP-1042', '客户端超过上限仍在重试', '网络', '待评审', ['已交付 PR #286', '—'], {
    current_round: 1,
    progress: ['已交付 PR #286', '—'],
    expected_behavior: '网络切换后，同一请求最多重试 3 次；临时失败时，仍然可以重试成功。',
    merged_pr_id: 'pr-286',
  }),
  ticket('t-1043', 'FP-1043', '返回列表后端设备表丢失', '列表', '待修复·已就绪', ['复现信息齐全', '—'], {
    triage_state: 'ready',
    progress: ['复现信息齐全', '—'],
    affected_version: '2.1.0',
    reproduce_condition: '从详情页返回列表',
    expected_behavior: '从详情返回列表后，设备表不应为空。',
    target_branch: 'main',
  }),
  ticket('t-1045', 'FP-1045', '横屏时工具栏被遮挡', '布局', '待修复·待补充', ['缺少复现机型', '—'], {
    triage_state: 'need_info',
    progress: ['缺少复现机型', '—'],
    expected_behavior: '横屏时工具栏应完整可见。',
    triage_gaps: [{ field: 'reproduce_condition', reason: '工单未给出可复现的步骤或触发条件' }],
  }),
  ticket('t-1048', 'FP-1048', '推送权限状态未及时更新', '通知', '分析中', ['本地模型正在分类', '—'], {
    triage_state: 'pending',
    progress: ['本地模型正在分类', '—'],
    expected_behavior: '从系统设置返回后，权限提示应展示当前状态。',
  }),
  ticket('t-1039', 'FP-1039', '清空搜索后列表仍显示结果', '搜索', '已完成', ['PR #279 已合入 release/mobile', '—'], {
    current_round: 1,
    external_merged: true,
    merged_pr_id: 'pr-279',
    progress: ['PR #279 已合入 release/mobile', '—'],
    expected_behavior: '清空搜索词后，列表应展示空态。',
  }),
]

const rounds: Record<string, TicketRound[]> = {
  't-1046': [
    {
      id: 'r-1046-1',
      ticket_id: 't-1046',
      round_no: 1,
      state: 'running',
      base_commit: '6df210b',
      head_commit: null,
      branch: 'forgepilot/FP-1046',
      pr_id: null,
      task_id: 'task-1046',
      started_at: iso(-90),
      ended_at: null,
    },
  ],
  't-1042': [
    {
      id: 'r-1042-1',
      ticket_id: 't-1042',
      round_no: 1,
      state: 'delivered',
      base_commit: '6df210b',
      head_commit: 'a83c51e',
      branch: 'forgepilot/FP-1042',
      pr_id: 'pr-286',
      task_id: 'task-1042',
      started_at: iso(-1440),
      ended_at: iso(-120),
    },
  ],
}

const prs: Record<string, PullRequest> = {
  'pr-286': {
    id: 'pr-286',
    ticket_id: 't-1042',
    round_no: 1,
    pr_no: '#286',
    repo: 'forge/payments',
    branch: 'forgepilot/FP-1042',
    base_commit: '6df210b',
    head_commit: 'a83c51e',
    state: 'open',
    merge_state: 'NOT_STARTED',
    external_merge: false,
  },
  'pr-279': {
    id: 'pr-279',
    ticket_id: 't-1039',
    round_no: 1,
    pr_no: '#279',
    repo: 'forge/payments',
    branch: 'forgepilot/FP-1039',
    base_commit: '9ab41e0',
    head_commit: '9ab41e0',
    state: 'merged',
    merge_state: 'MERGED',
    external_merge: false,
  },
}

const opinions: Record<string, Opinion[]> = {
  't-1042': [
    {
      id: 'op-1',
      ticket_id: 't-1042',
      round_no: 1,
      pr_id: 'pr-286',
      author_principal_id: PRINCIPAL_ID,
      body: '这里的重试上限建议提成配置项，不要写死。',
      status: 'PENDING_NEXT_ROUND',
      anchor_type: 'code_line',
      anchor: {
        type: 'code_line',
        repo: 'forge/payments',
        file_path: 'src/network/retry.ts',
        line_no: 47,
        line_text: 'if (retry.count < MAX_RETRIES) {',
        function_signature: 'function scheduleRetry(request) {',
        base_commit: '6df210b',
      },
      addressed_round: null,
      addressed_by_heuristic: false,
      created_at: iso(-60),
    },
  ],
}

const tasksById: Record<string, TaskView> = {
  'task-1046': {
    id: 'task-1046',
    ticket_id: 't-1046',
    round_no: 1,
    status: '执行中',
    env_type: 'vm',
    current_step: '定位原因',
    created_at: iso(-90),
    updated_at: iso(-5),
  },
}

const events: Record<string, TicketEvent[]> = {
  't-1042': [
    {
      event_id: 'ev-1',
      type: 'ticket.synced',
      version: 1,
      occurred_at: iso(-1440),
      aggregate: { type: 'ticket', id: 't-1042' },
      payload: { ticket_id: 't-1042', tapd_status: '已解决' },
      trace_id: 'trace-1042-1',
    },
    {
      event_id: 'ev-2',
      type: 'ticket.triaged',
      version: 1,
      occurred_at: iso(-1400),
      aggregate: { type: 'ticket', id: 't-1042' },
      payload: { ticket_id: 't-1042', ready: true, extracted: {}, gaps: [] },
      trace_id: 'trace-1042-2',
    },
    {
      event_id: 'ev-3',
      type: 'ticket.status_changed',
      version: 1,
      occurred_at: iso(-120),
      aggregate: { type: 'ticket', id: 't-1042' },
      payload: { ticket_id: 't-1042', from: '修复中', to: '待评审' },
      trace_id: 'trace-1042-3',
    },
  ],
}

function find(id: string): MockTicket | undefined {
  return tickets.find((item) => item.id === id || item.ticket_no === id)
}

export interface TicketQuery {
  tab?: TicketTab
  module?: string
  q?: string
  owner?: string
  cursor?: string
  limit?: number
}

const TAB_MATCHERS: Record<TicketTab, (status: TicketStatus) => boolean> = {
  全部: () => true,
  分析中: (status) => status === '分析中',
  待修复: (status) => status === '待修复·待补充' || status === '待修复·已就绪',
  修复中: (status) => status === '修复中',
  待评审: (status) => status === '待评审',
  已完成: (status) => status === '已完成',
}

export const mock = {
  async listTickets(query: TicketQuery = {}): Promise<Page<TicketSummary>> {
    const tab = query.tab ?? '全部'
    const keyword = (query.q ?? '').trim().toLowerCase()
    const matched = tickets.filter((item) => {
      if (!TAB_MATCHERS[tab](item.status)) return false
      if (query.module && item.module !== query.module) return false
      if (keyword) {
        const haystack = `${item.ticket_no} ${item.title}`.toLowerCase()
        if (!haystack.includes(keyword)) return false
      }
      return true
    })
    const limit = Math.min(query.limit ?? 20, 50)
    const start = query.cursor ? Number(query.cursor) : 0
    const slice = matched.slice(start, start + limit)
    const hasMore = start + limit < matched.length
    return {
      items: slice.map(({ progress: _progress, ...rest }) => rest),
      next_cursor: hasMore ? String(start + limit) : null,
      has_more: hasMore,
    }
  },

  async getTicket(id: string): Promise<TicketDetail> {
    const found = find(id)
    if (!found) throw new Error(`工单 ${id} 不存在`)
    const { progress: _progress, ...rest } = found
    return rest
  },

  async listTicketEvents(id: string): Promise<TicketEvent[]> {
    return events[find(id)?.id ?? ''] ?? []
  },

  async listTicketOpinions(id: string): Promise<Opinion[]> {
    return opinions[find(id)?.id ?? ''] ?? []
  },

  async listTicketRounds(id: string): Promise<TicketRound[]> {
    return rounds[find(id)?.id ?? ''] ?? []
  },

  async getPullRequest(ticketId: string): Promise<PullRequest | null> {
    const found = find(ticketId)
    if (!found?.merged_pr_id) return null
    return prs[found.merged_pr_id] ?? null
  },

  async getTask(id: string): Promise<TaskView | null> {
    return tasksById[id] ?? null
  },

  async me(): Promise<Me> {
    return {
      principal_id: PRINCIPAL_ID,
      groups: ['forgepilot.repair'],
      active: true,
      capabilities: { can_view: true, can_start_repair: true, can_merge: true },
      available_actions: ['can_view', 'can_start_repair', 'can_merge'],
    }
  },

  async checkAuthz(_resourceId: string, _action: string): Promise<{ allowed: boolean; reason: string }> {
    return { allowed: true, reason: '是该单负责人' }
  },

  async sendAgentMessage(_sessionId: string, message: string): Promise<AgentReply> {
    const matched = tickets.filter((item) => item.title.includes(message.trim()))
    return {
      reply:
        matched.length > 0
          ? `找到 ${matched.length} 张相关工单。`
          : '我这边没有找到匹配的工单，可以说点更具体的信息，或者换个说法。',
      cards: matched.map((item) => ({
        kind: 'ticket' as const,
        id: item.id,
        status: item.status,
        title: item.title,
        action: '查看进度',
      })),
      pending_confirmation: null,
      actions: [],
    }
  },

  /** 命令会真的改工单状态，这样交互链路可以完整走通。 */
  async submitCommand(ticketId: string, command: string, params: Record<string, unknown> = {}) {
    const found = find(ticketId)
    if (!found) throw new Error(`工单 ${ticketId} 不存在`)
    switch (command) {
      case 'start_repair':
        found.status = '修复中'
        found.current_round += 1
        found.status_reason = '用户确认开工'
        found.progress = ['正在定位与修复中', String(params.env ?? 'vm')]
        break
      case 'submit_missing_info':
        found.status = '分析中'
        found.status_reason = '补充信息后重新初筛'
        found.progress = ['本地模型正在分类', '—']
        break
      case 're_triage':
        found.status = '分析中'
        found.status_reason = '人工重跑初筛'
        found.progress = ['本地模型正在分类', '—']
        break
      case 'request_changes':
        found.status = '修复中'
        found.current_round += 1
        found.status_reason = '评审要求返修'
        found.progress = ['正在定位与修复中', '云端 VM']
        break
      case 'merge':
        found.status = '已完成'
        found.status_reason = '评审通过并合入'
        found.external_merged = true
        found.progress = ['PR 已合入 release/mobile', '—']
        break
      default:
        throw new Error(`未知命令 ${command}`)
    }
    found.version += 1
    found.updated_at = new Date().toISOString()
    return {
      command_id: crypto.randomUUID(),
      ticket_id: ticketId,
      command,
      accepted: true,
      resulting_status: found.status,
      round: found.current_round,
    }
  },
}
