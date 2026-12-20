# -*- coding: utf-8 -*-
"""护送录制器 v4 —— 像路线录制器一样：下拉列表选地图 → 录制/回放对应路线
地图自动识别不做在本工具里（以后集成到 dnaga 项目时才做），
但录制时仍会默默保存画面特征+距离条带，供以后识别用。
录制：Raw Input 记录鼠标原始位移(dx/dy)/左右中键/滚轮，低级键盘钩子记录按键
回放：按时间戳 1:1 复现（鼠标 mouse_event / 键盘 SendInput）
"""
import base64
import ctypes
import glob
import json
import os
import queue
import sys
import threading
import time
from ctypes import wintypes

import tkinter as tk
from tkinter import filedialog, scrolledtext, ttk

import cv2
import mss
import numpy as np
import win32api
import win32gui
import win32process

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

# ---------------- 常量 ----------------
WM_INPUT = 0x00FF
RIDEV_INPUTSINK = 0x00000100
RID_INPUT = 0x10000003
RIM_TYPEMOUSE = 0
MOUSE_MOVE_ABSOLUTE = 0x02

WH_KEYBOARD_LL = 13
WM_KEYDOWN, WM_KEYUP = 0x0100, 0x0101
WM_SYSKEYDOWN, WM_SYSKEYUP = 0x0104, 0x0105
LLKHF_EXTENDED = 0x01

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_SCANCODE = 0x0008
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP = 0x0002, 0x0004
MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP = 0x0008, 0x0010
MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP = 0x0020, 0x0040
MOUSEEVENTF_WHEEL = 0x0800

VK_F8 = 0x77   # 开始/停止录制
VK_F9 = 0x78   # 紧急停止

# ---------------- Raw Input 结构体 ----------------
class RAWINPUTDEVICE(ctypes.Structure):
    _fields_ = [("usUsagePage", ctypes.c_ushort), ("usUsage", ctypes.c_ushort),
                ("dwFlags", ctypes.c_ulong), ("hwndTarget", wintypes.HWND)]

class RAWINPUTHEADER(ctypes.Structure):
    _fields_ = [("dwType", ctypes.c_ulong), ("dwSize", ctypes.c_ulong),
                ("hDevice", wintypes.HANDLE), ("wParam", wintypes.WPARAM)]

class RAWMOUSE(ctypes.Structure):
    class _U(ctypes.Union):
        _fields_ = [("ulButtons", ctypes.c_ulong),
                    ("usButtonFlags", ctypes.c_ushort),
                    ("usButtonData", ctypes.c_ushort)]
    _anonymous_ = ("u",)
    _fields_ = [("usFlags", ctypes.c_ushort), ("u", _U),
                ("ulRawButtons", ctypes.c_ulong),
                ("lLastX", ctypes.c_long), ("lLastY", ctypes.c_long),
                ("ulExtraInformation", ctypes.c_ulong)]

class RAWINPUT(ctypes.Structure):
    class _D(ctypes.Union):
        _fields_ = [("mouse", RAWMOUSE)]
    _fields_ = [("header", RAWINPUTHEADER), ("data", _D)]

class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("vkCode", wintypes.DWORD), ("scanCode", wintypes.DWORD),
                ("flags", wintypes.DWORD), ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.c_void_p)]

# ---------------- SendInput ----------------
PUL = ctypes.POINTER(ctypes.c_ulong)

class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", ctypes.c_ushort), ("wScan", ctypes.c_ushort),
                ("dwFlags", ctypes.c_ulong), ("time", ctypes.c_ulong),
                ("dwExtraInfo", PUL)]

class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", ctypes.c_long), ("dy", ctypes.c_long),
                ("mouseData", ctypes.c_ulong), ("dwFlags", ctypes.c_ulong),
                ("time", ctypes.c_ulong), ("dwExtraInfo", PUL)]

class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", ctypes.c_ulong), ("wParamL", ctypes.c_ushort),
                ("wParamH", ctypes.c_ushort)]

class _INPUTUNION(ctypes.Union):
    _fields_ = [("ki", KEYBDINPUT), ("mi", MOUSEINPUT), ("hi", HARDWAREINPUT)]

class INPUT(ctypes.Structure):
    _anonymous_ = ("i",)
    _fields_ = [("type", ctypes.c_ulong), ("i", _INPUTUNION)]

def send_key(scan, ext, down):
    flags = KEYEVENTF_SCANCODE
    if ext:
        flags |= KEYEVENTF_EXTENDEDKEY
    if not down:
        flags |= KEYEVENTF_KEYUP
    ii = INPUT(type=1)
    ii.ki = KEYBDINPUT(0, scan, flags, 0, None)
    user32.SendInput(1, ctypes.byref(ii), ctypes.sizeof(INPUT))

def send_mouse_move(dx, dy):
    # 本机实测 SendInput 鼠标注入无效（光标不动且不进 Raw Input 流），改用 mouse_event
    user32.mouse_event(MOUSEEVENTF_MOVE, dx, dy, 0, 0)

def send_mouse_button(which, down):
    flag = {("left", True): MOUSEEVENTF_LEFTDOWN, ("left", False): MOUSEEVENTF_LEFTUP,
            ("right", True): MOUSEEVENTF_RIGHTDOWN, ("right", False): MOUSEEVENTF_RIGHTUP,
            ("middle", True): MOUSEEVENTF_MIDDLEDOWN, ("middle", False): MOUSEEVENTF_MIDDLEUP}[(which, down)]
    user32.mouse_event(flag, 0, 0, 0, 0)

def send_wheel(delta):
    user32.mouse_event(MOUSEEVENTF_WHEEL, 0, 0, delta & 0xFFFFFFFF, 0)

