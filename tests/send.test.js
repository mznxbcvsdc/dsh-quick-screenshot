import assert from 'node:assert/strict'
import test from 'node:test'
import { deliverScreenshot, focusComposer, isFrozenPhase } from '../src/client/send.js'

const FILE = { name: 'capture.png', type: 'image/png' }

/** 造一个最小可用的 conversation / shell，形状对齐 DSH 的真实对象。 */
function fakeHost(options = {}) {
  const calls = []
  const attachments = new Map()
  const listeners = new Set()
  const state = {
    phase: options.phase ?? 'plain',
    draft: options.draft ?? '',
    attachmentIds: options.attachmentIds ?? [],
    ...(options.claim === undefined ? {} : { claim: options.claim }),
  }
  const publish = () => {
    for (const listener of [...listeners]) listener()
  }
  const setPhase = (phase) => {
    state.phase = phase
    publish()
  }

  let shellPresent = options.shellMissing !== true
  const uiWorkspace = {
    openSession(target) {
      calls.push(['openSession', target])
      if (options.mountOnOpen === true) shellPresent = true
    },
  }

  const conversation = {
    createDrafts(sessionId, files, uploadImages) {
      calls.push(['createDrafts', sessionId, files.length, uploadImages])
      return files.map((file, index) => {
        const id = `a${index + 1}`
        attachments.set(id, { id, kind: 'image', file })
        return { id, kind: 'image', file }
      })
    },
    releaseDraftAttachment(id) { calls.push(['release', id]); attachments.delete(id) },
    input: {
      shell(sessionId) {
        if (!shellPresent) return undefined
        return {
          state: {
            getSnapshot: () => state,
            subscribe: (listener) => {
              listeners.add(listener)
              return () => listeners.delete(listener)
            },
          },
          editor: { focus: () => calls.push(['focus']) },
          actions: {
            addAttachments(ids) {
              calls.push(['addAttachments', ...ids])
              if (state.phase === 'adjudicating' || state.phase === 'submitting' || state.phase === 'sending') {
                return false
              }
              if (options.refuseAttach === true) return false
              if (options.refuseFirst === true && calls.filter((c) => c[0] === 'addAttachments').length === 1) {
                return false
              }
              state.attachmentIds = [...state.attachmentIds, ...ids]
              return true
            },
          },
        }
      },
    },
  }

  const ctx = {
    get: (name) => {
      if (name === 'conversation') return conversation
      if (name === 'uiWorkspace') return uiWorkspace
      return undefined
    },
  }
  return { ctx, calls, state, setPhase }
}

test('交付：登记草稿附件 → 挂到输入框，不提交', async () => {
  const host = fakeHost()
  const result = await deliverScreenshot({ ctx: host.ctx, sessionId: 's1', file: FILE })

  assert.deepEqual(result, { mode: 'drafted' })
  assert.deepEqual(host.calls.map((call) => call[0]), ['createDrafts', 'addAttachments'])
  assert.equal(host.calls[0][3], true, '必须走上传路径（uploadImages=true）')
})

test('交付后把光标还给输入框', async () => {
  const host = fakeHost()
  await deliverScreenshot({ ctx: host.ctx, sessionId: 's1', file: FILE })
  await new Promise((resolve) => setTimeout(resolve, 10))
  assert.equal(host.calls.some((call) => call[0] === 'focus'), true)
})

test('输入框已有内容也照样附加——不读也不改用户的文字', async () => {
  const host = fakeHost({ draft: '我正在写一半' })
  const result = await deliverScreenshot({ ctx: host.ctx, sessionId: 's1', file: FILE })

  assert.equal(result.mode, 'drafted')
  assert.equal(host.state.draft, '我正在写一半', '不得覆盖草稿文字')
  assert.equal(host.state.attachmentIds.length, 1)
})

test('输入框里是 / 命令（claimed）：照样放入，不当作「正在发送」', async () => {
  const host = fakeHost({
    phase: 'claimed',
    draft: '/plan 帮我规划一下',
    claim: { name: 'plan', token: '/plan' },
  })
  const result = await deliverScreenshot({ ctx: host.ctx, sessionId: 's1', file: FILE })

  assert.equal(result.mode, 'drafted')
  assert.equal(host.state.attachmentIds.length, 1)
  assert.equal(host.state.draft, '/plan 帮我规划一下')
})

test('命令声明支持附件（attachments=true）时不提示', async () => {
  const host = fakeHost({
    phase: 'claimed',
    draft: '/shot 说明',
    claim: { name: 'shot', token: '/shot', attachments: true },
  })
  const result = await deliverScreenshot({ ctx: host.ctx, sessionId: 's1', file: FILE })
  assert.equal(result.warning, undefined)
})

test('命令未声明支持附件：照样放入，但给一句提示', async () => {
  const host = fakeHost({
    phase: 'claimed',
    draft: '/plan 帮我规划一下',
    claim: { name: 'plan', token: '/plan' },
  })
  const result = await deliverScreenshot({ ctx: host.ctx, sessionId: 's1', file: FILE })

  assert.equal(result.mode, 'drafted')
  assert.match(result.warning, /\/plan/)
  assert.match(result.warning, /未声明支持图片/)
  assert.equal(host.state.attachmentIds.length, 1)
})

