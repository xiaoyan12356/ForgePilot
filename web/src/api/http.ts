/** HTTP 层：解包 `{data, meta}`、把错误体映射成 `ApiError`。 */

import type { ApiErrorBody, Envelope } from './types'

export class ApiError extends Error {
  readonly code: string
  readonly status: number
  readonly details: Record<string, unknown>

  constructor(code: string, message: string, status: number, details: Record<string, unknown> = {}) {
    super(message)
    this.name = 'ApiError'
    this.code = code
    this.status = status
    this.details = details
  }

  /** 是否「资源不可见」—— 404 意味着不该知道它存不存在。 */
  get isNotFound(): boolean {
    return this.status === 404
  }
}

export class NetworkError extends Error {
  constructor(message: string) {
    super(message)
    this.name = 'NetworkError'
  }
}

const TOKEN_KEY = 'forgepilot.token'

export function getToken(): string | null {
  return window.localStorage.getItem(TOKEN_KEY)
}

export function setToken(token: string | null): void {
  if (token === null) {
    window.localStorage.removeItem(TOKEN_KEY)
  } else {
    window.localStorage.setItem(TOKEN_KEY, token)
  }
}

interface RequestOptions {
  method?: string
  body?: unknown
  query?: Record<string, string | number | boolean | undefined | null>
  signal?: AbortSignal
  /** 写接口必须带幂等键（design §3.1.4） */
  idempotencyKey?: string
}

export function buildQuery(query: RequestOptions['query']): string {
  if (!query) return ''
  const params = new URLSearchParams()
  for (const [key, value] of Object.entries(query)) {
    if (value === undefined || value === null || value === '') continue
    params.set(key, String(value))
  }
  const text = params.toString()
  return text ? `?${text}` : ''
}

export async function request<T>(
  path: string,
  options: RequestOptions = {},
): Promise<T> {
  const { method = 'GET', body, query, signal, idempotencyKey } = options
  const headers: Record<string, string> = { Accept: 'application/json' }
  if (body !== undefined) headers['Content-Type'] = 'application/json'
  const token = getToken()
  if (token) headers.Authorization = `Bearer ${token}`
  if (idempotencyKey) headers['Idempotency-Key'] = idempotencyKey

  let response: Response
  try {
    response = await fetch(`/api/v1${path}${buildQuery(query)}`, {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
      signal,
    })
  } catch (error) {
    if (error instanceof DOMException && error.name === 'AbortError') throw error
    throw new NetworkError(error instanceof Error ? error.message : String(error))
  }

  if (response.status === 204) {
    return undefined as T
  }

  const text = await response.text()
  let parsed: unknown
  let parsedOk = false
  if (text) {
    try {
      parsed = JSON.parse(text)
      parsedOk = true
    } catch {
      parsedOk = false
    }
  }

  if (!response.ok) {
    // 错误响应必须是结构化 JSON —— 否则说明后端根本没起来（代理错误页、
    // SPA 回退、空 body），按「不可达」处理，交给上层回退到本地假数据。
    // 结构化错误体说明后端在、只是拒绝了这次请求，不回退。
    if (!parsedOk) {
      throw new NetworkError(
        `响应不是结构化 JSON（HTTP ${response.status}），后端可能未启动或路由未实现`,
      )
    }
    const error = (parsed as ApiErrorBody | undefined)?.error
    throw new ApiError(
      error?.code ?? 'UNKNOWN',
      error?.message ?? `请求失败（HTTP ${response.status}）`,
      response.status,
      error?.details ?? {},
    )
  }

  if (!parsedOk) {
    return undefined as T
  }
  const envelope = parsed as Envelope<T> | undefined
  return (envelope?.data ?? (parsed as T)) as T
}
