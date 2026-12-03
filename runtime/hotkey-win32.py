#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""全局热键守护进程（Windows）。

为什么需要它：DSH 桌面端的宿主进程是 `ELECTRON_RUN_AS_NODE=1` 的纯 Node 进程，
拿不到 Electron 的 globalShortcut；页面里的 keydown 又只在渲染进程有焦点时才收到，
所以在桌面、别的应用、乃至 DSH 自己的插件页（焦点在 iframe 里）按快捷键都没反应。

只有 RegisterHotKey 是系统级的：注册之后无论前台是谁，按键都会落到本进程。
本进程只做三件事：
  1. 注册 Ctrl+Alt+S（整屏）与 Ctrl+Alt+Shift+S（DSH 窗口）；
  2. 命中时 AllowSetForegroundWindow(ASFW_ANY)——把「可以抢前台」的许可交给随后
     启动的框选进程，不然全屏浮层在后台进程里可能抢不到焦点、收不到 Esc；
  3. 向宿主 POST 一条事件，由宿主去抓屏（抓屏仍走 runtime/screenshot-win32.py）。

生命周期：宿主把它的 PID 通过 DSH_SCREENSHOT_PARENT_PID 传进来，父进程一退出本进程
自行收场；宿主正常卸载插件时也会直接 kill 它。

环境变量：
    DSH_SCREENSHOT_HOTKEY_URL    宿主的收件地址（必填），如 http://127.0.0.1:53359/screenshot/api/hotkey
    DSH_SCREENSHOT_HOTKEY_TOKEN  共享口令，宿主用它区分「自家事件」和其他本地进程
    DSH_SCREENSHOT_PARENT_PID    宿主 PID（可选；用于父进程退出检测）

退出码：
    0  正常收场（父进程退出 / 收到停止信号）
    3  两个热键都被别的程序占了（宿主据此退回页面级快捷键）
    4  缺少必要配置
