/**
 * dsh-quick-screenshot · 浏览器侧入口。
 *
 * 输入框右侧一枚相机按钮：点开是一个中文二级菜单，选「截取屏幕」或「截取 DSH 界面」，
 * 再让宿主弹出覆盖整个屏幕的框选浮层 → 把裁剪结果交给输入框。
 * 两个快捷键仍然直达，不用过菜单。
 *
 * 为什么框选在宿主做：DSH 桌面端禁止渲染层使用 getDisplayMedia（主进程把
 * setDisplayMediaRequestHandler 实现成 callback({})），而网页内的遮罩只能覆盖
 * 应用窗口、把桌面缩进窗口里选。只有能创建置顶全屏窗口的进程，才能做到
 * 「整个屏幕变暗、在真实像素上框选」。
 */
import { createElement, useCallback, useEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { dataUrlToFile, pickRegion } from './api.js'
import { deliverScreenshot } from './send.js'

/** 取景方式。与宿主 /screenshot/api/pick 的 mode 一一对应。 */
export const MODES = ['screen', 'dsh']

/** 快捷键（页面级：DSH 窗口有焦点时生效；无壳则无法注册系统级热键）。 */
export const HOTKEY = { key: 's', ctrl: true, alt: true, shift: false }

/** 每个取景一条绑定：Shift 多按一下就是「截 DSH 自己」。 */
export const HOTKEYS = [
  { ...HOTKEY, mode: 'screen' },
  { key: 's', ctrl: true, alt: true, shift: true, mode: 'dsh' },
]

/** 菜单宽度（px）：原生浮层那种窄条，定位时用它把弹层右对齐到按钮。 */
const MENU_WIDTH = 216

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
export function ScreenshotButton({ sessionId, ctx }) {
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

  const start = useCallback(async (mode) => {
    if (runningRef.current) return
    runningRef.current = true
    setBusyMode(mode)
    setMenuOpen(false)
    try {
      const picked = await pickRegion({ mode })
      if (picked.cancelled === true) {
        showToast(text.cancelled, false)
        return
      }
      const file = await dataUrlToFile(picked.dataUrl, mode === 'dsh' ? 'dsh-window.png' : 'capture.png')
      await deliverScreenshot({ ctx, sessionId, file })
      showToast(mode === 'dsh' ? text.draftedDsh : text.drafted, false)
    } catch (reason) {
      showToast(reason instanceof Error ? reason.message : String(reason), true)
    } finally {
      runningRef.current = false
      setBusyMode(null)
    }
  }, [ctx, sessionId, showToast, text.cancelled, text.drafted, text.draftedDsh])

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

  // 快捷键：只在窗口有焦点时可用（无壳拿不到系统级热键）。
  // 带 Ctrl+Alt 的组合不产生文字，所以在输入框里也照常响应——光标通常在输入框里，
  // 要是那里按不动，这个快捷键基本等于没有。没有修饰键的绑定仍避开输入框。
  useEffect(() => {
    if (hotkeyOwner !== null) return undefined
    hotkeyOwner = ownerRef.current
    const onKeyDown = (event) => {
      if (hotkeyOwner !== ownerRef.current) return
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

  return createElement('div', { className: 'qs-btn-wrap' }, [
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
    toast === null ? null : createElement('div', {
      key: 'toast', className: 'qs-toast', 'data-error': toast.isError ? '1' : '0',
      role: 'status', 'aria-live': 'polite',
    }, toast.message),
  ])
}

/** 客户端服务依赖：只要槽位；conversation 服务在用到时再取，缺失可诊断且不会卡住加载。 */
export const inject = ['slots']

/**
 * 注册入口。
 * @param {object} ctx 客户端 cordis 上下文
 */
export function apply(ctx) {
  ctx.slots.inject('conversation.input.right', () => ctx.slots.register({
    name: 'conversation.input.right',
    id: 'dsh-quick-screenshot',
    // 比润色按钮（-10）再靠右一点，贴着发送键一侧。
    order: -9,
    inject: (sessionId) => ({ sessionId, ctx }),
  }, ScreenshotButton))
}