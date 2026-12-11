/** 工单状态标签 —— 状态到配色的映射集中在一处。 */

import type { TicketStatus } from '../api/types'

const STATUS_TONE: Record<TicketStatus, string> = {
  分析中: 'tag-blue',
  待修复·待补充: 'tag-amber',
  待修复·已就绪: 'tag-purple',
  修复中: 'tag-blue',
  待评审: 'tag-amber',
  已完成: 'tag-green',
  失败: 'tag-red',
}

export function StatusTag({ status }: { status: TicketStatus }) {
  return <span className={`tag ${STATUS_TONE[status] ?? 'tag-gray'}`}>{status}</span>
}
