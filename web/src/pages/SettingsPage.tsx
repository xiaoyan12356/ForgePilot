/** 个人偏好设置。

自动修复的执行环境、通知方式等。这里只改本地偏好；
与后端账号相关的设置走企业 SSO，不在本页维护。
 */

import { useState } from 'react'

import { useToast } from '../state/useToast'

export function SettingsPage() {
  const { show } = useToast()
  const [autoFix, setAutoFix] = useState(true)
  const [notify, setNotify] = useState(true)
  const [email, setEmail] = useState(true)
  const [env, setEnv] = useState('vm')

  return (
    <div className="list-wrap" style={{ maxWidth: 720 }}>
      <h1 style={{ fontSize: 24, letterSpacing: '-0.5px', margin: '4px 0 18px' }}>
        偏好设置
      </h1>

      <div className="panel">
        <div className="panel-h">
          <span className="panel-title">自动修复</span>
          <span className="panel-kicker">design §1.2.1</span>
        </div>
        <p className="panel-desc">
          自动修复只在 09:00–20:00 触发，且开工仍需携带已确认的执行环境。
        </p>
        <div className="setting-row">
          <div>
            <div className="t">允许自动进入修复队列</div>
            <div className="d">信息齐全的工单在窗口内自动排队</div>
          </div>
          <button
            type="button"
            className={autoFix ? 'switch on' : 'switch'}
            aria-label="允许自动进入修复队列"
            onClick={() => setAutoFix((value) => !value)}
          />
        </div>
        <div className="setting-row">
          <div>
            <div className="t">默认执行环境</div>
            <div className="d">自动修复使用的环境，开工时可临时改派</div>
          </div>
          <select
            className="select"
            value={env}
            onChange={(event) => setEnv(event.target.value)}
          >
            <option value="vm">云端 VM</option>
            <option value="local">本地执行器</option>
          </select>
        </div>
      </div>

      <div className="panel">
        <div className="panel-h">
          <span className="panel-title">通知</span>
        </div>
        <div className="setting-row">
          <div>
            <div className="t">站内消息</div>
            <div className="d">状态变更、待评审、验证失败</div>
          </div>
          <button
            type="button"
            className={notify ? 'switch on' : 'switch'}
            aria-label="站内消息"
            onClick={() => setNotify((value) => !value)}
          />
        </div>
        <div className="setting-row">
          <div>
            <div className="t">邮件</div>
            <div className="d">合入完成与阻塞告警</div>
          </div>
          <button
            type="button"
            className={email ? 'switch on' : 'switch'}
            aria-label="邮件"
            onClick={() => setEmail((value) => !value)}
          />
        </div>
      </div>

      <div className="row" style={{ marginTop: 16, justifyContent: 'flex-end' }}>
        <button
          type="button"
          className="btn btn-primary"
          onClick={() => show('偏好已保存')}
        >
          保存
        </button>
      </div>
    </div>
  )
}
