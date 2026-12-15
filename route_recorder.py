# -*- coding: utf-8 -*-
"""探险无尽·路线录制器（独立 GUI 工具）。

用法：游戏里走到你要录的地图 → 本工具选地图 → 按 F8 开始录制 →
      手动跑一遍你要的走法（到解锁/交互完成为止）→ 按 F9 停止并保存。
保存到 mod/endless_routes/<地图名>.json，自动无尽探险的「路线回放」模式会按时序回放。

录制内容：全局键盘按下/抬起事件（毫秒时间轴），F8/F9 本身不录入。
注意：录制期间请保持游戏窗口处于你要的操作状态；esc 会开游戏菜单，默认不录入。
"""
import json
import os
import time
import threading

import tkinter as tk
from tkinter import ttk, messagebox

from pynput import keyboard

BASE = os.path.dirname(os.path.abspath(__file__))
ROUTE_DIR = os.path.normpath(os.path.join(BASE, 'mod', 'endless_routes'))
HOLD_ROUTE_DIR = os.path.normpath(os.path.join(BASE, 'mod', 'hold_routes'))
MAPS = ['探险平地', '探险平地暗', '探险高台', '探险电梯', '调停',
        '扼守平地', '狗洞', '高台']
# 扼守旧地图的路线存独立目录（与自动扼守（旧地图）任务的 ROUTE_DIR 一致）
HOLD_MAPS = {'扼守平地', '狗洞', '高台'}


def route_dir_for(map_name):
    """按地图名返回路线存放目录：扼守旧地图三图独立目录（mod/hold_routes）。"""
    return HOLD_ROUTE_DIR if map_name in HOLD_MAPS else ROUTE_DIR

# pynput 按键 → 录制键名
SPECIAL = {
    keyboard.Key.space: 'space', keyboard.Key.shift: 'shift',
    keyboard.Key.shift_l: 'shift', keyboard.Key.shift_r: 'shift',
    keyboard.Key.ctrl_l: 'ctrl', keyboard.Key.ctrl_r: 'ctrl',
    keyboard.Key.alt_l: 'alt', keyboard.Key.alt_r: 'alt',
    keyboard.Key.esc: 'esc', keyboard.Key.enter: 'enter',
    keyboard.Key.tab: 'tab', keyboard.Key.up: 'up', keyboard.Key.down: 'down',
    keyboard.Key.left: 'left', keyboard.Key.right: 'right',
    keyboard.Key.backspace: 'backspace',
}
STOP_KEYS = {'f8', 'f9'}            # F8=开始/停止切换，F9=停止并保存
EXCLUDE_KEYS = {'esc'}              # esc 开游戏菜单，不录入