"""
import ctypes
import ctypes.wintypes as wt
import json
import os
import sys
import time
import urllib.request

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_NOREPEAT = 0x4000
WM_HOTKEY = 0x0312
WM_QUIT = 0x0012
PM_REMOVE = 0x0001
VK_S = 0x53
ASFW_ANY = 0xFFFFFFFF
SYNCHRONIZE = 0x00100000
WAIT_TIMEOUT = 0x00000102
WAIT_OBJECT_0 = 0x00000000

# (热键 id, 取景方式, 修饰键, 虚拟键)
HOTKEYS = (
    (1, 'screen', MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, VK_S),
    (2, 'dsh', MOD_CONTROL | MOD_ALT | MOD_SHIFT | MOD_NOREPEAT, VK_S),
)

READY_PREFIX = 'hotkey-ready'
UNAVAILABLE_PREFIX = 'hotkey-unavailable'
ERROR_PREFIX = 'hotkey-error'


def log(line):
    """宿主按行读 stderr；一行一件事，不做缓冲。"""
    sys.stderr.write(line + '\n')
    sys.stderr.flush()


def load_user32():
    user32 = ctypes.WinDLL('user32', use_last_error=True)
    user32.RegisterHotKey.argtypes = [wt.HWND, ctypes.c_int, ctypes.c_uint, ctypes.c_uint]
    user32.RegisterHotKey.restype = wt.BOOL
    user32.UnregisterHotKey.argtypes = [wt.HWND, ctypes.c_int]
    user32.UnregisterHotKey.restype = wt.BOOL
    user32.PeekMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, ctypes.c_uint, ctypes.c_uint, ctypes.c_uint]
    user32.PeekMessageW.restype = wt.BOOL
    user32.TranslateMessage.argtypes = [ctypes.POINTER(wt.MSG)]
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wt.MSG)]
    user32.DispatchMessageW.restype = ctypes.c_ssize_t
    user32.AllowSetForegroundWindow.argtypes = [wt.DWORD]
    user32.AllowSetForegroundWindow.restype = wt.BOOL
    return user32


def load_kernel32():
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    kernel32.OpenProcess.restype = wt.HANDLE
    kernel32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
    kernel32.WaitForSingleObject.restype = wt.DWORD
    kernel32.CloseHandle.argtypes = [wt.HANDLE]
    return kernel32


def parse_parent():
    raw = os.environ.get('DSH_SCREENSHOT_PARENT_PID', '').strip()
    try:
        value = int(raw)
    except ValueError:
        return 0
    return value if value > 0 else 0


def build_opener():
    """直连本机端口：系统代理不该插手 127.0.0.1 的 POST。"""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def post_event(opener, url, token, mode):
    payload = json.dumps({'mode': mode}).encode('utf-8')
    request = urllib.request.Request(
        url,
        data=payload,
        method='POST',
        headers={
            'content-type': 'application/json',
            'x-dsh-quick-screenshot-token': token,
        },
    )
    try:
        with opener.open(request, timeout=15) as response:
            response.read(256)
        return True
    except Exception as error:  # noqa: BLE001 - 宿主可能正在重启，不该把守护进程带走
        log(f'{ERROR_PREFIX} {type(error).__name__}: {error}')
        return False


def probe(user32):
    """只试探、不驻留：报告两个组合键现在能不能注册。"""
    result = {}
    for ident, mode, modifiers, key in HOTKEYS:
        ok = bool(user32.RegisterHotKey(None, ident, modifiers, key))
        result[mode] = ok
        if ok:
            user32.UnregisterHotKey(None, ident)
    sys.stdout.write(json.dumps(result))
    sys.stdout.flush()
    return 0 if any(result.values()) else 3


def main(argv):
    user32 = load_user32()
    if '--probe' in argv:
        return probe(user32)

    url = os.environ.get('DSH_SCREENSHOT_HOTKEY_URL', '').strip()
    token = os.environ.get('DSH_SCREENSHOT_HOTKEY_TOKEN', '').strip()
    if url == '' or token == '':
        log(f'{ERROR_PREFIX} 缺少 DSH_SCREENSHOT_HOTKEY_URL / DSH_SCREENSHOT_HOTKEY_TOKEN')
        return 4

    registered = []
    failed = []
    for ident, mode, modifiers, key in HOTKEYS:
        if user32.RegisterHotKey(None, ident, modifiers, key):
            registered.append(mode)
        else:
            failed.append({'mode': mode, 'error': ctypes.get_last_error()})

    if not registered:
        log(f'{UNAVAILABLE_PREFIX} {json.dumps(failed, ensure_ascii=False)}')
        return 3

    log(f'{READY_PREFIX} {json.dumps({"modes": registered, "failed": failed}, ensure_ascii=False)}')

    opener = build_opener()
    kernel32 = load_kernel32()
    parent_pid = parse_parent()
    parent_handle = None
    if parent_pid:
        parent_handle = kernel32.OpenProcess(SYNCHRONIZE, False, parent_pid)

    message = wt.MSG()
    tick = 0
    try:
        while True:
            while user32.PeekMessageW(ctypes.byref(message), None, 0, 0, PM_REMOVE):
                if message.message == WM_QUIT:
                    return 0
                if message.message == WM_HOTKEY:
                    ident = int(message.wParam)
                    mode = next((entry[1] for entry in HOTKEYS if entry[0] == ident), None)
                    if mode is not None:
                        # 把「可以设置前台窗口」的许可交出去：框选进程是另一个进程，
                        # 没有这句它在后台按热键时可能抢不到焦点。
                        try:
                            user32.AllowSetForegroundWindow(ASFW_ANY)
                        except Exception:  # noqa: BLE001 - 老系统上缺这个导出也不致命
                            pass
                        post_event(opener, url, token, mode)
                user32.TranslateMessage(ctypes.byref(message))
                user32.DispatchMessageW(ctypes.byref(message))

            # 50 ms 一次空转：RegisterHotKey 的消息只在这个线程，负载可忽略。
            time.sleep(0.05)
            tick += 1
            if parent_handle is not None and tick % 20 == 0:
                if kernel32.WaitForSingleObject(parent_handle, 0) == WAIT_OBJECT_0:
                    log(f'{ERROR_PREFIX} 宿主进程已退出，守护进程收场')
                    return 0
    finally:
        for ident, _mode, _modifiers, _key in HOTKEYS:
            user32.UnregisterHotKey(None, ident)
        if parent_handle is not None:
            kernel32.CloseHandle(parent_handle)


if __name__ == '__main__':
    raise SystemExit(main(sys.argv[1:]))