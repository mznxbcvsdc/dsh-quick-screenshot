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
    3  抓屏失败 / 剪贴板写入失败
    4  无可用显示
    5  运行环境不可用（缺 ctypes / tkinter）
    6  dsh 模式下找不到本应用窗口
    7  已复制到剪贴板（浮层里的「复制」，不落图）

自检：python screenshot-win32.py --selftest        （不开窗口，只跑纯函数断言）
      python screenshot-win32.py --selftest-focus  （开浮层，700 ms 后报告前台归属并取消）
      python screenshot-win32.py --selftest-view out.png   （抓下用户视角的浮层画面）
      python screenshot-win32.py --selftest-window         （只报告能找到哪个应用窗口）
      python screenshot-win32.py --selftest-hover          （不开窗，打印悬停候选与命中结果）
      python screenshot-win32.py --selftest-copy           （写 4×4 图进剪贴板并读回校验，会覆盖剪贴板）
      python screenshot-win32.py --selftest-ui             （开浮层：框选→缩放手柄→确认）
      python screenshot-win32.py --selftest-ui-double      （开浮层：双击应停在可调整态、不落图）
"""

import base64
import ctypes
import ctypes.wintypes as wt
import math
import os
import struct
import sys
import time
import zlib

# 浮条与尺寸角标用 Pillow 画成「先超采样、再缩回」的位图，圆角和图标才有抗锯齿；
# Tk 的 canvas 图元只能画硬边（圆角是阶梯状的）。没有 Pillow 时全部退回 Tk 图元，
# 功能不变，只是边缘会重新变成阶梯——所以这里是可选依赖，不是硬依赖。
try:
    from PIL import Image, ImageDraw, ImageTk
    PIL_OK = True
except Exception:  # pragma: no cover - 只有缺少 Pillow 的环境会走到
    Image = ImageDraw = ImageTk = None
    PIL_OK = False

# 超采样倍数：3 倍足够把 1~2 px 的圆角磨平，渲染成本仍在毫秒级。
AA_SCALE = 3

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
# 枚举「悬停可选中」的窗口时要排掉的东西。
DWMWA_CLOAKED = 14
GWL_EXSTYLE = -20
WS_EX_TRANSPARENT = 0x00000020
# 桌面外壳的窗口类：它们铺满屏幕，但不该成为框选对象。
SHELL_WINDOW_CLASSES = frozenset({"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"})

# ---------- 交互常量 ----------

MIN_SELECT = 8
DIM_LEVEL = 0.42
FONT = ("Microsoft YaHei UI", 9)
# 尺寸角标的内边距（药丸底）：小一号的徽标，贴着选区不抢画面。
PILL_PAD_X = 6
PILL_PAD_Y = 3
# 确认条：轻量浮条——白底、大圆角、三项等权（图标 + 文字），没有实底主按钮。
FONT_BAR = ("Microsoft YaHei UI", 14)
TOOLBAR_HEIGHT = 52
TOOLBAR_GAP = 10
# 全屏截图时浮条没地方停，直接停进选区右下角；离右边和下边各留这么多。
TOOLBAR_INSET = 16
TOOLBAR_PAD_X = 10
TOOLBAR_PAD_Y = 4
TOOLBAR_BUTTON_PAD = 0
TOOLBAR_BUTTON_GAP = 12
TOOLBAR_RADIUS = 14
ICON_SIZE = 17
ICON_TEXT_GAP = 8
TOOLBAR_TEXT = (("copy", "复制"), ("cancel", "取消"), ("confirm", "确认"))
COLOR_BAR_BG = "#FFFFFF"
COLOR_BAR_BORDER = "#EDF0F5"
COLOR_BAR_SHADOW = "#E7EAF1"
COLOR_BAR_TEXT = "#1B1F27"
COLOR_BAR_HOVER = "#F2F4F8"
# 缩放手柄：8 个（4 角 + 4 边），画在选区内侧；白底蓝边的小圆点。
HANDLE_SIZE = 10
HANDLE_HIT = 6
COLOR_HANDLE = "#4FC3F7"
COLOR_HANDLE_FILL = "#FFFFFF"
COLOR_PILL_BG = "#111827"
COLOR_PILL_TEXT = "#F4F7FF"
HANDLE_CURSORS = {
    "nw": "size_nw_se", "se": "size_nw_se", "ne": "size_ne_sw", "sw": "size_ne_sw",
    "n": "size_ns", "s": "size_ns", "e": "size_we", "w": "size_we",
}
# 「复制」走的退出码：0=图、2=取消、7=已复制（宿主据此回 { copied: true }）。
EXIT_COPIED = 7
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


# ---------- 选区几何（纯函数，可单测） ----------

HANDLE_NAMES = ("nw", "n", "ne", "e", "se", "s", "sw", "w")


def clamp_rect(rect, bounds):
    """把矩形夹进 bounds（放不下时优先保住左上角）。"""
    if rect is None or bounds is None:
        return rect
    width = min(rect[2] - rect[0], bounds[2] - bounds[0])
    height = min(rect[3] - rect[1], bounds[3] - bounds[1])
    x1 = min(max(rect[0], bounds[0]), bounds[2] - width)
    y1 = min(max(rect[1], bounds[1]), bounds[3] - height)
    return (x1, y1, x1 + width, y1 + height)


def move_selection(rect, dx, dy, bounds=None):
    """整体平移，保持尺寸不变。"""
    if rect is None:
        return None
    moved = (rect[0] + int(dx), rect[1] + int(dy), rect[2] + int(dx), rect[3] + int(dy))
    return clamp_rect(moved, bounds)


def resize_selection(rect, handle, x, y, bounds=None):
    """拖某个手柄：只动它对应的那一两条边，并保住最小尺寸（不翻转）。"""
    if rect is None or handle not in HANDLE_NAMES:
        return rect
    x1, y1, x2, y2 = rect
    x, y = int(x), int(y)
    if "w" in handle:
        x1 = min(x, x2 - MIN_SELECT)
    if "e" in handle:
        x2 = max(x, x1 + MIN_SELECT)
    if "n" in handle:
        y1 = min(y, y2 - MIN_SELECT)
    if "s" in handle:
        y2 = max(y, y1 + MIN_SELECT)
    if bounds is not None:
        x1 = max(x1, bounds[0])
        y1 = max(y1, bounds[1])
        x2 = min(x2, bounds[2])
        y2 = min(y2, bounds[3])
        if x2 - x1 < MIN_SELECT or y2 - y1 < MIN_SELECT:
            return rect
    return (int(x1), int(y1), int(x2), int(y2))


def handle_rects(rect, size=HANDLE_SIZE):
    """8 个手柄的矩形（画在选区内侧，避免被裁掉一半）。"""
    if rect is None:
        return []
    x1, y1, x2, y2 = rect
    half = size // 2
    centers = {
        "nw": (x1, y1), "n": ((x1 + x2) // 2, y1), "ne": (x2, y1),
        "w": (x1, (y1 + y2) // 2), "e": (x2, (y1 + y2) // 2),
        "sw": (x1, y2), "s": ((x1 + x2) // 2, y2), "se": (x2, y2),
    }
    out = []
    for name in HANDLE_NAMES:
        cx, cy = centers[name]
        cx = min(max(cx, x1 + half), x2 - half)
        cy = min(max(cy, y1 + half), y2 - half)
        out.append((name, (cx - half, cy - half, cx + half, cy + half)))
    return out


def pick_handle(x, y, rect, tolerance=HANDLE_HIT):
    """命中哪个手柄（容差放宽，鼠标不必精确压住 8 px）。"""
    for name, (hx1, hy1, hx2, hy2) in handle_rects(rect):
        if hx1 - tolerance <= x <= hx2 + tolerance and hy1 - tolerance <= y <= hy2 + tolerance:
            return name
    return None


def rounded_rect_points(x1, y1, x2, y2, radius, steps=6):
    """圆角矩形的多边形顶点。

    Tk 的 canvas 没有圆角矩形，只能把四个角按圆弧采样成多边形；
    半径会自动夹到不超过短边的一半，所以 pill（radius=h/2）也能直接用。
    """
    radius = max(0.0, min(float(radius), (x2 - x1) / 2.0, (y2 - y1) / 2.0))
    if radius <= 0:
        return [x1, y1, x2, y1, x2, y2, x1, y2]
    points = []
    corners = (
        (x2 - radius, y1 + radius, -90.0, 0.0),
        (x2 - radius, y2 - radius, 0.0, 90.0),
        (x1 + radius, y2 - radius, 90.0, 180.0),
        (x1 + radius, y1 + radius, 180.0, 270.0),
    )
    for cx, cy, start, end in corners:
        for index in range(steps + 1):
            angle = math.radians(start + (end - start) * index / steps)
            points.append(cx + radius * math.cos(angle))
            points.append(cy + radius * math.sin(angle))
    return points


def toolbar_layout(rect, screen_w, screen_h, widths, height=TOOLBAR_HEIGHT, gap=TOOLBAR_GAP,
                   bounds=None, inset=TOOLBAR_INSET):
    """确认条的位置与三个按钮的矩形。

    widths 是三个按钮的文字宽度（Tk 量出来传进来，纯函数才好测）。
    默认贴在选区右下、下方放不下就翻到上方；上下都放不下（整屏就是选区）时，
    停进选区**右下角**、离两条边留 inset——这时 docked=True，尺寸角标要改放左上角躲开它。
    bounds 是「允许选的区域」（dsh 模式的窗口），浮条不能跑到它外面。
    """
    pad = TOOLBAR_PAD_X
    button_gap = TOOLBAR_BUTTON_GAP
    total_w = sum(widths) + pad * 2 + button_gap * (len(widths) - 1)
    total_w = min(total_w, screen_w)
    x2 = rect[2]
    x1 = x2 - total_w
    if x1 < 0:
        x1 = 0
        x2 = total_w
    docked = False
    y1 = rect[3] + gap
    if y1 + height > screen_h:
        above = rect[1] - gap - height
        if above >= 0:
            y1 = above
        else:
            # 上下都没有空地：全屏截图就是这种情形。停进选区右下角。
            docked = True
            y1 = rect[3] - inset - height
            if y1 < rect[1] + inset:
                y1 = rect[1] + inset
            x2 = rect[2] - inset
            x1 = x2 - total_w
            if x1 < inset:
                x1 = inset
                x2 = x1 + total_w
    if bounds is not None:
        if x1 < bounds[0]:
            x1 = bounds[0]
            x2 = min(bounds[2], x1 + total_w)
        if y1 < bounds[1] or y1 + height > bounds[3]:
            inner = rect[3] - height - gap
            if inner >= rect[1]:
                y1 = inner
                docked = True
    y1 = min(max(0, y1), max(0, screen_h - height))
    bar = (int(x1), int(y1), int(x2), int(y1 + height))
    buttons = {}
    cursor = x1 + pad
    inner_top = y1 + TOOLBAR_PAD_Y
    inner_bottom = y1 + height - TOOLBAR_PAD_Y
    for index, name in enumerate(("copy", "cancel", "confirm")):
        width = widths[index]
        buttons[name] = (int(cursor), int(inner_top), int(cursor + width), int(inner_bottom))
        cursor += width + button_gap
    return {"bar": bar, "buttons": buttons, "docked": docked}


def hit_test_toolbar(x, y, layout):
    """点中哪个按钮；点在条上但不在按钮里返回 'bar'，条外返回 None。"""
    if layout is None:
        return None
    for name, (bx1, by1, bx2, by2) in layout["buttons"].items():
        if bx1 <= x <= bx2 and by1 <= y <= by2:
            return name
    bx1, by1, bx2, by2 = layout["bar"]
    if bx1 <= x <= bx2 and by1 <= y <= by2:
        return "bar"
    return None


# ---------- 剪贴板（只有「复制」按钮会用到） ----------

def dib_bytes(bgra, width, height):
    """top-down BGRA → CF_DIB 需要的 BITMAPINFOHEADER + 底朝上像素。

    倒序按行切片拼装（不是逐像素循环），2K 截图也在毫秒级。
    """
    header = BITMAPINFOHEADER()
    header.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    header.biWidth = width
    header.biHeight = height
    header.biPlanes = 1
    header.biBitCount = 32
    header.biCompression = 0
    header.biSizeImage = width * height * 4
    stride = width * 4
    rows = [bytes(bgra[row * stride:(row + 1) * stride]) for row in range(height - 1, -1, -1)]
    return ctypes.string_at(ctypes.byref(header), ctypes.sizeof(header)) + b"".join(rows)


def copy_dib_to_clipboard(user32, kernel32, bgra, width, height):
    """把裁剪结果写进剪贴板（CF_DIB）。失败返回 False，不抛。"""
    payload = dib_bytes(bgra, width, height)
    if not user32.OpenClipboard(None):
        return False
    try:
        user32.EmptyClipboard()
        handle = kernel32.GlobalAlloc(0x0042, len(payload))  # GMEM_MOVEABLE | GMEM_ZEROINIT
        if not handle:
            return False
        pointer = kernel32.GlobalLock(handle)
        if not pointer:
            return False
        try:
            ctypes.memmove(pointer, payload, len(payload))
        finally:
            kernel32.GlobalUnlock(handle)
        if not user32.SetClipboardData(8, handle):  # CF_DIB
            return False
        return True
    finally:
        user32.CloseClipboard()


def clipboard_dib_size(user32, kernel32):
    """读回剪贴板里的 DIB 尺寸，自检用；没有 DIB 返回 None。"""
    if not user32.OpenClipboard(None):
        return None
    try:
        handle = user32.GetClipboardData(8)
        if not handle:
            return None
        pointer = kernel32.GlobalLock(handle)
        if not pointer:
            return None
        try:
            header = BITMAPINFOHEADER.from_address(pointer)
            return (int(header.biWidth), int(header.biHeight))
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()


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
    user32.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int
    user32.GetWindowLongW.argtypes = [wt.HWND, ctypes.c_int]
    user32.GetWindowLongW.restype = ctypes.c_long
    user32.GetShellWindow.restype = wt.HWND
    user32.GetCursorPos.argtypes = [ctypes.POINTER(wt.POINT)]
    user32.GetCursorPos.restype = wt.BOOL
    # 剪贴板：只有「复制」按钮会用到，但签名要一次声明清楚（64 位下句柄会被截断）。
    user32.OpenClipboard.argtypes = [wt.HWND]
    user32.OpenClipboard.restype = wt.BOOL
    user32.EmptyClipboard.restype = wt.BOOL
    user32.CloseClipboard.restype = wt.BOOL
    user32.SetClipboardData.argtypes = [wt.UINT, wt.HANDLE]
    user32.SetClipboardData.restype = wt.HANDLE
    user32.GetClipboardData.argtypes = [wt.UINT]
    user32.GetClipboardData.restype = wt.HANDLE
    kernel32.GlobalAlloc.argtypes = [wt.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wt.HGLOBAL
    kernel32.GlobalLock.argtypes = [wt.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wt.HGLOBAL]
    kernel32.GlobalUnlock.restype = wt.BOOL
    kernel32.GlobalSize.argtypes = [wt.HGLOBAL]
    kernel32.GlobalSize.restype = ctypes.c_size_t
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


def window_class_name(user32, hwnd):
    buffer = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buffer, 256)
    return buffer.value


def window_is_cloaked(dwmapi, hwnd):
    """DWM 屏蔽的窗口（UWP 的隐藏页、被虚拟桌面藏起来的窗口）不该被悬停选中。"""
    if dwmapi is None:
        return False
    cloaked = ctypes.c_int(0)
    try:
        if dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, ctypes.byref(cloaked),
                                        ctypes.sizeof(cloaked)) == 0:
            return cloaked.value != 0
    except Exception:  # noqa: BLE001 - 老系统没有这个属性
        return False
    return False


def collect_windows(user32, dwmapi, gx, gy, width, height, limit=64):
    """冻结帧对应的顶层窗口清单：[(hwnd, 浮层坐标矩形, 标题)]，z 序，顶层在前。

    必须在抓帧之后、显示浮层之前调用：那时光标下的窗口就是帧里的窗口，
    而且浮层自己还不存在（否则全屏浮层会挡住所有命中）。
    """
    shell_hwnd = user32.GetShellWindow()
    found = []

    def callback(hwnd, _lparam):
        if len(found) >= limit:
            return True
        if shell_hwnd and hwnd == shell_hwnd:
            return True
        if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
            return True
        if user32.GetWindowTextLengthW(hwnd) <= 0:
            return True
        if user32.GetWindowLongW(hwnd, GWL_EXSTYLE) & WS_EX_TRANSPARENT:
            return True  # 点穿窗口（悬浮 HUD 之类）不该被选中
        if window_class_name(user32, hwnd) in SHELL_WINDOW_CLASSES:
            return True
        if window_is_cloaked(dwmapi, hwnd):
            return True
        frame = window_frame(user32, dwmapi, hwnd)
        if frame is None:
            return True
        rect = intersect_rect(
            (frame[0] - gx, frame[1] - gy, frame[0] - gx + frame[2], frame[1] - gy + frame[3]),
            (0, 0, width, height))
        if rect is None:
            return True
        if (rect[2] - rect[0]) < 16 or (rect[3] - rect[1]) < 16:
            return True
        found.append((hwnd, rect, window_title(user32, hwnd)))
        return True

    try:
        user32.EnumWindows(ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)(callback), 0)
    except Exception as error:  # noqa: BLE001
        sys.stderr.write(f"EnumWindows failed: {error}\n")
    return found


def pick_window_at(windows, x, y):
    """按 z 序返回第一个包含 (x, y) 的窗口：(矩形, 标题) 或 None。

    纯函数：给一串 ((hwnd, rect, title), ...) 就能算，自检不开窗也能测。
    """
    for _hwnd, rect, title in windows:
        if rect[0] <= x < rect[2] and rect[1] <= y < rect[3]:
            return (rect, title)
    return None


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
    """全屏置顶浮层：压暗底图 + 悬停/拖拽选区 + 确认条（复制 / 取消 / 确认）。

    窗口显示之前就把冻结帧交给 set_frames()——浮层一露面就是成品画面，没有待命黑底。
    bounds 是「允许选的区域」（浮层坐标）；dsh 模式把它限死在应用窗口内，
    screen 模式不设限，并额外拿到一份窗口清单用于悬停自动框选。

    交互（双击一律不落图）：
        idle      移动鼠标 → hover；按下拖动 → dragging
        hover     停在窗口上出框；移到桌面消失；单击 = 选中该窗口进 adjust；双击同左
        dragging  松手且选区可用 → adjust；不足 8×8 → 回 idle（或单击行为）
        adjust    可拖手柄缩放、拖选区内部平移；确认/Enter 才落图
    """

    def __init__(self, root, w, h, user32, kernel32, bounds=None, windows=()):
        import tkinter as tk
        from tkinter import font as tkfont

        self.tk = tk
        self.root = root
        self.user32 = user32
        self.kernel32 = kernel32
        self.w, self.h = w, h
        self.bounds = bounds
        self.windows = list(windows)
        self.sel = None
        self.hover = None
        self.state = "idle"
        self.drag_from = None
        self.drag_kind = None
        self.drag_origin = None
        self.press_hover = None
        self.done = False
        self.cancelled = False
        self.copied = False
        self.toolbar = None
        self._hole_photo = None
        self._dim_photo = None
        self._dim_source = None
        self._escape_down = None
        self._handle_items = []
        self._toolbar_items = []
        self._toolbar_buttons = {}
        self._hovered_button = None
        # 抗锯齿浮条/角标：底图原始 BGRA 像素（用来把半透明的边缘合成到真正的背景上），
        # 以及复用同一个 canvas image 项，避免每次重画都新建图元把文字压在下面。
        self._dim_bgra = None
        self._bright_bgra = None
        self._hole_rect = None
        self._dim_w = self.w
        self._dim_h = self.h
        self._bar_photo = None
        self._bar_item = None
        self._bar_box = None
        self._pill_photo = None
        self._pill_item = None
        self._bar_font = tkfont.Font(family=FONT_BAR[0], size=FONT_BAR[1])
        self._label_widths = [self._bar_font.measure(label) for _name, label in TOOLBAR_TEXT]
        # 每个按钮：左右各 16 内边距 + 18 图标 + 9 间距 + 文字
        self._bar_widths = [TOOLBAR_BUTTON_PAD * 2 + ICON_SIZE + ICON_TEXT_GAP + label
                            for label in self._label_widths]

        self.canvas = tk.Canvas(root, width=w, height=h, highlightthickness=0, bd=0,
                                bg="black", cursor="crosshair")
        self.canvas.pack(fill="both", expand=True)
        # 图层：底图＝整屏压暗；亮块＝选区内的原色裁剪。
        self.base = self.canvas.create_image(0, 0, anchor="nw")
        self.hole = self.canvas.create_image(0, 0, anchor="nw")
        # dsh 模式：给可截范围描一圈虚线，否则深色主题下窗口和纯黑背景分不开。
        self.frame = None
        if bounds is not None:
            self.frame = self.canvas.create_rectangle(
                bounds[0], bounds[1], bounds[2], bounds[3],
                outline="#4FC3F7", width=2, dash=(6, 4))

        self.sel_box = self.canvas.create_rectangle(0, 0, 0, 0, outline="#4FC3F7", width=2)
        # 尺寸角标：深色药丸，按文字实际宽度在 draw_selection 里重建。
        self.size_bg = None
        self.size_label = self.canvas.create_text(0, 0, text="", anchor="ne", fill=COLOR_PILL_TEXT, font=FONT)
        self._pill_font = tkfont.Font(family=FONT[0], size=FONT[1])
        self._pill_box = None
        self._hide_chrome()

        self.canvas.bind("<Motion>", self.on_motion)
        self.canvas.bind("<Leave>", self.on_leave)
        self.canvas.bind("<Button-1>", self.on_press)
        self.canvas.bind("<B1-Motion>", self.on_drag)
        self.canvas.bind("<ButtonRelease-1>", self.on_release)
        # 双击＝进入确认（可调整）流程，不落图。
        self.canvas.bind("<Double-Button-1>", self.on_double)
        # 右键取消：保留（鼠标不依赖键盘焦点）。
        self.canvas.bind("<Button-3>", self.cancel)
        # Esc 取消 / Enter 确认：只绑 all（对任意控件焦点都触发，且一次事件只跑一次回调）。
        # 抢不到焦点时另由 _poll_escape 兜底。
        root.bind_all("<Escape>", self.cancel)
        root.bind_all("<Return>", self.on_enter)

    # ---- 视觉 ----

    def _hide_chrome(self):
        for item in (self.sel_box, self.size_label):
            self.canvas.itemconfigure(item, state="hidden")
        if self.size_bg is not None:
            self.canvas.delete(self.size_bg)
            self.size_bg = None
        if self._pill_item is not None:
            self.canvas.delete(self._pill_item)
            self._pill_item = None
            self._pill_photo = None
        self._pill_box = None
        self._clear_handles()
        self._clear_toolbar()

    def set_frames(self, dim_photo, bright_photo, dim_bgra=None, bright_bgra=None):
        """冻结帧就位。调用方保证：这一句之后才让窗口显示。"""
        if self.done or self.cancelled:
            return
        self._dim_photo = dim_photo
        self._dim_source = bright_photo
        if dim_bgra is not None:
            # 压暗后的整屏 BGRA：抗锯齿位图的边缘要合成到它上面，才不会有灰边。
            self._dim_bgra = dim_bgra
        if bright_bgra is not None:
            # 原色整屏：浮条/角标压在选区内时，边缘要按「亮块」而不是压暗底来合成。
            self._bright_bgra = bright_bgra
        self.canvas.itemconfigure(self.base, image=dim_photo)

    # ---- 抗锯齿绘制（Pillow） ----

    def _bg_crop(self, left, top, right, bottom):
        """从冻结帧里抠一块 RGB，作为半透明边缘的合成底色。

        挖出来的亮块是单独一层：落在亮块里的像素要取原色，否则浮条压进选区时
        边缘会带上压暗灰。
        """
        if not PIL_OK or self._dim_bgra is None:
            return None
        left, top = max(0, left), max(0, top)
        right = min(self.w, right)
        bottom = min(self.h, bottom)
        width, height = right - left, bottom - top
        if width <= 0 or height <= 0:
            return None
        stride = self._dim_w * 4
        hole = self._hole_rect
        rows = []
        for y in range(top, bottom):
            start = y * stride + left * 4
            row = self._dim_bgra[start:start + width * 4]
            if hole is not None and self._bright_bgra is not None and hole[1] <= y < hole[3]:
                x1, x2 = max(left, hole[0]), min(right, hole[2])
                if x2 > x1:
                    a, b = (x1 - left) * 4, (x2 - left) * 4
                    bright_start = y * stride + x1 * 4
                    row = row[:a] + self._bright_bgra[bright_start:bright_start + (b - a)] + row[b:]
            rows.append(row)
        return Image.frombytes("RGB", (width, height), b"".join(rows), "raw", "BGRX")

    def _aa_photo(self, box, paint):
        """把 paint(draw, s, ox, oy) 画在 s 倍画布上再缩回来，合成到底图上。"""
        left, top, right, bottom = box
        bg = self._bg_crop(left, top, right, bottom)
        if bg is None:
            return None
        width, height = right - left, bottom - top
        layer = Image.new("RGBA", (width * AA_SCALE, height * AA_SCALE), (0, 0, 0, 0))
        paint(ImageDraw.Draw(layer), AA_SCALE, left, top)
        layer = layer.resize((width, height), Image.LANCZOS)
        merged = Image.alpha_composite(bg.convert("RGBA"), layer).convert("RGB")
        return ImageTk.PhotoImage(merged, master=self.root)

    def _raise_chrome(self):
        """描边与角标永远在亮块之上，别被选区盖住。"""
        if self.frame is not None:
            self.canvas.tag_raise(self.frame)
        for item in self._handle_items:
            self.canvas.tag_raise(item)
        for item in self._toolbar_items:
            self.canvas.tag_raise(item)
        if self.size_bg is not None:
            self.canvas.tag_raise(self.size_bg)
        if self._pill_item is not None:
            self.canvas.tag_raise(self._pill_item)
        self.canvas.tag_raise(self.size_label)

    def reveal(self, rect):
        """选区内恢复原色：底图是压暗版，这里贴一块原图裁剪。"""
        if self._dim_source is None:
            return
        if rect is None:
            self.canvas.itemconfigure(self.hole, image="")
            self._hole_photo = None
            self._hole_rect = None
            return
        x1, y1, x2, y2 = rect
        x1, y1 = max(0, int(x1)), max(0, int(y1))
        x2, y2 = min(self.w, int(x2)), min(self.h, int(y2))
        if x2 - x1 < 1 or y2 - y1 < 1:
            self.canvas.itemconfigure(self.hole, image="")
            self._hole_photo = None
            self._hole_rect = None
            return
        self._hole_rect = (x1, y1, x2, y2)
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
        self._place_pill()
        self.canvas.tag_raise(self.sel_box)
        self._raise_chrome()

    def _place_pill(self):
        """尺寸角标：优先贴在选区**外面的右上角**，不压住画面内容。

        上面放不下、或确认条翻到了选区上方时，收进选区右上角——两种位置二选一，
        总有一处不打架。
        """
        if self.sel is None or not is_selectable(self.sel):
            return
        x1, y1, x2, y2 = self.sel
        layout = self.toolbar
        docked = bool(layout and layout.get("docked"))
        bar_above = layout is not None and layout["bar"][3] <= y1
        self.canvas.itemconfigure(self.size_label, text=f"{x2 - x1} × {y2 - y1}", state="normal")
        box = None
        if docked:
            # 全屏：浮条停进右下角了，角标改放**左上角**，两边离得越远越好。
            self.canvas.itemconfigure(self.size_label, anchor="nw")
            self.canvas.coords(self.size_label, min(self.w - 10, x1 + 12), min(self.h - 10, y1 + 12))
            box = self.canvas.bbox(self.size_label)
        elif not bar_above:
            # 角标底边压在选区的上边缘外侧，右端对齐选区右边缘。
            self.canvas.itemconfigure(self.size_label, anchor="se")
            self.canvas.coords(self.size_label, min(self.w - 4, x2), y1 - 7)
            box = self.canvas.bbox(self.size_label)
            if box is None or box[1] - 5 < 2:
                box = None
        if box is None:
            self.canvas.itemconfigure(self.size_label, anchor="ne")
            self.canvas.coords(self.size_label, min(self.w - 10, x2 - 10), max(6, y1 + 10))
            box = self.canvas.bbox(self.size_label)
        if box is None:
            return
        self._pill_box = (box[0] - PILL_PAD_X, box[1] - PILL_PAD_Y,
                         box[2] + PILL_PAD_X, box[3] + PILL_PAD_Y)
        self._paint_pill()

    def _paint_pill(self):
        if self._pill_box is None:
            return
        left, top, right, bottom = self._pill_box
        left, top = max(0, left), max(0, top)
        right, bottom = min(self.w, right), min(self.h, bottom)
        if right - left < 2 or bottom - top < 2:
            return
        radius = (bottom - top) / 2
        photo = None
        if PIL_OK:
            photo = self._aa_photo((left, top, right, bottom), lambda d, s, ox, oy: d.rounded_rectangle(
                [(left - ox) * s, (top - oy) * s, (right - ox) * s, (bottom - oy) * s],
                radius=radius * s, fill=COLOR_PILL_BG))
        if photo is not None:
            self._pill_photo = photo
            if self._pill_item is None:
                self._pill_item = self.canvas.create_image(left, top, anchor="nw", image=photo)
            else:
                self.canvas.itemconfigure(self._pill_item, image=photo)
                self.canvas.coords(self._pill_item, left, top)
            if self.size_bg is not None:
                self.canvas.delete(self.size_bg)
                self.size_bg = None
        elif self.size_bg is None:
            self.size_bg = self.canvas.create_polygon(
                rounded_rect_points(left, top, right, bottom, radius),
                fill=COLOR_PILL_BG, outline="")
        else:
            self.canvas.coords(self.size_bg,
                               *rounded_rect_points(left, top, right, bottom, radius))
        if self._pill_item is not None:
            self.canvas.tag_raise(self._pill_item)
        self.canvas.tag_raise(self.size_label)

    def _clear_handles(self):
        for item in self._handle_items:
            self.canvas.delete(item)
        self._handle_items = []

    def _show_handles(self):
        self._clear_handles()
        for _name, rect in handle_rects(self.sel):
            item = self.canvas.create_oval(
                rect[0], rect[1], rect[2], rect[3],
                outline=COLOR_HANDLE, fill=COLOR_HANDLE_FILL, width=2)
            self._handle_items.append(item)
        self._raise_chrome()

    def _clear_toolbar(self):
        for item in self._toolbar_items:
            self.canvas.delete(item)
        self._toolbar_items = []
        self._toolbar_buttons = {}
        self.toolbar = None
        self._hovered_button = None
        self._bar_photo = None
        self._bar_item = None
        self._bar_box = None

    def _round_rect(self, rect, radius, **options):
        item = self.canvas.create_polygon(
            rounded_rect_points(rect[0], rect[1], rect[2], rect[3], radius), **options)
        self._toolbar_items.append(item)
        return item

    def _draw_icon(self, name, left, center_y, color):
        """三条细线图标，全部用 canvas 图元画——比字形干净，也不依赖字体里有没有符号。

        复制＝两张错开的圆角框；取消＝一个 ×；确认＝一个对勾。
        """
        size = ICON_SIZE
        top = center_y - size // 2
        width = 1.7
        items = []
        if name == "copy":
            # 后一张框先画（只有描边），前一张框填白把它盖住一截——就是常见的「两张纸」。
            items.append(self.canvas.create_polygon(
                rounded_rect_points(left + size * 0.42, top + 1,
                                    left + size - 1, top + size - 5, 3),
                fill="", outline=color, width=width))
            items.append(self.canvas.create_polygon(
                rounded_rect_points(left + 1, top + size * 0.28,
                                    left + size * 0.58 + 1, top + size - 1, 3),
                fill=COLOR_BAR_BG, outline=color, width=width))
        elif name == "cancel":
            items.append(self.canvas.create_line(
                left + 3, top + 3, left + size - 3, top + size - 3,
                fill=color, width=width, capstyle="round"))
            items.append(self.canvas.create_line(
                left + size - 3, top + 3, left + 3, top + size - 3,
                fill=color, width=width, capstyle="round"))
        else:
            items.append(self.canvas.create_line(
                left + 2.5, top + size * 0.55, left + size * 0.42, top + size - 4,
                left + size - 2, top + 3,
                fill=color, width=width + 0.5, capstyle="round", joinstyle="round"))
        for item in items:
            self.canvas.itemconfigure(item, tags=("toolbar-icon",))
        return items

    def _paint_icon(self, draw, s, ox, oy, name, left, center_y, hovered=None):
        """把图标直接画进超采样层：线宽也跟着 s 放大，缩回来才是干净的圆角。"""
        size = ICON_SIZE
        top = center_y - size / 2
        width = max(1, round(1.7 * s))

        def px(v):
            return (left + v - ox) * s

        def py(v):
            return (top + v - oy) * s

        if name == "copy":
            draw.rounded_rectangle([px(size * 0.42), py(1), px(size - 1), py(size - 5)],
                                   radius=3 * s, outline=COLOR_BAR_TEXT, width=width)
            front = COLOR_BAR_HOVER if hovered == "copy" else COLOR_BAR_BG
            draw.rounded_rectangle([px(1), py(size * 0.28), px(size * 0.58 + 1), py(size - 1)],
                                   radius=3 * s, fill=front, outline=COLOR_BAR_TEXT, width=width)
        elif name == "cancel":
            draw.line([px(3), py(3), px(size - 3), py(size - 3)], fill=COLOR_BAR_TEXT, width=width)
            draw.line([px(size - 3), py(3), px(3), py(size - 3)], fill=COLOR_BAR_TEXT, width=width)
        else:
            draw.line([px(2.5), py(size * 0.55), px(size * 0.42), py(size - 4), px(size - 2), py(3)],
                      fill=COLOR_BAR_TEXT, width=width, joint="curve")

    def _paint_bar(self, hovered):
        """把浮条的底、投影、悬停底和图标画成一张抗锯齿位图；文字仍由 Tk 画（更清晰）。"""
        layout = self.toolbar
        if not PIL_OK or layout is None or self._bar_box is None:
            return
        left, top, right, bottom = self._bar_box
        x1, y1, x2, y2 = layout["bar"]

        def paint(draw, s, ox, oy):
            draw.rounded_rectangle(
                [(x1 - 1 - ox) * s, (y1 + 2 - oy) * s, (x2 + 1 - ox) * s, (y2 + 4 - oy) * s],
                radius=(TOOLBAR_RADIUS + 1) * s, fill=COLOR_BAR_SHADOW)
            draw.rounded_rectangle(
                [(x1 - ox) * s, (y1 - oy) * s, (x2 - ox) * s, (y2 - oy) * s],
                radius=TOOLBAR_RADIUS * s, fill=COLOR_BAR_BG,
                outline=COLOR_BAR_BORDER, width=max(1, s))
            if hovered is not None:
                rect = layout["buttons"][hovered]
                draw.rounded_rectangle(
                    [(rect[0] - 6 - ox) * s, (rect[1] - 4 - oy) * s,
                     (rect[2] + 6 - ox) * s, (rect[3] + 4 - oy) * s],
                    radius=10 * s, fill=COLOR_BAR_HOVER)
            for name, _label in TOOLBAR_TEXT:
                rect = layout["buttons"][name]
                self._paint_icon(draw, s, ox, oy, name, rect[0] + TOOLBAR_BUTTON_PAD,
                                 (rect[1] + rect[3]) / 2, hovered)

        photo = self._aa_photo(self._bar_box, paint)
        if photo is None:
            return
        self._bar_photo = photo
        if self._bar_item is None:
            self._bar_item = self.canvas.create_image(left, top, anchor="nw", image=photo)
            self._toolbar_items.insert(0, self._bar_item)
        else:
            self.canvas.itemconfigure(self._bar_item, image=photo)
            self.canvas.coords(self._bar_item, left, top)

    def _draw_toolbar(self):
        self._clear_toolbar()
        if self.sel is None:
            return
        layout = toolbar_layout(self.sel, self.w, self.h, self._bar_widths, bounds=self.bounds)
        self.toolbar = layout
        x1, y1, x2, y2 = layout["bar"]
        aa = PIL_OK and self._dim_bgra is not None
        if aa:
            # 位图比浮条本体四周多留几像素：投影要往下溢 4 px，抗锯齿边缘也要一点余量。
            self._bar_box = (max(0, int(x1) - 4), max(0, int(y1) - 2),
                             min(self.w, int(x2) + 5), min(self.h, int(y2) + 7))
            self._paint_bar(None)
        else:
            # 没有 Pillow：退回 Tk 图元（功能一样，圆角是阶梯状）。
            shadow = self.canvas.create_polygon(
                rounded_rect_points(x1 - 1, y1 + 2, x2 + 1, y2 + 4, TOOLBAR_RADIUS + 1),
                fill=COLOR_BAR_SHADOW, outline="")
            self._toolbar_items.append(shadow)
            self._round_rect((x1, y1, x2, y2), TOOLBAR_RADIUS,
                             fill=COLOR_BAR_BG, outline=COLOR_BAR_BORDER, width=1)
        for index, (name, label) in enumerate(TOOLBAR_TEXT):
            rect = layout["buttons"][name]
            bg = None
            icons = []
            if not aa:
                # 悬停底比点击区大一圈：按钮本身不留内边距（浮条才窄），高亮才有呼吸。
                bg = self._round_rect(
                    (rect[0] - 6, rect[1] - 4, rect[2] + 6, rect[3] + 4), 10,
                    fill=COLOR_BAR_BG, outline="")
            center_y = (rect[1] + rect[3]) // 2
            icon_left = rect[0] + TOOLBAR_BUTTON_PAD
            if not aa:
                icons = self._draw_icon(name, icon_left, center_y, COLOR_BAR_TEXT)
                self._toolbar_items.extend(icons)
            text = self.canvas.create_text(
                icon_left + ICON_SIZE + ICON_TEXT_GAP, center_y, text=label,
                anchor="w", fill=COLOR_BAR_TEXT, font=FONT_BAR)
            self._toolbar_items.append(text)
            self._toolbar_buttons[name] = (bg, icons, text)
        # 浮条翻到选区上方时，角标要让位（收进选区），所以布局定下来后再摆一次。
        self._place_pill()
        self._raise_chrome()

    def _set_toolbar_hover(self, name):
        if name == self._hovered_button:
            return
        self._hovered_button = name
        if self._bar_item is not None and PIL_OK:
            # 抗锯齿版：整张重画（悬停底和「复制」前面那张实底都在位图里）。
            self._paint_bar(name)
            return
        for button_name, (item, icons, _text) in self._toolbar_buttons.items():
            fill = COLOR_BAR_HOVER if button_name == name else COLOR_BAR_BG
            if item is not None:
                self.canvas.itemconfigure(item, fill=fill)
            # 「复制」前面那张框是实底（用来盖住后面那张的线），底色得跟着走。
            if button_name == "copy" and len(icons) > 1:
                self.canvas.itemconfigure(icons[1], fill=fill)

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

    def clamp(self, rect):
        """把选区夹进允许范围（dsh 模式下就是窗口矩形）。"""
        if rect is None:
            return None
        if self.bounds is None:
            return rect
        return intersect_rect(rect, self.bounds)

    @staticmethod
    def _inside(rect, x, y):
        return rect is not None and rect[0] <= x < rect[2] and rect[1] <= y < rect[3]

    def on_motion(self, event):
        if self.done or self.cancelled:
            return
        x, y = event.x, event.y
        if self.state == "adjust":
            name = hit_test_toolbar(x, y, self.toolbar)
            self._set_toolbar_hover(name if name in ("copy", "cancel", "confirm") else None)
            if name in ("copy", "cancel", "confirm"):
                self.canvas.configure(cursor="hand2")
                return
            handle = pick_handle(x, y, self.sel)
            if handle is not None:
                self.canvas.configure(cursor=HANDLE_CURSORS.get(handle, "sizing"))
            elif self._inside(self.sel, x, y):
                self.canvas.configure(cursor="fleur")
            else:
                self.canvas.configure(cursor="crosshair")
            return
        if self.drag_from is not None:
            return
        if self.bounds is not None or not self.windows:
            return
        hit = pick_window_at(self.windows, x, y)
        if hit is None:
            if self.state == "hover":
                self._clear_hover()
            return
        rect, _title = hit
        if self.state == "hover" and self.hover is not None and self.hover[0] == rect:
            return
        self.hover = hit
        self.state = "hover"
        self.sel = rect
        self.reveal(rect)
        self.draw_selection(rect)

    def on_leave(self, _event):
        if self.state == "hover" and self.drag_from is None:
            self._clear_hover()

    def _clear_hover(self):
        self.hover = None
        self.state = "idle"
        self.sel = None
        self.reveal(None)
        self._hide_chrome()

    def on_press(self, event):
        if self.done or self.cancelled:
            return
        x, y = event.x, event.y
        if self.state == "adjust":
            name = hit_test_toolbar(x, y, self.toolbar)
            if name in ("copy", "cancel", "confirm"):
                self._activate(name)
                return
            if name == "bar":
                return
            handle = pick_handle(x, y, self.sel)
            if handle is not None:
                self.drag_kind = handle
                self.drag_origin = (x, y, self.sel)
                return
            if self._inside(self.sel, x, y):
                self.drag_kind = "move"
                self.drag_origin = (x, y, self.sel)
                return

        # 开始一次新的拖拽：悬停状态先记住它，松手时若没拖动就当「单击选中」。
        self.press_hover = self.hover
        self.state = "dragging"
        self.drag_kind = None
        self.drag_origin = None
        self.hover = None
        self._clear_toolbar()
        self._clear_handles()
        if self.bounds is not None:
            x = min(max(x, self.bounds[0]), self.bounds[2] - 1)
            y = min(max(y, self.bounds[1]), self.bounds[3] - 1)
        self.drag_from = (x, y)
        self.sel = None
        self.reveal(None)
        self._hide_chrome()

    def on_drag(self, event):
        if self.done or self.cancelled:
            return
        if self.state == "dragging" and self.drag_from is not None:
            self.sel = self.clamp(norm_rect(self.drag_from[0], self.drag_from[1], event.x, event.y))
            self.reveal(self.sel)
            if self.sel is None:
                self._hide_chrome()
                return
            self.draw_selection(self.sel)
            return
        if self.state == "adjust" and self.drag_kind is not None and self.drag_origin is not None:
            x0, y0, origin = self.drag_origin
            area = self.bounds if self.bounds is not None else (0, 0, self.w, self.h)
            if self.drag_kind == "move":
                self.sel = move_selection(origin, event.x - x0, event.y - y0, area)
            else:
                self.sel = resize_selection(origin, self.drag_kind, event.x, event.y, area)
            self.reveal(self.sel)
            self.draw_selection(self.sel)
            self._show_handles()
            self._draw_toolbar()
            return

    def on_release(self, event):
        if self.done or self.cancelled:
            return
        if self.state == "dragging":
            self.drag_from = None
            rect = self.clamp(self.sel)
            if is_selectable(rect):
                self._enter_adjust(rect)
            elif self.press_hover is not None:
                # 单击（没有拖动）＝选中悬停的那个窗口
                self._enter_adjust(self.press_hover[0])
            else:
                self._clear_hover()
            self.press_hover = None
            return
        if self.state == "adjust":
            self.drag_kind = None
            self.drag_origin = None
            if not is_selectable(self.sel):
                self._clear_hover()

    def on_double(self, _event):
        """双击只进确认流程，不落图。"""
        if self.done or self.cancelled or self.state == "adjust":
            return
        if self.hover is not None:
            self._enter_adjust(self.hover[0])
            return
        if self.bounds is not None:
            self._enter_adjust(self.bounds)

    def on_enter(self, _event=None):
        if self.state == "adjust":
            self.confirm()

    def _enter_adjust(self, rect):
        if not is_selectable(rect):
            return
        self.state = "adjust"
        self.sel = rect
        self.hover = None
        self.press_hover = None
        self.reveal(rect)
        self.draw_selection(rect)
        self._show_handles()
        self._draw_toolbar()
        self.canvas.configure(cursor="fleur")

    def _activate(self, name):
        if name == "confirm":
            self.confirm()
        elif name == "cancel":
            self.cancel()
        elif name == "copy":
            self.copy()

    def confirm(self, *_event):
        if self.done or self.cancelled:
            return
        if not is_selectable(self.sel):
            return
        self.done = True
        self.root.destroy()

    def copy(self, *_event):
        """复制选区并收场：不落图，由 main() 写剪贴板。"""
        if self.done or self.cancelled:
            return
        if not is_selectable(self.sel):
            return
        self.done = True
        self.copied = True
        self.root.destroy()

    def cancel(self, *_event):
        # Esc 绑定与轮询可能同时打进来，只认第一次。
        if self.done or self.cancelled:
            return
        self.cancelled = True
        self.root.destroy()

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

    # ---- 悬停命中：按 z 序取第一个包含该点的窗口 ----
    windows = [
        (11, (100, 100, 300, 300), "top"),
        (22, (0, 0, 500, 500), "behind"),
    ]
    assert pick_window_at(windows, 150, 150) == ((100, 100, 300, 300), "top")
    assert pick_window_at(windows, 350, 350) == ((0, 0, 500, 500), "behind")
    assert pick_window_at(windows, 600, 600) is None
    assert pick_window_at([], 0, 0) is None
    assert pick_window_at([(1, (10, 10, 20, 20), "x")], 10, 10) == ((10, 10, 20, 20), "x")
    assert pick_window_at([(1, (10, 10, 20, 20), "x")], 20, 20) is None, "右下角是开区间"

    # ---- 确认条：位置、翻转、按钮命中 ----
    widths = [60, 60, 60]
    layout = toolbar_layout((400, 300, 800, 600), 1200, 900, widths)
    assert layout["bar"][3] - layout["bar"][1] == TOOLBAR_HEIGHT
    assert layout["bar"][1] >= 600, "默认在选区下方"
    assert layout["bar"][2] == 800, "右对齐选区右边缘"
    copy_rect = layout["buttons"]["copy"]
    confirm_rect = layout["buttons"]["confirm"]
    assert hit_test_toolbar((copy_rect[0] + copy_rect[2]) // 2,
                            (copy_rect[1] + copy_rect[3]) // 2, layout) == "copy"
    assert hit_test_toolbar((confirm_rect[0] + confirm_rect[2]) // 2,
                            (confirm_rect[1] + confirm_rect[3]) // 2, layout) == "confirm"
    assert hit_test_toolbar(0, 0, layout) is None
    assert hit_test_toolbar(layout["bar"][0] + 1, layout["bar"][1] + 1, layout) == "bar"

    near_bottom = toolbar_layout((400, 800, 800, 895), 1200, 900, widths)
    assert near_bottom["bar"][3] <= 800, "下方放不下时翻到选区上方"
    edge = toolbar_layout((1150, 300, 1190, 320), 1200, 900, widths)
    assert edge["bar"][0] >= 0 and edge["bar"][2] <= 1200, "整体夹在屏幕内"

    # 整屏就是选区（上下都没空地）：停进右下角，离右边和下边各留 TOOLBAR_INSET。
    full = toolbar_layout((0, 0, 1200, 900), 1200, 900, widths)
    assert full["docked"] is True, "整屏时浮条要停进右下角"
    assert full["bar"][2] == 1200 - TOOLBAR_INSET, full["bar"]
    assert full["bar"][3] == 900 - TOOLBAR_INSET, full["bar"]
    assert hit_test_toolbar(full["bar"][0] + 1, full["bar"][1] + 1, full) == "bar"

    # ---- 圆角：采样点落在框内、半径为 0 时退化成直角 ----
    points = rounded_rect_points(0, 0, 100, 40, 10)
    assert len(points) % 2 == 0
    xs, ys = points[0::2], points[1::2]
    assert min(xs) >= 0 and max(xs) <= 100, (min(xs), max(xs))
    assert min(ys) >= 0 and max(ys) <= 40, (min(ys), max(ys))
    assert len(rounded_rect_points(0, 0, 100, 40, 0)) == 8, "半径 0 退化成矩形"
    assert len(rounded_rect_points(0, 0, 100, 40, 999)) > 8, "过大的半径被夹住"

    # ---- 允许区域：dsh 模式整窗选中时，浮条不能跑到窗口外 ----
    window = (100, 100, 900, 700)
    inside = toolbar_layout(window, 1200, 900, widths, bounds=window)
    assert inside["bar"][1] >= window[1] and inside["bar"][3] <= window[3], inside["bar"]
    assert inside["bar"][0] >= window[0] and inside["bar"][2] <= window[2], inside["bar"]

    # ---- 手柄与缩放/平移 ----
    rect = (100, 100, 300, 300)
    assert len(handle_rects(rect)) == 8
    assert pick_handle(100, 100, rect) == "nw"
    assert pick_handle(300, 300, rect) == "se"
    assert pick_handle(200, 100, rect) == "n", "上边中点命中 n"
    assert pick_handle(500, 500, rect) is None
    assert resize_selection(rect, "e", 400, 0) == (100, 100, 400, 300)
    assert resize_selection(rect, "se", 400, 500) == (100, 100, 400, 500)
    assert resize_selection(rect, "w", 150, 0) == (150, 100, 300, 300)
    tiny = resize_selection(rect, "e", 101, 0)
    assert tiny[2] - tiny[0] >= MIN_SELECT, "缩放不会小于最小尺寸"
    assert resize_selection(rect, "nw", 500, 500) == (292, 292, 300, 300), "反向拖被挡住、不翻转"
    assert move_selection(rect, 50, 60) == (150, 160, 350, 360)
    assert move_selection(rect, -500, 0, (0, 0, 1000, 1000)) == (0, 100, 200, 300), "平移不越界"
    assert move_selection(rect, 5000, 0, (0, 0, 320, 400)) == (120, 100, 320, 300)
    assert clamp_rect((0, 0, 50, 50), (10, 10, 100, 100)) == (10, 10, 60, 60)

    # ---- 剪贴板 DIB 头 ----
    dib = dib_bytes(bytes([1, 2, 3, 255] * 4), 2, 2)
    assert len(dib) == ctypes.sizeof(BITMAPINFOHEADER) + 16
    header = BITMAPINFOHEADER.from_buffer_copy(dib[:ctypes.sizeof(BITMAPINFOHEADER)])
    assert (header.biWidth, header.biHeight) == (2, 2)
    assert header.biBitCount == 32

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
    if "--selftest-copied" in sys.argv:
        # 只验证「复制」这条退出码协议，不碰剪贴板。
        raise SystemExit(EXIT_COPIED)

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

    if "--selftest-hover" in sys.argv:
        # 不开窗：打印悬停候选与几个命中结果，用来在真实桌面上核对清单。
        candidates = collect_windows(user32, dwmapi, gx, gy, vw, vh)
        print(f"windows={len(candidates)}")
        for hwnd, rect, title in candidates:
            print(f"  hwnd={hwnd} rect={rect} title={title!r}")
        for label, (px, py) in (("desktop", (gx + vw - 2, gy + vh - 2)),):
            hit = pick_window_at(candidates, px - gx, py - gy)
            print(f"pick {label} ({px},{py}) -> {hit!r}")
        return

    if "--selftest-copy" in sys.argv:
        # 真实写一次剪贴板再读回（会覆盖当前剪贴板内容）。
        sample = bytes([10, 20, 30, 255] * 16)  # 4x4 纯色
        ok = copy_dib_to_clipboard(user32, kernel32, sample, 4, 4)
        size = clipboard_dib_size(user32, kernel32)
        sys.stderr.write(f"copy={ok} size={size}\n")
        raise SystemExit(0 if ok and size == (4, 4) else 8)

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
    overlay = ScreenshotOverlay(root, vw, vh, user32, kernel32, bounds=bounds)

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
            # 悬停候选必须在「抓到帧之后、浮层显示之前」采集：
            # 这时的窗口就是画面里的窗口，而浮层自己还没出现（否则会挡住所有命中）。
            overlay.windows = collect_windows(user32, dwmapi, gx, gy, vw, vh)

        # 先把冻结帧编码好、交给浮层，**之后**才显示窗口：浮层一露面就是成品画面，
        # 中间那 0.2~0.35 s 屏幕上是桌面（DSH 已收起），不会闪窗口、也不会黑屏。
        bright = base64.b64encode(png_from_bgra(raw, vw, vh, level=1))
        dim_raw = raw.translate(dim_table())
        dimmed = base64.b64encode(png_from_bgra(dim_raw, vw, vh, level=1))
        overlay.set_frames(tk.PhotoImage(data=dimmed), tk.PhotoImage(data=bright), dim_raw, raw)

        root.deiconify()
        root.attributes("-topmost", True)
        root.lift()
        pump(root)
        overlay.claim_keyboard()

        if "--selftest-ui" in sys.argv:
            def scripted():
                area = overlay.bounds if overlay.bounds is not None else (300, 200, 900, 600)
                overlay._enter_adjust(area)
                start = overlay.sel
                # 模拟拖右下角手柄放大，再点「确认」——覆盖缩放 + 落图整条链路。
                overlay.drag_kind = "se"
                overlay.drag_origin = (start[0], start[1], start)

                class _Event:
                    x = start[2] + 40
                    y = start[3] + 30

                overlay.on_drag(_Event())
                overlay.drag_kind = None
                sys.stderr.write(f"adjust sel={overlay.sel} state={overlay.state}\n")
                root.after(200, overlay.confirm)

            root.after(500, scripted)

        if "--selftest-hover-ui" in sys.argv:
            def scripted_hover():
                # 用合成事件走一遍悬停绑定：清单非空时必须命中一个窗口并进入 hover。
                point = None
                if overlay.windows:
                    _hwnd, rect, _title = overlay.windows[0]
                    point = ((rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2)
                else:
                    point = (10, 10)

                class _Motion:
                    x, y = point

                overlay.on_motion(_Motion())
                overlay.hover_check_ok = (
                    (not overlay.windows and overlay.state == "idle")
                    or (bool(overlay.windows) and overlay.state == "hover" and overlay.sel is not None)
                )
                sys.stderr.write(
                    f"after-hover state={overlay.state} sel={overlay.sel} "
                    f"windows={len(overlay.windows)} ok={overlay.hover_check_ok}\n")
                overlay.cancel()

            root.after(500, scripted_hover)

        if "--selftest-ui-double" in sys.argv:
            def scripted_double():
                area = overlay.bounds if overlay.bounds is not None else (300, 200, 900, 600)
                overlay.hover = (area, "selftest")
                overlay.state = "hover"
                overlay.sel = area
                overlay.reveal(area)
                overlay.draw_selection(area)
                overlay.on_double(None)
                overlay.double_check_ok = overlay.state == "adjust" and not overlay.done
                sys.stderr.write(
                    f"after-double state={overlay.state} done={overlay.done} "
                    f"ok={overlay.double_check_ok}\n")
                overlay.cancel()

            root.after(500, scripted_double)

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
                area = overlay.bounds if overlay.bounds is not None else (300, 200, 900, 600)
                overlay._enter_adjust(area)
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

    if "--selftest-ui-double" in sys.argv and getattr(overlay, "double_check_ok", True) is False:
        sys.stderr.write("selftest-ui-double: 双击后不应落图\n")
        raise SystemExit(9)

    if "--selftest-hover-ui" in sys.argv and getattr(overlay, "hover_check_ok", True) is False:
        sys.stderr.write("selftest-hover-ui: 悬停没有进入可调整前的 hover 态\n")
        raise SystemExit(9)

    if overlay.copied:
        # 「复制」：把当前选区写进剪贴板，然后以退出码 7 收场（不落图）。
        cropped, cw, ch = crop_bgra(raw, vw, vh, overlay.sel)
        if cw <= 0 or ch <= 0:
            raise SystemExit(2)
        if copy_dib_to_clipboard(user32, kernel32, cropped, cw, ch):
            sys.stderr.write(f"copied {cw}x{ch}\n")
            raise SystemExit(EXIT_COPIED)
        sys.stderr.write("clipboard write failed\n")
        raise SystemExit(3)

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