class RouteRecorder:
    def __init__(self, root):
        self.root = root
        root.title('委托路线录制器（探险/调停/扼守旧地图）')
        root.geometry('560x420')
        root.attributes('-topmost', True)

        self.recording = False
        self.events = []
        self.t0 = 0.0
        self.listener = keyboard.Listener(on_press=self.on_press,
                                          on_release=self.on_release)

        frm = ttk.Frame(root, padding=10)
        frm.pack(fill='both', expand=True)

        ttk.Label(frm, text='选择地图：').grid(row=0, column=0, sticky='w')
        self.map_var = tk.StringVar(value=MAPS[0])
        ttk.Combobox(frm, textvariable=self.map_var, values=MAPS,
                     state='readonly', width=20).grid(row=0, column=1, sticky='w')

        self.btn_toggle = ttk.Button(frm, text='开始录制 (F8)', command=self.toggle)
        self.btn_toggle.grid(row=1, column=0, pady=8, sticky='w')
        self.btn_save = ttk.Button(frm, text='停止并保存 (F9)', command=self.stop_save,
                                   state='disabled')
        self.btn_save.grid(row=1, column=1, pady=8, sticky='w')

        # 重放区：验证"录制→回放能否复原操作"
        ttk.Label(frm, text='重放通道：').grid(row=6, column=0, sticky='w', pady=(8, 0))
        self.channel_var = tk.StringVar(value='后台消息 (PostMessage)')
        ttk.Combobox(frm, textvariable=self.channel_var, state='readonly', width=24,
                     values=['后台消息 (PostMessage)', '真实按键 (SendInput, 需游戏前台)']
                     ).grid(row=6, column=1, sticky='w')
        self.btn_replay = ttk.Button(frm, text='重放当前录制', command=self.replay)
        self.btn_replay.grid(row=7, column=0, pady=4, sticky='w')
        self.btn_stop_replay = ttk.Button(frm, text='停止重放 (F10)', command=self.stop_replay,
                                          state='disabled')
        self.btn_stop_replay.grid(row=7, column=1, pady=4, sticky='w')

        self.status_var = tk.StringVar(value='待命：选地图后按 F8 开始录制')
        ttk.Label(frm, textvariable=self.status_var, foreground='#c60').grid(
            row=2, column=0, columnspan=2, sticky='w')

        ttk.Label(frm, text='已录事件（按键时间轴）：').grid(row=3, column=0, sticky='w',
                                                          pady=(8, 0))
        self.txt = tk.Text(frm, height=14, width=66, font=('Consolas', 9))
        self.txt.grid(row=4, column=0, columnspan=2, sticky='nsew')
        frm.columnconfigure(1, weight=1)
        frm.rowconfigure(4, weight=1)

        ttk.Label(frm, foreground='#888',
                  text='提示：F8 开始/停止，F9 停止并保存。录制即回放：你按多久就回放多久，\n'
                       '中间停顿超过 2 秒会被压缩（可在任务配置里调）。esc 不录入。').grid(
            row=5, column=0, columnspan=2, sticky='w', pady=(6, 0))

        self.listener.start()

    # ---------- pynput 回调（监听线程） ----------
    def on_press(self, key):
        # F8/F9/F10 优先处理（功能键不在键名映射表里，必须先判）
        if key == keyboard.Key.f8:
            self.root.after(0, self.toggle)
            return
        if key == keyboard.Key.f9:
            self.root.after(0, self.stop_save)
            return
        if key == keyboard.Key.f10:
            self.root.after(0, self.stop_replay)
            return
        name = self._keyname(key)
        if not name or name in EXCLUDE_KEYS or name in STOP_KEYS:
            return
        self._append('down', key)

    def _keyname(self, key):
        if isinstance(key, keyboard.Key):
            return SPECIAL.get(key)
        try:
            ch = key.char
            return ch.lower() if ch else None
        except AttributeError:
            return None

    def _append(self, kind, key):
        if not self.recording:
            return
        name = self._keyname(key)
        if not name or name in EXCLUDE_KEYS or name in STOP_KEYS:
            return
        t = int((time.monotonic() - self.t0) * 1000)
        self.events.append({'t': t, 'type': kind, 'key': name})
        self.root.after(0, self._refresh, len(self.events), name, kind)

    def on_release(self, key):
        self._append('up', key)

    def on_stopkey(self):
        if self.recording:
            self.stop_save()

    # ---------- UI 线程 ----------
    def _refresh(self, n, name, kind):
        self.status_var.set(f'录制中… 已录 {n} 个事件')
        self.txt.insert('end', f'{n:4d}  {kind:<4s} {name}\n')
        self.txt.see('end')

    def toggle(self):
        if not self.recording:
            self.events = []
            self.t0 = time.monotonic()
            self.recording = True
            self.txt.delete('1.0', 'end')
            self.btn_toggle.config(text='重新开始 (F8)')
            self.btn_save.config(state='normal')
            self.status_var.set('录制中… 按你的走法操作，完成后按 F9 保存')
        else:
            self.stop_save()

    def stop_save(self):
        if not self.recording:
            return
        self.recording = False
        self.btn_save.config(state='disabled')
        self.btn_toggle.config(text='开始录制 (F8)')
        if not self.events:
            self.status_var.set('没有录到任何按键，未保存')
            return
        map_name = self.map_var.get()
        route_dir = route_dir_for(map_name)
        os.makedirs(route_dir, exist_ok=True)
        path = os.path.join(route_dir, f'{map_name}.json')
        if os.path.exists(path):
            bak = path + f'.bak-{time.strftime("%H%M%S")}'
            os.replace(path, bak)
            self.log(f'已有路线备份为 {os.path.basename(bak)}')
        duration = self.events[-1]['t'] / 1000.0
        json.dump({'map': map_name, 'created': time.strftime('%Y-%m-%d %H:%M:%S'),
                   'duration_s': round(duration, 2), 'events': self.events},
                  open(path, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
        self.status_var.set(f'✅ 已保存 {map_name}：{len(self.events)} 个事件，'
                            f'时长 {duration:.1f} 秒 → {os.path.basename(path)}')
        # 组合键警示：后台消息通道无法复现修饰键（shift/ctrl/alt）状态
        mods = [e for e in self.events if any(m in str(e.get('key', '')).lower()
                                              for m in ('shift', 'ctrl', 'alt'))]
        if mods:
            self.status_var.set(f'⚠️ 已保存但含 {len(mods)} 个组合键事件（shift/ctrl 等）——'
                                '后台回放无法复现修饰键，建议只用单键重录')
            self.log(f'⚠️ 警告：录制含 {len(mods)} 个 shift/ctrl/alt 事件，后台回放不能复现组合键')
        self.log(f'✅ 保存 {path}')

    # ---------- 重放（验证"录制→回放能否复原操作"） ----------
    _VK = {'w': 0x57, 'a': 0x41, 's': 0x53, 'd': 0x44, 'space': 0x20, 'shift': 0x10,
           'q': 0x51, 'e': 0x45, 'f': 0x46, 'r': 0x52, 'z': 0x5A, 'ctrl': 0x11,
           'enter': 0x0D, 'tab': 0x09, 'up': 0x26, 'down': 0x28,
           'left': 0x25, 'right': 0x27}

    def replay(self):
        if self.recording:
            self.status_var.set('录制中不能重放，先按 F9 保存')
            return
        events = self.events
        if not events:
            path = os.path.join(route_dir_for(self.map_var.get()), f'{self.map_var.get()}.json')
            if os.path.exists(path):
                events = json.load(open(path, encoding='utf-8')).get('events', [])
        if not events:
            messagebox.showinfo('提示', '没有可重放的内容：先录制，或确认已保存路线存在')
            return
        channel = self.channel_var.get()
        self._replay_stop = False
        self.btn_replay.config(state='disabled')
        self.btn_stop_replay.config(state='normal')
        threading.Thread(target=self._replay_thread,
                         args=(list(events), channel), daemon=True).start()

    def stop_replay(self):
        self._replay_stop = True

    def _find_game_hwnd(self):
        """枚举游戏窗口，选抓帧有内容（非黑屏）的那个。"""
        import ctypes
        import numpy as np
        u = ctypes.windll.user32
        found = []
        def cb(h, l):
            b = ctypes.create_unicode_buffer(256)
            u.GetClassNameW(h, b, 256)
            t = ctypes.create_unicode_buffer(256)
            u.GetWindowTextW(h, t, 256)
            if b.value == 'UnrealWindow' and '二重螺旋' in t.value:
                found.append(h)
            return 1
        CB = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)
        u.EnumWindows(CB(cb), 0)
        best = 0
        for h in found:
            # 亮度快检：抓一帧看是不是真游戏窗口
            try:
                w, hh = 1600, 900
                dc = u.GetDC(h)
                gdi = ctypes.windll.gdi32
                hmem = gdi.CreateCompatibleDC(dc)
                class _B(ctypes.Structure):
                    _fields_=[('biSize',ctypes.c_uint),('biWidth',ctypes.c_long),
                              ('biHeight',ctypes.c_long),('biPlanes',ctypes.c_ushort),
                              ('biBitCount',ctypes.c_ushort),('biCompression',ctypes.c_uint),
                              ('biSizeImage',ctypes.c_uint),('biXPelsPerMeter',ctypes.c_long),
                              ('biYPelsPerMeter',ctypes.c_long),('biClrUsed',ctypes.c_uint),
                              ('biClrImportant',ctypes.c_uint)]
                bi=_B(); bi.biSize=ctypes.sizeof(_B); bi.biWidth=w; bi.biHeight=-hh
                bi.biPlanes=1; bi.biBitCount=32
                buf=ctypes.c_void_p()
                hb=gdi.CreateDIBSection(hmem, ctypes.byref(bi), 0, ctypes.byref(buf), None, 0)
                old=gdi.SelectObject(hmem, hb)
                u.PrintWindow(h, hmem, 2)
                gdi.SelectObject(hmem, old)
                a=np.frombuffer((ctypes.c_ubyte*w*hh*4).from_address(buf.value),
                                dtype=np.uint8).reshape(hh,w,4)[:,:,:3].copy()
                gdi.DeleteObject(hb); gdi.DeleteDC(hmem); u.ReleaseDC(h, dc)
                if a.shape[0] == 900 and a.mean() > 5:
                    best = h
                    break
            except Exception:
                continue
        return best

    def _replay_thread(self, events, channel):
        import ctypes
        try:
            hwnd = 0
            if channel.startswith('后台'):
                hwnd = self._find_game_hwnd()
                if not hwnd:
                    self.root.after(0, lambda: self.status_var.set(
                        '未找到游戏窗口（游戏需要运行且非最小化）'))
                    return
                self.root.after(0, lambda: self.status_var.set(
                    '后台消息回放中… (F10 停止)'))
            else:
                self.root.after(0, lambda: self.status_var.set(
                    '3 秒后开始真实按键回放，请点一下游戏窗口保持前台！'))
                time.sleep(3.0)
            u = ctypes.windll.user32
            t0 = time.monotonic()
            sent = 0
            for ev in events:
                if self._replay_stop:
                    break
                t = ev['t'] / 1000.0
                wait = t - (time.monotonic() - t0)
                if wait > 0:
                    time.sleep(wait)
                vk = self._VK.get(str(ev.get('key', '')).lower())
                if not vk:
                    continue
                down = ev.get('type') == 'down'
                scan = u.MapVirtualKeyW(vk, 0)
                if channel.startswith('后台'):
                    lp = 1 | ((scan & 0xFF) << 16) | ((0 if down else 3) << 30)
                    u.PostMessageW(hwnd, 0x0100 if down else 0x0101, vk, lp)
                else:
                    u.keybd_event(vk, scan, 0 if down else 2, 0)
                sent += 1
            done = '已停止' if self._replay_stop else '完成'
            self.root.after(0, lambda: self.status_var.set(
                f'重放{done}：发送 {sent} 个事件（{channel.split(" ")[0]}通道）'))
        except Exception as err:
            msg = f'重放出错: {err}'
            self.root.after(0, lambda: self.status_var.set(msg))
        finally:
            self.root.after(0, lambda: (self.btn_replay.config(state='normal'),
                                        self.btn_stop_replay.config(state='disabled')))


    def log(self, s):
        self.txt.insert('end', s + '\n')
        self.txt.see('end')


def main():
    root = tk.Tk()
    RouteRecorder(root)
    root.mainloop()


if __name__ == '__main__':
    main()
