/** 轻提示（toast）的上下文定义。 */

import { createContext } from 'react'

export type ToastKind = 'ok' | 'err'

export interface ToastItem {
  id: number
  message: string
  kind: ToastKind
}

export interface ToastApi {
  show: (message: string, kind?: ToastKind) => void
}

export const ToastContext = createContext<ToastApi | null>(null)
