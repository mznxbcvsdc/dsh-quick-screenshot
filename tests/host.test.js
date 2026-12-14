import assert from 'node:assert/strict'
import test from 'node:test'
import { apply } from '../lib/index.js'
import { isPickMode, normalizeMode } from '../lib/pick.js'

/**
 * 用假的 webServer / connection 装配真实产物，直接驱动 handler，
 * 覆盖闸门、方法、请求体与诊断四条路径（不触发真实抓屏）。
 */
function mount(options = {}) {
  const routes = new Map()
  const disposers = []
  const ctx = {
    webServer: {
      register(route) {
        routes.set(route.path, route)
        return () => routes.delete(route.path)
      },
      // 有 origin 才会去拉守护进程；测试里给一个假的，让它走「不启动」的分支。
      getOrigin: options.getOrigin,
    },
    effect(factory) {
      disposers.push(factory())
    },
  }
  apply(ctx)
  return { routes, disposers }
}

function fakeReq({ method = 'POST', body = '', headers = {} } = {}) {
  const chunks = body === '' ? [] : [Buffer.from(body)]
  const listeners = new Map()
  return {
    method,
    headers,
    on(name, listener) {
      listeners.set(name, listener)
      return this
    },
    async *[Symbol.asyncIterator]() {
      for (const chunk of chunks) yield chunk
    },
  }
}

function fakeRes() {
  const record = { status: 0, headers: null, body: '', chunks: [], listeners: new Map() }
  const res = {
    record,
    writeHead(status, headers) { record.status = status; record.headers = headers },
    write(text) { record.chunks.push(text) },
    end(text) {
      if (text !== undefined) record.chunks.push(text)
      record.body = record.chunks.join('')
    },
    on(name, listener) { record.listeners.set(name, listener); return res },
  }
  return res
}

test('注册六条精确路由，并已挂到 effect 生命周期', () => {
  const { routes, disposers } = mount()
  assert.deepEqual([...routes.keys()].sort(), [
    '/screenshot/api/diag',
    '/screenshot/api/events',
    '/screenshot/api/hello',
    '/screenshot/api/hotkey',
    '/screenshot/api/pick',
    '/screenshot/api/report',
  ])
  assert.equal(routes.get('/screenshot/api/pick').kind, 'exact')
  // 六条路由 + 事件流 + 热键桥，各自一个 effect。
  assert.equal(disposers.length, 8)
})

test('准入交给宿主：只有热键口声明 anonymous', () => {
  const { routes } = mount()
  // 浏览器带着凭据，走宿主默认的 required；本地守护进程没凭据，靠共享口令自证。
  assert.equal(routes.get('/screenshot/api/hotkey').auth, 'anonymous')
  for (const path of ['/screenshot/api/pick', '/screenshot/api/events', '/screenshot/api/diag']) {
    assert.equal(routes.get(path).auth, undefined, `${path} 应使用默认 required`)
  }
})

test('非 POST 请求返回 405', async () => {
  const { routes } = mount()
  const res = fakeRes()
  await routes.get('/screenshot/api/pick').handler(fakeReq({ method: 'GET' }), res)
  assert.equal(res.record.status, 405)
})

test('非法 JSON 返回 400 而不是 500', async () => {
  const { routes } = mount()
  const res = fakeRes()
  await routes.get('/screenshot/api/pick').handler(fakeReq({ body: '{ not json' }), res)
  assert.equal(res.record.status, 400)
  assert.equal(JSON.parse(res.record.body).error.code, 'bad-request')
})

test('请求体超限返回 400', async () => {
  const { routes } = mount()
  const res = fakeRes()
  const big = JSON.stringify({ pad: 'x'.repeat(70 * 1024) })
  await routes.get('/screenshot/api/pick').handler(fakeReq({ body: big }), res)
  assert.equal(res.record.status, 400)
})

test('未知 mode 返回 400，且不会去启动框选', async () => {
  const { routes } = mount()
  const res = fakeRes()
  await routes.get('/screenshot/api/pick').handler(fakeReq({ body: JSON.stringify({ mode: 'desktop' }) }), res)
  assert.equal(res.record.status, 400)
  assert.equal(JSON.parse(res.record.body).error.code, 'bad-mode')
})