test('输入框正在发送中：先提示等待，解冻后自动放入', async () => {
  const host = fakeHost({ phase: 'sending' })
  let waited = 0
  const pending = deliverScreenshot({
    ctx: host.ctx,
    sessionId: 's1',
    file: FILE,
    onWaiting: () => { waited += 1 },
  })

  await new Promise((resolve) => setTimeout(resolve, 30))
  assert.equal(waited, 1, '应当先告诉用户要等')
  assert.equal(host.calls.length, 0, '冻结期间不应登记附件')

  host.setPhase('plain')
  const result = await pending
  assert.equal(result.mode, 'drafted')
  assert.equal(host.state.attachmentIds.length, 1)
})

test('一直冻结到超时：报错并带上相位', async () => {
  const host = fakeHost({ phase: 'submitting' })
  await assert.rejects(
    () => deliverScreenshot({ ctx: host.ctx, sessionId: 's1', file: FILE, timeoutMs: 200 }),
    /一直在处理中（phase=submitting）/,
  )
  assert.equal(host.calls.length, 0)
})

test('首次挂载被拒（竞态）：等一拍重试成功', async () => {
  const host = fakeHost({ refuseFirst: true })
  const result = await deliverScreenshot({ ctx: host.ctx, sessionId: 's1', file: FILE })
  assert.equal(result.mode, 'drafted')
  assert.equal(host.calls.filter((call) => call[0] === 'addAttachments').length, 2)
  assert.equal(host.state.attachmentIds.length, 1)
})

test('输入框拒绝挂载：释放附件并报错', async () => {
  const host = fakeHost({ refuseAttach: true })
  await assert.rejects(() => deliverScreenshot({ ctx: host.ctx, sessionId: 's1', file: FILE }), /拒绝了挂载/)
  assert.deepEqual(host.calls.map((call) => call[0]), ['createDrafts', 'addAttachments', 'addAttachments', 'release'])
})

test('相位白名单：只有三个冻结相位算「不可挂载」', () => {
  assert.equal(isFrozenPhase('sending'), true)
  assert.equal(isFrozenPhase('submitting'), true)
  assert.equal(isFrozenPhase('adjudicating'), true)
  assert.equal(isFrozenPhase('claimed'), false)
  assert.equal(isFrozenPhase('plain'), false)
  assert.equal(isFrozenPhase(undefined), false)
})

test('输入框未挂载：先切回会话，挂上后照常放入', async () => {
  const host = fakeHost({ shellMissing: true, mountOnOpen: true })
  const result = await deliverScreenshot({
    ctx: host.ctx, sessionId: 's9', file: FILE, mountTimeoutMs: 500,
  })
  assert.deepEqual(result, { mode: 'drafted' })
  assert.deepEqual(host.calls[0], ['openSession', 's9'], '应先用会话导航把视图切回去')
  assert.deepEqual(host.calls.map((call) => call[0]).slice(1), ['createDrafts', 'addAttachments'])
})

test('输入框始终挂不上：超时后给出可诊断信息', async () => {
  const host = fakeHost({ shellMissing: true })
  await assert.rejects(
    () => deliverScreenshot({ ctx: host.ctx, sessionId: 's9', file: FILE, mountTimeoutMs: 60 }),
    /未挂载/,
  )
  assert.deepEqual(host.calls[0], ['openSession', 's9'])
})

test('conversation 服务缺失：不静默失败', async () => {
  await assert.rejects(
    () => deliverScreenshot({ ctx: { get: () => undefined }, sessionId: 's1', file: FILE }),
    /conversation 服务不可用/,
  )
})

test('DSH 0.3 形状：input.shellFor(binding) 也能交付', async () => {
  const calls = []
  const shell = {
    state: { getSnapshot: () => ({ phase: 'plain' }), subscribe: () => () => {} },
    editor: { focus() {} },
    actions: {
      addAttachments(ids) {
        calls.push(['addAttachments', ...ids])
        return true
      },
    },
  }
  const conversation = {
    createDrafts(sessionId, files, uploadImages) {
      calls.push(['createDrafts', sessionId, uploadImages])
      return files.map((_file, index) => ({ id: `a${index + 1}` }))
    },
    releaseDraftAttachment() {},
    input: {
      shellFor(binding) {
        calls.push(['shellFor', binding.id])
        return binding.ok ? shell : undefined
      },
    },
  }
  const ctx = {
    get: (name) => {
      if (name === 'conversation') return conversation
      if (name === 'sessions') return { binding: (id) => (id === 's1' ? { id, ok: true } : undefined) }
      return undefined
    },
  }
  const result = await deliverScreenshot({ ctx, sessionId: 's1', file: FILE, mountTimeoutMs: 60 })
  assert.deepEqual(result, { mode: 'drafted' })
  assert.deepEqual(calls[0], ['shellFor', 's1'])
  assert.deepEqual(calls.map((c) => c[0]).slice(1), ['createDrafts', 'addAttachments'])
})

test('focusComposer：editor 缺失或抛错时都不影响主流程', () => {
  assert.doesNotThrow(() => focusComposer({}))
  assert.doesNotThrow(() => focusComposer({ editor: { focus() { throw new Error('boom') } } }))
})