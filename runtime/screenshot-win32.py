"""dsh-quick-screenshot · Windows 全屏框选（精简版：只框选，不标注）。

一次进程做完三件事：
    抓屏（screen 模式 GDI BitBlt 整屏；dsh 模式 PrintWindow 抓自己的窗口）
    → 原生全屏浮层：冻结帧 1:1 铺满屏幕、整屏压暗、拖拽框选
    → 松手即完成，裁剪并编码 PNG，base64 走 stdout

两种取景（DSH_SCREENSHOT_TARGET）：
    screen（默认）  收起本应用的**所有**窗口（不只是前台那个），抓整个桌面——
                    用来截「别的程序」。DSH 自己不会出现在这张图里，
                    所以和 dsh 模式不会重叠：一个「除 DSH 之外的屏幕」，一个「只有 DSH」。
    dsh             不收起窗口，只抓本应用自己的那个窗口（DWM 外框），
                    再把它贴到黑底全屏帧上——用来截「DSH 自己的界面」，
                    截图后让模型看着修 UI、答问题。选区被限制在窗口内。
                    这种模式下浮层还支持双击＝整窗，省一次拖拽。
                    窗口被别的程序挡住也照样抓到（PrintWindow），不打扰前台。

为什么要有这个进程：DSH 桌面端禁止渲染层使用 getDisplayMedia，而网页内的遮罩只能
覆盖应用窗口、把桌面缩进窗口里选。要做到「整个屏幕变暗、在真实像素上框选」，
必须由一个能创建置顶全屏窗口的进程来做。

与带标注的完整版相比：没有工具条、没有颜色、没有撤销——框完就走。
这让浮层只剩一件事要正确，也为插件市场留一个最小的维护面。

取消键（Esc 为什么曾经无效）
    浮层是无边框（overrideredirect）的置顶窗口。Windows 不会因为 Tk 的 focus_force()
    就把键盘焦点交给它——实测 GetForegroundWindow() 仍停在别的窗口上，于是按键事件
    压根到不了浮层；右键却照旧好用（鼠标按命中测试投递，与焦点无关）。所以这里把
    取消做成两条路：
      · 尽力抢前台（AttachThreadInput + SetForegroundWindow），抢到就由 Tk 绑定收键；
      · 无论抢没抢到，每 20 ms 读一次物理键状态（GetAsyncKeyState），按住 Esc 即取消。
    后者不依赖焦点，是兜底的那条；右键照旧保留。

窗口时序（「闪一下」与那段黑屏）
    以前最小化后等抓屏一完成就恢复窗口，于是窗口先弹回来、几百毫秒后才被浮层盖住——
    那就是用户看到的「闪一下」。现在恢复推迟到浮层关闭之后（try/finally），而浮层本身
    要等冻结帧编码好才显示：那 0.2~0.35 s 里屏幕上是桌面（DSH 已收起），接着同一块桌面
    变暗成冻结帧，切换几乎无缝，既没有窗口闪回，也没有黑屏过场。
    代价：点下去到浮层出现约 0.3~0.4 s，这段时间里没有可取消的东西（Esc/右键要等浮层出来）。

环境变量：
    DSH_SCREENSHOT_HIDE=0     截图前不最小化本应用窗口
    DSH_SCREENSHOT_HIDE=dry   只报告隐藏决策（诊断用）
    DSH_SCREENSHOT_TARGET     screen（默认）| dsh，见上
    DSH_SCREENSHOT_FOCUS=1    收场后把 DSH 抬回前台（全局热键触发时用：
                        那时 DSH 常常在别的应用后面，截完得让用户能回来提问）
    DSH_SCREENSHOT_WINDOW     诊断用：直接指定窗口 HWND（十进制或 0x 前缀），
                        跳过「按进程祖先找窗口」。只在 target=dsh 时生效。

退出码：
    0  成功，stdout = 裁剪后 PNG 的 base64
    2  用户取消（Esc / 右键）
    3  抓屏失败
    4  无可用显示
    5  运行环境不可用（缺 ctypes / tkinter）
    6  dsh 模式下找不到本应用窗口

自检：python screenshot-win32.py --selftest        （不开窗口，只跑纯函数断言）
      python screenshot-win32.py --selftest-focus  （开浮层，700 ms 后报告前台归属并取消）
      python screenshot-win32.py --selftest-view out.png   （抓下用户视角的浮层画面）
      python screenshot-win32.py --selftest-window         （只报告能找到哪个应用窗口）
"""

import base64
import ctypes
import ctypes.wintypes as wt
import os
import struct
import sys
import time
import zlib

# ---------- Win32 常量 ----------

SRCCOPY = 0x00CC0020
DIB_RGB_COLORS = 0
BI_RGB = 0
SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN = 76, 77
SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN = 78, 79
SW_MINIMIZE, SW_RESTORE = 6, 9
TH32CS_SNAPPROCESS = 0x00000002
MAX_PATH = 260
VK_ESCAPE = 0x1B
KEY_PRESSED = 0x8000
# DWM 外框（不含阴影、含被系统裁掉的那几像素）：比 GetWindowRect 干净，
# 最大化窗口不会把我们自己的 7 px 隐形边框带进截图。
DWMWA_EXTENDED_FRAME_BOUNDS = 9
# PrintWindow 的第二面：让窗口把内容画进我们给的 DC（含 GPU 合成的内容）。
PW_RENDERFULLCONTENT = 2

# ---------- 交互常量 ----------

