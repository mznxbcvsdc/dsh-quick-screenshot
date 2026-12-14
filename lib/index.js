/**
 * dsh-quick-screenshot · 宿主侧入口。
 *
 * 路由（都挂在 webServer 上、都走 DSH 自己的 Host/Origin 与鉴权闸门）：
 *   POST /screenshot/api/pick     在真实屏幕上框选，返回裁剪后的 { dataUrl, width, height }
 *                           body.mode = 'screen'（默认，整个桌面）| 'dsh'（只截 DSH 窗口）
 *                           用户取消时返回 { cancelled: true }（不是错误）
 *   GET  /screenshot/api/events   SSE：宿主把「全局热键触发 → 抓屏结果」推给页面
 *   POST /screenshot/api/hotkey   热键守护进程的收件口；凭共享口令鉴权，不走 Origin 闸门
 *   POST /screenshot/api/diag     报告框选后端与全局热键的可用性（排障用，不弹浮层）
 *
 * 图像数据不落盘、不经临时文件、不进日志：Python 子进程 stdout 直出 base64，
 * 经由 HTTP 响应（或 SSE 事件）交给渲染层。
 */
import { randomBytes } from 'node:crypto'
import { createHotkeyBridge, describeHotkey } from './hotkey.js'
import { createEventHub } from './events.js'
import { pickRegion, diagnose, isPickMode } from './pick.js'

/** 插件身份（cordis.yml 行名）。 */
export const name = 'dsh-quick-screenshot'

/**
 * webServer 提供服务端路由与准入。
 *
 * DSH 0.3 起路由自带 `auth` 策略（默认 `required`：要求一个存活的 Peer），
 * 不再由插件自己调 `connection.requestRejection()`——那个方法已经没了。
 * 浏览器的请求带着凭据，走默认策略；只有本地热键守护进程没凭据，
 * 那条路由显式声明 `auth: 'anonymous'`，靠共享口令自证。
 */
export const inject = ['webServer']

const ROUTE_PICK = '/screenshot/api/pick'
const ROUTE_DIAG = '/screenshot/api/diag'
const ROUTE_HELLO = '/screenshot/api/hello'
const ROUTE_REPORT = '/screenshot/api/report'
const ROUTE_EVENTS = '/screenshot/api/events'
const ROUTE_HOTKEY = '/screenshot/api/hotkey'

/** 请求体上限：本插件只收一个布尔开关，不需要更多。 */
const MAX_BODY_BYTES = 64 * 1024

/** 热键事件的鉴权头。口令每次加载插件时重新生成，不落盘。 */
const HOTKEY_HEADER = 'x-dsh-quick-screenshot-token'

function writeJson(res, status, body) {
  const text = JSON.stringify(body)
  res.writeHead(status, {
    'content-type': 'application/json; charset=utf-8',
    'content-length': Buffer.byteLength(text),
    'cache-control': 'no-store',
  })
  res.end(text)
}

function writeError(res, status, code, message) {
  writeJson(res, status, { ok: false, error: { code, message } })
}

/**
 * 读 JSON 请求体。空体视为 {}。
 * @param {import('node:http').IncomingMessage} req
 * @returns {Promise<object>}
 */
async function readJsonBody(req) {
  const chunks = []
  let size = 0
  for await (const chunk of req) {
    size += chunk.length
    if (size > MAX_BODY_BYTES) throw new Error('请求体过大')
    chunks.push(chunk)
  }
  if (size === 0) return {}
  const text = Buffer.concat(chunks).toString('utf8').trim()
  if (text === '') return {}
  const parsed = JSON.parse(text)
  if (parsed === null || typeof parsed !== 'object' || Array.isArray(parsed)) {
    throw new Error('请求体必须是 JSON 对象')
  }
  return parsed
}

/**
 * 注册一条路由，并把它绑到本插件的 effect 生命周期上。
 * @param {object} ctx
 * @param {{kind: 'exact'|'prefix', path: string, handler: Function}} route
 * @param {string} label
 */
function register(ctx, route, label) {
  ctx.effect(() => ctx.webServer.register(route), `dsh-quick-screenshot: ${label}`)
}

/**
 * @param {object} ctx 宿主 cordis 上下文
 */