# ---------------- 全局状态 ----------------
LOCK = threading.Lock()
actions = []            # 录制的动作 [{"t":ms,"type":...}]
RECORDING = False
REPLAYING = False
STOP_REQ = False        # 紧急停止
T0 = 0.0
MAP_FEATURE = None      # 当前录制的地图特征
MAP_NAME = ""           # 当前录制的地图名称
LOG_Q = queue.Queue()

# --- 回放质量保障 ---
CP_INTERVAL = 2000      # 录制时 checkpoint 截帧间隔（毫秒）
CP_THRESHOLD = 0.65     # 回放中 checkpoint 画面比对失配阈值
CP_HARD_FAIL = 0.45     # 严重失联线：低于它才硬中止；0.45~0.65 软通过继续放
CP_SOFT_MAX = 3         # 软通过累计上限：连续偏离轨迹这么多次说明真跑丢了

REPLAY_SENS = 1.0       # 回放鼠标灵敏度倍率（GUI 旋钮，>1 放大位移 / <1 缩小）
GUI_ROOT = None         # Tk 根窗口，只在主线程碰
APP = None              # App 实例；工作线程不直接摸控件，改投 UI_Q
UI_Q = queue.Queue()    # 工作线程 → GUI 的回调队列（poll_log 里消费）

def log(msg):
    LOG_Q.put(msg)
    try:                                  # 同时落盘，便于诊断
        with open(os.path.join(get_base_dir(), "recorder_debug.log"),
                  "a", encoding="utf-8") as f:
            f.write(time.strftime("[%H:%M:%S] ") + msg + "\n")
    except Exception:
        pass

def now_ms():
    return int((time.perf_counter() - T0) * 1000)

def add_action(a):
    if not RECORDING:
        return
    with LOCK:
        # 合并 3ms 内的连续位移，控制文件体积
        if a["type"] == "move" and actions and actions[-1]["type"] == "move" \
                and a["t"] - actions[-1]["t"] < 3:
            actions[-1]["dx"] += a["dx"]
            actions[-1]["dy"] += a["dy"]
            actions[-1]["t"] = a["t"]
            return
        actions.append(a)

def find_game_window():
    my_pid = kernel32.GetCurrentProcessId()
    res = []
    def cb(h, _):
        if not win32gui.IsWindowVisible(h):
            return
        title = win32gui.GetWindowText(h).strip()
        if "二重螺旋" not in title or "录制" in title:
            return
        _, pid = win32process.GetWindowThreadProcessId(h)
        if pid == my_pid:
            return
        try:
            l, t, r, b = win32gui.GetWindowRect(h)
            if (r - l) < 100 or (b - t) < 100:
                return
        except Exception:
            return
        res.append((h, title))
    win32gui.EnumWindows(cb, None)
    return res[0][0] if res else None

# ---------------- 地图特征（截图识别） ----------------
FEAT_W, FEAT_H = 320, 180

def get_game_client_rect():
    """返回游戏窗口客户区的屏幕坐标 (left, top, width, height)"""
    game = find_game_window()
    if not game:
        return None
    try:
        rect = wintypes.RECT()
        if not user32.GetClientRect(game, ctypes.byref(rect)):
            return None
        pt = wintypes.POINT(0, 0)
        user32.ClientToScreen(game, ctypes.byref(pt))
        return (pt.x, pt.y, rect.right - rect.left, rect.bottom - rect.top)
    except Exception:
        return None

def feature_to_img(feat_b64):
    buf = np.frombuffer(base64.b64decode(feat_b64), np.uint8)
    img = cv2.imdecode(buf, cv2.IMREAD_GRAYSCALE)
    return cv2.GaussianBlur(img, (3, 3), 0)      # 降噪，提升对微小偏移的鲁棒性

def match_score(feat_b64, current_small):
    """归一化相关系数：1=几乎一样，0=无关，负=相反（dnaga 集成时用）"""
    feat = feature_to_img(feat_b64)
    if feat.shape != current_small.shape:
        feat = cv2.resize(feat, (current_small.shape[1], current_small.shape[0]))
    cur = cv2.GaussianBlur(current_small, (3, 3), 0)
    return float(cv2.matchTemplate(cur, feat, cv2.TM_CCOEFF_NORMED)[0][0])

# ---------------- 护送距离条带识别（黄标下方 NNN米） ----------------
STRIP_FEAT_W, STRIP_FEAT_H = 56, 24

def find_distance_marker(img_bgr):
    """在客户区截图里找黄色菱形护送标记，返回 (dbot, dcx) 或 None"""
    ch, cw = img_bgr.shape[:2]
    hsv = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2HSV)
    x1, y1 = int(cw * 0.15), int(ch * 0.12)
    x2, y2 = int(cw * 0.60), int(ch * 0.55)
    roi = hsv[y1:y2, x1:x2]
    mask = cv2.inRange(roi, (18, 120, 120), (35, 255, 255))
    mask = cv2.dilate(mask, np.ones((3, 3), np.uint8))
    n, _lab, stats, _cent = cv2.connectedComponentsWithStats(mask)
    cands = []
    for i in range(1, n):
        x, y, w, h, area = stats[i]
        if area < 80 or w < 10 or w > 44 or h < 10 or h > 44:
            continue
        if h > w * 2 or w > h * 2:
            continue
        if area / (w * h) < 0.15:          # 菱形是空心描边，填充率低
            continue
        cands.append((area, x + x1, y + y1, w, h))
    for area, gx, gy, gw, gh in sorted(cands, key=lambda c: -c[0]):
        dbot = gy + gh
        dcx = gx + gw // 2
        ty1, ty2 = dbot + 4, dbot + 30
        tx1, tx2 = dcx - 50, dcx + 50
        if ty2 >= ch or tx1 < 0 or tx2 >= cw:
            continue
        # 下方要有白色（低饱和度）数字行，金色文字饱和度高会被排除
        band_h = hsv[ty1:ty2, tx1:tx2]
        white = ((band_h[:, :, 1] < 90) & (band_h[:, :, 2] > 140)).sum()
        if int(white) < 25:
            continue
        return (int(dbot), int(dcx))
    return None

