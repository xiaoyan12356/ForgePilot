/** 应用外壳：左侧导航 + 内容区。 */

import type { ReactNode } from 'react'
import { NavLink, useLocation } from 'react-router-dom'

import { useAuth } from '../state/useAuth'

export interface NavItem {
  id: string
  label: string
  icon: string
  to: string
  badge?: number
}

export function Shell({
  items,
  children,
}: {
  items: NavItem[]
  children: ReactNode
}) {
  const { me } = useAuth()
  const location = useLocation()

  return (
    <div className="app">
      <aside className="sidebar">
        <div className="brand">
          <span className="brand-mark">F</span>
          ForgePilot
        </div>
        <div className="side-label">工作台</div>
        {items.map((item) => (
          <NavLink
            key={item.id}
            to={item.to}
            className={({ isActive }) =>
              isActive || location.pathname.startsWith(item.to)
                ? 'nav-item active'
                : 'nav-item'
            }
          >
            <span aria-hidden>{item.icon}</span>
            {item.label}
            {item.badge ? <span className="nav-badge">{item.badge}</span> : null}
          </NavLink>
        ))}
        <div className="side-foot">
          <span className="avatar">{(me?.principal_id ?? '?').slice(0, 1)}</span>
          <div style={{ minWidth: 0 }}>
            <div style={{ fontSize: 13, fontWeight: 600 }}>
              {me?.groups.includes('forgepilot.repair') ? '可开工' : '研发工程师'}
            </div>
            <div className="small muted">{(me?.groups ?? []).join('、') || '无权限组'}</div>
          </div>
        </div>
      </aside>
      <main className="page">{children}</main>
    </div>
  )
}
