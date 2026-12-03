"""端到端验证：热键守护进程能否收到真实按键并 POST 给宿主。

流程：起一个本地收件口 → 拉起守护进程 → 用 SendInput 注入 Ctrl+Alt+S →
看收件口是否收到 {"mode":"screen"}。全程不弹框选浮层。
"""
import ctypes
import ctypes.wintypes as wt
import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, 'runtime', 'hotkey-win32.py')
TOKEN = 'selftest-token'
received = []


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        length = int(self.headers.get('content-length', '0'))
        body = self.rfile.read(length).decode('utf-8')
        received.append({'token': self.headers.get('x-dsh-quick-screenshot-token'), 'body': body})
        self.send_response(200)
        self.send_header('content-type', 'application/json')
        self.end_headers()
        self.wfile.write(b'{"ok":true}')

    def log_message(self, *_args):
        pass


def send_keys(extra_shift=False):
    user32 = ctypes.WinDLL('user32', use_last_error=True)
    KEYEVENTF_KEYUP = 0x0002
    VK_MENU, VK_CONTROL, VK_SHIFT, VK_S = 0x12, 0x11, 0x10, 0x53
    down = [VK_CONTROL, VK_MENU, VK_S] if not extra_shift else [VK_CONTROL, VK_MENU, VK_SHIFT, VK_S]
    up = list(reversed(down))
    for key in down:
        user32.keybd_event(key, 0, 0, 0)
        time.sleep(0.02)
    for key in up:
        user32.keybd_event(key, 0, KEYEVENTF_KEYUP, 0)
        time.sleep(0.02)


def main():
    server = HTTPServer(('127.0.0.1', 0), Handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f'http://127.0.0.1:{port}/screenshot/api/hotkey'

    env = dict(os.environ)
    env['DSH_SCREENSHOT_HOTKEY_URL'] = url
    env['DSH_SCREENSHOT_HOTKEY_TOKEN'] = TOKEN
    env['DSH_SCREENSHOT_PARENT_PID'] = str(os.getpid())

    python = sys.executable
    child = subprocess.Popen(
        [python, SCRIPT],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
    )

    ready = None
    deadline = time.time() + 8
    while time.time() < deadline:
        line = child.stderr.readline()
        if line == '':
            break
        print('daemon stderr:', line.strip())
        if line.startswith('hotkey-ready'):
            ready = json.loads(line[len('hotkey-ready'):].strip())
            break
        if line.startswith('hotkey-unavailable'):
            break
    if ready is None:
        print('FAIL: 守护进程没有注册成功')
        child.kill()
        return 1

    print('registered modes:', ready['modes'])

    def wait_for(count):
        deadline = time.time() + 5
        while time.time() < deadline and len(received) < count:
            time.sleep(0.05)

    time.sleep(0.4)
    send_keys()
    wait_for(1)
    time.sleep(0.3)
    send_keys(extra_shift=True)
    wait_for(2)

    modes = [json.loads(item['body'])['mode'] for item in received]
    ok = (
        len(received) >= 2
        and all(item['token'] == TOKEN for item in received)
        and modes == ['screen', 'dsh']
    )
    print('received:', received)
    child.kill()
    child.wait(timeout=5)
    server.shutdown()
    print('RESULT:', 'PASS' if ok else 'FAIL')
    return 0 if ok else 1


if __name__ == '__main__':
    raise SystemExit(main())