def make_strip_feature(gray, dbot, dcx):
    """菱形正下方距离数字条带 → 二值化 → bbox 归一化 56x24 → base64 png"""
    ch, cw = gray.shape[:2]
    ty1, ty2 = dbot + 4, dbot + 30
    tx1, tx2 = dcx - 50, dcx + 50
    if ty2 >= ch or tx1 < 0 or tx2 >= cw:
        return None
    band = gray[ty1:ty2, tx1:tx2]
    bw = (band > 110).astype(np.uint8) * 255
    ys, xs = np.where(bw > 0)
    if len(ys) == 0:
        return None
    x1, x2, y1, y2 = xs.min(), xs.max(), ys.min(), ys.max()
    w, h = int(x2 - x1 + 1), int(y2 - y1 + 1)
    if not (18 <= w <= 60 and 6 <= h <= 20 and 60 <= bw.sum() / 255 <= 400):
        return None                       # 不像 'NNN米' 文字，放弃
    sub = bw[max(0, y1 - 1):y2 + 2, max(0, x1 - 1):x2 + 2]
    feat = cv2.resize(sub, (STRIP_FEAT_W, STRIP_FEAT_H), interpolation=cv2.INTER_AREA)
    ok, buf = cv2.imencode(".png", feat)
    return base64.b64encode(buf.tobytes()).decode() if ok else None

def decode_strip_feat(b64):
    buf = np.frombuffer(base64.b64decode(b64), np.uint8)
    return cv2.imdecode(buf, cv2.IMREAD_GRAYSCALE)

def strip_match(feat_a, feat_b):
    """两条带相似度：1=一样，0=无关。模糊后相关匹配抗 1px 位移（dnaga 集成时用）"""
    if feat_a is None or feat_b is None:
        return None
    a = decode_strip_feat(feat_a)
    b = decode_strip_feat(feat_b)
    if a is None or b is None:
        return None
    if a.shape != b.shape:
        b = cv2.resize(b, (a.shape[1], a.shape[0]))
    a = cv2.GaussianBlur(a, (3, 3), 0)
    b = cv2.GaussianBlur(b, (3, 3), 0)
    return float(cv2.matchTemplate(a, b, cv2.TM_CCOEFF_NORMED)[0][0])

def capture_map_features():
    """一次截图同时产出：画面特征 + 距离条带（都默默保存，dnaga 集成时才用到识别）"""
    box = get_game_client_rect()
    if not box:
        log("✗ 截图失败：找不到游戏窗口")
        return None, None
    cl, ct, cw, ch = box
    try:
        with mss.mss() as sct:
            img = np.array(sct.grab({"left": cl, "top": ct, "width": cw, "height": ch}))
        bgr = img[:, :, :3]
        gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
        # 画面特征
        small = cv2.resize(gray, (FEAT_W, FEAT_H))
        ok, buf = cv2.imencode(".png", small)
        feat_b64 = base64.b64encode(buf.tobytes()).decode() if ok else None
        # 距离条带（黄标下方数字，识别逻辑以后进 dnaga 项目）
        strip_b64 = None
        mk = find_distance_marker(bgr)
        if mk:
            strip_b64 = make_strip_feature(gray, *mk)
        return feat_b64, strip_b64
    except Exception as e:
        log("✗ 截图异常: %s" % e)
        return None, None

def capture_checkpoint_feat():
    """录制中定时截 320x180 灰度特征（checkpoint 画面校验用），失败返回 None"""
    box = get_game_client_rect()
    if not box:
        return None
    cl, ct, cw, ch = box
    try:
        with mss.mss() as sct:
            img = np.array(sct.grab({"left": cl, "top": ct, "width": cw, "height": ch}))
        gray = cv2.cvtColor(img[:, :, :3], cv2.COLOR_BGR2GRAY)
        small = cv2.resize(gray, (FEAT_W, FEAT_H))
        ok, buf = cv2.imencode(".png", small)
        return base64.b64encode(buf.tobytes()).decode() if ok else None
    except Exception:
        return None

def current_screen_small():
    """截当前游戏画面 → 320x180 灰度 numpy（门控/checkpoint 校验用），失败返回 None"""
    box = get_game_client_rect()
    if not box:
        return None
    cl, ct, cw, ch = box
    try:
        with mss.mss() as sct:
            img = np.array(sct.grab({"left": cl, "top": ct, "width": cw, "height": ch}))
        gray = cv2.cvtColor(img[:, :, :3], cv2.COLOR_BGR2GRAY)
        return cv2.resize(gray, (FEAT_W, FEAT_H))
    except Exception:
        return None

def bgr_to_small(bgr):
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    return cv2.resize(gray, (FEAT_W, FEAT_H))



# ---------------- Raw Input 监听（鼠标位移/按键/滚轮） ----------------
BTN_FLAGS = {0x0001: ("left", True), 0x0002: ("left", False),
             0x0004: ("right", True), 0x0008: ("right", False),
             0x0010: ("middle", True), 0x0020: ("middle", False)}

def raw_wndproc(hwnd, msg, wparam, lparam):
    if msg == WM_INPUT and RECORDING:
        try:
            size = ctypes.c_uint(0)
            user32.GetRawInputData(lparam, RID_INPUT, None, ctypes.byref(size),
                                   ctypes.sizeof(RAWINPUTHEADER))
            buf = ctypes.create_string_buffer(size.value)
            if user32.GetRawInputData(lparam, RID_INPUT, buf, ctypes.byref(size),
                                      ctypes.sizeof(RAWINPUTHEADER)):
                raw = RAWINPUT.from_buffer_copy(buf)
                if raw.header.dwType == RIM_TYPEMOUSE:
                    m = raw.data.mouse
                    if not (m.usFlags & MOUSE_MOVE_ABSOLUTE):
                        t = now_ms()
                        if m.lLastX or m.lLastY:
                            add_action({"t": t, "type": "move",
                                        "dx": m.lLastX, "dy": m.lLastY})
                        bf = m.usButtonFlags
                        for flag, (btn, down) in BTN_FLAGS.items():
                            if bf & flag:
                                add_action({"t": t, "type": "btn",
                                            "btn": btn, "down": down})
                        if bf & 0x0400:                      # 滚轮
                            add_action({"t": t, "type": "wheel",
                                        "delta": ctypes.c_short(m.usButtonData).value})
        except Exception:
            pass
    return win32gui.DefWindowProc(hwnd, msg, wparam, lparam)