MIN_SELECT = 8
DIM_LEVEL = 0.42
FONT = ("Microsoft YaHei UI", 13)
FONT_HINT = ("Microsoft YaHei UI", 14)
HINT_TEXT = "拖拽框选，松手即完成 · Esc 取消"
HINT_TEXT_DSH = "只截 DSH 窗口：拖拽框选 · 双击整窗 · Esc 取消"
# 取消键轮询间隔：20 ms 够快（60 Hz 的一帧）而又几乎不占 CPU。
ESCAPE_POLL_MS = 20
# 最小化动画的收尾等待：IsIconic 在动画刚开始就为真，抓屏要等它真的退场。
MINIMIZE_SETTLE = 0.22
# 把窗口抬到前台之后等它真的画上来再抓（DWM 合成有一两帧的延迟）。
WINDOW_RAISE_SETTLE = 0.12
# 抢前台的几次尝试（毫秒）。窗口刚映射时 Win32 可能还没准备好接受激活。
FOREGROUND_RETRIES = (0, 80, 240)


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG),
        ("biPlanes", wt.WORD), ("biBitCount", wt.WORD), ("biCompression", wt.DWORD),
        ("biSizeImage", wt.DWORD), ("biXPelsPerMeter", wt.LONG), ("biYPelsPerMeter", wt.LONG),
        ("biClrUsed", wt.DWORD), ("biClrImportant", wt.DWORD),
    ]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wt.DWORD * 3)]


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wt.DWORD), ("cntUsage", wt.DWORD), ("th32ProcessID", wt.DWORD),
        ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)), ("th32ModuleID", wt.DWORD),
        ("cntThreads", wt.DWORD), ("th32ParentProcessID", wt.DWORD),
        ("pcPriClassBase", wt.LONG), ("dwFlags", wt.DWORD),
        ("szExeFile", wt.WCHAR * MAX_PATH),
    ]


# ============================================================
# 纯函数区：几何、裁剪、PNG 编码（可被 --selftest 覆盖）
# ============================================================

def norm_rect(x1, y1, x2, y2):
    """两个角点 → 规范化矩形（宽高恒为正）。"""
    return (min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2))


def is_selectable(rect):
    """太小的拖拽视为误触，不当作一次框选。"""
    if rect is None:
        return False
    return (rect[2] - rect[0]) >= MIN_SELECT and (rect[3] - rect[1]) >= MIN_SELECT


def crop_bgra(raw, w, h, sel):
    """按选区裁剪 top-down BGRA 缓冲，返回可写缓冲。"""
    x1, y1, x2, y2 = sel
    x1 = max(0, min(x1, w))
    x2 = max(0, min(x2, w))
    y1 = max(0, min(y1, h))
    y2 = max(0, min(y2, h))
    cw, ch = x2 - x1, y2 - y1
    if cw <= 0 or ch <= 0:
        return bytearray(), 0, 0
    stride = w * 4
    out = bytearray(cw * ch * 4)
    for row in range(ch):
        src = (y1 + row) * stride + x1 * 4
        dst = row * cw * 4
        out[dst:dst + cw * 4] = raw[src:src + cw * 4]
    return out, cw, ch


def png_from_bgra(raw, w, h, level=6):
    """BGRA → RGB（filter 0）→ zlib → 最小 PNG（color type 2）。"""
    stride = w * 4
    rows = bytearray()
    for y in range(h):
        line = raw[y * stride:(y + 1) * stride]
        rows.append(0)
        rgb = bytearray(w * 3)
        rgb[0::3] = line[2::4]
        rgb[1::3] = line[1::4]
        rgb[2::3] = line[0::4]
        rows += rgb

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    header = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
            + chunk(b"IDAT", zlib.compress(bytes(rows), level)) + chunk(b"IEND", b""))


def dim_table(level=DIM_LEVEL):
    """压暗用的字节翻译表（C 速度，与合成器无关）。"""
    return bytes(min(255, int(i * level)) for i in range(256))


def intersect_rect(a, b):
    """两个矩形的交集；不相交返回 None。"""
    x1 = max(a[0], b[0])
    y1 = max(a[1], b[1])
    x2 = min(a[2], b[2])
    y2 = min(a[3], b[3])
    if x2 <= x1 or y2 <= y1:
        return None
    return (x1, y1, x2, y2)


def compose_frame(frame_w, frame_h, window_raw, window_w, window_h, offset_x, offset_y):
    """把窗口位图贴到一张全黑的整屏帧上（都是 top-down BGRA）。

    dsh 模式只抓本应用窗口，浮层却仍是整屏尺寸——把窗口帧按它在屏幕上的
    真实位置贴上去，其余留黑。这样后面的框选/裁剪逻辑与 screen 模式一字不差，
    也顺带说明了「能选的范围只有这个窗口」。
    """
    frame = bytearray(frame_w * frame_h * 4)
    stride = frame_w * 4
    for row in range(window_h):
        dst = (offset_y + row) * stride + offset_x * 4
        src = row * window_w * 4
        frame[dst:dst + window_w * 4] = window_raw[src:src + window_w * 4]
    return bytes(frame)


# ============================================================
# Win32
# ============================================================

def load_libraries():
    try:
        return (ctypes.WinDLL("user32", use_last_error=True),
                ctypes.WinDLL("gdi32", use_last_error=True),
                ctypes.WinDLL("kernel32", use_last_error=True))
    except OSError as error:
        sys.stderr.write(f"cannot load Win32 libraries: {error}\n")
        raise SystemExit(5)


