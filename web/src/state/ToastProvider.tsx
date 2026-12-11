/** 轻提示 Provider。 */

import { useCallback, useMemo, useState } from 'react'
import type { ReactNode } from 'react'

import { ToastContext, type ToastApi, type ToastItem, type ToastKind } from './toast'

const AUTO_DISMISS_MS = 3200

export function ToastProvider({ children }: { children: ReactNode }) {
  const [items, setItems] = useState<ToastItem[]>([])

  const show = useCallback((message: string, kind: ToastKind = 'ok') => {
    const id = Date.now() + Math.random()
    setItems((current) => [...current, { id, message, kind }])
    window.setTimeout(() => {
      setItems((current) => current.filter((item) => item.id !== id))
    }, AUTO_DISMISS_MS)
  }, [])

  const api = useMemo<ToastApi>(() => ({ show }), [show])

  return (
    <ToastContext.Provider value={api}>
      {children}
      <div className="toast-wrap">
        {items.map((item) => (
          <div key={item.id} className={item.kind === 'err' ? 'toast err' : 'toast'}>
            {item.kind === 'err' ? '✕' : '✓'} {item.message}
          </div>
        ))}
      </div>
    </ToastContext.Provider>
  )
}
