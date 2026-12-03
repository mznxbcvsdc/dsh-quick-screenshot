/**
 * 事件流（SSE）单测：帧格式、seq 递增、断连清理、closeAll。
 * 不碰网络——直接把假的 req/res 塞进去。
 */
import assert from 'node:assert/strict'
import test from 'node:test'
import { createEventHub } from '../lib/events.js'
import { describeHotkey } from '../lib/hotkey.js'

function fakeReq() {
  const listeners = new Map()
  return {
    on(name, listener) {
      listeners.set(name, listener)
      return this
    },
    emit(name) {
      listeners.get(name)?.()
    },
  }
}

function fakeRes() {
  const record = { status: 0, headers: null, chunks: [], ended: false }
  const res = {
    record,
    writeHead(status, headers) { record.status = status; record.headers = headers },
    write(text) { record.chunks.push(text); return true },
    end(text) {
      if (text !== undefined) record.chunks.push(text)
      record.ended = true
    },
    on() { return res },
  }
  return res
}

test('订阅时立刻写 SSE 头与 hello 帧', () => {
  const hub = createEventHub()
  const req = fakeReq()
  const res = fakeRes()
  hub.subscribe(req, res, () => ({ globalHotkey: true }))
  assert.equal(res.record.status, 200)
  assert.match(res.record.headers['content-type'], /text\/event-stream/)
  const text = res.record.chunks.join('')
  assert.match(text, /^retry: 2000/)
  assert.match(text, /event: hello/)
  assert.match(text, /"globalHotkey":true/)
  assert.equal(hub.size(), 1)
  hub.closeAll()
})

test('broadcast 递增 seq 并写到每个订阅者', () => {
  const hub = createEventHub()
  const first = fakeRes()
  const second = fakeRes()
  hub.subscribe(fakeReq(), first, () => ({}))
  hub.subscribe(fakeReq(), second, () => ({}))
  const delivered = hub.broadcast('capture', { dataUrl: 'data:image/png;base64,AA' })
  assert.equal(delivered, 2)
  const frame = first.record.chunks.at(-1)
  assert.match(frame, /event: capture/)
  const data = JSON.parse(frame.split('\n')[1].slice('data: '.length))
  assert.equal(data.seq, 1)
  assert.equal(data.dataUrl, 'data:image/png;base64,AA')
  hub.broadcast('hotkey', { mode: 'dsh' })
  const second2 = JSON.parse(second.record.chunks.at(-1).split('\n')[1].slice('data: '.length))
  assert.equal(second2.seq, 2)
  hub.closeAll()
})

test('连接关闭后不再算订阅者', () => {
  const hub = createEventHub()
  const req = fakeReq()
  const res = fakeRes()
  hub.subscribe(req, res, () => ({}))
  assert.equal(hub.size(), 1)
  req.emit('close')
  assert.equal(hub.size(), 0)
  assert.equal(res.record.ended, true)
  hub.closeAll()
})

test('closeAll 结束所有连接并清空', () => {
  const hub = createEventHub()
  const res = fakeRes()
  hub.subscribe(fakeReq(), res, () => ({}))
  hub.closeAll()
  assert.equal(hub.size(), 0)
  assert.equal(res.record.ended, true)
})

test('热键状态翻成人话', () => {
  assert.match(describeHotkey({ state: 'ready', modes: ['screen', 'dsh'] }), /全局热键可用/)
  assert.match(describeHotkey({ state: 'unavailable', error: 'Ctrl+Alt+S 已被其他程序占用' }), /占用/)
  assert.match(describeHotkey({ state: 'unsupported', error: null }), /不支持/)
  assert.match(describeHotkey({ state: 'failed', error: '找不到 Python' }), /找不到 Python/)
  assert.match(describeHotkey({ state: 'starting' }), /正在启动/)
  assert.match(describeHotkey({ state: 'stopped' }), /已停止/)
  assert.match(describeHotkey({ state: 'wat' }), /未知/)
})