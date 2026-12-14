window.__ModuleLoader__.load({
  id: "dsh-quick-screenshot",
  factory: (require) => {
    var module = { exports: {} }
    var exports = module.exports
    const { createElement, useCallback, useEffect, useRef, useState } = require("react")
    const { createPortal } = require("react-dom")

// ---- send.js ----
/**
 * 把一张图交接到当前会话的输入框。
 *
 * 只做一件事：注册草稿附件 → 挂到输入框 → 把光标交回去。
 * 不发、不替你按回车——图进了输入框之后，写什么、发不发都是你的事。
 *
 * 依赖的公开面（均来自 @deepseek-ai/dsh-client-ui-conversation）：
 *   ctx.get('conversation').createDrafts(sessionId, files, uploadImages)
 *   ctx.get('conversation').input.shell(sessionId).{state, actions, editor}
 *   ctx.get('conversation').releaseDraftAttachment(id)
 *
 * 关于「什么时候能挂附件」：DSH 的输入框有个状态机
 *   phase ∈ { plain, claimed, adjudicating, submitting, sending }
 * 只有 adjudicating / submitting / sending 三个状态会拒绝挂附件（addAttachments 返回 false）；
 * `claimed` 只是「输入框里有一段 / 命令」，照样允许挂附件。所以这里只对那三个状态排队等待，
 * 不再把带命令的输入框当成「正在发送」挡掉。
 */

/** DSH 只在收到这些相位时拒绝挂附件。 */
const FROZEN_PHASES = new Set(['adjudicating', 'submitting', 'sending'])

/** 等输入框解除冻结的上限：等的是「上一轮收尾」，不是人的操作。 */
const WAIT_TIMEOUT_MS = 90000

/** 解冻轮询间隔；同时订阅 state，正常情况下订阅先到。 */
const WAIT_POLL_MS = 250

/**
 * 输入框没挂载时（设置页盖住了会话），等它挂回来的上限。
 * 这一等通常伴随一次「切回会话」的导航，几百毫秒就好。
 */
const MOUNT_TIMEOUT_MS = 10000

/** 等输入框挂载的轮询间隔。 */
const MOUNT_POLL_MS = 120

/** 取 conversation 服务；缺失时给出可诊断的错误。 */
function conversationOf(ctx) {
  const conversation = ctx.get('conversation')
  if (conversation === undefined || conversation === null) {
    throw new Error('conversation 服务不可用（宿主未加载 ui-conversation？）')
  }
  return conversation
}

/** 取某个会话的输入外壳与动作面。 */
function composerOf(ctx, sessionId) {
  const conversation = conversationOf(ctx)
  if (typeof conversation.createDrafts !== 'function') {
    throw new Error('宿主版本不支持 createDrafts（需要 DSH >= 0.2.2-rc.1）')
  }
  const pair = tryComposerOf(ctx, sessionId)
  if (pair === null) {
    throw new Error(`会话 ${sessionId} 的输入框未挂载`)
  }
  return pair
}

/**
 * 尝试拿输入外壳，**不抛**：未挂载时返回 null。
 *
 * 设置页会顶掉会话区，输入框随之卸载；这时调用方要么切回会话，要么等它挂回来。
 * @returns {{conversation: object, shell: object}|null}
 */
function tryComposerOf(ctx, sessionId) {
  const conversation = ctx.get('conversation')
  if (conversation === undefined || conversation === null) return null
  const input = conversation.input
  if (input === undefined || input === null) return null
  let shell
  if (typeof input.shell === 'function') {
    // DSH 0.2.x：按 sessionId 直接取。
    try {
      shell = input.shell(sessionId)
    } catch {
      return null
    }
  } else if (typeof input.shellFor === 'function') {
    // DSH 0.3：输入外壳挂在 SessionBinding 上，先从 sessions 服务拿 binding。
    const sessions = ctx.get('sessions')
    if (sessions === undefined || sessions === null || typeof sessions.binding !== 'function') return null
    let binding
    try {
      binding = sessions.binding(sessionId)
    } catch {
      return null
    }
    if (binding === undefined || binding === null) return null
    try {
      shell = input.shellFor(binding)
    } catch {
      return null
    }
  } else {
    return null
  }
  if (shell === undefined || shell === null || shell.actions === undefined) return null
  return { conversation, shell }
}

/**
 * 等输入框挂回来（切回会话、关掉设置页之后）。
 * @returns {Promise<{conversation: object, shell: object}|null>} 超时返回 null
 */
function waitForComposer(ctx, sessionId, timeoutMs = MOUNT_TIMEOUT_MS, pollMs = MOUNT_POLL_MS) {
  return new Promise((resolve) => {
    const started = Date.now()
    const check = () => {
      const pair = tryComposerOf(ctx, sessionId)
      if (pair !== null) {
        resolve(pair)
        return
      }
      if (Date.now() - started >= timeoutMs) {
        resolve(null)
        return
      }
      setTimeout(check, pollMs)
    }
    check()
  })
}

/** 当前相位是否禁止挂附件。 */
function isFrozenPhase(phase) {
  return FROZEN_PHASES.has(phase)
}

/** 取当前快照（state 缺失时返回 undefined，不抛）。 */
function snapshotOf(shell) {
  try {
    return shell.state?.getSnapshot?.()
  } catch {
    return undefined
  }
}

/**
 * 等输入框从 frozen 相位里出来。
 *
 * 先订阅 state（解冻那一刻就到），再用 250 ms 轮询兜底——订阅接口在旧宿主上可能没有。
 * @param {object} shell
 * @param {number} timeoutMs
 * @returns {Promise<void>}
 */
function waitForUnfrozen(shell, timeoutMs = WAIT_TIMEOUT_MS) {
  return new Promise((resolve, reject) => {
    const started = Date.now()
    let settled = false
    let timer = null
    let unsubscribe = null

    const stop = (error) => {
      if (settled) return
      settled = true
      if (timer !== null) {
        clearTimeout(timer)
        timer = null
      }
      if (typeof unsubscribe === 'function') {
        try {
          unsubscribe()
        } catch {
          // 退订失败不影响结果。
        }
      }
      if (error === null) resolve()
      else reject(error)
    }

    const check = () => {
      if (settled) return
      if (timer !== null) {
        clearTimeout(timer)
        timer = null
      }
      const phase = snapshotOf(shell)?.phase
      if (!isFrozenPhase(phase)) {
        stop(null)
        return
      }
      if (Date.now() - started >= timeoutMs) {
        stop(new Error(`输入框一直在处理中（phase=${phase}），请稍后再试`))
        return
      }
      timer = setTimeout(check, WAIT_POLL_MS)
    }

    try {
      unsubscribe = shell.state?.subscribe?.(check)
    } catch {
      unsubscribe = null
    }
    check()
  })
}

/** 释放草稿附件（失败路径的兜底，不抛错）。 */
function release(conversation, ids) {
  for (const id of ids) {
    try {
      conversation.releaseDraftAttachment?.(id)
    } catch {
      // 释放失败不影响可观测结果，交给宿主下一次清扫。
    }
  }
}

function sleep(ms) {
  return new Promise((resolve) => { setTimeout(resolve, ms) })
}

/**
 * 把光标还给输入框，用户可以直接打字提问。
 * @param {object} shell
 */
function focusComposer(shell) {
  // 让出一帧：遮罩卸载与焦点转移在同一批里做会被后者的清理覆盖。
  setTimeout(() => {
    try {
      shell.editor?.focus?.()
    } catch {
      // editor 是宿主的 Lexical 实例，接口变化时不该让交付失败。
    }
  }, 0)
}

/**
 * 交付一张截图到输入框。
 *
 * @param {object} params
 * @param {object} params.ctx 客户端 cordis 上下文
 * @param {string} params.sessionId 目标会话
 * @param {File} params.file 截图文件（image/png）
 * @param {() => void} [params.onWaiting] 需要等输入框解冻时回调一次（用于提示「等这一轮结束」）
 * @param {number} [params.timeoutMs] 等待解冻的上限
 * @returns {Promise<{mode: 'drafted', warning?: string}>}
 */
async function deliverScreenshot({ ctx, sessionId, file, onWaiting, onNavigating, timeoutMs = WAIT_TIMEOUT_MS, mountTimeoutMs = MOUNT_TIMEOUT_MS }) {
  // 服务缺失是配置问题，不是「没挂载」：立刻报出来，别去等一个永远不会来的输入框。
  conversationOf(ctx)
  let pair = tryComposerOf(ctx, sessionId)
  if (pair === null) {
    // 设置页/其它视图顶掉了会话区，输入框被卸载：先切回去，再等它挂上来。
    // openSession 是 DSH 客户端的公开导航面；拿不到就只等，等不到再报错。
    onNavigating?.()
    try {
      ctx.get('uiWorkspace')?.openSession?.(sessionId)
    } catch {
      // 导航失败不影响后面的等待：如果输入框自己挂回来，照常放入。
    }
    pair = await waitForComposer(ctx, sessionId, mountTimeoutMs)
    if (pair === null) {
      throw new Error('会话输入框未挂载：切回该会话后会自动放入')
    }
  }
  const { conversation, shell } = pair

  let state = snapshotOf(shell)
  if (isFrozenPhase(state?.phase)) {
    // 正在发送/裁定：先告诉用户「已截图、排队中」，解冻后自动放入。
    onWaiting?.()
    await waitForUnfrozen(shell, timeoutMs)
    state = snapshotOf(shell)
  }

  const drafts = conversation.createDrafts(sessionId, [file], true)
  const ids = drafts.map((draft) => draft.id)
  if (ids.length !== 1) {
    release(conversation, ids)
    throw new Error('宿主未能登记这张图片（格式或尺寸不被接受）')
  }

  // 极窄的竞态：读快照之后、挂载之前刚好开始发送。等一拍再试一次。
  let attached = shell.actions.addAttachments(ids)
  if (!attached) {
    await sleep(120)
    attached = shell.actions.addAttachments(ids)
  }
  if (!attached) {
    release(conversation, ids)
    throw new Error(`输入框拒绝了挂载（phase=${snapshotOf(shell)?.phase ?? '未知'}）`)
  }

  focusComposer(shell)

  // 输入框里是 / 命令，且这条命令没声明支持附件：照常放入（用户要的就是这个），
  // 但提前说一句，免得发送时才被宿主拦下。
  const claim = snapshotOf(shell)?.claim
  const warning = claim !== undefined && claim.attachments !== true
    ? `已放入输入框；命令 ${claim.token ?? `/${claim.name ?? ''}`} 未声明支持图片，发送时若被拒请清掉命令`
    : undefined
  return warning === undefined ? { mode: 'drafted' } : { mode: 'drafted', warning }
}

// ---- api.js ----
/**
 * 宿主抓屏接口。
 *
 * 走的是 webServer 的普通 HTTP 路由（同源），不是 Fetch 路由表：
 * 返回体是 2~4 MB 的 base64 PNG，用 node 的 res 直接写最省事。
 */

const ROUTE = '/screenshot/api/pick'

/**
 * 请求一次屏幕框选。宿主会弹出覆盖整个桌面的浮层，用户在真实像素上框选，
 * 返回的是**已裁剪**的图。
 *
 * mode：
 *   screen  收起 DSH 后抓整个桌面（默认，老行为）
 *   dsh     不动 DSH，只抓 DSH 自己的窗口，供你截自己的界面提问
 *
 * 超时给足 5 分钟：等待的是人的操作，不是机器的响应。
 * @param {{mode?: 'screen'|'dsh', hideWindow?: boolean, timeoutMs?: number}} [options]
 * @returns {Promise<{cancelled?: boolean, dataUrl?: string, width?: number, height?: number, mode?: string}>}
 */
async function pickRegion(options = {}) {
  const controller = new AbortController()
  // 比宿主的 300 s 多留 5 s：让宿主自己先超时、返回那句中文错误，
  // 而不是浏览器先中断、把 AbortError 的英文原文甩给用户。
  const timeout = window.setTimeout(() => controller.abort(), options.timeoutMs ?? 305000)
  try {
    const response = await fetch(ROUTE, {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ mode: options.mode ?? 'screen', hideWindow: options.hideWindow }),
      signal: controller.signal,
    })
    let body
    try {
      body = await response.json()
    } catch {
      throw new Error(`抓屏接口返回了非 JSON（HTTP ${response.status}）`)
    }
    if (body?.ok !== true || body.value === undefined) {
      throw new Error(body?.error?.message ?? `框选失败（HTTP ${response.status}）`)
    }
    return body.value
  } catch (error) {
    if (error instanceof Error && error.name === 'AbortError') {
      throw new Error('框选等待超时（>5 分钟），请重试')
    }
    throw error
  } finally {
    window.clearTimeout(timeout)
  }
}

/**
 * 诊断：宿主能否抓屏、用的是哪个后端。
 * @returns {Promise<object>}
 */
async function probeBackend() {
  const response = await fetch('/screenshot/api/diag', {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: '{}',
  })
  return await response.json()
}

/** dataUrl → File（浏览器自带解码，不手写 base64 解析）。 */
async function dataUrlToFile(dataUrl, name = 'capture.png') {
  const response = await fetch(dataUrl)
  const blob = await response.blob()
  return new File([blob], name, { type: 'image/png' })
}


// ---- index.js ----
/**
 * dsh-quick-screenshot · 浏览器侧入口。
 *
 * 输入框右侧一枚相机按钮：点开是一个中文二级菜单，选「截取屏幕」或「截取 DSH 界面」，
 * 再让宿主弹出覆盖整个屏幕的框选浮层 → 把裁剪结果交给输入框。
 *
 * 三条触发路径，最终都落到同一个交付动作：
 *   1. 点按钮 / 选菜单（渲染层发起，POST /screenshot/api/pick）；
 *   2. 全局快捷键（宿主注册 RegisterHotKey，抓完经 SSE 推 base64 过来）——
 *      DSH 在桌面、在别的应用后面、甚至焦点在插件页的 iframe 里都能用；
 *   3. 页面级 keydown（只在热键进程不可用时兜底，且只在 DSH 有焦点时有效）。
 *
 * 为什么框选在宿主做：DSH 桌面端禁止渲染层使用 getDisplayMedia（主进程把
 * setDisplayMediaRequestHandler 实现成 callback({})），而网页内的遮罩只能覆盖
 * 应用窗口、把桌面缩进窗口里选。只有能创建置顶全屏窗口的进程，才能做到
 * 「整个屏幕变暗、在真实像素上框选」。
 */

/** 取景方式。与宿主 /screenshot/api/pick 的 mode 一一对应。 */
const MODES = ['screen', 'dsh']

/** 快捷键（页面级兜底：DSH 窗口有焦点、且全局热键没能注册时才用）。 */
const HOTKEY = { key: 's', ctrl: true, alt: true, shift: false }

/** 每个取景一条绑定：Shift 多按一下就是「截 DSH 自己」。 */
const HOTKEYS = [
  { ...HOTKEY, mode: 'screen' },
  { key: 's', ctrl: true, alt: true, shift: true, mode: 'dsh' },
]

/** 菜单宽度（px）：原生浮层那种窄条，定位时用它把弹层右对齐到按钮。 */
const MENU_WIDTH = 216

/** 已挂载的按钮实例：全局热键的结果要交给「当前看得见的那个会话」。 */
const mountedButtons = new Set()

/**
 * 最近一次挂载的按钮所在会话。
 *
 * 设置页（或其他视图）会顶掉会话区，输入框和相机按钮一起卸载；这时热键截的图
 * 仍然属于「你刚才在的那个会话」。记下它，结果到达时先试着直接交付，
 * 输入框没挂就切回该会话再交付（见 send.js 的 deliverScreenshot）。
 */
let lastTarget = null

/** 客户端模块版本：宿主在 diag 里对照它，确认页面跑的是不是新代码。 */
const CLIENT_VERSION = '0.3.8'

/** 向宿主回报一句（best-effort；失败不影响任何流程）。 */
function report(stage, seq, message) {
  try {
    void fetch('/screenshot/api/report', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ version: CLIENT_VERSION, stage, seq, message }),
    }).catch(() => {})
  } catch {
    // 上报失败不是功能失败。
  }
}

