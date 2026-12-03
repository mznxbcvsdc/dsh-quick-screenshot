/**
 * 宿主 → 渲染层的单向事件流（SSE）。
 *
 * 什么时候需要它：全局热键是在**别的应用**里按下的。那一刻 DSH 没有焦点，
 * 页面里的 keydown 收不到任何东西；热键进程只能说给宿主听，宿主再通过这条
 * 常连推给页面。抓屏是在宿主完成的，所以推过去的是成品（dataUrl）。
 *
 * 为什么走 SSE 而不是轮询：窗口在后台/最小化时，Chromium 会把定时器压到很低的
 * 频率，轮询会明显变慢；SSE 是网络事件，不受计时器节流影响，而且断线会自动重连。
 */

/** 心跳间隔：中间没有代理，20 秒足够防止空闲连接被回收。 */
const HEARTBEAT_MS = 20000

/**
 * SSE 帧。data 里不能出现裸换行，JSON.stringify 会把它们转义掉。
 * @param {string} name 事件名
 * @param {object} payload
 */
function frame(name, payload) {
  return `event: ${name}\ndata: ${JSON.stringify(payload)}\n\n`
}

/**
 * 创建一个事件中心。
 * @returns {{subscribe: (req: object, res: object, hello: () => object) => void, broadcast: (name: string, payload: object) => number, size: () => number, closeAll: () => void}}
 */
export function createEventHub() {
  const clients = new Set()
  let seq = 0
  const heartbeat = setInterval(() => {
    for (const res of clients) {
      try {
        res.write(': ping\n\n')
      } catch {
        clients.delete(res)
      }
    }
  }, HEARTBEAT_MS)
  if (typeof heartbeat.unref === 'function') heartbeat.unref()

  function subscribe(req, res, hello) {
    res.writeHead(200, {
      'content-type': 'text/event-stream; charset=utf-8',
      'cache-control': 'no-store, no-transform',
      connection: 'keep-alive',
      'x-accel-buffering': 'no',
    })
    // 断线重连间隔交给浏览器；先发一次 hello，让页面立刻知道热键状态。
    res.write('retry: 2000\n\n')
    res.write(frame('hello', { ...hello(), seq }))
    clients.add(res)
    const drop = () => {
      clients.delete(res)
      try {
        res.end()
      } catch {
        // 连接已经没了。
      }
    }
    req.on('close', drop)
    req.on('error', drop)
    res.on('error', drop)
  }

  function broadcast(name, payload) {
    seq += 1
    const text = frame(name, { ...payload, seq })
    let delivered = 0
    for (const res of clients) {
      try {
        res.write(text)
        delivered += 1
      } catch {
        clients.delete(res)
      }
    }
    return delivered
  }

  return {
    subscribe,
    broadcast,
    size: () => clients.size,
    closeAll() {
      clearInterval(heartbeat)
      for (const res of clients) {
        try {
          res.end()
        } catch {
          // 忽略
        }
      }
      clients.clear()
    },
  }
}