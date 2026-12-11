/** 登录页。

后端的 SSO 回调（`POST /auth/sso/callback`）尚未落地，这里先用**账号选择**占位：
选中即写入一个本地令牌，再调 `/me` 拿主体与能力。换成真实 SSO 时只需替换
`signIn` 的取令牌方式。
 */

import { useState } from 'react'

import { useAuth } from '../state/useAuth'

const ACCOUNTS = [
  { token: 'mock-engineer', name: '林子', role: '研发工程师 · 可开工' },
  { token: 'mock-owner', name: '周敏', role: '交易模块 owner · 可合入' },
  { token: 'mock-viewer', name: '陈默', role: '评审人 · 只读' },
]

export function LoginPage() {
  const { signIn } = useAuth()
  const [pending, setPending] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)

  const handlePick = async (token: string) => {
    setPending(token)
    setError(null)
    try {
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
              key={account.token}
              type="button"
              className="acct"
              disabled={pending !== null}
              onClick={() => void handlePick(account.token)}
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
        <div className="login-note">演示环境使用本地账号，接入企业 SSO 后此处替换。</div>
      </div>
    </div>
  )
}