/** 页面加载时自报身份，供宿主确认模块版本。 */
function sayHello() {
  try {
    void fetch('/screenshot/api/hello', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ version: CLIENT_VERSION }),
    }).catch(() => {})
  } catch {
    // 同上。
  }
}

/**
 * 没有相机按钮在场时（设置页等）也能看见的提示条。
 * 不依赖 React：这时组件可能整个没挂载。
 */
function standaloneToast(message, isError) {
  if (typeof document === 'undefined' || document.body === null) return
  const ID = 'dsh-quick-screenshot-standalone-toast'
  let host = document.getElementById(ID)
  if (host === null) {
    host = document.createElement('div')
    host.id = ID
    host.style.cssText = 'position:fixed;top:64px;left:50%;transform:translateX(-50%);max-width:70vw;'
      + 'padding:7px 16px;border-radius:9px;font:13px/20px "Microsoft YaHei UI","PingFang SC",sans-serif;'
      + 'box-shadow:0 6px 24px rgba(0,0,0,.18);z-index:2147483647;pointer-events:none;'
      + 'white-space:normal;text-align:center;transition:opacity .2s'
    document.body.appendChild(host)
  }
  host.style.background = isError ? 'rgba(140,32,32,.95)' : 'rgba(20,24,32,.95)'
  host.style.color = '#fff'
  host.textContent = message
  host.style.opacity = '1'
  window.clearTimeout(host.__qsTimer)
  host.__qsTimer = window.setTimeout(() => { host.style.opacity = '0' }, 3200)
}