export function apply(ctx) {
  const hub = createEventHub()
  ctx.effect(() => () => hub.closeAll(), 'dsh-quick-screenshot: events')

  /**
   * 热键口令：只给自家守护进程，用来区分「自家事件」和别的本地进程。
   * 允许用环境变量钉死（自检与排障时对照用）；默认每次加载重新随机，不落盘。
   */
  const pinnedToken = (process.env.DSH_SCREENSHOT_HOTKEY_TOKEN ?? '').trim()
  const hotkeyToken = pinnedToken !== '' ? pinnedToken : randomBytes(24).toString('hex')

  /** 热键触发抓屏的并发闸门（pick.js 自己也有一层，这里只用来做去重与统计）。 */
  let hotkeyBusy = false
  const stats = { triggered: 0, dropped: 0, failed: 0 }
  /** 页面自报的版本与交付阶段：出问题时从这里看，不必让人开 devtools。 */
  let clientInfo = null
  const clientReports = []
  let captureSeq = 0
  let lastCapture = null

  /**
   * 热键命中：先告诉页面「开始截了」，抓完再推成品或错误。
   * 抓屏放在宿主而不是页面：页面在后台可能被节流，而浮层是独立进程，不受影响。
   */
  async function captureFromHotkey(mode) {
    if (hotkeyBusy) {
      stats.dropped += 1
      return
    }
    if (hub.size() === 0) {
      // 没有页面在听：截了也没处放，别弹一个没人用的全屏浮层。
      stats.dropped += 1
      return
    }
    hotkeyBusy = true
    stats.triggered += 1
    hub.broadcast('hotkey', { mode })
    try {
      const value = await pickRegion({ mode, focusApp: true })
      if (value.cancelled === true) {
        hub.broadcast('hotkey-cancel', { mode })
        return
      }
      captureSeq += 1
      // 全局唯一：SSE 的 seq 每次插件重载都从 1 重数，页面拿它当去重键会和新事件撞车。
      const captureId = `${Date.now().toString(36)}-${captureSeq}`
      lastCapture = { seq: captureSeq, id: captureId, at: Date.now(), mode, width: value.width, height: value.height }
      hub.broadcast('capture', {
        captureId,
        seq: captureSeq,
        mode,
        width: value.width,
        height: value.height,
        dataUrl: value.dataUrl,
      })
    } catch (error) {
      const message = error instanceof Error ? error.message : String(error)
      // 「已有一次框选在进行中」是页面那边刚点了按钮，热键这次让位就好，别报错。
      if (message.includes('已有一次框选在进行中')) {
        stats.dropped += 1
        return
      }
      stats.failed += 1
      hub.broadcast('hotkey-error', { mode, message })
    } finally {
      hotkeyBusy = false
    }
  }

  /** 全局热键。拿不到 origin 时退化成「只有页面级快捷键」。 */
  let hotkeyUrl = ''
  try {
    hotkeyUrl = `${ctx.webServer.getOrigin()}${ROUTE_HOTKEY}`
  } catch {
    hotkeyUrl = ''
  }
  const bridge = createHotkeyBridge({
    url: hotkeyUrl,
    token: hotkeyToken,
    onTrigger: (mode) => {
      void captureFromHotkey(mode)
    },
    // 热键进程可能比页面晚就绪（或中途重启）：状态一变就推一次 hello，
    // 页面据此在「自己的 keydown 兜底」和「交给宿主」之间切换。
    onStatus: (status) => {
      hub.broadcast('hello', { globalHotkey: status.state === 'ready', hotkey: status })
    },
    onLog: (line) => {
      ctx.logger?.debug?.(`dsh-quick-screenshot: ${line}`)
    },
  })
  ctx.effect(() => () => bridge.dispose(), 'dsh-quick-screenshot: hotkey')
  if (hotkeyUrl !== '') {
    void bridge.start()
  } else {
    // getOrigin 不该失败；真失败了就记一句，diag 里能看到。
    ctx.logger?.warn?.('dsh-quick-screenshot: 拿不到 webServer origin，全局热键未启动')
  }

  register(ctx, {
    kind: 'exact',
    path: ROUTE_PICK,
    handler: async (req, res) => {
      if (req.method !== 'POST') {
        writeError(res, 405, 'method', '只接受 POST')
        return
      }
      let body
      try {
        body = await readJsonBody(req)
      } catch (error) {
        writeError(res, 400, 'bad-request', error instanceof Error ? error.message : String(error))
        return
      }
      if (body.mode !== undefined && !isPickMode(body.mode)) {
        writeError(res, 400, 'bad-mode', 'mode 只能是 screen 或 dsh')
        return
      }
      try {
        const value = await pickRegion({
          mode: body.mode,
          hideWindow: body.hideWindow !== false,
        })
        writeJson(res, 200, { ok: true, value })
      } catch (error) {
        writeError(res, 500, 'pick-failed', error instanceof Error ? error.message : String(error))
      }
    },
  }, ROUTE_PICK)

  register(ctx, {
    kind: 'exact',
    path: ROUTE_EVENTS,
    handler: (req, res) => {
      if (req.method !== 'GET') {
        writeError(res, 405, 'method', '只接受 GET')
        return
      }
      hub.subscribe(req, res, () => {
        const status = bridge.status()
        return {
          globalHotkey: status.state === 'ready',
          hotkey: status,
        }
      })
    },
  }, ROUTE_EVENTS)

  register(ctx, {
    kind: 'exact',
    path: ROUTE_HOTKEY,
    // 调用方是本地守护进程，没有浏览器的凭据；口令就是它的身份。
    auth: 'anonymous',
    handler: async (req, res) => {
      // 这条路由的凭证是共享口令，不是 Host/Origin：调用方是本地守护进程，没有 Origin。
      if (req.method !== 'POST') {
        writeError(res, 405, 'method', '只接受 POST')
        return
      }
      const presented = req.headers[HOTKEY_HEADER]
      if (typeof presented !== 'string' || presented !== hotkeyToken) {
        writeError(res, 403, 'forbidden', '热键口令不匹配')
        return
      }
      let body
      try {
        body = await readJsonBody(req)
      } catch (error) {
        writeError(res, 400, 'bad-request', error instanceof Error ? error.message : String(error))
        return
      }
      if (!isPickMode(body.mode)) {
        writeError(res, 400, 'bad-mode', 'mode 只能是 screen 或 dsh')
        return
      }
      // 先回执，再去抓屏：守护进程不该等一次可能长达 5 分钟的人工框选。
      writeJson(res, 202, { ok: true, mode: body.mode })
      void captureFromHotkey(body.mode)
    },
  }, ROUTE_HOTKEY)

  register(ctx, {
    kind: 'exact',
    path: ROUTE_DIAG,
    handler: async (req, res) => {
      if (req.method !== 'POST') {
        writeError(res, 405, 'method', '只接受 POST')
        return
      }
      try {
        const status = bridge.status()
        const value = {
          ...(await diagnose()),
          hotkey: {
            ...status,
            summary: describeHotkey(status),
            url: hotkeyUrl,
            clients: hub.size(),
            ...stats,
          },
          client: clientInfo,
          reports: clientReports.slice(-10),
          lastCapture,
        }
        writeJson(res, 200, { ok: true, value })
      } catch (error) {
        writeError(res, 500, 'diag-failed', error instanceof Error ? error.message : String(error))
      }
    },
  }, ROUTE_DIAG)

  // 页面自报身份：确认它跑的是哪一版客户端模块（热更新后有没有换过来）。
  register(ctx, {
    kind: 'exact',
    path: ROUTE_HELLO,
    handler: async (req, res) => {
      if (req.method !== 'POST') {
        writeError(res, 405, 'method', '只接受 POST')
        return
      }
      let body
      try {
        body = await readJsonBody(req)
      } catch (error) {
        writeError(res, 400, 'bad-request', error instanceof Error ? error.message : String(error))
        return
      }
      clientInfo = {
        version: typeof body.version === 'string' ? body.version.slice(0, 40) : '',
        at: Date.now(),
      }
      writeJson(res, 200, { ok: true })
    },
  }, ROUTE_HELLO)

  // 交付阶段回报：收到 → 认领 → 放入（或失败原因）。diag 里能看到最近 10 条。
  register(ctx, {
    kind: 'exact',
    path: ROUTE_REPORT,
    handler: async (req, res) => {
      if (req.method !== 'POST') {
        writeError(res, 405, 'method', '只接受 POST')
        return
      }
      let body
      try {
        body = await readJsonBody(req)
      } catch (error) {
        writeError(res, 400, 'bad-request', error instanceof Error ? error.message : String(error))
        return
      }
      clientReports.push({
        at: Date.now(),
        seq: typeof body.seq === 'number' ? body.seq : null,
        stage: typeof body.stage === 'string' ? body.stage.slice(0, 40) : '',
        message: typeof body.message === 'string' ? body.message.slice(0, 300) : '',
      })
      if (clientReports.length > 20) clientReports.splice(0, clientReports.length - 20)
      writeJson(res, 200, { ok: true })
    },
  }, ROUTE_REPORT)
}