def raw_input_thread():
    wc = win32gui.WNDCLASS()
    wc.hInstance = win32gui.GetModuleHandle(None)
    wc.lpszClassName = "EscortRecorderRaw"
    wc.lpfnWndProc = raw_wndproc
    cls = win32gui.RegisterClass(wc)
    hwnd = win32gui.CreateWindow(cls, "rec", 0, 0, 0, 0, 0, 0, 0, wc.hInstance, None)
    rid = RAWINPUTDEVICE(0x01, 0x02, RIDEV_INPUTSINK, hwnd)
    user32.RegisterRawInputDevices(ctypes.byref(rid), 1, ctypes.sizeof(RAWINPUTDEVICE))
    win32gui.PumpMessages()

# ---------------- 键盘低级钩子 ----------------
HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
_hook_thread_id = 0

def kbd_hook_proc(code, wparam, lparam):
    if code >= 0 and RECORDING:
        try:
            kb = KBDLLHOOKSTRUCT.from_address(lparam)
            down = wparam in (WM_KEYDOWN, WM_SYSKEYDOWN)
            if kb.vkCode == 0x76:                     # F7 = 重新截取画面特征
                if down:
                    f, strip_f = capture_map_features()
                    if f:
                        globals()["MAP_FEATURE"] = f
                        globals()["MAP_STRIP"] = strip_f
                        log("🗺 已重新截取画面特征（F7）")
                return user32.CallNextHookEx(None, code, wparam, lparam)
            if kb.vkCode in (0x77, 0x78):             # F8/F9 = 功能键，不录入动作
                return user32.CallNextHookEx(None, code, wparam, lparam)
            add_action({"t": now_ms(), "type": "key",
                        "vk": kb.vkCode, "scan": kb.scanCode,
                        "ext": bool(kb.flags & LLKHF_EXTENDED), "down": down})
        except Exception:
            pass
    return user32.CallNextHookEx(None, code, wparam, lparam)

def keyboard_hook_thread():
    global _hook_thread_id
    _hook_thread_id = kernel32.GetCurrentThreadId()
    proc = HOOKPROC(kbd_hook_proc)
    globals()["_hook_proc_ref"] = proc          # 防 GC
    h = user32.SetWindowsHookExW(WH_KEYBOARD_LL, proc, None, 0)
    if not h:
        log("✗ 键盘钩子安装失败")
        return
    globals()["_hook_handle"] = h
    msg = wintypes.MSG()
    while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
        user32.TranslateMessage(ctypes.byref(msg))
        user32.DispatchMessageW(ctypes.byref(msg))
    user32.UnhookWindowsHookEx(globals()["_hook_handle"])

def start_keyboard_hook():
    globals()["_hook_handle"] = None
    t = threading.Thread(target=keyboard_hook_thread, daemon=True)
    t.start()
    time.sleep(0.3)

def stop_keyboard_hook():
    if _hook_thread_id:
        user32.PostThreadMessageW(_hook_thread_id, 0x0012, 0, 0)   # WM_QUIT

# ---------------- 录制 ----------------
def record_worker():
    global RECORDING, T0, STOP_REQ
    try:
        _record_worker_inner()
    except Exception:
        import traceback
        log("✗ 录制线程出错：")
        for line in traceback.format_exc().splitlines():
            log("    " + line)
        RECORDING = False
    finally:
        if APP:
            UI_Q.put(APP.record_finished)

def _record_worker_inner():
    global RECORDING, T0, STOP_REQ
    log("录制线程已启动...")
    game = find_game_window()
    if not game:
        log("✗ 未找到游戏窗口，请先启动游戏")
        RECORDING = False
        return
    log("✓ 游戏窗口: " + win32gui.GetWindowText(game).strip())

    globals()["MAP_FEATURE"] = None
    globals()["MAP_STRIP"] = None
    feat, strip_f = capture_map_features()
    globals()["MAP_FEATURE"] = feat
    globals()["MAP_STRIP"] = strip_f
    if feat:
        log("🗺 已截取画面特征（录制中随时按 F7 可重新截取）")
    else:
        log("⚠ 未截到画面特征（不影响录制和回放）")

    with LOCK:
        actions.clear()
    T0 = time.perf_counter()
    RECORDING = True
    start_keyboard_hook()
    log("● 录制中！去游戏里打一遍你的操作。按 F8 或「停止录制」结束")

    checkpoints = []                      # [{"t":ms, "feat":b64}] 每 2 秒画面快照
    next_cp = T0 + CP_INTERVAL / 1000.0
    while RECORDING and not STOP_REQ:
        time.sleep(0.1)
        if time.perf_counter() >= next_cp:
            t_ms = int((time.perf_counter() - T0) * 1000)
            f = capture_checkpoint_feat()
            if f:
                checkpoints.append({"t": t_ms, "feat": f})
            next_cp += CP_INTERVAL / 1000.0
    RECORDING = False
    stop_keyboard_hook()
    time.sleep(0.4)

    with LOCK:
        data = list(actions)
    if not data:
        log("✗ 没录到任何动作")
        return
    duration = data[-1]["t"]
    map_name = (globals().get("MAP_NAME") or "").strip()
    meta = {"version": 3,
            "recorded_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "window": win32gui.GetWindowText(game).strip(),
            "map_name": map_name,
            "duration_ms": duration,
            "event_count": len(data)}
    out = dict(meta, events=data)
    if globals().get("MAP_FEATURE"):
        out["map_feature"] = globals()["MAP_FEATURE"]
    if globals().get("MAP_STRIP"):
        out["dist_strip"] = globals()["MAP_STRIP"]
    if checkpoints:
        out["checkpoints"] = checkpoints
    base = get_base_dir()
    rec_dir = os.path.join(base, "recordings")
    os.makedirs(rec_dir, exist_ok=True)
    safe_name = "".join(c for c in map_name if c not in '\\/:*?"<>|').strip()
    prefix = safe_name if safe_name else "护送录制"
    path = os.path.join(rec_dir, "%s_%s.json" % (prefix, time.strftime("%Y%m%d_%H%M%S")))
    log("正在写入文件（%d 个动作）..." % len(data))
    with open(path, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
    log("✅ 文件已写入: " + path)
    import collections
    cnt = collections.Counter(e["type"] for e in data)
    log("✅ 录制完成: %.1f 秒, %d 个动作 (位移%d 按键%d 鼠标键%d 滚轮%d), 画面checkpoint %d 个" % (
        duration / 1000, len(data), cnt["move"], cnt["key"], cnt["btn"], cnt["wheel"], len(checkpoints)))
    log("已保存: " + path)
    log("接下来：下拉选这张地图 → 点「▶ 回放所选地图」即可 1:1 复现（回放前有 3 秒切窗口时间）")

def get_base_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))