/** 页面级快捷键让位给全局热键：宿主说热键进程就绪，就不再自己响应 keydown。 */
let hostHotkey = false

/** 页面身份：多个窗口同时收到热键结果时，用它抢交付权（同一个 seq 只交一次）。 */
const pageToken = Math.random().toString(36).slice(2) + Date.now().toString(36)

/** SSE 连接状态：只建一条，所有会话共用。 */
let eventStream = null

/** 看门狗定时器（0=未安装）与已重建次数。 */
let streamWatch = 0
let streamRevives = 0

/** 看门狗间隔：插件热重载后最多这么久恢复热键推送。 */
const STREAM_WATCH_MS = 5000

/** 最多重建多少次就放弃（约 5 分钟），避免宿主根本不支持时每 5 秒打一次。 */
const STREAM_MAX_REVIVES = 60

const STRINGS = {
  zh: {
    button: '截图提问',
    tooltip: '截图提问：整屏 / DSH 界面（Ctrl+Alt+S 直接截屏）',
    menuTitle: '截取哪里？',
    screenTitle: '截取屏幕',
    screenDesc: '收起 DSH，框选桌面任意区域',
    screenKey: 'Ctrl+Alt+S',
    dshTitle: '截取 DSH 界面',
    dshDesc: '只框选 DSH 自己的窗口；双击选整窗',
    dshKey: 'Ctrl+Alt+Shift+S',
    pickingScreen: '在屏幕上框选…',
    pickingDsh: '框选 DSH 界面…',
    drafted: '已放入输入框，按回车发送',
    draftedDsh: '已截取 DSH 界面，按回车发送',
    waiting: '已截图，等当前回复结束自动放入…',
    copied: '已复制到剪贴板',
    cancelled: '已取消',
  },
  en: {
    button: 'Capture and ask',
    tooltip: 'Capture and ask: whole screen or the DSH window (Ctrl+Alt+S for screen)',
    menuTitle: 'What to capture?',
    screenTitle: 'Capture the screen',
    screenDesc: 'Hide DSH, then box-select anything on the desktop',
    screenKey: 'Ctrl+Alt+S',
    dshTitle: 'Capture the DSH window',
    dshDesc: 'Keep DSH open; box-select inside its own window only. Double-click for the whole window',
    dshKey: 'Ctrl+Alt+Shift+S',
    pickingScreen: 'Selecting on screen…',
    pickingDsh: 'Selecting inside DSH…',
    drafted: 'Added to the composer — press Enter to send',
    draftedDsh: 'DSH window captured — press Enter to send',
    waiting: 'Captured. It will be added when the current reply finishes…',
    copied: 'Copied to the clipboard',
    cancelled: 'Cancelled',
  },
}

