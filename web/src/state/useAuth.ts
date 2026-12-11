/** 读取登录态的 hook。 */

import { useContext } from 'react'

import { SessionContext, type SessionState } from './session'

export function useAuth(): SessionState {
  const context = useContext(SessionContext)
  if (!context) {
    throw new Error('useAuth 必须在 AuthProvider 内使用')
  }
  return context
}
