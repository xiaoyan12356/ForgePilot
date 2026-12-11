/** 我的 Bug 列表（页面直达入口）。

design §3.3 / §3.1.5：游标分页，`limit` 默认 20、上限 50；
越权工单**不出现在结果里**，且分页元数据不泄露越权单据数量。
 */

import { useCallback, useEffect, useMemo, useState } from 'react'
import { useNavigate, useSearchParams } from 'react-router-dom'

import { api } from '../api'
import type { TicketSummary, TicketTab } from '../api/types'
import { StatusTag } from '../components/StatusTag'
import { useAuth } from '../state/useAuth'
import { useToast } from '../state/useToast'

const TABS: TicketTab[] = ['全部', '分析中', '待修复', '修复中', '待评审', '已完成']

const PAGE_SIZE = 20

export function BugsPage() {
  const navigate = useNavigate()
  const { me } = useAuth()
  const { show } = useToast()
  const [params, setParams] = useSearchParams()

  const tab = (params.get('tab') as TicketTab | null) ?? '全部'
  const module = params.get('module') ?? ''
  const keyword = params.get('q') ?? ''
  const cursor = params.get('cursor') ?? ''

  const [items, setItems] = useState<TicketSummary[]>([])
  const [hasMore, setHasMore] = useState(false)
  const [loading, setLoading] = useState(true)

  const load = useCallback(async () => {
    setLoading(true)
    try {
      const page = await api.listTickets({
        tab,
        module: module || undefined,
        q: keyword || undefined,
        cursor: cursor || undefined,
        limit: PAGE_SIZE,
      })
      setItems(page.items)
      setHasMore(page.has_more)
    } catch (error) {
      show(error instanceof Error ? error.message : String(error), 'err')
    } finally {
      setLoading(false)
    }
  }, [tab, module, keyword, cursor, show])

  useEffect(() => {
    void load()
  }, [load])

  const setParam = useCallback(
    (key: string, value: string) => {
      const next = new URLSearchParams(params)
      if (value) {
        next.set(key, value)
      } else {
        next.delete(key)
      }
      if (key !== 'cursor') next.delete('cursor')
      setParams(next)
    },
    [params, setParams],
  )

  const modules = useMemo(() => Array.from(new Set(items.map((item) => item.module))), [items])

  return (
    <div className="list-wrap">
      <div className="autofix">
        <div>
          <div style={{ fontWeight: 600 }}>自动修复</div>
          <div className="small muted">
            信息齐全的工单会在 09:00–20:00 自动进入修复队列，仍需你确认执行环境。
          </div>
        </div>
        <button type="button" className="btn btn-default btn-sm">
          偏好设置
        </button>
      </div>

      <div className="tabs">
        {TABS.map((item) => (
          <button
            key={item}
            type="button"
            className={item === tab ? 'tab active' : 'tab'}
            onClick={() => setParam('tab', item === '全部' ? '' : item)}
          >
            {item}
          </button>
        ))}
      </div>

      <div className="filters">
        <label className="search">
          <span className="muted" aria-hidden>
            ⌕
          </span>
          <input
            value={keyword}
            placeholder="搜索工单号或标题"
            onChange={(event) => setParam('q', event.target.value)}
          />
        </label>
        <select
          className="select"
          value={module}
          onChange={(event) => setParam('module', event.target.value)}
        >
          <option value="">全部模块</option>
          {modules.map((name) => (
            <option key={name} value={name}>
              {name}
            </option>
          ))}
        </select>
        <span className="small muted" style={{ marginLeft: 'auto' }}>
          {me ? `${me.principal_id.slice(0, 8)}…` : ''}
        </span>
      </div>

      <div className="table-wrap">
        <table>
          <thead>
            <tr>
              <th style={{ width: '38%' }}>工单</th>
              <th style={{ width: '16%' }}>模块</th>
              <th style={{ width: '16%' }}>状态</th>
              <th style={{ width: '14%' }}>轮次</th>
              <th style={{ width: '16%' }}>负责人</th>
            </tr>
          </thead>
          <tbody>
            {items.map((item) => (
              <tr key={item.id} style={{ cursor: 'pointer' }} onClick={() => navigate(`/bugs/${item.id}`)}>
                <td>
                  {item.title}
                  <span className="tid">{item.ticket_no}</span>
                </td>
                <td className="st">{item.module}</td>
                <td>
                  <span className="st">
                    <span className={`dot ${item.status === '修复中' ? 'live' : ''}`} />
                  </span>
                  <StatusTag status={item.status} />
                </td>
                <td className="st">第 {item.current_round} 轮</td>
                <td className="st">{item.owner_principal_id.slice(0, 8)}</td>
              </tr>
            ))}
            {items.length === 0 && !loading ? (
              <tr>
                <td colSpan={5}>
                  <div className="empty">这里没有工单。换个状态页签或清空搜索词试试。</div>
                </td>
              </tr>
            ) : null}
          </tbody>
        </table>
        <div className="table-foot">
          <span>共 {items.length} 条{items.length >= PAGE_SIZE ? '（可能还有更多）' : ''}</span>
          <span>
            {cursor ? (
              <button type="button" className="btn btn-default btn-sm" onClick={() => setParam('cursor', '')}>
                回到第一页
              </button>
            ) : null}
            {hasMore ? (
              <button
                type="button"
                className="btn btn-default btn-sm"
                onClick={() => setParam('cursor', String(items.length))}
              >
                下一页
              </button>
            ) : null}
          </span>
        </div>
      </div>
    </div>
  )
}