# ---------------- 回放 ----------------
def game_is_foreground():
    """游戏窗口是否处于前台焦点（注入只对前台窗口生效）"""
    try:
        game = find_game_window()
        return bool(game) and win32gui.GetForegroundWindow() == game
    except Exception:
        return False

def wait_game_focus(max_wait=20.0):
    """等用户把游戏切到前台；超时返回 False"""
    t0 = time.time()
    notified = False
    while time.time() - t0 < max_wait:
        if game_is_foreground():
            return True
        if not notified:
            log("⏸ 等待切到游戏窗口（Alt+Tab），注入只对前台窗口生效…")
            notified = True
        time.sleep(0.5)
    return game_is_foreground()

def replay_worker(path):
    global REPLAYING, STOP_REQ
    try:
        _replay_worker_inner(path)
    except Exception:
        import traceback
        log("✗ 回放线程出错：")
        for line in traceback.format_exc().splitlines():
            log("    " + line)
        REPLAYING = False
    finally:
        if APP:
            UI_Q.put(APP.replay_finished)

def _replay_worker_inner(path):
    global REPLAYING, STOP_REQ
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        log("✗ 读文件失败: %s" % e)
        REPLAYING = False
        return
    events = data.get("events", [])
    if not events:
        log("✗ 文件里没有动作")
        REPLAYING = False
        return
    log("载入: %s (%d 个动作, %.1f 秒)" % (os.path.basename(path), len(events),
                                          data.get("duration_ms", 0) / 1000))
    _run_replay(events, data)
    REPLAYING = False

