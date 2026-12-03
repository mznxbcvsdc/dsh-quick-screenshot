/**
 * 全局热键桥：把「系统级快捷键」接到宿主事件上。
 *
 * 为什么要一个常驻子进程：宿主是 ELECTRON_RUN_AS_NODE 的纯 Node 进程，没有 Electron
 * 的 globalShortcut；而 RegisterHotKey 要求注册和取消息在同一个线程里，Node 的主线程
 * 不能长阻塞。于是让 runtime/hotkey-win32.py 常驻注册热键，命中后 POST 回宿主。
 *
 * 这个模块只管三件事：起进程、读它的就绪/错误行、进程死了按退避重启。
 * 抓屏仍然交给 pick.js——热键只负责「什么时候截」，不负责「怎么截」。
 */
import { spawn } from 'node:child_process'
import { findRuntimeScript, resolvePython } from './pick.js'

/** 重启退避（毫秒）：热键进程很轻，但不能在配置错误时疯狂拉起。 */
const RETRY_DELAYS = [1000, 2000, 4000]

/** 一条 stderr 行最长多少字符还值得解析（防止异常输出撑爆缓冲）。 */
const MAX_LINE = 4096

/**
 * 创建热键桥。
 *
 * @param {object} options
 * @param {string} options.url 收件地址（宿主自己的 /screenshot/api/hotkey）
 * @param {string} options.token 共享口令，宿主用它确认事件来自自家守护进程
 * @param {(mode: 'screen'|'dsh') => void} options.onTrigger 命中回调
 * @param {(status: object) => void} [options.onStatus] 状态变化（就绪/不可用/失败/退出）
 * @param {(line: string) => void} [options.onLog] 守护进程的非协议输出
 * @returns {{start: () => Promise<object>, status: () => object, dispose: () => void}}
 */
