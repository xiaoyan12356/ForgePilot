/**
 * 前端冒烟检查：用真实 Chrome 打开构建产物，注入登录态，逐页取渲染文本。
 *
 * 用法：node scripts/smoke.mjs [baseUrl]
 *
 * 登录态默认是假令牌（配合本地假数据）；接真后端时用
 * ``FORGEPILOT_SMOKE_TOKEN=<access_token>`` 传入真实令牌。
 */

const BASE = process.argv[2] ?? 'http://127.0.0.1:4173'
const DEBUG_PORT = 9222
const TOKEN = process.env.FORGEPILOT_SMOKE_TOKEN ?? 'mock-engineer'

const sleep = (ms) => new Promise((r) => setTimeout(r, ms))

async function findTarget() {
  for (let i = 0; i < 40; i += 1) {
    try {
      const res = await fetch(`http://127.0.0.1:${DEBUG_PORT}/json`)
      const targets = await res.json()
      const page = targets.find((t) => t.type === 'page')
      if (page) return page
    } catch {
      /* 浏览器还没起来 */
    }
    await sleep(500)
  }
  throw new Error('找不到 Chrome 调试目标')
}

class Cdp {
  constructor(ws) {
    this.ws = ws
    this.id = 0
    this.pending = new Map()
    ws.addEventListener('message', (event) => {
      const msg = JSON.parse(event.data)
      if (msg.id && this.pending.has(msg.id)) {
        const { resolve, reject } = this.pending.get(msg.id)
        this.pending.delete(msg.id)
        if (msg.error) reject(new Error(JSON.stringify(msg.error)))
        else resolve(msg.result)
      }
    })
  }

  send(method, params = {}) {
    this.id += 1
    const id = this.id
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject })
      this.ws.send(JSON.stringify({ id, method, params }))
    })
  }

  async evaluate(expression) {
    const result = await this.send('Runtime.evaluate', {
      expression,
      awaitPromise: true,
      returnByValue: true,
    })
    if (result.exceptionDetails) {
      throw new Error(result.exceptionDetails.text ?? '页面脚本异常')
    }
    return result.result.value
  }
}

async function main() {
  const target = await findTarget()
  const ws = new WebSocket(target.webSocketDebuggerUrl)
  await new Promise((resolve, reject) => {
    ws.addEventListener('open', resolve, { once: true })
    ws.addEventListener('error', reject, { once: true })
  })
  const cdp = new Cdp(ws)

  // 登录态在页面脚本执行前注入（about:blank 是 opaque origin，写不了 localStorage）
  await cdp.send('Page.enable')
  await cdp.send('Page.addScriptToEvaluateOnNewDocument', {
    source: `try { localStorage.setItem('forgepilot.token', ${JSON.stringify(TOKEN)}) } catch (e) {}`,
  })

  const check = async (path, expectations) => {
    await cdp.send('Page.navigate', { url: `${BASE}${path}` })
    await sleep(1800)
    const text = await cdp.evaluate('document.body.innerText.replace(/\\s+/g," ").trim()')
    const missing = expectations.filter((word) => !text.includes(word))
    const status = missing.length === 0 ? 'PASS' : 'FAIL'
    console.log(`[${status}] ${path}`)
    console.log(`       ${text.slice(0, 180)}`)
    if (missing.length) console.log(`       缺少: ${missing.join(' / ')}`)
    return missing.length === 0
  }

  const results = []
  results.push(await check('/bugs', ['我的 Bug', 'FP-1046', '推送权限状态未及时更新']))
  results.push(await check('/bugs/t-1042', ['客户端超过上限仍在重试', '待评审', '同意合入']))
  results.push(await check('/bugs/t-1043', ['返回列表后端设备表丢失', '开始修复']))
  results.push(await check('/bugs/t-1045', ['横屏时工具栏被遮挡', '补充信息']))
  results.push(await check('/bugs/t-1048', ['推送权限状态未及时更新', '正在初筛']))
  results.push(await check('/agent', ['想从哪里开始', 'Super Agent']))
  results.push(await check('/settings', ['偏好设置', '自动修复']))

  // 交互检查：点「开始修复」应弹出开工确认（含执行环境选择）
  await cdp.send('Page.navigate', { url: `${BASE}/bugs/t-1043` })
  await sleep(1800)
  await cdp.evaluate(
    "[...document.querySelectorAll('button')].find(b => b.textContent.includes('开始修复'))?.click(); 1",
  )
  await sleep(600)
  const modalText = await cdp.evaluate('document.body.innerText.replace(/\s+/g, " ").trim()')
  const modalOk = modalText.includes('确认开工') && modalText.includes('云端 VM')
  console.log(`[${modalOk ? 'PASS' : 'FAIL'}] 交互：开始修复 → 开工确认弹窗`)
  if (!modalOk) console.log(`       ${modalText.slice(0, 160)}`)
  results.push(modalOk)

  ws.close()
  const failed = results.filter((ok) => !ok).length
  console.log(`\n${results.length - failed}/${results.length} 通过`)
  process.exit(failed === 0 ? 0 : 1)
}

main().catch((error) => {
  console.error(error)
  process.exit(1)
})
