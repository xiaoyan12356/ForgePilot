/** Super Agent 对话（入口 A）。

设计 §1.2.1：对话入口与页面直达**共用同一套业务能力**，M9 只做定位、确认、
委派、跟踪与回灌；`pending_confirmation` 存在时**前端不得自动执行**。
 */

import { useCallback, useEffect, useRef, useState } from 'react'
import { useNavigate } from 'react-router-dom'

import { api } from '../api'
import type { AgentReply } from '../api/types'
import { useToast } from '../state/useToast'

interface Message {
  id: number
  role: 'user' | 'agent'
  text: string
  reply?: AgentReply
}

const CHIPS = [
  '我有哪些 Bug 在处理',
  '看看待评审的工单',
  'FP-1042 现在什么状态',
]

export function AgentPage() {
  const navigate = useNavigate()
  const { show } = useToast()
  const [messages, setMessages] = useState<Message[]>([])
  const [input, setInput] = useState('')
  const [sending, setSending] = useState(false)
  // 会话 id 要**真建** —— 后端按 id 找会话，写死的假 id 一律 404
  const [sessionId, setSessionId] = useState<string | null>(null)
  const nextId = useRef(1)

  useEffect(() => {
    let cancelled = false
    void api
      .createAgentSession()
      .then((created) => {
        if (!cancelled) setSessionId(created.session_id)
      })
      .catch((error: unknown) => {
        show(error instanceof Error ? error.message : String(error), 'err')
      })
    return () => {
      cancelled = true
    }
  }, [show])

  const send = useCallback(
    async (text: string) => {
      const content = text.trim()
      if (!content || sending) return
      setInput('')
      setSending(true)
      const userMessage: Message = { id: nextId.current++, role: 'user', text: content }
      setMessages((current) => [...current, userMessage])
      try {
        if (sessionId === null) return
        const reply = await api.sendAgentMessage(sessionId, content)
        setMessages((current) => [
          ...current,
          { id: nextId.current++, role: 'agent', text: reply.reply, reply },
        ])
      } catch (error) {
        show(error instanceof Error ? error.message : String(error), 'err')
      } finally {
        setSending(false)
      }
    },
    [sending, sessionId, show],
  )

  useEffect(() => {
    const handler = (event: KeyboardEvent) => {
      if (event.key === 'Enter' && (event.metaKey || event.ctrlKey)) {
        event.preventDefault()
        void send(input)
      }
    }
    window.addEventListener('keydown', handler)
    return () => window.removeEventListener('keydown', handler)
  }, [input, send])

  return (
    <div>
      {messages.length === 0 ? (
        <div className="agent-wrap agent-empty">
          <span className="hero-mark">✦</span>
          <h1 style={{ margin: 0, fontSize: 27, letterSpacing: '-0.7px' }}>想从哪里开始？</h1>
          <p className="muted" style={{ marginTop: 8, fontSize: 14 }}>
            问我你的 Bug 进展，或直接交代一件修复任务。
          </p>
          <div className="chips">
            {CHIPS.map((chip) => (
              <button key={chip} type="button" className="chip" onClick={() => void send(chip)}>
                {chip}
              </button>
            ))}
          </div>
        </div>
      ) : (
        <div className="chat">
          {messages.map((message) => (
            <div key={message.id} className={`msg ${message.role}`}>
              <span className="who">{message.role === 'agent' ? 'F' : '我'}</span>
              <div className="bubble-wrap">
                {message.role === 'agent' ? (
                  <div className="agent-name">ForgePilot</div>
                ) : null}
                <div className="bubble">
                  <p>{message.text}</p>
                  {message.reply?.cards.length ? (
                    <div className="reply-card">
                      <div className="reply-head">
                        <h3>相关工单</h3>
                        <p>共 {message.reply.cards.length} 张</p>
                      </div>
                      {message.reply.cards.map((card) => (
                        <button
                          key={card.id}
                          type="button"
                          className="reply-row"
                          style={{ width: '100%', textAlign: 'left' }}
                          onClick={() => navigate(`/bugs/${card.id}`)}
                        >
                          <span className="tid">{card.id}</span>
                          <span className="t">{card.title}</span>
                          {card.status ? <span className="tag tag-gray">{card.status}</span> : null}
                        </button>
                      ))}
                    </div>
                  ) : null}
                  {message.reply?.pending_confirmation ? (
                    <div className="callout warn" style={{ marginTop: 12 }}>
                      需要你确认后才能继续：{message.reply.pending_confirmation.need.join('、')}
                    </div>
                  ) : null}
                </div>
              </div>
            </div>
          ))}
        </div>
      )}

      <div className="composer">
        <div className="composer-inner">
          <textarea
            value={input}
            placeholder="问问我的 Bug，或交代一件修复任务…"
            onChange={(event) => setInput(event.target.value)}
          />
          <div className="composer-actions">
            <span className="small muted">Ctrl / ⌘ + Enter 发送</span>
            <button
              type="button"
              className="btn btn-primary"
              disabled={sending || !input.trim()}
              onClick={() => void send(input)}
            >
              {sending ? '思考中…' : '发送'}
            </button>
          </div>
        </div>
      </div>
    </div>
  )
}