export function createHotkeyBridge({ url, token, onTrigger, onStatus, onLog }) {
  /** @type {import('node:child_process').ChildProcess|null} */
  let child = null
  let disposed = false
  let attempts = 0
  let timer = null
  let buffer = ''
  let readyResolve = null

  const status = {
    state: 'starting',
    modes: [],
    failed: [],
    error: null,
    pid: null,
    restarts: 0,
  }

  function snapshot() {
    return {
      state: status.state,
      modes: [...status.modes],
      failed: status.failed.map((entry) => ({ ...entry })),
      error: status.error,
      pid: status.pid,
      restarts: status.restarts,
    }
  }

  function settleReady() {
    if (readyResolve !== null) {
      const resolve = readyResolve
      readyResolve = null
      resolve(snapshot())
    }
    // 状态一变就告诉上层：页面要据此决定还用不用自己的 keydown 兜底。
    if (onStatus === undefined || disposed) return
    try {
      onStatus(snapshot())
    } catch (error) {
      onLog?.(`hotkey-status-failed ${error instanceof Error ? error.message : String(error)}`)
    }
  }

  function handleLine(line) {
    const text = line.trim()
    if (text === '') return
    if (text.startsWith('hotkey-ready')) {
      const payload = parsePayload(text)
      status.state = 'ready'
      status.modes = Array.isArray(payload.modes) ? payload.modes : []
      status.failed = Array.isArray(payload.failed) ? payload.failed : []
      status.error = null
      // 重新就绪就算一次新生：之后偶发崩溃，重启预算从头算。
      attempts = 0
      settleReady()
      return
    }
    if (text.startsWith('hotkey-unavailable')) {
      status.state = 'unavailable'
      status.modes = []
      status.failed = []
      status.error = 'Ctrl+Alt+S 已被其他程序占用'
      settleReady()
      return
    }
    if (text.startsWith('hotkey-error')) {
      // 守护进程的看门狗/请求失败：记下来，但进程还在跑就别当致命错误。
      status.error = text.slice('hotkey-error'.length).trim() || '热键进程报错'
      onLog?.(text)
      settleReady()
      return
    }
    onLog?.(text)
  }

  function parsePayload(line) {
    const space = line.indexOf(' ')
    if (space === -1) return {}
    try {
      const parsed = JSON.parse(line.slice(space + 1))
      return parsed !== null && typeof parsed === 'object' ? parsed : {}
    } catch {
      return {}
    }
  }

  function onStderr(chunk) {
    buffer += chunk.toString('utf8')
    if (buffer.length > MAX_LINE && buffer.includes('\n') === false) {
      // 没换行的超长输出：整段当一条日志丢掉，别让缓冲无限长。
      onLog?.(buffer.slice(0, MAX_LINE))
      buffer = ''
      return
    }
    let index = buffer.indexOf('\n')
    while (index !== -1) {
      handleLine(buffer.slice(0, index))
      buffer = buffer.slice(index + 1)
      index = buffer.indexOf('\n')
    }
  }

  function scheduleRestart(reason) {
    if (disposed) return
    if (attempts >= RETRY_DELAYS.length) {
      status.state = 'failed'
      status.error = reason
      settleReady()
      return
    }
    const delay = RETRY_DELAYS[attempts]
    attempts += 1
    status.state = 'starting'
    status.error = reason
    status.restarts += 1
    timer = setTimeout(() => {
      timer = null
      void launch()
    }, delay)
    if (typeof timer.unref === 'function') timer.unref()
  }

  function onExit(code, signal) {
    child = null
    status.pid = null
    if (disposed) return
    // 3 = 两个组合键都被占用，重试也没用。
    if (code === 3) {
      status.state = 'unavailable'
      if (status.error === null) status.error = 'Ctrl+Alt+S 已被其他程序占用'
      settleReady()
      return
    }
    scheduleRestart(`热键进程退出（code=${code ?? 'null'} signal=${signal ?? 'null'}）`)
  }

  async function launch() {
    if (disposed) return snapshot()
    if (process.platform !== 'win32') {
      status.state = 'unsupported'
      status.error = '全局热键目前只实现了 Windows'
      settleReady()
      return snapshot()
    }
    const script = findRuntimeScript('hotkey-win32.py')
    if (script === null) {
      status.state = 'failed'
      status.error = '找不到热键脚本 runtime/hotkey-win32.py'
      settleReady()
      return snapshot()
    }
    const python = await resolvePython()
    if (python === null || python === '' || disposed) {
      status.state = 'failed'
      status.error = '找不到可用的 Python 解释器，全局热键不可用'
      settleReady()
      return snapshot()
    }

    const env = {
      ...process.env,
      DSH_SCREENSHOT_HOTKEY_URL: url,
      DSH_SCREENSHOT_HOTKEY_TOKEN: token,
      DSH_SCREENSHOT_PARENT_PID: String(process.pid),
    }
    const spawned = spawn(python, [script], {
      stdio: ['ignore', 'ignore', 'pipe'],
      windowsHide: true,
      env,
    })
    child = spawned
    status.pid = spawned.pid ?? null
    status.state = 'starting'
    spawned.stderr.setEncoding('utf8')
    spawned.stderr.on('data', onStderr)
    spawned.on('error', (error) => {
      scheduleRestart(`热键进程启动失败：${error.message}`)
    })
    spawned.on('exit', (code, signal) => onExit(code, signal))
    return snapshot()
  }

  return {
    /** 起进程；最多等就绪 6 秒，等不到就把当前状态交回去（不阻塞插件加载）。 */
    async start() {
      const wait = new Promise((resolve) => { readyResolve = resolve })
      void launch()
      const timeout = new Promise((resolve) => {
        const handle = setTimeout(() => resolve(snapshot()), 6000)
        if (typeof handle.unref === 'function') handle.unref()
      })
      return await Promise.race([wait, timeout])
    },
    status: snapshot,
    dispose() {
      disposed = true
      if (timer !== null) {
        clearTimeout(timer)
        timer = null
      }
      if (child !== null) {
        try {
          child.kill()
        } catch {
          // 已经退出的进程再 kill 会抛，忽略即可。
        }
        child = null
      }
      status.state = 'stopped'
      status.pid = null
      settleReady()
    },
  }
}

/** 供 diag 用：把状态翻成一句人话。 */
export function describeHotkey(status) {
  switch (status.state) {
    case 'ready':
      return `全局热键可用（${status.modes.join(' / ')}）`
    case 'unavailable':
      return status.error ?? '全局热键被占用'
    case 'unsupported':
      return status.error ?? '当前平台不支持全局热键'
    case 'failed':
      return status.error ?? '全局热键不可用'
    case 'starting':
      return '全局热键正在启动'
    case 'stopped':
      return '全局热键已停止'
    default:
      return '全局热键状态未知'
  }
}