function strings() {
  const lang = typeof document === 'undefined' ? 'zh' : (document.documentElement.lang || 'zh').toLowerCase()
  return lang.startsWith('zh') ? STRINGS.zh : STRINGS.en
}

const BUTTON_CSS = `
.qs-btn-wrap{position:relative;display:grid;place-items:center;grid-auto-flow:column}
.qs-btn{background:0 0;border:none;border-radius:999px;width:28px;height:28px;padding:0;display:grid;place-items:center;cursor:pointer;color:var(--dsw-alias-label-secondary,#8a94a6);transition:background-color .15s,color .15s}
.qs-btn:hover:not(:disabled),.qs-btn[aria-expanded="true"]{background:var(--dsw-alias-interactive-bg-hover-solid,rgba(0,0,0,.06));color:var(--dsw-alias-label-primary,#111)}
.qs-btn:focus-visible{outline:2px solid var(--dsw-alias-brand-primary,#4d6bfe);outline-offset:1px}
.qs-btn:disabled{opacity:.5;cursor:default}
.qs-btn[data-busy="1"]{animation:qs-pulse 1.2s ease-in-out infinite}
@keyframes qs-pulse{0%,100%{opacity:.45}50%{opacity:1}}
@media (prefers-reduced-motion: reduce){.qs-btn[data-busy="1"]{animation:none;opacity:.6}}
.qs-menu{position:fixed;z-index:2147483647;box-sizing:border-box;padding:4px;border-radius:10px;background:var(--dsw-alias-bg-layer-1,#fff);border:1px solid var(--dsw-alias-border-l1,rgba(0,0,0,.08));box-shadow:0 6px 20px rgba(0,0,0,.12);font:13px/20px var(--dsw-font-family,"Microsoft YaHei UI","PingFang SC",sans-serif);color:var(--dsw-alias-label-primary,#111)}
.qs-item{display:flex;align-items:center;gap:12px;width:100%;box-sizing:border-box;padding:6px 10px;border:none;border-radius:7px;background:0 0;cursor:pointer;text-align:left;color:inherit;font:inherit}
.qs-item:hover:not(:disabled){background:var(--dsw-alias-interactive-bg-hover-solid,rgba(0,0,0,.06))}
.qs-item:focus-visible{outline:2px solid var(--dsw-alias-brand-primary,#4d6bfe);outline-offset:-2px}
.qs-item:disabled{opacity:.5;cursor:default}
.qs-item-label{flex:1;white-space:nowrap}
.qs-kbd{flex:none;font-size:11px;color:var(--dsw-alias-label-secondary,#8a94a6);white-space:nowrap}
.qs-toast{position:fixed;top:64px;left:50%;transform:translateX(-50%);max-width:70vw;padding:7px 16px;border-radius:9px;font:13px/20px var(--dsw-font-family,"Microsoft YaHei UI","PingFang SC",sans-serif);background:var(--dsw-alias-toast-bg,rgba(20,24,32,.95));color:var(--dsw-alias-toast-label,#fff);box-shadow:0 6px 24px rgba(0,0,0,.18);white-space:normal;text-align:center;z-index:2147483647;pointer-events:none}
.qs-toast[data-error="1"]{background:var(--dsw-alias-state-error-primary,#8c2020);color:#fff}
`

