/** 登录态 Provider：令牌存 localStorage，主体信息每次启动从 `/me` 拉。 */

import { useCallback, useEffect, useMemo, useState } from 'react'
import type { ReactNode } from 'react'

import { api } from '../api'
import { getToken, setToken } from '../api/http'
import type { Me } from '../api/types'
import { SessionContext, type SessionState } from './session'

export function AuthProvider({ children }: { children: ReactNode }) {
  const [me, setMe] = useState<Me | null>(null)
  const [loading, setLoading] = useState(true)

  const load = useCallback(async () => {
    if (!getToken()) {
      setMe(null)
      setLoading(false)
      return
    }
    try {
      setMe(await api.me())
    } catch {
      // 令牌失效：清掉重新登录
      setToken(null)
      setMe(null)
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void load()
  }, [load])

  const signIn = useCallback(
    async (token: string) => {
      setToken(token)
      setLoading(true)
      await load()
    },
    [load],
  )

  const signOut = useCallback(() => {
    setToken(null)
    setMe(null)
  }, [])

  const value = useMemo<SessionState>(
    () => ({ me, loading, signedIn: me !== null, signIn, signOut }),
    [me, loading, signIn, signOut],
  )

  return <SessionContext.Provider value={value}>{children}</SessionContext.Provider>
}
