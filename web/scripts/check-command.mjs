/**
 * 前端命令流检查：点「开始修复」→ 确认开工 → 状态真的变了吗。
 *
 * 用法：FORGEPILOT_SMOKE_TOKEN=<access token> node scripts/check-command.mjs <baseUrl> <ticketId>
 */

const BASE = process.argv[2] ?? 'http://127.0.0.1:5173'
const TICKET_ID = process.argv[3]
const TOKEN = process.env.FORGEPILOT_SMOKE_TOKEN
const DEBUG_PORT = 9222

const sleep = (ms) => new Promise((r) => setTimeout(r, ms))

const res = await fetch(`http://127.0.0.1:${DEBUG_PORT}/json`)
const targets = await res.json()
const page = targets.find((t) => t.type === 'page')
const ws = new WebSocket(page.webSocketDebuggerUrl)
await new Promise((r) => ws.addEventListener('open', r, { once: true }))

let id = 0
const pending = new Map()
ws.addEventListener('message', (event) => {
  const msg = JSON.parse(event.data)
  if (msg.id && pending.has(msg.id)) {
    pending.get(msg.id)(msg.result)
    pending.delete(msg.id)
  }
})
const send = (method, params = {}) => {
  id += 1
  return new Promise((resolve) => {
    pending.set(id, resolve)
    ws.send(JSON.stringify({ id, method, params }))
  })
}
const evaluate = async (expression) =>
  (await send('Runtime.evaluate', { expression, awaitPromise: true, returnByValue: true })).result.value

await send('Page.enable')
await send('Page.addScriptToEvaluateOnNewDocument', {
  source: `try { localStorage.setItem('forgepilot.token', ${JSON.stringify(TOKEN)}) } catch (e) {}`,
})

await send('Page.navigate', { url: `${BASE}/bugs/${TICKET_ID}` })
await sleep(2500)
const before = await evaluate('document.body.innerText.replace(/\\s+/g," ").trim()')
console.log('[开工前]', before.match(/修复中|待修复·已就绪/)?.[0])

await evaluate("[...document.querySelectorAll('button')].find(b => b.textContent.includes('开始修复'))?.click(); 1")
await sleep(800)
const modal = await evaluate('document.body.innerText.replace(/\\s+/g," ").trim()')
console.log('[弹窗]', modal.includes('确认开工') ? '确认开工弹窗已弹出' : '弹窗未出现')

await evaluate("[...document.querySelectorAll('button')].find(b => b.textContent.includes('确认开工'))?.click(); 1")
await sleep(2500)
const after = await evaluate('document.body.innerText.replace(/\\s+/g," ").trim()')
console.log('[开工后]', after.match(/修复中|待修复·已就绪/)?.[0])
console.log('[提示]', after.match(/start_repair 已受理[^。]*。?/)?.[0] ?? '(无提示)')
ws.close()
