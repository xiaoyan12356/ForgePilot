/**
 * API 门面。
 *
 * 每个方法先打真实后端；**网络不可达时回退到本地假数据**（后端的查询接口族
 * 尚未落地，见 tasks-v1.md Task 12）。用 `VITE_USE_MOCK=false` 可关闭回退。
 */

import { ApiError, NetworkError, request } from './http'
import { mock, type TicketQuery } from './mock'
import type {
  AgentReply,
  CommandAccepted,
  Me,
  Opinion,
  Page,
  PullRequest,
  TaskView,
  TicketDetail,
  TicketEvent,
  TicketRound,
  TicketSummary,
} from './types'

const USE_MOCK = import.meta.env.VITE_USE_MOCK !== 'false'

/** 后端不可达时是否回退到假数据（后端可达但返回 4xx/5xx 时**不回退**）。 */
function shouldFallback(error: unknown): boolean {
  return USE_MOCK && error instanceof NetworkError
}

async function withFallback<T>(real: () => Promise<T>, fallback: () => Promise<T>): Promise<T> {
  try {
    return await real()
  } catch (error) {
    if (shouldFallback(error)) return fallback()
    throw error
  }
}

export const api = {
  listTickets(query: TicketQuery = {}): Promise<Page<TicketSummary>> {
    return withFallback(
      () =>
        request<Page<TicketSummary>>('/tickets', {
          query: {
            tab: query.tab,
            module: query.module,
            q: query.q,
            owner: query.owner,
            cursor: query.cursor,
            limit: query.limit,
          },
        }),
      () => mock.listTickets(query),
    )
  },

  getTicket(id: string): Promise<TicketDetail> {
    return withFallback(
      () => request<TicketDetail>(`/tickets/${id}`),
      () => mock.getTicket(id),
    )
  },

  listTicketEvents(id: string): Promise<TicketEvent[]> {
    return withFallback(
      () => request<TicketEvent[]>(`/tickets/${id}/events`),
      () => mock.listTicketEvents(id),
    )
  },

  listTicketOpinions(id: string): Promise<Opinion[]> {
    return withFallback(
      () => request<Opinion[]>(`/tickets/${id}/opinions`),
      () => mock.listTicketOpinions(id),
    )
  },

  listTicketRounds(id: string): Promise<TicketRound[]> {
    return withFallback(
      () => request<TicketRound[]>(`/tickets/${id}/rounds`),
      () => mock.listTicketRounds(id),
    )
  },

  getPullRequest(ticketId: string): Promise<PullRequest | null> {
    return withFallback(
      () => request<PullRequest | null>(`/tickets/${ticketId}/pr`),
      () => mock.getPullRequest(ticketId),
    )
  },

  getTask(id: string): Promise<TaskView | null> {
    return withFallback(
      () => request<TaskView | null>(`/tasks/${id}`),
      () => mock.getTask(id),
    )
  },

  me(): Promise<Me> {
    return withFallback(
      () => request<Me>('/me'),
      () => mock.me(),
    )
  },

  checkAuthz(resourceId: string, action: string): Promise<{ allowed: boolean; reason: string }> {
    return withFallback(
      () =>
        request<{ allowed: boolean; reason: string }>('/authz/check', {
          method: 'POST',
          body: { resource_type: 'ticket', resource_id: resourceId, action },
        }),
      () => mock.checkAuthz(resourceId, action),
    )
  },

  /**
   * 新建会话（Super Agent 入口 A 的第一步）。
   *
   * 走 mock 回退是为了**后端没起时也能演示界面** —— 回退出来的会话 id 只在
   * mock 路径下有意义（`sendAgentMessage` 的回退分支不查库）。
   */
  createAgentSession(contextTicketIds: string[] = []): Promise<{ session_id: string }> {
    return withFallback(
      () =>
        request<{ session_id: string }>('/agent/sessions', {
          method: 'POST',
          body: { context_ticket_ids: contextTicketIds },
          idempotencyKey: crypto.randomUUID(),
        }),
      async () => ({ session_id: 'local-session' }),
    )
  },

  sendAgentMessage(sessionId: string, message: string): Promise<AgentReply> {
    return withFallback(
      () =>
        request<AgentReply>(`/agent/sessions/${sessionId}/messages`, {
          method: 'POST',
          // 后端的字段名是 `body`（不是 `content`）
          body: { body: message },
          idempotencyKey: crypto.randomUUID(),
        }),
      () => mock.sendAgentMessage(sessionId, message),
    )
  },

  submitCommand(
    ticketId: string,
    command: string,
    params: Record<string, unknown> = {},
  ): Promise<CommandAccepted> {
    return withFallback(
      () =>
        request<CommandAccepted>(
          `/tickets/${ticketId}/commands`,
          {
            method: 'POST',
            body: { command, params },
            idempotencyKey: crypto.randomUUID(),
          },
        ),
      () => mock.submitCommand(ticketId, command, params),
    )
  },

  submitOpinion(
    ticketId: string,
    body: { body: string; anchor_type: string; anchor?: Record<string, unknown> | null },
  ): Promise<Opinion> {
    return withFallback(
      () =>
        request<Opinion>(`/tickets/${ticketId}/opinions`, {
          method: 'POST',
          body,
          idempotencyKey: crypto.randomUUID(),
        }),
      async () => ({
        id: crypto.randomUUID(),
        ticket_id: ticketId,
        round_no: null,
        pr_id: null,
        author_principal_id: 'mock',
        body: body.body,
        status: 'PENDING_NEXT_ROUND',
        anchor_type: body.anchor_type as Opinion['anchor_type'],
        anchor: body.anchor ?? null,
        addressed_round: null,
        addressed_by_heuristic: false,
        created_at: new Date().toISOString(),
      }),
    )
  },

  /**
   * 开发登录（仅本地演示）：后端要开着 `FORGEPILOT_DEV_LOGIN=1` 才有这条路由。
   *
   * **不走 mock 回退** —— 登录失败就该让人看见失败，静默回退成假身份最坏。
   */
  devLogin(name: string): Promise<{ token: string; principal_name: string }> {
    return request<{ token: string; principal_name: string }>('/auth/dev-login', {
      method: 'POST',
      body: { name },
    })
  },
}

export { ApiError, NetworkError }
export * from './types'