const BUTTON_STYLE_ID = 'dsh-quick-screenshot/button.css'

function ensureButtonStyle() {
  if (typeof document === 'undefined') return
  let tag = document.querySelector(`style[data-qs-css="${BUTTON_STYLE_ID}"]`)
  if (tag === null) {
    tag = document.createElement('style')
    tag.dataset.dssCss = BUTTON_STYLE_ID
    document.head.appendChild(tag)
  }
  // 插件热更新时旧样式表可能还挂在 DOM 上：内容不一样就换掉，不能只判断「存在」。
  if (tag.textContent !== BUTTON_CSS) tag.textContent = BUTTON_CSS
}

/** 快捷键的独占权：多个输入框同时挂载时只让最先挂载的响应。 */
let hotkeyOwner = null

/** 快捷键匹配：`key` 在中文输入法/非拉丁布局下可能不是 's'，补一条物理键位判断。 */
function matchesHotkey(event, binding) {
  const byKey = event.key.toLowerCase() === binding.key
  const byCode = event.code === `Key${binding.key.toUpperCase()}`
  return (byKey || byCode)
    && event.ctrlKey === binding.ctrl
    && event.altKey === binding.alt
    && event.shiftKey === binding.shift
}

function isTypingTarget(target) {
  if (!(target instanceof HTMLElement)) return false
  if (target.isContentEditable) return true
  const tag = target.tagName
  return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT'
}

/** 解析一条 SSE 事件的 JSON；坏包直接丢掉，不能让它打断整条流。 */
function parseEventData(event) {
  try {
    const parsed = JSON.parse(event.data)
    return parsed !== null && typeof parsed === 'object' ? parsed : null
  } catch {
    return null
  }
}

/** 元素真的布局出来了（不是 display:none / 零尺寸）。 */
function isLaidOut(element) {
  return element !== null && element !== undefined && element.isConnected && element.getClientRects().length > 0
}

/**
 * 挑一个交付目标：优先「看得见且含焦点」的那个会话，其次最后挂载的可见会话，
 * 最后退回最后挂载的那个（例如设置页盖住了会话区，输入框服务通常还活着）。
 * @returns {object|null}
 */
function pickDeliveryTarget() {
  const entries = [...mountedButtons]
  if (entries.length === 0) return null
  const laidOut = entries.filter((entry) => isLaidOut(entry.root?.()))
  const focused = laidOut.find((entry) => {
    const root = entry.root?.()
    return root !== null && root !== undefined && root.contains(document.activeElement)
  })
  if (focused !== undefined) return focused
  if (laidOut.length > 0) return laidOut[laidOut.length - 1]
  return entries[entries.length - 1]
}

/**
 * 抢一次事件的交付权：同一个 captureId 只让一个窗口交付。
 * 先占位、隔一拍再读回来——最后写入者胜，输的那个安静退出。
 *
 * 去重键必须是**全局唯一**的 captureId：SSE 的 seq 每次插件重载都从 1 重数，
 * 拿它当键会把重载后的新截图误判成「重复」直接丢掉（localStorage 跨重载还在）。
 * @param {string|number|undefined} seq
 * @returns {Promise<boolean>}
 */
async function claimSequence(seq) {
  if (typeof seq !== 'number' && typeof seq !== 'string') return true
  try {
    const key = `dsh-quick-screenshot/claim/${seq}`
    if (window.localStorage.getItem(key) !== null) return false
    window.localStorage.setItem(key, pageToken)
    await new Promise((resolve) => { window.setTimeout(resolve, 60) })
    const won = window.localStorage.getItem(key) === pageToken
    if (won) {
      // 清掉旧版本留下的 claim 键，避免越积越多、也避免它们再撞新事件。
      try {
        for (let i = window.localStorage.length - 1; i >= 0; i -= 1) {
          const k = window.localStorage.key(i)
          if (k !== null && k.startsWith('dsh-quick-screenshot/claim/') && k !== key) {
            window.localStorage.removeItem(k)
          }
        }
      } catch {
        // 清理失败不影响本次交付。
      }
    }
    return won
  } catch {
    // 私密模式/禁用存储：没法去重，就按「我来交付」处理。
    return true
  }
}