def declare_signatures(user32, kernel32):
    """显式声明签名：HWND 在 64 位下是指针，默认的 int 参数/返回值会被截断。"""
    user32.GetForegroundWindow.restype = wt.HWND
    user32.GetParent.argtypes = [wt.HWND]
    user32.GetParent.restype = wt.HWND
    user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
    user32.GetWindowThreadProcessId.restype = wt.DWORD
    user32.AttachThreadInput.argtypes = [wt.DWORD, wt.DWORD, wt.BOOL]
    user32.AttachThreadInput.restype = wt.BOOL
    user32.SetForegroundWindow.argtypes = [wt.HWND]
    user32.SetForegroundWindow.restype = wt.BOOL
    user32.SetFocus.argtypes = [wt.HWND]
    user32.SetFocus.restype = wt.HWND
    user32.BringWindowToTop.argtypes = [wt.HWND]
    user32.SetActiveWindow.argtypes = [wt.HWND]
    user32.IsIconic.argtypes = [wt.HWND]
    user32.IsIconic.restype = wt.BOOL
    user32.IsWindowVisible.argtypes = [wt.HWND]
    user32.IsWindowVisible.restype = wt.BOOL
    user32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
    user32.GetWindowRect.restype = wt.BOOL
    user32.GetWindowTextLengthW.argtypes = [wt.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.PrintWindow.argtypes = [wt.HWND, wt.HDC, wt.UINT]
    user32.PrintWindow.restype = wt.BOOL
    user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wt.BOOL
    user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
    user32.GetAsyncKeyState.restype = ctypes.c_short
    kernel32.GetCurrentThreadId.restype = wt.DWORD


def escape_pressed(user32):
    """物理 Esc 是否正被按住。

    这条通道与键盘焦点无关：浮层抢不到前台时，Tk 的 <Escape> 绑定收不到任何按键，
    但 GetAsyncKeyState 读的是全局按键状态，照样能看见 Esc。
    """
    return bool(user32.GetAsyncKeyState(VK_ESCAPE) & KEY_PRESSED)


def toplevel_hwnd(root, user32):
    """浮层的 Win32 顶层句柄：优先 wm frame，退回 winfo_id 的父窗口。"""
    try:
        frame = root.frame()
        if frame:
            return int(frame, 16)
    except Exception:  # noqa: BLE001 - 窗口尚未映射时 Tcl 也会抛
        pass
    try:
        parent = user32.GetParent(root.winfo_id())
    except Exception:  # noqa: BLE001
        parent = 0
    return parent or root.winfo_id()


def claim_foreground(user32, kernel32, hwnd):
    """尽力把浮层做成前台窗口。

    拿到前台的意义不只是 Esc：前台窗口才收得到键盘，快捷键才不会漏给背后的应用。
    拿不到也不算失败——取消键另有不依赖焦点的轮询通道。
    """
    if not hwnd:
        return False
    foreground = user32.GetForegroundWindow()
    if foreground == hwnd:
        return True
    current_tid = kernel32.GetCurrentThreadId()
    target_tid = user32.GetWindowThreadProcessId(foreground, None) if foreground else 0
    attached = False
    if target_tid and target_tid != current_tid:
        # 把输入队列挂到前台线程上，SetForegroundWindow 才不会被前台锁拒掉。
        attached = bool(user32.AttachThreadInput(current_tid, target_tid, True))
    try:
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
        user32.SetFocus(hwnd)
        user32.SetActiveWindow(hwnd)
    finally:
        if attached:
            user32.AttachThreadInput(current_tid, target_tid, False)
    return user32.GetForegroundWindow() == hwnd


def process_table(kernel32):
    """{pid: (父 pid, 可执行文件名小写)}。拿不到就返回空表。"""
    snapshot = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snapshot == -1:
        return {}
    table = {}
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        if kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
            while True:
                table[entry.th32ProcessID] = (
                    entry.th32ParentProcessID,
                    (entry.szExeFile or "").lower(),
                )
                if not kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                    break
    finally:
        kernel32.CloseHandle(snapshot)
    return table


#: 桌面外壳：它们的窗口不是「本应用的窗口」，最小化桌面或任务栏只会闹鬼。
SHELL_EXECUTABLES = frozenset({"explorer.exe"})


def app_pids(kernel32, start=None):
    """「本应用」的 PID 集合。

    只认同一个可执行文件连成的那一段祖先进程：宿主（DeepSeek Harness.exe）→ Electron
    主进程。不能拿整条祖先链说话——DSH 往往是从 explorer 或某个启动器里开起来的，
    整条链会带上 explorer.exe，于是「收起本应用窗口」会顺手把桌面、资源管理器窗口
    一起最小化。从外部 shell 跑自检时父进程是 shell，这里只会得到 shell 自己，
    自然也就没有窗口可动——那正是自检想要的结果。
    """
    table = process_table(kernel32)
    own = start if start is not None else os.getpid()
    parent = table.get(own, (0, ""))[0]
    if not parent:
        return {own}
    exe = table.get(parent, (0, ""))[1]
    if exe in SHELL_EXECUTABLES or exe == "":
        return {parent}

    chain = set()
    pid = parent
    while pid and pid not in chain and table.get(pid, (0, ""))[1] == exe:
        chain.add(pid)
        pid = table.get(pid, (0, ""))[0]
    return chain or {parent}


def load_dwm():
    """dwmapi 只用来读窗口外框；找不到就退回 GetWindowRect。"""
    try:
        return ctypes.WinDLL("dwmapi", use_last_error=True)
    except OSError:
        return None


def window_frame(user32, dwmapi, hwnd):
    """窗口的可见外框 (left, top, w, h)：优先 DWM 扩展边界。"""
    rect = wt.RECT()
    if dwmapi is not None:
        try:
            hresult = dwmapi.DwmGetWindowAttribute(
                hwnd, DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(rect), ctypes.sizeof(rect))
            if hresult == 0 and rect.right > rect.left and rect.bottom > rect.top:
                return (rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top)
        except Exception:  # noqa: BLE001 - 老系统上没这个属性
            pass
    if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        if rect.right > rect.left and rect.bottom > rect.top:
            return (rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top)
    return None


def app_window_candidates(user32, dwmapi, kernel32, include_iconic=False):
    """本应用自己的顶层窗口列表（可见、有标题、默认排除已最小化的）。"""
    wanted = app_pids(kernel32)
    found = []

    def callback(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        if not include_iconic and user32.IsIconic(hwnd):
            return True
        pid = wt.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value not in wanted:
            return True
        # 只认有标题的窗口：隐藏的工具窗、Tk 的空标题窗都排除。
        if user32.GetWindowTextLengthW(hwnd) <= 0:
            return True
        frame = window_frame(user32, dwmapi, hwnd)
        if frame is None:
            return True
        found.append((hwnd, frame[0], frame[1], frame[2], frame[3]))
        return True

    try:
        user32.EnumWindows(ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)(callback), 0)
    except Exception as error:  # noqa: BLE001
        sys.stderr.write(f"EnumWindows failed: {error}\n")
    return found


def parse_window_override():
    """诊断用的 DSH_SCREENSHOT_WINDOW：十进制或 0x 前缀。"""
    raw = os.environ.get("DSH_SCREENSHOT_WINDOW", "").strip()
    if raw == "":
        return None
    try:
        return int(raw, 0)
    except ValueError:
        return None


def window_title(user32, hwnd):
    length = user32.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return ""
    buffer = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buffer, length + 1)
    return buffer.value