test('mode 白名单只有 screen / dsh；缺省等价于 screen', () => {
  assert.equal(isPickMode('screen'), true)
  assert.equal(isPickMode('dsh'), true)
  assert.equal(isPickMode('desktop'), false)
  assert.equal(isPickMode(undefined), false)
  assert.equal(normalizeMode(undefined), 'screen')
  assert.equal(normalizeMode('screen'), 'screen')
  assert.equal(normalizeMode('dsh'), 'dsh')
  assert.equal(normalizeMode('whatever'), 'screen')
})

test('诊断接口报告平台与 Python 解析结果', async (t) => {
  if (process.platform !== 'win32') {
    t.skip('仅在 Windows 上验证')
    return
  }
  const { routes } = mount()
  const res = fakeRes()
  await routes.get('/screenshot/api/diag').handler(fakeReq({ body: '{}' }), res)
  assert.equal(res.record.status, 200)
  const body = JSON.parse(res.record.body)
  assert.equal(body.ok, true)
  assert.equal(body.value.supported, true)
  assert.deepEqual(body.value.modes, ['screen', 'dsh'])
  assert.ok(body.value.script.endsWith('screenshot-win32.py'))
  assert.ok(typeof body.value.python === 'string' && body.value.python.length > 0)
  // 全局热键的状态也要能从这里看见（启动中/不可用都行，但字段必须在）。
  assert.ok(typeof body.value.hotkey === 'object')
  assert.ok(typeof body.value.hotkey.summary === 'string' && body.value.hotkey.summary.length > 0)
  assert.equal(typeof body.value.hotkey.clients, 'number')
})

test('事件流只接受 GET，且先发 hello 帧', async () => {
  const { routes } = mount()
  const res = fakeRes()
  await routes.get('/screenshot/api/events').handler(fakeReq({ method: 'GET' }), res)
  assert.equal(res.record.status, 200)
  assert.match(res.record.headers['content-type'], /text\/event-stream/)
  const text = res.record.chunks.join('')
  assert.match(text, /retry: 2000/)
  assert.match(text, /event: hello/)
  const dataLine = text.split('\n').find((line) => line.startsWith('data: '))
  const hello = JSON.parse(dataLine.slice('data: '.length))
  assert.equal(typeof hello.globalHotkey, 'boolean')
})

test('热键收件口必须带口令', async () => {
  const previous = process.env.DSH_SCREENSHOT_HOTKEY_TOKEN
  process.env.DSH_SCREENSHOT_HOTKEY_TOKEN = 'test-token'
  try {
    const { routes } = mount()
    const route = routes.get('/screenshot/api/hotkey')

    const wrongMethod = fakeRes()
    await route.handler(fakeReq({ method: 'GET' }), wrongMethod)
    assert.equal(wrongMethod.record.status, 405)

    const noToken = fakeRes()
    await route.handler(fakeReq({ body: JSON.stringify({ mode: 'screen' }) }), noToken)
    assert.equal(noToken.record.status, 403)

    const wrongToken = fakeRes()
    await route.handler(fakeReq({
      body: JSON.stringify({ mode: 'screen' }),
      headers: { 'x-dsh-quick-screenshot-token': 'nope' },
    }), wrongToken)
    assert.equal(wrongToken.record.status, 403)

    const badMode = fakeRes()
    await route.handler(fakeReq({
      body: JSON.stringify({ mode: 'desktop' }),
      headers: { 'x-dsh-quick-screenshot-token': 'test-token' },
    }), badMode)
    assert.equal(badMode.record.status, 400)

    // 合法请求：先回执；没有订阅者时不会去弹浮层。
    const accepted = fakeRes()
    await route.handler(fakeReq({
      body: JSON.stringify({ mode: 'screen' }),
      headers: { 'x-dsh-quick-screenshot-token': 'test-token' },
    }), accepted)
    assert.equal(accepted.record.status, 202)
    assert.equal(JSON.parse(accepted.record.body).mode, 'screen')
  } finally {
    if (previous === undefined) delete process.env.DSH_SCREENSHOT_HOTKEY_TOKEN
    else process.env.DSH_SCREENSHOT_HOTKEY_TOKEN = previous
  }
})