/** 收到宿主推来的成品：交给当前会话的输入框。 */
async function receiveCapturedImage(data) {
  if (typeof data?.dataUrl !== 'string' || data.dataUrl === '') return
  report('received', data.seq)
  const allowed = await claimSequence(data.captureId ?? data.seq)
  if (!allowed) {
    report('duplicate', data.seq)
    return
  }
  const target = pickDeliveryTarget()
  if (target !== null) {
    await target.deliver(data)
    return
  }
  // 没有按钮在：用户此刻在设置页之类的视图里。仍然交给「刚才那个会话」——
  // 输入框若已卸载，交付会自己切回去并等它挂上。
  if (lastTarget !== null) {
    await deliverWithoutButton(lastTarget.ctx, lastTarget.sessionId, data)
    return
  }
  report('no-target', data.seq)
  standaloneToast('截图完成，但当前没有可交付的会话', true)
}

/**
 * 按钮不在场时的交付（设置页场景）。
 * 结果用独立提示条显示——这时没有 React 组件可以挂 toast。
 */
async function deliverWithoutButton(ctx, sessionId, data) {
  const mode = data.mode === 'dsh' ? 'dsh' : 'screen'
  try {
    const file = await dataUrlToFile(data.dataUrl, mode === 'dsh' ? 'dsh-window.png' : 'capture.png')
    await deliverScreenshot({ ctx, sessionId, file })
    report('delivered', data.seq)
    standaloneToast('截图已放入会话', false)
  } catch (reason) {
    const message = reason instanceof Error ? reason.message : String(reason)
    report('failed', data.seq, message)
    standaloneToast(message, true)
  }
}

/**
 * 建立（并且只建立一条）SSE。
 * 页面拿不到宿主事件流时（老宿主、路由被拒），退回页面级快捷键。
 */
function startEventStream() {
  // 插件被停用/重载时，宿主的 SSE 路由会先消失：EventSource 收到非 2xx 会
  // **永久关闭**（readyState=2），不会自己重连。所以这里补一条看门狗：
  // 发现流已经死了就重建，插件热重载后最多几秒就恢复，不必刷新页面。
  if (typeof window === 'undefined' || typeof window.EventSource !== 'function') return null
  if (eventStream !== null) return eventStream

  // 插件被停用/重载时，宿主的 SSE 路由会先消失：EventSource 收到非 2xx 会
  // **永久关闭**（readyState=2），不会自己重连。所以这里补一条看门狗：
  // 发现流已经死了就重建，插件热重载后最多几秒就恢复，不必刷新页面。
  if (streamWatch === 0 && typeof window.setInterval === 'function') {
    streamWatch = window.setInterval(() => {
      if (eventStream === null) return
      if (eventStream.readyState !== 2) return
      if (streamRevives >= STREAM_MAX_REVIVES) {
        window.clearInterval(streamWatch)
        streamWatch = 0
        return
      }
      streamRevives += 1
      try {
        eventStream.close()
      } catch {
        // 已经关了
      }
      eventStream = null
      startEventStream()
    }, STREAM_WATCH_MS)
  }

  let failures = 0
  const source = new window.EventSource('/screenshot/api/events')
  eventStream = source

  source.addEventListener('hello', (event) => {
    const data = parseEventData(event)
    hostHotkey = data?.globalHotkey === true
    failures = 0
    streamRevives = 0
  })

  source.addEventListener('hotkey', (event) => {
    const data = parseEventData(event)
    const target = pickDeliveryTarget()
    target?.busy?.(data?.mode ?? null)
  })

  source.addEventListener('capture', (event) => {
    const data = parseEventData(event)
    void receiveCapturedImage(data)
  })

  source.addEventListener('hotkey-cancel', () => {
    const target = pickDeliveryTarget()
    target?.idle?.()
    target?.toast?.(strings().cancelled, false)
  })

  source.addEventListener('hotkey-error', (event) => {
    const data = parseEventData(event)
    const target = pickDeliveryTarget()
    target?.idle?.()
    target?.toast?.(data?.message ?? '截图失败', true)
  })

  source.onerror = () => {
    failures += 1
    // 先假设「热键进程还在、只是这条流断了」不成立：断流时页面级快捷键接管，
    // 至少 DSH 有焦点时还能截。连续失败说明这个宿主根本不支持这条路由，收掉。
    hostHotkey = false
    if (failures > 10) {
      source.close()
      if (eventStream === source) eventStream = null
    }
  }

  return source
}

/** 相机：截整个屏幕（老图标，形状没动）。 */
function cameraIcon() {
  return createElement('svg', { viewBox: '0 0 16 16', width: 15, height: 15, fill: 'none', 'aria-hidden': true },
    createElement('path', {
      d: 'M5.1 3.2a.5.5 0 0 1 .4-.2h5a.5.5 0 0 1 .4.2l.9 1.2h2.2a1 1 0 0 1 1 1v6.6a1 1 0 0 1-1 1H2a1 1 0 0 1-1-1V5.4a1 1 0 0 1 1-1h2.2l.9-1.2Zm-.06.8-.75 1H2v7h12v-7h-2.29l-.75-1H5.04ZM8 11a3 3 0 1 0 0-6 3 3 0 0 0 0 6Zm0-1.2a1.8 1.8 0 1 1 0-3.6 1.8 1.8 0 0 1 0 3.6Z',
      fill: 'currentColor',
    }))
}

