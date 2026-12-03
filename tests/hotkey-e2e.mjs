/**
 * 端到端验证（真按键、真浮层、真 SSE）：默认不跑，手动执行。
 *
 *   node tests/hotkey-e2e.mjs
 *
 * 它做的是：起一个本地 HTTP 服务器，把插件的真实路由挂上去 → 拉真实的宿主产物
 * （apply()）→ 由守护进程注册真实的全局热键 → 用 SendInput 注入 Ctrl+Alt+S →
 * 框选用 --selftest-ui 自动选一块（屏幕会暗约 1 秒）→ 从 SSE 收 capture 事件。
 *
 * 覆盖的是「热键 → 宿主抓屏 → 推给页面」这整条链路，不含浏览器里的交付动作。
 */
import { execFile } from 'node:child_process'
import http from 'node:http'
import { apply } from '../lib/index.js'

const TOKEN = 'e2e-token'
const SELFTEST = process.env.DSH_SCREENSHOT_SELFTEST ?? 'selftest-ui'
process.env.DSH_SCREENSHOT_HOTKEY_TOKEN = TOKEN
process.env.DSH_SCREENSHOT_SELFTEST = SELFTEST

const routes = new Map()
const disposers = []
const received = []
const frames = []
let capture = null
let hotkeyStart = null
let hotkeyReady = false

function log(...args) {
  console.log(...args)
}

const server = http.createServer((req, res) => {
  const { pathname } = new URL(req.url, 'http://127.0.0.1')
  const route = routes.get(pathname)
  if (route === undefined) {
    res.writeHead(404).end()
    return
  }
  Promise.resolve(route.handler(req, res)).catch((error) => {
    log('handler failed:', error)
    try { res.writeHead(500).end(String(error)) } catch { /* 已经回了 */ }
  })
})

await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve))
const origin = `http://127.0.0.1:${server.address().port}`
log('origin:', origin)

apply({
  webServer: {
    register(route) {
      routes.set(route.path, route)
      return () => routes.delete(route.path)
    },
    getOrigin: () => origin,
  },
  connection: { requestRejection: () => undefined },
  effect(factory) {
    disposers.push(factory())
  },
})

// SSE 客户端：等同浏览器里的 EventSource。
const request = http.get(`${origin}/screenshot/api/events`, (res) => {
  log('events status:', res.statusCode, res.headers['content-type'])
  res.setEncoding('utf8')
  let buffer = ''
  res.on('data', (chunk) => {
    buffer += chunk
    let index = buffer.indexOf('\n\n')
    while (index !== -1) {
      const block = buffer.slice(0, index)
      buffer = buffer.slice(index + 2)
      const name = block.split('\n').find((line) => line.startsWith('event: '))?.slice(7)
      const data = block.split('\n').filter((line) => line.startsWith('data: ')).map((line) => line.slice(6)).join('\n')
      if (name !== undefined) {
        frames.push(name)
        if (name === 'hello') {
          const hello = JSON.parse(data)
          if (hello.globalHotkey === true) hotkeyReady = true
          log('hello:', `globalHotkey=${hello.globalHotkey}`, hello.hotkey?.state ?? '')
        }
        if (name === 'hotkey') hotkeyStart = JSON.parse(data)
        if (name === 'capture') {
          capture = JSON.parse(data)
          log(`capture: mode=${capture.mode} ${capture.width}x${capture.height} base64=${capture.dataUrl.length} chars`)
        }
        if (name === 'hotkey-error') log('hotkey-error:', data)
        if (name === 'hotkey-cancel') log('hotkey-cancel', data)
      }
      index = buffer.indexOf('\n\n')
    }
  })
})
request.on('error', (error) => log('events error:', error.message))

function pressKeys(shift = false) {
  const script = `
import ctypes, time
u = ctypes.WinDLL('user32', use_last_error=True)
keys = [0x11, 0x12] + ([0x10] if ${shift ? 'True' : 'False'} else []) + [0x53]
for k in keys:
    u.keybd_event(k, 0, 0, 0); time.sleep(0.02)
for k in reversed(keys):
    u.keybd_event(k, 0, 2, 0); time.sleep(0.02)
`
  return new Promise((resolve) => {
    execFile('python', ['-c', script], (error) => resolve(error === null))
  })
}

async function waitFor(check, timeoutMs) {
  const deadline = Date.now() + timeoutMs
  while (Date.now() < deadline) {
    if (check()) return true
    await new Promise((resolve) => setTimeout(resolve, 100))
  }
  return check()
}

// 等守护进程就绪（页面也是靠这条 hello 决定要不要交出自己的 keydown 兜底）。
const ready = await waitFor(() => hotkeyReady, 15000)
log('hotkey ready:', ready)
if (!ready) {
  log('RESULT: FAIL（热键没注册成功）')
  process.exit(1)
}

log('pressing Ctrl+Alt+S …')
log('key sent:', await pressKeys(false))

const ok = await waitFor(() => capture !== null, 30000)
log('frames:', frames.join(','))
log('hotkey event:', JSON.stringify(hotkeyStart))

for (const dispose of disposers.reverse()) {
  try { dispose() } catch (error) { log('dispose failed:', error.message) }
}
request.destroy()
server.close()

const pass = ok
  && hotkeyStart?.mode === 'screen'
  && typeof capture?.dataUrl === 'string'
  && capture.dataUrl.startsWith('data:image/png;base64,')
  && capture.width > 0
  && capture.height > 0
log('RESULT:', pass ? 'PASS' : 'FAIL')
process.exit(pass ? 0 : 1)