def _run_replay(events, data=None):
    """执行动作序列，含门控 + checkpoint 画面校验 + 3 秒倒计时。
    data: 完整录制 dict（取 map_feature / checkpoints）。返回 True=完整跑完"""
    global STOP_REQ
    data = data or {}
    checkpoints = data.get("checkpoints") or []

    # ---- 焦点安全闸：没切到游戏前绝不注入 ----
    game = find_game_window()
    if not game:
        log("✗ 未找到游戏窗口，已取消回放")
        return False
    try:
        if win32gui.GetForegroundWindow() != game:
            # 用户刚点完回放按钮、本进程在前台时，允许直接把焦点让给游戏
            win32gui.SetForegroundWindow(game)
            time.sleep(0.5)
    except Exception:
        pass
    if not game_is_foreground():
        if not wait_game_focus(20):
            log("✗ 20 秒内没切到游戏窗口，已取消回放（防止鼠标打在别的窗口上）")
            return False
    log("✓ 游戏窗口已在前台")

    start_t_ms = 0   # 回放前不做任何画面校验，直接从头复现

    if checkpoints:
        log("checkpoint 监控：后台每 %d 秒比对画面，只记日志——回放全程不暂停、不中断" % (CP_INTERVAL // 1000))
    else:
        log("⚠ 该录制无 checkpoint 数据（旧版文件），不做中途监控")

    log(">>> 3 秒后开始回放，请切到游戏！想中断按 F9 或点「停止回放」 <<<")
    for i in range(3, 0, -1):
        if STOP_REQ:
            log("已取消")
            return False
        while not game_is_foreground() and not STOP_REQ:
            log("    ⏸ 倒计时暂停——请切到游戏窗口（Alt+Tab）")
            time.sleep(1)
        log("    %d ..." % i)
        time.sleep(1)

    # 回放鼠标灵敏度倍率：>1 放大位移、<1 缩小（GUI 旋钮 REPLAY_SENS）
    sens = 1.0
    try:
        sens = float(globals().get("REPLAY_SENS", 1.0) or 1.0)
    except Exception:
        sens = 1.0
    sens = max(0.1, min(5.0, sens))
    if abs(sens - 1.0) > 1e-6:
        log("🎚 回放鼠标灵敏度倍率: %.2fx" % sens)

    # 多点匹配起点：跳过起点之前的动作（其效果已体现在当前画面里）
    if start_t_ms > 0:
        n_skip = sum(1 for e in events if e["t"] < start_t_ms)
        events = [e for e in events if e["t"] >= start_t_ms]
        checkpoints = [c for c in checkpoints if c["t"] >= start_t_ms]
        log("⏩ 跳过 %.1f 秒前的 %d 个动作，从匹配点继续复现（剩余 %d 个）" % (
            start_t_ms / 1000, n_skip, len(events)))

    mon = {"t0": None, "stop": False}
    if checkpoints:
        threading.Thread(target=_cp_monitor, args=(checkpoints, mon), daemon=True).start()

    # 时间基准对齐到匹配点：首个事件立即执行，后续按录制时间轴推进
    t0 = time.perf_counter() - start_t_ms / 1000.0
    mon["t0"] = t0
    sent = 0
    for ev in events:
        if STOP_REQ:
            log("■ 回放被手动中断 (已执行 %d/%d)" % (sent, len(events)))
            break
        # 失焦保护（快速检查，不阻塞）：注入打到别的窗口上既无效又危险
        if sent % 50 == 0 and not game_is_foreground():
            log("✗ 游戏窗口失去前台焦点，已中止回放（注入会打到别的窗口）")
            log("   已执行 %d/%d 个动作；重新回放请回起点再点一次" % (sent, len(events)))
            break
        target = t0 + ev["t"] / 1000.0
        while True:
            now = time.perf_counter()
            if now >= target or STOP_REQ:
                break
            if target - now > 0.002:
                time.sleep(min(target - now - 0.001, 0.02))
            else:
                time.sleep(0)
        if STOP_REQ:
            log("■ 回放被手动中断 (已执行 %d/%d)" % (sent, len(events)))
            break
        ty = ev["type"]
        if ty == "move":
            dx = int(round(ev["dx"] * sens))
            dy = int(round(ev["dy"] * sens))
            if dx or dy or not (abs(ev["dx"]) or abs(ev["dy"])):
                send_mouse_move(dx, dy)
        elif ty == "key":
            send_key(ev["scan"], ev.get("ext", False), ev["down"])
        elif ty == "btn":
            send_mouse_button(ev["btn"], ev["down"])
        elif ty == "wheel":
            send_wheel(ev["delta"])
        sent += 1
    mon["stop"] = True
    if not STOP_REQ and sent >= len(events):
        log("✅ 回放完成! %d 个动作全部复现（画面监控见上方 👁 日志）" % sent)
    return sent >= len(events) and not STOP_REQ


def _cp_monitor(checkpoints, mon):
    """后台监控线程：到点比对画面，只记日志，绝不暂停/中断回放主循环"""
    idx = 0
    while idx < len(checkpoints):
        if mon.get("stop") or STOP_REQ:
            return
        time.sleep(0.15)
        if mon.get("t0") is None:
            continue
        now_rel = (time.perf_counter() - mon["t0"]) * 1000.0
        while idx < len(checkpoints) and checkpoints[idx]["t"] <= now_rel:
            cp = checkpoints[idx]
            idx += 1
            cur = current_screen_small()
            if cur is None:
                continue
            s = match_score(cp["feat"], cur)
            if s >= CP_THRESHOLD:
                log("👁 checkpoint@%.1fs 相似度 %.3f" % (cp["t"] / 1000, s))
            else:
                log("👁 checkpoint@%.1fs 相似度 %.3f 偏低（仅提示，回放继续）" % (cp["t"] / 1000, s))

# ---------------- 按所选地图回放 ----------------
def replay_map_worker(map_name):
    global REPLAYING, STOP_REQ
    try:
        _replay_map_inner(map_name)
    except Exception:
        import traceback
        log("✗ 按地图回放出错：")
        for line in traceback.format_exc().splitlines():
            log("    " + line)
        REPLAYING = False
    finally:
        if APP:
            UI_Q.put(APP.replay_finished)

def _replay_map_inner(map_name):
    global REPLAYING, STOP_REQ
    base = get_base_dir()
    rec_dir = os.path.join(base, "recordings")
    files = sorted(glob.glob(os.path.join(rec_dir, "*.json")))
    if not files:
        log("✗ recordings 目录里没有录制文件")
        REPLAYING = False
        return
    hits = []
    for p in files:
        try:
            with open(p, encoding="utf-8") as f:
                d = json.load(f)
        except Exception:
            d = {}
        name = (d.get("map_name") or "").strip()
        basef = os.path.splitext(os.path.basename(p))[0]
        if name == map_name or basef == map_name or basef.startswith(map_name + "_") \
                or basef.startswith("护送录制_" + map_name + "_"):
            hits.append((os.path.getmtime(p), p, d))
    if not hits:
        log("✗ 没找到地图「%s」的录制文件。先选这张图录一条，或检查拼写" % map_name)
        REPLAYING = False
        return
    hits.sort(key=lambda x: -x[0])
    mt, best_p, best_d = hits[0]
    extra = "（另有 %d 条）" % (len(hits) - 1) if len(hits) > 1 else ""
    log("🗺 地图「%s」→ %s%s" % (map_name, os.path.basename(best_p), extra))
    _run_replay(best_d.get("events", []), best_d)
    REPLAYING = False

def list_known_maps():
    """预设地图 + recordings 里已有录制对应的地图名（供下拉列表）"""
    presets = ["225米图", "261米图", "149米图", "282米图"]
    known = []
    rec_dir = os.path.join(get_base_dir(), "recordings")
    for p in sorted(glob.glob(os.path.join(rec_dir, "*.json"))):
        try:
            with open(p, encoding="utf-8") as f:
                d = json.load(f)
        except Exception:
            continue
        name = (d.get("map_name") or "").strip()
        if name and name not in known:
            known.append(name)
    return presets + [k for k in known if k not in presets]

# ---------------- GUI ----------------
class App:
    def __init__(self):
        global GUI_ROOT, APP
        GUI_ROOT = self.root = tk.Tk()
        APP = self
        self.recording = False
        self.replaying = False
        self._prev_f9 = False
        self._prev_f8 = False
        self.file_path = None
        self.root.title("护送录制器 - 录制/回放")
        self.root.geometry("640x560")
        self.root.configure(bg="#1e1e28")
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

        row1 = tk.Frame(self.root, bg="#1e1e28")
        row1.pack(fill="x", padx=14, pady=(14, 4))
        self.btn_rec = tk.Button(row1, text="●  开始录制", command=self.toggle_record,
                                 font=("Microsoft YaHei UI", 12, "bold"),
                                 bg="#d05050", fg="white", relief="flat",
                                 width=12, height=2, cursor="hand2",
                                 activebackground="#e06060")
        self.btn_rec.pack(side="left")
        col1 = tk.Frame(row1, bg="#1e1e28")
        col1.pack(side="left", padx=(12, 0))
        self.lbl_rec = tk.Label(col1, text="选好地图 → 切游戏按 F8 开始/停止录制", fg="#8888a0",
                                bg="#1e1e28", font=("Microsoft YaHei UI", 10))
        self.lbl_rec.pack(anchor="w")
        row1b = tk.Frame(col1, bg="#1e1e28")
        row1b.pack(anchor="w", pady=(2, 0))
        tk.Label(row1b, text="选择地图:", fg="#8888a0", bg="#1e1e28",
                 font=("Microsoft YaHei UI", 9)).pack(side="left")
        self.cmb_map = ttk.Combobox(row1b, width=14, state="normal",
                                    font=("Microsoft YaHei UI", 9))
        self.cmb_map["values"] = list_known_maps()
        if self.cmb_map["values"]:
            self.cmb_map.current(0)
        self.cmb_map.pack(side="left", padx=(4, 0))
        tk.Label(row1b, text="(可下拉选，也可直接输入新地图名)", fg="#66667c", bg="#1e1e28",
                 font=("Microsoft YaHei UI", 8)).pack(side="left", padx=(6, 0))

        row2 = tk.Frame(self.root, bg="#1e1e28")
        row2.pack(fill="x", padx=14, pady=4)
        self.btn_pick = tk.Button(row2, text="选择录制文件", command=self.pick_file,
                                  font=("Microsoft YaHei UI", 10),
                                  bg="#3a3a4c", fg="white", relief="flat",
                                  cursor="hand2", activebackground="#4a4a5c")
        self.btn_pick.pack(side="left")
        self.lbl_file = tk.Label(row2, text="(未选择)", fg="#8888a0", bg="#1e1e28",
                                 font=("Microsoft YaHei UI", 9))
        self.lbl_file.pack(side="left", padx=(8, 0))

        row3 = tk.Frame(self.root, bg="#1e1e28")
        row3.pack(fill="x", padx=14, pady=4)
        self.btn_play = tk.Button(row3, text="▶  开始回放", command=self.toggle_play,
                                  font=("Microsoft YaHei UI", 12, "bold"),
                                  bg="#3fae5a", fg="white", relief="flat",
                                  width=11, height=2, cursor="hand2",
                                  activebackground="#48c268")
        self.btn_play.pack(side="left")
        self.btn_auto = tk.Button(row3, text="▶ 回放所选地图", command=self.toggle_map_replay,
                                  font=("Microsoft YaHei UI", 12, "bold"),
                                  bg="#3f7fae", fg="white", relief="flat",
                                  width=13, height=2, cursor="hand2",
                                  activebackground="#4a8fc0")
        self.btn_auto.pack(side="left", padx=(10, 0))
        self.btn_stop = tk.Button(row3, text="■  紧急停止", command=self.emergency_stop,
                                  font=("Microsoft YaHei UI", 12, "bold"),
                                  bg="#d8a020", fg="white", relief="flat",
                                  width=10, height=2, cursor="hand2",
                                  activebackground="#e8b030")
        self.btn_stop.pack(side="left", padx=(10, 0))

        # 回放灵敏度旋钮：>1 放大回放鼠标位移，<1 缩小
        tk.Label(row3, text="灵敏度×", fg="#8888a0", bg="#1e1e28",
                 font=("Microsoft YaHei UI", 9)).pack(side="left", padx=(12, 2))
        self.sp_sens = tk.Spinbox(row3, from_=0.5, to=3.0, increment=0.1,
                                  textvariable=tk.StringVar(value="1.0"),
                                  width=5, font=("Microsoft YaHei UI", 10),
                                  bg="#2a2a38", fg="white", relief="flat",
                                  buttonbackground="#3a3a4a")
        self.sp_sens.pack(side="left")

        tip = tk.Label(self.root,
                       text="用法（和路线录制器一样）：\n"
                            "  1. 先在下拉框选好地图 → 切到游戏 → 按 F8 开始录制 → 打一遍 → 再按 F8 停止保存\n"
                            "  2. 回放：下拉选地图 → 点「▶ 回放所选地图」（自动用这条地图最新录的那份）\n"
                            "  3. 「开始回放」= 手动选具体某条录制文件；「灵敏度×」= 回放鼠标位移倍率\n"
                            "回放机制：点回放后 3 秒倒计时直接复现（无画面校验）；回放中每 2 秒后台比对画面（👁 日志仅提示），\n"
                            "  全程不暂停、不中断，只有 F9 / 失焦才会停\n"
                            "同一条地图可以录多条路线，回放永远用最新的那条；旧文件都保留不会覆盖\n"
                            "F8 = 开始/停止录制（后台随时按）· F9 = 紧急停止 · 录制中 F7 = 重新截画面特征",
                       fg="#8888a0", bg="#1e1e28", font=("Microsoft YaHei UI", 9),
                       justify="left")
        tip.pack(fill="x", padx=14, pady=(2, 0))

        self.txt = scrolledtext.ScrolledText(self.root, bg="#12121a", fg="#d8d8e8",
                                             font=("Consolas", 10), state="disabled",
                                             relief="flat")
        self.txt.pack(fill="both", expand=True, padx=14, pady=(6, 14))

        threading.Thread(target=raw_input_thread, daemon=True).start()
        self.root.after(150, self.poll_log)
        self.root.after(80, self.poll_f9)
        self.root.after(80, self.poll_f8)
        self.root.mainloop()

    def poll_f9(self):
        s = win32api.GetAsyncKeyState(VK_F9)
        f9 = bool(s & 0x8000) or bool(s & 0x0001)
        if f9 and not self._prev_f9:
            self.emergency_stop()
        self._prev_f9 = f9
        self.root.after(80, self.poll_f9)

    def poll_f8(self):
        s = win32api.GetAsyncKeyState(VK_F8)
        f8 = bool(s & 0x8000) or bool(s & 0x0001)
        if f8 and not self._prev_f8:
            self.toggle_record()
        self._prev_f8 = f8
        self.root.after(80, self.poll_f8)

    def toggle_record(self):
        global RECORDING, STOP_REQ, MAP_NAME
        if self.replaying:
            log("回放进行中，先停止回放")
            return
        if not self.recording:
            if find_game_window() is None:
                log("✗ 未找到游戏窗口，请先启动游戏")
                return
            MAP_NAME = self.cmb_map.get().strip()
            if not MAP_NAME:
                log("✗ 请先在下拉框选择或输入地图名")
                return
            self.refresh_maps()
            STOP_REQ = False
            RECORDING = True
            self.recording = True
            self.btn_rec.config(text="■  停止录制", bg="#8888a0", activebackground="#9999a8")
            self.lbl_rec.config(text="● 录制中...", fg="#e06060")
            threading.Thread(target=record_worker, daemon=True).start()
        else:
            RECORDING = False
            self.recording = False
            self.btn_rec.config(text="●  开始录制", bg="#d05050", activebackground="#e06060")
            self.lbl_rec.config(text="已停止，正在保存...", fg="#e8c060")

    def refresh_maps(self):
        vals = list_known_maps()
        self.cmb_map["values"] = vals
        if self.cmb_map.get().strip() not in vals and vals:
            pass                                  # 保留用户手输的名字

    def toggle_map_replay(self):
        global REPLAYING, STOP_REQ
        if self.recording:
            log("录制进行中，先停止录制")
            return
        if not self.replaying:
            map_name = self.cmb_map.get().strip()
            if not map_name:
                log("✗ 请先在下拉框选择或输入地图名")
                return
            STOP_REQ = False
            self._read_sens()
            REPLAYING = True
            self.replaying = True
            self.btn_auto.config(state="disabled")
            threading.Thread(target=replay_map_worker, args=(map_name,), daemon=True).start()
        else:
            self.emergency_stop()

    def _read_sens(self):
        """从灵敏度旋钮读倍率到全局 REPLAY_SENS"""
        global REPLAY_SENS
        try:
            REPLAY_SENS = max(0.5, min(3.0, float(self.sp_sens.get())))
        except Exception:
            REPLAY_SENS = 1.0

    def record_finished(self):
        """录制线程收尾（无论正常/异常）：复位录制按钮和提示"""
        if not RECORDING:
            self.recording = False
            self.btn_rec.config(text="●  开始录制", bg="#d05050",
                                activebackground="#e06060")
            self.lbl_rec.config(text="已停止", fg="#8ad0a0")

    def replay_finished(self):
        """回放线程收尾（无论正常/异常）：复位回放按钮"""
        if not REPLAYING:
            self.replaying = False
            self.btn_play.config(state="normal")
            self.btn_auto.config(state="normal")

    def emergency_stop(self):
        global STOP_REQ, REPLAYING, RECORDING
        STOP_REQ = True
        if self.replaying:
            self.replaying = False
            self.btn_play.config(state="normal")
            self.btn_auto.config(state="normal")

    def pick_file(self):
        base = get_base_dir()
        rec_dir = os.path.join(base, "recordings")
        path = filedialog.askopenfilename(
            initialdir=rec_dir if os.path.isdir(rec_dir) else base,
            filetypes=[("录制文件", "*.json"), ("所有文件", "*.*")],
            title="选择录制文件")
        if path:
            self.file_path = path
            self.lbl_file.config(text=os.path.basename(path), fg="#6fe08a")

    def toggle_play(self):
        global REPLAYING, STOP_REQ
        if self.recording:
            log("录制进行中，先停止录制")
            return
        if not self.replaying:
            if not self.file_path:
                log("请先点「选择录制文件」")
                return
            STOP_REQ = False
            self._read_sens()
            REPLAYING = True
            self.replaying = True
            self.btn_play.config(state="disabled")
            threading.Thread(target=replay_worker, args=(self.file_path,), daemon=True).start()
        else:
            self.emergency_stop()

    def emergency_stop(self):
        global STOP_REQ, REPLAYING, RECORDING
        STOP_REQ = True
        if self.replaying:
            self.replaying = False
            self.btn_play.config(state="normal")
        if self.recording:
            RECORDING = False
            self.recording = False
            self.btn_rec.config(text="●  开始录制", bg="#d05050")
            self.lbl_rec.config(text="已停止", fg="#e8c060")
        log("■ 紧急停止")

    def poll_log(self):
        try:
            while True:
                line = LOG_Q.get_nowait()
                self.txt.config(state="normal")
                self.txt.insert("end", line + "\n")
                self.txt.see("end")
                self.txt.config(state="disabled")
        except queue.Empty:
            pass
        try:                                  # 工作线程投递的 GUI 状态复位
            while True:
                fn = UI_Q.get_nowait()
                try:
                    fn()
                except Exception:
                    pass
        except queue.Empty:
            pass
        self.root.after(150, self.poll_log)

    def on_close(self):
        global RECORDING, REPLAYING, STOP_REQ
        STOP_REQ = True
        RECORDING = False
        REPLAYING = False
        try:
            self.root.destroy()
        except Exception:
            pass

if __name__ == "__main__":
    try:
        user32.SetProcessDPIAware()          # 避免高 DPI 缩放导致截图坐标错位
    except Exception:
        pass
    App()