/**
 * 输入框右侧的相机按钮 + 中文二级菜单。
 * @param {object} props
 * @param {string} props.sessionId 由 slot 的 inject 注入
 * @param {object} props.ctx 客户端 cordis 上下文
 */
function ScreenshotButton({ sessionId, ctx }) {
  const text = strings()
  // 正在跑哪种取景：null 表示空闲。
  const [busyMode, setBusyMode] = useState(null)
  const [menuOpen, setMenuOpen] = useState(false)
  const [menuStyle, setMenuStyle] = useState(null)
  const [toast, setToast] = useState(null)
  const toastTimer = useRef(0)
  const ownerRef = useRef(Symbol('dsh-quick-screenshot'))
  const runningRef = useRef(false)
  const anchorRef = useRef(null)
  const menuRef = useRef(null)

  const showToast = useCallback((message, isError) => {
    setToast({ message, isError: isError === true })
    window.clearTimeout(toastTimer.current)
    toastTimer.current = window.setTimeout(() => setToast(null), 3200)
  }, [])

  useEffect(() => {
    ensureButtonStyle()
    return () => window.clearTimeout(toastTimer.current)
  }, [])

  /** 一次完整的取景：浮层 → 裁剪 → 放进输入框。 */
  const start = useCallback(async (mode) => {
    if (runningRef.current) return
    runningRef.current = true
    setBusyMode(mode)
    setMenuOpen(false)
    try {
      const picked = await pickRegion({ mode })
      if (picked.copied === true) {
        showToast(text.copied, false)
        return
      }
      if (picked.cancelled === true) {
        showToast(text.cancelled, false)
        return
      }
      const file = await dataUrlToFile(picked.dataUrl, mode === 'dsh' ? 'dsh-window.png' : 'capture.png')
      const result = await deliverScreenshot({
        ctx,
        sessionId,
        file,
        onWaiting: () => showToast(text.waiting, false),
      })
      // 输入框里是 / 命令且命令不收附件时，宿主会提醒一句；没提醒就报「已放入」。
      showToast(result.warning ?? (mode === 'dsh' ? text.draftedDsh : text.drafted), false)
    } catch (reason) {
      const message = reason instanceof Error ? reason.message : String(reason)
      // 这一句说明另一次取景（多半是刚接管的全局热键）已经在跑了：让位，别报错。
      if (message.includes('已有一次框选在进行中')) return
      showToast(message, true)
    } finally {
      runningRef.current = false
      setBusyMode(null)
    }
  }, [ctx, sessionId, showToast, text.cancelled, text.copied, text.drafted, text.draftedDsh, text.waiting])

  /**
   * 全局热键那条路：图已经在宿主截好了，这里只负责放进输入框。
   * 不走 pickRegion，也不碰 runningRef 之外的状态机。
   */
  const deliverPushed = useCallback(async (data) => {
    if (runningRef.current) return
    runningRef.current = true
    const mode = data.mode === 'dsh' ? 'dsh' : 'screen'
    setBusyMode(mode)
    try {
      const file = await dataUrlToFile(data.dataUrl, mode === 'dsh' ? 'dsh-window.png' : 'capture.png')
      const result = await deliverScreenshot({
        ctx,
        sessionId,
        file,
        onWaiting: () => showToast(text.waiting, false),
      })
      report('delivered', data?.seq ?? null)
      showToast(result.warning ?? (mode === 'dsh' ? text.draftedDsh : text.drafted), false)
    } catch (reason) {
      const message = reason instanceof Error ? reason.message : String(reason)
      report('failed', data?.seq ?? null, message)
      showToast(message, true)
    } finally {
      runningRef.current = false
      setBusyMode(null)
    }
  }, [ctx, sessionId, showToast, text.drafted, text.draftedDsh, text.waiting])

  /** 把本实例登记给事件流：热键结果推过来时，靠这张表挑会话。 */
  useEffect(() => {
    const entry = {
      root: () => anchorRef.current,
      busy: (mode) => setBusyMode(mode === 'dsh' || mode === 'screen' ? mode : 'screen'),
      idle: () => setBusyMode(null),
      toast: (message, isError) => showToast(message, isError),
      deliver: (data) => deliverPushed(data),
    }
    mountedButtons.add(entry)
    lastTarget = { ctx, sessionId }
    return () => {
      mountedButtons.delete(entry)
    }
  }, [ctx, sessionId, deliverPushed, showToast])

  /**
   * 打开菜单：以按钮为锚点，默认向上弹；上方放不下才翻到下方。
   * 弹层 portal 到 body，避免被输入框的 overflow 裁掉。
   */
  const openMenu = useCallback(() => {
    const anchor = anchorRef.current
    if (anchor === null) return
    const rect = anchor.getBoundingClientRect()
    const width = Math.min(MENU_WIDTH, window.innerWidth - 16)
    const left = Math.min(Math.max(8, rect.right - width), window.innerWidth - width - 8)
    setMenuStyle(rect.top < 220
      ? { left, top: rect.bottom + 8, width }
      : { left, bottom: window.innerHeight - rect.top + 8, width })
    setMenuOpen(true)
  }, [])

  /** 菜单开着时：点外面/Esc/滚动/改尺寸都关掉，Esc 把焦点还给按钮。 */
  useEffect(() => {
    if (!menuOpen) return undefined
    const close = () => setMenuOpen(false)
    const onPointerDown = (event) => {
      const target = event.target
      if (menuRef.current?.contains(target)) return
      if (anchorRef.current?.contains(target)) return
      close()
    }
    const onKeyDown = (event) => {
      if (event.key !== 'Escape') return
      event.preventDefault()
      event.stopPropagation()
      close()
      anchorRef.current?.focus?.()
    }
    window.addEventListener('mousedown', onPointerDown, true)
    window.addEventListener('keydown', onKeyDown, true)
    // 只在窗口尺寸变了才关：会话区自己滚动（边出字边滚）不该把菜单顶掉，
    // 弹层是 fixed 定位、锚在输入框按钮上，滚动不影响它。
    window.addEventListener('resize', close)
    const raf = window.requestAnimationFrame(() => {
      menuRef.current?.querySelector('button')?.focus?.({ preventScroll: true })
    })
    return () => {
      window.cancelAnimationFrame(raf)
      window.removeEventListener('mousedown', onPointerDown, true)
      window.removeEventListener('keydown', onKeyDown, true)
      window.removeEventListener('resize', close)
    }
  }, [menuOpen])

  // 页面级快捷键：只在「全局热键没接管」时兜底（宿主没注册成功、或事件流断了）。
  // 带 Ctrl+Alt 的组合不产生文字，所以在输入框里也照常响应——光标通常在输入框里，
  // 要是那里按不动，这个快捷键基本等于没有。没有修饰键的绑定仍避开输入框。
  useEffect(() => {
    if (hotkeyOwner !== null) return undefined
    hotkeyOwner = ownerRef.current
    const onKeyDown = (event) => {
      if (hotkeyOwner !== ownerRef.current) return
      if (hostHotkey) return
      const binding = HOTKEYS.find((entry) => matchesHotkey(event, entry))
      if (binding === undefined) return
      if (isTypingTarget(event.target) && !(binding.ctrl && binding.alt)) return
      event.preventDefault()
      void start(binding.mode)
    }
    window.addEventListener('keydown', onKeyDown)
    return () => {
      window.removeEventListener('keydown', onKeyDown)
      if (hotkeyOwner === ownerRef.current) hotkeyOwner = null
    }
  }, [start])

  const menuItem = (mode, title, desc, shortcut) => createElement('button', {
    key: mode,
    type: 'button',
    role: 'menuitem',
    className: 'qs-item',
    title: desc,
    disabled: busyMode !== null,
    onClick: () => { void start(mode) },
  }, [
    createElement('span', { key: 'label', className: 'qs-item-label' }, title),
    createElement('span', { key: 'kbd', className: 'qs-kbd' }, shortcut),
  ])

  const menu = menuOpen && menuStyle !== null && typeof document !== 'undefined'
    ? createPortal(createElement('div', {
      key: 'menu',
      ref: menuRef,
      className: 'qs-menu',
      role: 'menu',
      'aria-label': text.menuTitle,
      style: menuStyle,
      onKeyDown: (event) => {
        if (event.key !== 'ArrowDown' && event.key !== 'ArrowUp') return
        event.preventDefault()
        const items = [...(menuRef.current?.querySelectorAll('button') ?? [])]
        if (items.length === 0) return
        const index = items.indexOf(document.activeElement)
        const step = event.key === 'ArrowDown' ? 1 : -1
        items[(index + step + items.length) % items.length]?.focus?.()
      },
    }, [
      menuItem('screen', text.screenTitle, text.screenDesc, text.screenKey),
      menuItem('dsh', text.dshTitle, text.dshDesc, text.dshKey),
    ]), document.body)
    : null

  // toast 也 portal 到 body：设置页盖住会话区时，composer 可能被隐藏，
  // 提示挂在它下面会一起消失；fixed 定位放到 body 才总是看得见。
  const toastNode = toast === null || typeof document === 'undefined'
    ? null
    : createPortal(createElement('div', {
      key: 'toast', className: 'qs-toast', 'data-error': toast.isError ? '1' : '0',
      role: 'status', 'aria-live': 'polite',
    }, toast.message), document.body)

  return [
    createElement('div', { key: 'wrap', className: 'qs-btn-wrap' }, [
      createElement('button', {
        key: 'trigger',
        ref: anchorRef,
        type: 'button',
        className: 'qs-btn',
        disabled: busyMode !== null,
        'data-busy': busyMode !== null ? '1' : '0',
        'aria-haspopup': 'menu',
        'aria-expanded': menuOpen ? 'true' : 'false',
        title: busyMode !== null
          ? (busyMode === 'dsh' ? text.pickingDsh : text.pickingScreen)
          : text.tooltip,
        'aria-label': text.button,
        onClick: () => { if (menuOpen) setMenuOpen(false); else openMenu() },
      }, cameraIcon()),
      menu,
    ]),
    toastNode,
  ]
}

/** 客户端服务依赖：只要槽位；conversation 服务在用到时再取，缺失可诊断且不会卡住加载。 */
const inject = ['slots']

/**
 * 注册入口。
 * @param {object} ctx 客户端 cordis 上下文
 */
function apply(ctx) {
  // 一条 SSE，进程内只建一次：热键结果要靠它推回来。
  startEventStream()
  // 自报身份：宿主 diag 里能看到页面跑的是哪一版客户端模块。
  sayHello()
  ctx.effect?.(() => () => {
    eventStream?.close?.()
    eventStream = null
  }, 'dsh-quick-screenshot: events')
  ctx.slots.inject('conversation.input.right', () => ctx.slots.register({
    name: 'conversation.input.right',
    id: 'dsh-quick-screenshot',
    // 比润色按钮（-10）再靠右一点，贴着发送键一侧。
    order: -9,
    inject: (sessionId) => ({ sessionId, ctx }),
  }, ScreenshotButton))
}

    exports.apply = apply
    exports.inject = inject
    exports.ScreenshotButton = ScreenshotButton
    exports.HOTKEY = HOTKEY
    return module.exports
  }
})