def find_app_window(user32, dwmapi, kernel32):
    """挑出「DSH 自己的窗口」。

    优先前台窗口（用户刚在它上面点的按钮），否则取面积最大的那个可见窗口。
    最后一条兜底：前台窗口虽然没落在进程祖先里、但确实看得见，也认它——
    有的壳把窗口放在子进程里，按 PID 会漏。但只认标题里带 DeepSeek 的窗口，
    否则宁可报「找不到窗口」，也不能把别的程序悄悄截下来。
    """
    override = parse_window_override()
    if override is not None:
        frame = window_frame(user32, dwmapi, override)
        if frame is None:
            return None
        return (override, frame[0], frame[1], frame[2], frame[3])

    candidates = app_window_candidates(user32, dwmapi, kernel32)
    if candidates:
        foreground = user32.GetForegroundWindow()
        for entry in candidates:
            if entry[0] == foreground:
                return entry
        return max(candidates, key=lambda entry: entry[2] * entry[3])

    foreground = user32.GetForegroundWindow()
    if foreground and user32.IsWindowVisible(foreground) and not user32.IsIconic(foreground):
        frame = window_frame(user32, dwmapi, foreground)
        title = window_title(user32, foreground)
        if frame is not None and "deepseek" in title.lower():
            sys.stderr.write(f"app window not in process ancestry; using foreground hwnd={foreground}\n")
            return (foreground, frame[0], frame[1], frame[2], frame[3])
    return None


def focus_app_window(user32, dwmapi, kernel32):
    """把 DSH 自己的窗口抬回前台，返回 hwnd（找不到就是 None）。

    只在全局热键触发时用：那时 DSH 往往缩在别的应用后面，甚至是最小化的，
    截完不把它抬回来，用户看不见「已放入输入框」也不知道去哪儿提问。
    """
    candidates = app_window_candidates(user32, dwmapi, kernel32, include_iconic=True)
    target = None
    foreground = user32.GetForegroundWindow()
    for entry in candidates:
        if entry[0] == foreground:
            target = entry[0]
            break
    if target is None:
        visible = [entry for entry in candidates if not user32.IsIconic(entry[0])]
        pool = visible or candidates
        if pool:
            target = max(pool, key=lambda entry: entry[2] * entry[3])[0]
    if target is None:
        target = parse_window_override()
    if target is None:
        return None
    if user32.IsIconic(target):
        user32.ShowWindow(target, SW_RESTORE)
        time.sleep(MINIMIZE_SETTLE)
    claim_foreground(user32, kernel32, target)
    return target


def read_dib(gdi32, mem, bitmap, w, h):
    """从选入内存 DC 的位图读 top-down BGRA 字节。"""
    info = BITMAPINFO()
    info.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    info.bmiHeader.biWidth = w
    info.bmiHeader.biHeight = -h
    info.bmiHeader.biPlanes = 1
    info.bmiHeader.biBitCount = 32
    info.bmiHeader.biCompression = BI_RGB
    buffer = ctypes.create_string_buffer(w * h * 4)
    if not gdi32.GetDIBits(mem, bitmap, 0, h, buffer, ctypes.byref(info), DIB_RGB_COLORS):
        return None
    return buffer.raw


def grab(user32, gdi32, x, y, w, h):
    """BitBlt 一块屏幕区域，返回 top-down BGRA 字节。"""
    screen = user32.GetDC(0)
    if not screen:
        sys.stderr.write("GetDC(0) failed\n")
        raise SystemExit(3)
    mem = gdi32.CreateCompatibleDC(screen)
    bitmap = gdi32.CreateCompatibleBitmap(screen, w, h)
    previous = gdi32.SelectObject(mem, bitmap)
    try:
        if not gdi32.BitBlt(mem, 0, 0, w, h, screen, x, y, SRCCOPY):
            sys.stderr.write("BitBlt failed\n")
            raise SystemExit(3)
        raw = read_dib(gdi32, mem, bitmap, w, h)
        if raw is None:
            sys.stderr.write("GetDIBits failed\n")
            raise SystemExit(3)
        return raw
    finally:
        gdi32.SelectObject(mem, previous)
        gdi32.DeleteObject(bitmap)
        gdi32.DeleteDC(mem)
        user32.ReleaseDC(0, screen)


def grab_window(user32, gdi32, hwnd, w, h):
    """PrintWindow(PW_RENDERFULLCONTENT) 抓窗口自身内容。

    与 BitBlt 屏幕的区别：被别的窗口挡住也照样抓到窗口自己的像素，
    也不用把窗口抬到前台去打扰用户。GPU 合成的窗口偶尔会拒绝这条路，
    返回 None 交给调用方退回到「抬到最前 + BitBlt」。
    """
    screen = user32.GetDC(0)
    if not screen:
        return None
    mem = gdi32.CreateCompatibleDC(screen)
    bitmap = gdi32.CreateCompatibleBitmap(screen, w, h)
    previous = gdi32.SelectObject(mem, bitmap)
    try:
        if not user32.PrintWindow(hwnd, mem, PW_RENDERFULLCONTENT):
            return None
        raw = read_dib(gdi32, mem, bitmap, w, h)
        if raw is None:
            return None
        # PrintWindow 有「成功但全黑」的已知情况：抽样全 0 就当失败。
        sample = raw[::4093]
        if not any(sample):
            return None
        return raw
    finally:
        gdi32.SelectObject(mem, previous)
        gdi32.DeleteObject(bitmap)
        gdi32.DeleteDC(mem)
        user32.ReleaseDC(0, screen)


