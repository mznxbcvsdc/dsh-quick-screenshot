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
export function conversationOf(ctx) {
  const conversation = ctx.get('conversation')
  if (conversation === undefined || conversation === null) {
    throw new Error('conversation 服务不可用（宿主未加载 ui-conversation？）')
  }
  return conversation
}

/** 取某个会话的输入外壳与动作面。 */
export function composerOf(ctx, sessionId) {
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
export function tryComposerOf(ctx, sessionId) {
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
export function waitForComposer(ctx, sessionId, timeoutMs = MOUNT_TIMEOUT_MS, pollMs = MOUNT_POLL_MS) {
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
export function isFrozenPhase(phase) {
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
export function waitForUnfrozen(shell, timeoutMs = WAIT_TIMEOUT_MS) {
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
export function focusComposer(shell) {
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
export async function deliverScreenshot({ ctx, sessionId, file, onWaiting, onNavigating, timeoutMs = WAIT_TIMEOUT_MS, mountTimeoutMs = MOUNT_TIMEOUT_MS }) {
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