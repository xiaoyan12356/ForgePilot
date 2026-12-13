/**
 * 登录页。
 *
 * 后端的 SSO 回调（`POST /auth/sso/callback`）尚未落地，这里先用**账号选择**占位：
 * 选中即向**开发登录接口**换一个真令牌（后端要开着 `FORGEPILOT_DEV_LOGIN=1`），
 * 再调 `/me` 拿主体与能力。换成真实 SSO 时只需替换取令牌的方式。
 */

import { useState } from 'react'

import { api } from '../api'
import { useAuth } from '../state/useAuth'

const ACCOUNTS = [
  { name: '林子', role: '研发工程师 · 可开工' },
  { name: '周敏', role: '交易模块 owner · 可合入' },
  { name: '陈默', role: '评审人 · 只读' },
]

export function LoginPage() {
  const { signIn } = useAuth()
  const [pending, setPending] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)

  const handlePick = async (name: string) => {
    setPending(name)
    setError(null)
    try {
      const { token } = await api.devLogin(name)
      await signIn(token)
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause))
      setPending(null)
    }
  }

  return (
    <div className="modal-mask">
      <div className="login-card">
        <div className="login-brand">
          <span className="brand-mark">F</span>
          ForgePilot · 个人工作台
        </div>
        <h2>使用企业账号登录</h2>
        <p className="sub">选择你的企业账号进入工作台。</p>
        <div className="acct-list">
          {ACCOUNTS.map((account) => (
            <button
              key={account.name}
              type="button"
              className="acct"
              disabled={pending !== null}
              onClick={() => void handlePick(account.name)}
            >
              <span className="avatar">{account.name.slice(0, 1)}</span>
              <span style={{ minWidth: 0 }}>
                <span className="n" style={{ display: 'block' }}>
                  {account.name}
                </span>
                <span className="r">{account.role}</span>
              </span>
            </button>
          ))}
        </div>
        {error ? (
          <div className="callout warn" style={{ marginTop: 14 }}>
            登录失败：{error}
          </div>
        ) : null}
        <div className="login-note">
          演示环境使用本地账号（后端需开启 FORGEPILOT_DEV_LOGIN=1），接入企业 SSO 后此处替换。
        </div>
      </div>
    </div>
  )
}
