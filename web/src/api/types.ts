/** 领域类型 —— 与后端契约（design §3.3 / §3.1.6）一一对应。 */

export const TICKET_STATUSES = [
  '分析中',
  '待修复·待补充',
  '待修复·已就绪',
  '修复中',
  '待评审',
  '已完成',
  '失败',
] as const

export type TicketStatus = (typeof TICKET_STATUSES)[number]

export type TicketTab = '全部' | '分析中' | '待修复' | '修复中' | '待评审' | '已完成'

export interface TicketSummary {
  id: string
  ticket_no: string
  title: string
  module: string
  status: TicketStatus
  current_round: number
  version: number
  owner_principal_id: string
  updated_at: string
}

export interface TicketDetail extends TicketSummary {
  status_reason: string | null
  tapd_status_raw: string | null
  triage_state: string
  triage_gaps: TriageGap[]
  triage_failure_kind: string | null
  affected_version: string | null
  reproduce_condition: string | null
  expected_behavior: string | null
  target_branch: string | null
  target_repo: string | null
  external_closed: boolean
  external_merged: boolean
  merged_pr_id: string | null
  created_at: string
}

export interface TriageGap {
  field: string
  reason: string
}

export interface TicketEvent {
  event_id: string
  type: string
  version: number
  occurred_at: string
  aggregate: { type: string; id: string }
  payload: Record<string, unknown>
  trace_id: string | null
}

export interface Opinion {
  id: string
  ticket_id: string
  round_no: number | null
  pr_id: string | null
  author_principal_id: string
  body: string
  status: 'DRAFT' | 'PENDING_NEXT_ROUND' | 'ADDRESSED' | 'NOT_ADDRESSED'
  anchor_type: 'code_line' | 'screenshot' | 'test_report' | 'none' | null
  anchor: Record<string, unknown> | null
  addressed_round: number | null
  addressed_by_heuristic: boolean
  created_at: string | null
}

export interface TicketRound {
  id: string
  ticket_id: string
  round_no: number
  state: 'running' | 'delivered' | 'failed' | 'aborted'
  base_commit: string | null
  head_commit: string | null
  branch: string | null
  pr_id: string | null
  task_id: string | null
  started_at: string | null
  ended_at: string | null
}

export interface TaskView {
  id: string
  ticket_id: string
  round_no: number
  status: string
  env_type: string | null
  current_step: string | null
  created_at: string
  updated_at: string
}

export interface PullRequest {
  id: string
  ticket_id: string
  round_no: number | null
  pr_no: string
  repo: string
  branch: string
  base_commit: string | null
  head_commit: string | null
  state: 'open' | 'merged' | 'closed'
  merge_state: 'NOT_STARTED' | 'MERGING' | 'MERGED' | 'MERGE_FAILED'
  external_merge: boolean
}

export interface EvidenceSection {
  status: 'PRESENT' | 'MISSING'
  reason?: string
}

export interface EvidencePackage {
  package_version: number
  ticket_id: string
  round_no: number
  commit_sha: string | null
  sections: {
    before_after?: EvidenceSection
    regression?: EvidenceSection
    coverage?: EvidenceSection
    opinions?: EvidenceSection
  }
  provenance: { run_ids: string[]; produced_by: string }
}

/** 命令受理结果（design §3.2.1） */
export interface CommandAccepted {
  command_id: string
  ticket_id: string
  command: string
  accepted: boolean
  resulting_status: TicketStatus
  round: number
}

/** 统一响应封装（design §3.1.6） */
export interface Envelope<T> {
  data: T
  meta: { trace_id: string; served_at: string }
}

/** 游标分页体（design §3.1.5） */
export interface Page<T> {
  items: T[]
  next_cursor: string | null
  has_more: boolean
}

/** 统一错误体（design §3.1.6） */
export interface ApiErrorBody {
  error: {
    code: string
    message: string
    details?: Record<string, unknown>
    trace_id?: string
  }
}

export interface AgentCard {
  kind: 'ticket' | 'pr' | 'task'
  id: string
  status?: string
  title?: string
  action?: string
}

export interface AgentReply {
  reply: string
  cards: AgentCard[]
  pending_confirmation: {
    kind: string
    candidates: { ticket_id: string; title: string }[]
    need: string[]
  } | null
  actions: { kind: string; ticket_id: string; env?: string }[]
}

export interface Me {
  principal_id: string
  groups: string[]
  active: boolean
  capabilities: {
    can_view: boolean
    can_start_repair: boolean
    can_merge: boolean
  }
  available_actions: string[]
}
