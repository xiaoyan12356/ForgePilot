/** 登录态的上下文定义（不含组件，便于 react-refresh 规则通过）。 */

import { createContext } from 'react'

import type { Me } from '../api/types'

export interface SessionState {
  me: Me | null
  loading: boolean
  signedIn: boolean
  signIn: (token: string) => Promise<void>
  signOut: () => void
}

export const SessionContext = createContext<SessionState | null>(null)
