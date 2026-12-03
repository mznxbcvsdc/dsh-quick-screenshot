"""验证「后台按热键 → 浮层能否抢到前台键盘」。

流程：本进程注册 Ctrl+Alt+S → 等真实按键 → 调 AllowSetForegroundWindow(ASFW_ANY)
→ 拉起 screenshot-win32.py --selftest-focus（由它报告 foreground 是否等于浮层自己的
窗口）→ 打印子进程的 stderr。浮层只活 0.7 秒，不改变屏幕内容。

为什么值得单独测：热键是在别的应用里按的，浮层是**另一个进程**创建的；如果它抢不到
前台，Esc 就收不到，全屏浮层会变成关不掉的挡板。
"""
import ctypes
import ctypes.wintypes as wt
import os
import subprocess
import sys
import time

MOD_ALT, MOD_CONTROL, MOD_NOREPEAT = 0x0001, 0x0002, 0x4000
WM_HOTKEY = 0x0312
PM_REMOVE = 0x0001
VK_S = 0x53
ASFW_ANY = 0xFFFFFFFF

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUNTIME = os.path.join(ROOT, 'runtime', 'screenshot-win32.py')


def send_keys():
    u = ctypes.WinDLL('user32', use_last_error=True)
    for key in (0x11, 0x12, 0x53):
        u.keybd_event(key, 0, 0, 0)
        time.sleep(0.02)
    for key in (0x53, 0x12, 0x11):
        u.keybd_event(key, 0, 2, 0)
        time.sleep(0.02)


def main():
    user32 = ctypes.WinDLL('user32', use_last_error=True)
    user32.RegisterHotKey.argtypes = [wt.HWND, ctypes.c_int, ctypes.c_uint, ctypes.c_uint]
    user32.RegisterHotKey.restype = wt.BOOL

    if not user32.RegisterHotKey(None, 9, MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, VK_S):
        print('FAIL: 热键注册失败（可能被别的程序占用）')
        return 1
    try:
        send_keys()
        message = wt.MSG()
        deadline = time.time() + 8
        hit = False
        while time.time() < deadline:
            while user32.PeekMessageW(ctypes.byref(message), None, 0, 0, PM_REMOVE):
                if message.message == WM_HOTKEY:
                    hit = True
            if hit:
                break
            time.sleep(0.05)
        if not hit:
            print('FAIL: 没有收到热键')
            return 1

        print('hotkey hit; allowing foreground…')
        user32.AllowSetForegroundWindow(ASFW_ANY)
        child = subprocess.run(
            [sys.executable, RUNTIME, '--selftest-focus'],
            capture_output=True, text=True, timeout=30,
        )
        print('runtime stderr:')
        print(child.stderr.strip())
        match = 'match=True' in child.stderr
        print('RESULT:', 'PASS' if match else 'FAIL')
        return 0 if match else 1
    finally:
        user32.UnregisterHotKey(None, 9)


if __name__ == '__main__':
    raise SystemExit(main())