/** 应用入口：路由 + 登录闸门。 */

import { Navigate, Route, Routes } from 'react-router-dom'

import { Shell, type NavItem } from './components/Shell'
import { AgentPage } from './pages/AgentPage'
import { BugsPage } from './pages/BugsPage'
import { LoginPage } from './pages/LoginPage'
import { SettingsPage } from './pages/SettingsPage'
import { TicketDetailPage } from './pages/TicketDetailPage'
import { AuthProvider } from './state/AuthProvider'
import { ToastProvider } from './state/ToastProvider'
import { useAuth } from './state/useAuth'

const NAV: NavItem[] = [
  { id: 'agent', label: 'Super Agent', icon: '✦', to: '/agent' },
  { id: 'bugs', label: '我的 Bug', icon: '☰', to: '/bugs' },
  { id: 'settings', label: '偏好设置', icon: '⚙', to: '/settings' },
]

export default function App() {
  return (
    <AuthProvider>
      <ToastProvider>
        <Root />
      </ToastProvider>
    </AuthProvider>
  )
}

function Root() {
  const { signedIn, loading } = useAuth()

  if (loading) {
    return (
      <div className="empty" style={{ paddingTop: 120 }}>
        加载中…
      </div>
    )
  }

  if (!signedIn) {
    return <LoginPage />
  }

  return (
    <Shell items={NAV}>
      <Routes>
        <Route path="/" element={<Navigate to="/bugs" replace />} />
        <Route path="/agent" element={<AgentPage />} />
        <Route path="/bugs" element={<BugsPage />} />
        <Route path="/bugs/:ticketId" element={<TicketDetailPage />} />
        <Route path="/settings" element={<SettingsPage />} />
        <Route path="*" element={<Navigate to="/bugs" replace />} />
      </Routes>
    </Shell>
  )
}