# ============================================================
# 浮层：只有框选
# ============================================================

class ScreenshotOverlay:
    """全屏置顶浮层：压暗底图 + 选区内还原原色，松手即完成。

    窗口显示之前就把冻结帧交给 set_frames()——浮层一露面就是成品画面，没有待命黑底。
    bounds 是「允许选的区域」（浮层坐标）；dsh 模式把它限死在应用窗口内，
    screen 模式不设限。双击在 dsh 模式下直接整窗。
    """

    def __init__(self, root, w, h, user32, kernel32, hint=HINT_TEXT, bounds=None):
        import tkinter as tk
        self.tk = tk
        self.root = root
        self.user32 = user32
        self.kernel32 = kernel32
        self.w, self.h = w, h
        self.bounds = bounds
        self.sel = None
        self.drag_from = None
        self.done = False
        self.cancelled = False
        self._hole_photo = None
        self._dim_photo = None
        # 冻结帧的「原色源」：set_frames() 之前是 None，此时 reveal 不做还原。
        self._dim_source = None
        # None 表示还没读过物理键状态：浮层出现前就按住的 Esc 不算这一次取消。
        self._escape_down = None

        self.canvas = tk.Canvas(root, width=w, height=h, highlightthickness=0, bd=0,
                                bg="black", cursor="crosshair")
        self.canvas.pack(fill="both", expand=True)
        # 三个图层：底图＝整屏压暗；亮块＝选区内的原色裁剪；顶部一行操作提示。
        self.base = self.canvas.create_image(0, 0, anchor="nw")
        self.hole = self.canvas.create_image(0, 0, anchor="nw")
        # dsh 模式：给可截范围描一圈虚线，否则深色主题下窗口和纯黑背景分不开。
        self.frame = None
        if bounds is not None:
            self.frame = self.canvas.create_rectangle(
                bounds[0], bounds[1], bounds[2], bounds[3],
                outline="#4FC3F7", width=2, dash=(6, 4))
        hint_y = 46
        if bounds is not None:
            hint_y = min(bounds[1] + 46, max(bounds[1] + 18, bounds[3] - 18))
        # 提示文字垫一块深色底：截的是亮色界面时，纯白文字会直接看不见。
        self.hint_bg = self.canvas.create_rectangle(0, 0, 0, 0, fill="#0B1017", outline="")
        self.hint = self.canvas.create_text(w // 2, hint_y, text=hint, fill="#F2F7FF", font=FONT_HINT)
        self.hint_laid_out = False

        self.sel_box = self.canvas.create_rectangle(0, 0, 0, 0, outline="#4FC3F7", width=2)
        self.size_bg = self.canvas.create_rectangle(0, 0, 0, 0, fill="#0B1017", outline="")
        self.size_label = self.canvas.create_text(0, 0, text="", anchor="se", fill="#EAF4FF", font=FONT)
        self._hide_chrome()

        self.canvas.bind("<Button-1>", self.on_press)
        self.canvas.bind("<B1-Motion>", self.on_move)
        self.canvas.bind("<ButtonRelease-1>", self.on_release)
        # 双击＝整块（dsh 模式下就是整窗）；screen 模式没有 bounds，双击照常框选。
        self.canvas.bind("<Double-Button-1>", self.on_double)
        # 右键取消：保留（鼠标不依赖键盘焦点）。
        self.canvas.bind("<Button-3>", self.cancel)
        # Esc 取消：只绑 all（对任意控件焦点都触发，且一次事件只跑一次回调——
        # 同时绑 widget/toplevel/all 会在销毁窗口后继续派发，报 command 已失效）。
        # 抢不到焦点时另由 _poll_escape 兜底。
        root.bind_all("<Escape>", self.cancel)

    # ---- 视觉 ----

    def _hide_chrome(self):
        for item in (self.sel_box, self.size_bg, self.size_label):
            self.canvas.itemconfigure(item, state="hidden")

    def set_frames(self, dim_photo, bright_photo):
        """冻结帧就位。调用方保证：这一句之后才让窗口显示。"""
        if self.done or self.cancelled:
            return
        self._dim_photo = dim_photo
        self._dim_source = bright_photo
        self.canvas.itemconfigure(self.base, image=dim_photo)

    def _raise_chrome(self):
        """提示文字与窗口描边永远在亮块之上，别被选区盖住。"""
        if self.frame is not None:
            self.canvas.tag_raise(self.frame)
        self.canvas.tag_raise(self.hint_bg)
        self.canvas.tag_raise(self.hint)

    def layout_hint(self):
        """按文字实际宽度给提示垫底；窗口映射之后调用才量得准。"""
        box = self.canvas.bbox(self.hint)
        if box is None:
            return
        self.canvas.coords(self.hint_bg, box[0] - 12, box[1] - 5, box[2] + 12, box[3] + 5)
        self.hint_laid_out = True
        self._raise_chrome()

    def reveal(self, rect):
        """选区内恢复原色：底图是压暗版，这里贴一块原图裁剪。"""
        if self._dim_source is None:
            return
        if rect is None:
            self.canvas.itemconfigure(self.hole, image="")
            self._hole_photo = None
            return
        x1, y1, x2, y2 = rect
        x1, y1 = max(0, int(x1)), max(0, int(y1))
        x2, y2 = min(self.w, int(x2)), min(self.h, int(y2))
        if x2 - x1 < 1 or y2 - y1 < 1:
            self.canvas.itemconfigure(self.hole, image="")
            self._hole_photo = None
            return
        crop = self.tk.PhotoImage()
        crop.tk.call(crop, "copy", self._dim_source, "-from", x1, y1, x2, y2)
        self.canvas.itemconfigure(self.hole, image=crop)
        self.canvas.coords(self.hole, x1, y1)
        self._hole_photo = crop
        self._raise_chrome()

    def draw_selection(self, rect):
        if not is_selectable(rect):
            self._hide_chrome()
            return
        x1, y1, x2, y2 = rect
        self.canvas.coords(self.sel_box, x1, y1, x2, y2)
        self.canvas.itemconfigure(self.sel_box, state="normal")
        self.canvas.coords(self.size_label, min(self.w - 8, x2 - 6), min(self.h - 8, y2 - 6))
        self.canvas.itemconfigure(self.size_label, text=f"{x2 - x1} × {y2 - y1}", state="normal")
        box = self.canvas.bbox(self.size_label)
        if box is not None:
            self.canvas.coords(self.size_bg, box[0] - 7, box[1] - 3, box[2] + 7, box[3] + 3)
            self.canvas.itemconfigure(self.size_bg, state="normal")
            self.canvas.tag_raise(self.size_label)
        self.canvas.tag_raise(self.sel_box)
        self._raise_chrome()

    # ---- 键盘 ----

    def claim_keyboard(self):
        """把键盘尽量拿过来，并挂上不依赖焦点的 Esc 轮询。"""
        for delay in FOREGROUND_RETRIES:
            self.root.after(delay, self._try_foreground)
        self.root.after(ESCAPE_POLL_MS, self._poll_escape)

    def _try_foreground(self):
        if self.done or self.cancelled:
            return
        claim_foreground(self.user32, self.kernel32, toplevel_hwnd(self.root, self.user32))

    def _poll_escape(self):
        """浮层期间每 20 ms 看一次物理键：抢不到焦点时这是唯一能收到取消的通道。"""
        if self.done or self.cancelled:
            return
        down = escape_pressed(self.user32)
        if self._escape_down is None:
            self._escape_down = down
        elif down and not self._escape_down:
            self.cancel()
            return
        else:
            self._escape_down = down
        self.root.after(ESCAPE_POLL_MS, self._poll_escape)

    # ---- 交互 ----

    def on_press(self, event):
        x, y = event.x, event.y
        # 起点落在窗口外时夹到最近的边上：否则从黑区起手拖拽毫无反应，像坏了。
        if self.bounds is not None:
            x = min(max(x, self.bounds[0]), self.bounds[2] - 1)
            y = min(max(y, self.bounds[1]), self.bounds[3] - 1)
        self.drag_from = (x, y)
        self.sel = None
        self.reveal(None)
        self._hide_chrome()

    def clamp(self, rect):
        """把选区夹进允许范围（dsh 模式下就是窗口矩形）。"""
        if rect is None:
            return None
        if self.bounds is None:
            return rect
        return intersect_rect(rect, self.bounds)

    def on_move(self, event):
        if self.drag_from is None:
            return
        self.sel = self.clamp(norm_rect(self.drag_from[0], self.drag_from[1], event.x, event.y))
        self.reveal(self.sel)
        if self.sel is None:
            self._hide_chrome()
            return
        self.draw_selection(self.sel)

    def on_release(self, event):
        if self.drag_from is None:
            return
        self.drag_from = None
        self.sel = self.clamp(self.sel)
        if not is_selectable(self.sel):
            # 误触：清掉选区，留在框选态等下一次拖拽。
            self.sel = None
            self.reveal(None)
            self._hide_chrome()
            return
        # 松手即完成——这是「无编辑」版本的全部交互。
        self.finish()

    def on_double(self, _event):
        """双击：直接选整块。dsh 模式下 bounds 就是窗口，等于「整窗截图」。"""
        if self.bounds is None or self.done or self.cancelled:
            return
        self.drag_from = None
        self.sel = self.bounds
        self.reveal(self.sel)
        self.draw_selection(self.sel)
        self.finish()

    def finish(self):
        if self.done or self.cancelled:
            return
        if not is_selectable(self.sel):
            return
        self.done = True
        self.root.destroy()

    def cancel(self, *_event):
        # Esc 绑定与轮询可能同时打进来，只认第一次。
        if self.done or self.cancelled:
            return
        self.cancelled = True
        self.root.destroy()


# ============================================================
# 入口
# ============================================================

def selftest():
    """纯函数自检：不开窗口。"""
    assert norm_rect(90, 80, 10, 20) == (10, 20, 90, 80)
    assert norm_rect(10, 20, 90, 80) == (10, 20, 90, 80)
    assert is_selectable(None) is False
    assert is_selectable((0, 0, 7, 100)) is False, "宽度不足视为误触"
    assert is_selectable((0, 0, 8, 8)) is True

    w, h = 4, 3
    raw = bytearray()
    for y in range(h):
        for x in range(w):
            raw += bytes([x, y, 0, 255])
    cropped, cw, ch = crop_bgra(bytes(raw), w, h, (1, 1, 3, 3))
    assert (cw, ch) == (2, 2)
    assert cropped[0:4] == bytes([1, 1, 0, 255]), cropped[0:4]
    assert cropped[4:8] == bytes([2, 1, 0, 255]), cropped[4:8]
    _, cw2, ch2 = crop_bgra(bytes(raw), w, h, (-5, -5, 2, 2))
    assert (cw2, ch2) == (2, 2), "越界被夹住"

    table = dim_table()
    assert table[255] == int(255 * DIM_LEVEL)
    assert table[0] == 0

    assert intersect_rect((0, 0, 10, 10), (5, 5, 20, 20)) == (5, 5, 10, 10)
    assert intersect_rect((0, 0, 10, 10), (10, 10, 20, 20)) is None, "相接不算相交"
    assert intersect_rect((-5, -5, 5, 5), (0, 0, 10, 10)) == (0, 0, 5, 5)

    one = bytes([9, 8, 7, 255])
    frame = compose_frame(3, 2, one, 1, 1, 1, 1)
    assert len(frame) == 3 * 2 * 4
    assert frame[0:4] == b"\x00\x00\x00\x00", "窗口外必须留黑"
    assert frame[(1 * 3 + 1) * 4:(1 * 3 + 1) * 4 + 4] == one, "窗口像素要贴在真实位置"
    whole = compose_frame(2, 1, bytes([1, 2, 3, 255] * 2), 2, 1, 0, 0)
    assert whole == bytes([1, 2, 3, 255] * 2), "整屏贴合时不做任何改动"

    png = png_from_bgra(bytes(bytearray([200, 100, 50, 255] * 4)), 2, 2)
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    assert struct.unpack(">II", png[16:24]) == (2, 2)
    body = zlib.decompress(png[png.index(b"IDAT") + 4:png.rindex(b"IEND") - 8])
    assert len(body) == 2 * (1 + 2 * 3), len(body)
    assert body[1:4] == bytes([50, 100, 200]), body[1:4]

    print("selftest ok")


def pump(root):
    """跑一遍待处理事件；窗口在回调里被销毁时静默返回 False。"""
    try:
        root.update()
    except Exception:  # noqa: BLE001 - TclError: 窗口已销毁
        return False
    return True


def main():
    if "--selftest" in sys.argv:
        selftest()
        return
    if "--selftest-cancel" in sys.argv:
        raise SystemExit(2)

    target_mode = os.environ.get("DSH_SCREENSHOT_TARGET", "screen").strip().lower()
    if target_mode not in ("screen", "dsh"):
        sys.stderr.write(f"unknown DSH_SCREENSHOT_TARGET: {target_mode!r}\n")
        raise SystemExit(5)

    user32, gdi32, kernel32 = load_libraries()
    declare_signatures(user32, kernel32)
    try:
        user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except (AttributeError, OSError):
        user32.SetProcessDPIAware()

    dwmapi = load_dwm()

    if "--selftest-window" in sys.argv:
        found = find_app_window(user32, dwmapi, kernel32)
        if found is None:
            sys.stderr.write("window: none\n")
            raise SystemExit(6)
        sys.stderr.write(f"window hwnd={found[0]} rect={found[1:]}\n")
        return

    try:
        import tkinter as tk
    except Exception as error:  # noqa: BLE001
        sys.stderr.write(f"tkinter unavailable: {error}\n")
        raise SystemExit(5)

    vx = user32.GetSystemMetrics(SM_XVIRTUALSCREEN)
    vy = user32.GetSystemMetrics(SM_YVIRTUALSCREEN)
    vw = user32.GetSystemMetrics(SM_CXVIRTUALSCREEN)
    vh = user32.GetSystemMetrics(SM_CYVIRTUALSCREEN)
    if vw <= 0 or vh <= 0:
        sys.stderr.write("no display available (locked session or headless)\n")
        raise SystemExit(4)

    # 浮层原点：多屏且虚拟桌面原点为负时，Tk 的 +x+y 放不到负坐标，
    # 只能贴在主屏左上角（已知限制）。先把这个原点算出来，后面所有换算都用它。
    gx = vx if vx >= 0 else 0
    gy = vy if vy >= 0 else 0

    # screen 模式：收起自己再抓整个桌面。dsh 模式：不收起，只抓自己的窗口。
    hide_targets = []
    app_hwnd = None
    window_rect = None
    focus_requested = os.environ.get("DSH_SCREENSHOT_FOCUS", "0").strip().lower() not in ("", "0", "false")
    if target_mode == "screen":
        hide_mode = os.environ.get("DSH_SCREENSHOT_HIDE", "1").strip().lower()
        if hide_mode != "0":
            # 「截取屏幕」就该是「除 DSH 以外的屏幕」。只收前台窗口是不够的：
            # 全局热键常常是在别的应用里按的，那时前台不是 DSH，DSH 会留在画面里，
            # 截出来跟「截取 DSH 界面」重叠。所以按进程祖先把本应用的所有窗口都收起来。
            hide_targets = [entry[0] for entry in app_window_candidates(user32, dwmapi, kernel32)][:8]
            foreground = user32.GetForegroundWindow()
            if foreground in hide_targets:
                # 前台那个排第一：还原时把焦点还给它，顺序不跳。
                hide_targets.remove(foreground)
                hide_targets.insert(0, foreground)
            if hide_mode == "dry":
                sys.stderr.write(f"hide-decision hwnds={hide_targets}\n")
                hide_targets = []
    else:
        found = find_app_window(user32, dwmapi, kernel32)
        if found is None:
            sys.stderr.write("no DSH window found (target=dsh)\n")
            raise SystemExit(6)
        app_hwnd = found[0]
        if user32.IsIconic(app_hwnd):
            user32.ShowWindow(app_hwnd, SW_RESTORE)
            time.sleep(MINIMIZE_SETTLE)
        # 这里**不**抢前台：抓窗口走 PrintWindow，被挡住也能抓到自己的像素；
        # 万一 PrintWindow 不灵，再抬到最前用屏幕 BitBlt 兜底（见下面 grab_window 的失败分支）。
        refreshed = window_frame(user32, dwmapi, app_hwnd)
        if refreshed is None:
            sys.stderr.write("cannot read DSH window bounds\n")
            raise SystemExit(6)
        visible = intersect_rect(
            (refreshed[0], refreshed[1], refreshed[0] + refreshed[2], refreshed[1] + refreshed[3]),
            (gx, gy, gx + vw, gy + vh))
        if visible is None:
            sys.stderr.write("DSH window is outside the selectable screen area\n")
            raise SystemExit(6)
        window_rect = visible
        sys.stderr.write(f"dsh window hwnd={app_hwnd} rect={refreshed} visible={visible}\n")

    # 浮层外壳先建好、但不显示：Tk 首次建窗要一百多毫秒，把它挪到隐藏窗口之前，
    # 这样冻结帧一编码完就能立刻显示，不必再等建窗。
    root = tk.Tk()
    root.overrideredirect(True)
    root.attributes("-topmost", True)
    root.withdraw()
    root.geometry(f"{vw}x{vh}+{gx}+{gy}")
    bounds = None
    if window_rect is not None:
        bounds = (window_rect[0] - gx, window_rect[1] - gy,
                  window_rect[2] - gx, window_rect[3] - gy)
    overlay = ScreenshotOverlay(root, vw, vh, user32, kernel32,
                          hint=HINT_TEXT_DSH if bounds is not None else HINT_TEXT,
                          bounds=bounds)

    try:
        if target_mode == "dsh":
            # 只抓窗口那一块，再按它在屏幕上的位置贴进黑底整屏帧：
            # 别的程序、桌面壁纸都不会进这张图。
            # 注意窗口可能有一部分落在屏幕外（多屏/负原点）：PrintWindow 抓的是整窗，
            # 这里按「可见部分相对窗口左上角的偏移」裁一次再贴，坐标才对得上。
            wx, wy, ww, wh = refreshed
            vis = window_rect
            win_raw = grab_window(user32, gdi32, app_hwnd, ww, wh)
            if win_raw is not None:
                ox, oy = vis[0] - wx, vis[1] - wy
                piece, pw, ph = crop_bgra(win_raw, ww, wh,
                                          (ox, oy, ox + (vis[2] - vis[0]), oy + (vis[3] - vis[1])))
            else:
                # 有的合成器不吃 PrintWindow：退回「抬到最前 + 屏幕 BitBlt」。
                claim_foreground(user32, kernel32, app_hwnd)
                time.sleep(WINDOW_RAISE_SETTLE)
                pw, ph = vis[2] - vis[0], vis[3] - vis[1]
                piece = grab(user32, gdi32, vis[0], vis[1], pw, ph)
            raw = compose_frame(vw, vh, bytes(piece), pw, ph, vis[0] - gx, vis[1] - gy)
        else:
            if hide_targets:
                for hwnd in hide_targets:
                    user32.ShowWindow(hwnd, SW_MINIMIZE)
                time.sleep(MINIMIZE_SETTLE)
            raw = grab(user32, gdi32, vx, vy, vw, vh)

        # 先把冻结帧编码好、交给浮层，**之后**才显示窗口：浮层一露面就是成品画面，
        # 中间那 0.2~0.35 s 屏幕上是桌面（DSH 已收起），不会闪窗口、也不会黑屏。
        bright = base64.b64encode(png_from_bgra(raw, vw, vh, level=1))
        dimmed = base64.b64encode(png_from_bgra(raw.translate(dim_table()), vw, vh, level=1))
        overlay.set_frames(tk.PhotoImage(data=dimmed), tk.PhotoImage(data=bright))

        root.deiconify()
        root.attributes("-topmost", True)
        root.lift()
        pump(root)
        overlay.layout_hint()
        overlay.claim_keyboard()

        if "--selftest-ui" in sys.argv:
            def scripted():
                area = overlay.bounds
                if area is None:
                    area = (vx + 300, vy + 200, vx + 900, vy + 600)
                overlay.sel = area
                overlay.reveal(overlay.sel)
                overlay.draw_selection(overlay.sel)
                overlay.finish()

            root.after(500, scripted)

        if "--selftest-focus" in sys.argv:
            def report_focus():
                hwnd = toplevel_hwnd(root, user32)
                foreground = user32.GetForegroundWindow()
                sys.stderr.write(f"focus foreground={foreground} overlay={hwnd} "
                                 f"match={foreground == hwnd} escape_down={escape_pressed(user32)}\n")
                overlay.cancel()

            root.after(700, report_focus)

        if "--selftest-view" in sys.argv:
            out_path = sys.argv[sys.argv.index("--selftest-view") + 1]

            def dump():
                pump(root)
                time.sleep(0.25)
                frame = grab(user32, gdi32, vx, vy, vw, vh)
                with open(out_path, "wb") as handle:
                    handle.write(png_from_bgra(frame, vw, vh))
                overlay.cancel()

            def prep():
                area = overlay.bounds
                if area is None:
                    area = (vx + 300, vy + 200, vx + 900, vy + 600)
                overlay.sel = area
                overlay.reveal(overlay.sel)
                overlay.draw_selection(overlay.sel)
                root.after(150, dump)

            root.after(400, prep)

        if not overlay.cancelled and not overlay.done:
            try:
                root.mainloop()
            except tk.TclError:
                pass  # 回调里已经销毁了窗口
    finally:
        # screen 模式：窗口的最小化一直保持到浮层收场，这里才让它们回来——
        # 这就是「不再闪一下」。排在第一位的是按下热键时那个前台窗口，
        # 焦点还给它，用户不会觉得窗口顺序被搅乱。dsh 模式没动窗口大小，只把前台还给 DSH。
        if hide_targets:
            for hwnd in reversed(hide_targets):
                user32.ShowWindow(hwnd, SW_RESTORE)
            # 还原之后再把焦点交给「原来那个」，抢前台的许可由热键守护进程预先放行。
            claim_foreground(user32, kernel32, hide_targets[0])
            sys.stderr.write(f"restored hwnds={hide_targets}\n")
        elif app_hwnd:
            user32.SetForegroundWindow(app_hwnd)
        elif focus_requested:
            # 热键在别的应用里按的：这次没有收起过自己，得主动把 DSH 抬回来。
            target = focus_app_window(user32, dwmapi, kernel32)
            sys.stderr.write(f"focus-requested target={target}\n")

    if overlay.cancelled or not overlay.done or not is_selectable(overlay.sel):
        raise SystemExit(2)

    cropped, cw, ch = crop_bgra(raw, vw, vh, overlay.sel)
    if cw <= 0 or ch <= 0:
        raise SystemExit(2)
    sys.stdout.write(base64.b64encode(png_from_bgra(cropped, cw, ch)).decode("ascii"))
    sys.stdout.flush()
    sys.stderr.write(f"picked {cw}x{ch} target={target_mode}\n")


if __name__ == "__main__":
    main()
