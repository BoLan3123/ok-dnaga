"""自动迷津（坠入深渊）—— 从 kdg.exe（C++ RoguelikeController v0.12）完整移植。

来源：kdg.exe 的 C++ RoguelikeController 源码（controller.cpp，2074 行）+
app/（actions/fire_handler/popup_handler/return_to_main_interface/tracking）。
检测层：mod/abyss/color_points.json 的 70 个色点目标（src/dna_ui/AbyssPoints.py
向量化实现）。分辨率：与 kdg 一致锁定 1280x720——任务启动时把游戏窗口客户区
强制调整为 1280x720，全部坐标 1:1 使用 kdg 原值，不做任何缩放。

流程（与 kdg 一致）：
    回主界面 FSM → 进入深渊 → 第 0 门(红门=普通战斗) → 门循环：
    按 Z 展示目标 → 按门优先度找门(大红/小红/蓝门/黄门) → 走到门前 F 进入
    → 红门=战斗（6/13/20 门强制 Boss 图，20 门为嗜晶者大 Boss）/
      蓝门=奇遇（火焰对话） / 黄门=休整（商店购买在第 19 门）
    → 死亡=复苏 X；战斗失败=结算退出；找门失败=小退复位（暂离→深渊→继续）
    → 第 20 门红门打完即一轮完成，回到主界面开始下一轮。

与 kdg 的行为差异（刻意为之）：
1. 关键失败（进不了深渊）不再重启游戏进程，改为提示音 + Windows 通知后停止任务
   （重启游戏进程风险高，交用户手动处理）。
2. 停止方式走 ok 框架：禁用任务时 self.sleep 抛 TaskDisabledException 中断全流程。
3. 相机/鼠标：相对移动走 move_mouse_relative（含灵敏度换算），坐标点击走框架
   click（帧坐标）；像素偏移→鼠标位移换算按 720p 基准缩放，防高分辨率过冲。
"""
import math
import os
import threading
import time

import cv2
import numpy as np
import win32api
import win32con
import win32gui
import win32ui
from qfluentwidgets import FluentIcon

from ok import Logger, TaskDisabledException

from src.dna_ui.AbyssPoints import AbyssPoints, BASE_W, BASE_H
from src.tasks.BaseDNATask import BaseDNATask
from src.tasks.DNAOneTimeTask import DNAOneTimeTask

logger = Logger.get_logger(__name__)


class _ForceExitWatchdog(threading.Thread):
    """后台暴力兜底线程（用户 2026-12-26 要求：24 小时暴力巡屏，见菜单即点退出结算）。

    独立于 ok 框架运行：自带 PrintWindow+BitBlt 抓帧（与框架同款通道，
    不受窗口遮挡影响），每 1 秒检测一次 ESC 菜单（底部按钮条暗色覆盖层）：
    - 菜单持续 ≥3 秒未被主流程处理 → 立即点「退出并结算」→ 自动点确认框「确定」；
    - 主流程超过 6 分钟无进展（_last_progress_ts 不更新）→ 超时保底：
      拉前台 + ESC + 退出并结算，强行结束本轮；
    - 主流程正常使用菜单时（abandon/回主界面 FSM/购买流程）通过
      task._wd_suppress 让位，避免误点干扰。
    判定全部用像素区域统计，不依赖可能失配的色点。"""

    MENU_REGION = (620, 695, 600, 1280)     # y0,y1,x0,x1 @720p：底部按钮条
    TEXT_BAND = (640, 678, 700, 1280)       # 菜单按钮白字带
    CONFIRM_REGION = (400, 418, 350, 950)   # 确认框红幅
    MENU_THRESHOLD = 75.0                   # 区域均值 < 75 判为暗色覆盖层
    TEXT_THRESHOLD = 400                    # 按钮白字像素数 > 400 才判菜单
    CONFIRM_THRESHOLD = 30.0                # R-G > 30 判为确认框红幅
    MENU_STUCK_SECONDS = 3.0
    STALL_SECONDS = 360.0

    def __init__(self, task):
        super().__init__(daemon=True, name='AbyssForceExitWatchdog')
        self.task = task
        self._stop_evt = threading.Event()
        self._menu_since = 0.0
        self._last_action = 0.0
        self._ap = AbyssPoints()

    def stop(self):
        self._stop_evt.set()

    # ---- 基础设施（自带抓帧/输入，与 ok 框架同款通道） ----
    def _hwnd(self):
        method = getattr(self.task.executor, 'method', None)
        return getattr(getattr(method, 'hwnd_window', None), 'hwnd', 0)

    def _grab(self):
        hwnd = self._hwnd()
        if not hwnd:
            return None
        try:
            l, t, r, b = win32gui.GetWindowRect(hwnd)
            w, h = r - l, b - t
            if w <= 0 or h <= 0:
                return None
            window_dc = win32gui.GetWindowDC(hwnd)
            dc_object = win32ui.CreateDCFromHandle(window_dc)
            compatible_dc = dc_object.CreateCompatibleDC()
            bitmap = win32ui.CreateBitmap()
            bitmap.CreateCompatibleBitmap(dc_object, w, h)
            win32gui.PrintWindow(hwnd, dc_object.GetSafeHdc(), 2)
            compatible_dc.SelectObject(bitmap)
            compatible_dc.BitBlt((0, 0), (w, h), dc_object, (0, 0), win32con.SRCCOPY)
            image = np.frombuffer(bitmap.GetBitmapBits(True), dtype=np.uint8)
            image.shape = (h, w, 4)
            frame = image[:, :, :3].copy()
            win32gui.DeleteObject(bitmap.GetHandle())
            compatible_dc.DeleteDC()
            dc_object.DeleteDC()
            win32gui.ReleaseDC(hwnd, window_dc)
            if frame.shape[:2] != (BASE_H, BASE_W):
                frame = cv2.resize(frame, (BASE_W, BASE_H))
            return frame
        except Exception:
            return None

    def _menu_on(self, frame):
        """ESC 菜单判定：底部按钮条变暗 + 按钮白字像素充足 + 非结算屏。
        （结算屏/加载屏同样整体变暗，但结算屏可被「结算」色点排除，
        加载屏几乎无白字——实拍帧量化：菜单亮字1487 / 确认框95 / 结算屏0）"""
        y0, y1, x0, x1 = self.MENU_REGION
        if float(frame[y0:y1, x0:x1].mean()) >= self.MENU_THRESHOLD:
            return False
        ty0, ty1, tx0, tx1 = self.TEXT_BAND
        bright = int((frame[ty0:ty1, tx0:tx1].mean(axis=2) > 180).sum())
        if bright < self.TEXT_THRESHOLD:
            return False
        if self._ap.find(frame, '结算')[0]:
            return False
        return True

    @staticmethod
    def _confirm_on(frame):
        y0, y1, x0, x1 = _ForceExitWatchdog.CONFIRM_REGION
        reg = frame[y0:y1, x0:x1]
        return float(reg[:, :, 2].mean()) - float(reg[:, :, 1].mean()) > \
            _ForceExitWatchdog.CONFIRM_THRESHOLD

    def _pm_esc(self):
        hwnd = self._hwnd()
        if not hwnd:
            return
        win32gui.PostMessage(hwnd, WM_KEYDOWN_WD, 0x1B, 0x00010001)
        time.sleep(0.06)
        win32gui.PostMessage(hwnd, WM_KEYUP_WD, 0x1B, 0xC0010001)

    def _pm_click(self, x, y):
        hwnd = self._hwnd()
        if not hwnd:
            return
        try:
            win32gui.PostMessage(hwnd, WM_ACTIVATE_WD, 0x00000008, 0)
            win32gui.PostMessage(hwnd, WM_ACTIVATE_WD, 0x00000008, 0)
            win32gui.PostMessage(hwnd, WM_SETFOCUS_WD, 0, 0)
            lparam = (int(y) << 16) | int(x)
            for mx, my in ((x // 2, y // 2), (int(x * 3 // 4), int(y * 3 // 4)), (x, y)):
                win32gui.PostMessage(hwnd, WM_MOUSEMOVE_WD, 0, (int(my) << 16) | int(mx))
                time.sleep(0.04)
            win32gui.PostMessage(hwnd, WM_MOUSEMOVE_WD, 0, lparam)
            time.sleep(0.05)
            win32gui.PostMessage(hwnd, WM_LBUTTONDOWN_WD, 1, lparam)
            time.sleep(0.06)
            win32gui.PostMessage(hwnd, WM_LBUTTONUP_WD, 0, lparam)
        except Exception:
            pass

    def _force_exit_sequence(self, menu_already_open):
        """强制退出结算：菜单已开→直接点退出；否则先按 ESC。之后处理确认框。"""
        if menu_already_open:
            self._stop_evt.wait(0.5)
        else:
            self._pm_esc()
            self._stop_evt.wait(2.0)
            frame = self._grab()
            if frame is None or not self._menu_on(frame):
                self._pm_esc()          # 可能在加载，再试一次
                self._stop_evt.wait(2.0)
        for _ in range(3):
            if self._stop_evt.is_set():
                return
            self._pm_click(*POS_EXIT_SETTLE)
            dialog = False
            for _w in range(12):
                if self._stop_evt.is_set():
                    return
                self._stop_evt.wait(0.5)
                frame = self._grab()
                if frame is not None and self._confirm_on(frame):
                    dialog = True
                    break
            if dialog:
                self._pm_click(*POS_CONFIRM_OK)
                self._stop_evt.wait(5.0)
                self.task.log_info('🕷️ 兜底线程：已点击退出并结算+确定，等待结算屏')
                return
        self.task.log_info('🕷️ 兜底线程：本次强制退出未见确认框（可能仍在加载，稍后继续巡屏）')

    # ---- 主循环 ----
    def run(self):
        while not self._stop_evt.is_set():
            try:
                self._tick()
            except Exception:
                pass
            self._stop_evt.wait(1.0)

    def _tick(self):
        task = self.task
        frame = self._grab()
        if frame is None:
            self._menu_since = 0.0
            return
        now = time.time()
        if getattr(task, '_wd_suppress', False):
            self._menu_since = 0.0
            return
        menu = self._menu_on(frame)
        if menu:
            if not self._menu_since:
                self._menu_since = now
            elif now - self._menu_since >= self.MENU_STUCK_SECONDS \
                    and now - self._last_action >= 10.0:
                task.log_info('🕷️ 兜底线程：ESC 菜单持续 3 秒未处理，强制点 退出并结算')
                self._force_exit_sequence(menu_already_open=True)
                self._last_action = time.time()
                self._menu_since = 0.0
                return
        else:
            self._menu_since = 0.0
        lp = getattr(task, '_last_progress_ts', 0.0)
        if lp and now - lp >= self.STALL_SECONDS \
                and now - self._last_action >= 60.0:
            task.log_info('🕷️ 兜底线程：主流程 6 分钟无进展，超时保底强制退出结算')
            try:
                task._force_foreground()
            except Exception:
                pass
            self._force_exit_sequence(menu_already_open=False)
            task._last_progress_ts = time.time()
            self._last_action = time.time()


# PostMessage 常量（watchdog 线程独立使用）
WM_KEYDOWN_WD, WM_KEYUP_WD = 0x0100, 0x0101
WM_ACTIVATE_WD, WM_SETFOCUS_WD = 0x0006, 0x0007
WM_MOUSEMOVE_WD, WM_LBUTTONDOWN_WD, WM_LBUTTONUP_WD = 0x0200, 0x0201, 0x0202

# kdg 小地图常量（1280x720 基准）
MINIMAP_CX = 149
MINIMAP_CY = 107
MINIMAP_DEAD_R = 16

# kdg 默认找门优先度（kdg/kdg/config.json 用户配置；代码内置默认为 黄门>蓝门>大红>小红）
DEFAULT_DOOR_PRIORITY = ['大红', '小红', '蓝门', '黄门']

# 全屏 ROI（基准坐标）
ROI_FULL = (0, 0, BASE_W, BASE_H)
# 火焰对话检测区（fire_handler kFireRoi）
ROI_FIRE = (700, 200, 550, 515)
# 移动停止图检测区（move_towards_target stop_roi）
ROI_STOP = (730, 280, 400, 300)
# 金柱扫描区：避开左上角金色 HUD 文字（175917 帧曾误命中 (93,353) 文字区），
# 右侧保留到画面边缘（175917 帧光柱在 x1019-1234）
ROI_GATE = (320, 0, 960, 720)
# 小地图 ROI（find_door_on_minimap）
ROI_MINIMAP = (50, 25, 190, 170)
# 「确定战斗」小红点识别区
ROI_RED_DOT = (15, 200, 50, 80)
# Boss 房中央带（v13.7 防小地图误命中）
ROI_BOSS_CENTER = (240, 180, 840, 460)
# 炮台 F 提示区
ROI_CANNON_F = ROI_STOP

# ESC 菜单按钮中心（1280x720 基准；由实机截图测量，按钮宽 ~110px 容差充足）
POS_EXIT_SETTLE = (1193, 658)    # ESC 菜单「退出并结算」（1280x720 实测 2026-12-26）
POS_LIKAI = (1014, 658)          # ESC 菜单「暂离」（参考，当前版本色点已失效）
POS_CONFIRM_OK = (658, 440)      # 退出确认框「确定」按钮（实测 2026-12-26）

# 蓝门事件/火焰流程点击目标（fire_handler kFireClickTargets）
FIRE_CLICK_TARGETS = ['蓝门愚人1', '蓝门织梦师', '蓝门余温', '蓝门今夕2', '蓝门湖中',
                      '蓝门提灯', '蓝门圣像', '蓝门摇篮曲', '礼物2', '礼物1', '游戏',
                      '对话', '过程对话']
FIRE_DETECT_TARGETS = ['空格', '礼物1', '礼物2', '游戏', '对话']

# 战斗目标 ROI（normal/boss_combat 的 targets 表，None=全屏）
COMBAT_TARGETS = {
    '复苏': None,
    '结算': (360, 135, 350, 500),
    '深渊': (40, 5, 100, 100),
    'Z': (1200, 600, 60, 100),
    '完成': (130, 230, 100, 100),
    '消散了': (550, 100, 200, 140),
    '夫人开了': (250, 600, 120, 115),
    '红条': (400, 10, 50, 100),
    '白条': (400, 10, 50, 100),
}


class AutoAbyssRogue(DNAOneTimeTask, BaseDNATask):

    # 兜底线程共享状态（watchdog 线程读，主线程写）
    _wd_suppress = False
    _last_progress_ts = 0.0

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.icon = FluentIcon.FLAG
        self.name = "自动迷津"
        self.description = ("启动时强制游戏窗口为 1280x720，必须前台，建议使用苏乙（练度越高越好），其次最好把怪物自爆deff取消——感谢一位不愿透露姓名脚本大佬提供的自动迷津源码")
        self.group_name = "全自动"
        self.group_icon = FluentIcon.CAFE

        self.default_config['刷几轮'] = 0
        self.config_description['刷几轮'] = '完整打完几轮后停止（一轮 = 打到并通关第 20 门）；0 = 无限循环'
        self.default_config['角色模式'] = '夫人'
        self.config_description['角色模式'] = ('夫人=远程花弓循环；苏乙=JS battleLoop 逻辑'
                                             '（Q 大招管理+space 升空躲 Boss 无敌期）')
        self.config_type['角色模式'] = {'type': 'drop_down', 'options': ['夫人', '苏乙']}
        for i in range(1, 5):
            self.default_config[f'门优先度{i}'] = DEFAULT_DOOR_PRIORITY[i - 1]
            self.config_description[f'门优先度{i}'] = '找门扫描顺序（大红/小红=战斗，蓝门=奇遇，黄门=休整）'
            self.config_type[f'门优先度{i}'] = {'type': 'drop_down',
                                                'options': ['大红', '小红', '蓝门', '黄门']}

        self.abyss = AbyssPoints()
        # 运行态（kdg 成员变量）
        self.door_count_ = 0
        self.move_4_ = False
        self.move_shift_ = False
        self.critical_failure_ = False
        self.q_active_ = False
        self.space_held_ = False
        self.q_active_since_ = 0.0
        self.skip_q_until_ = 0.0
        self.q_buff_streak_ = 0
        self.last_buff_handled_ = 0.0

    # ==================================================================
    # 入口
    # ==================================================================
    # ==================================================================
    # 分辨率强制：kdg 锁定 1280x720，本任务不做任何坐标缩放适配，
    # 启动时把游戏窗口客户区强制调整为 1280x720，之后所有坐标与 kdg 1:1。
    # ==================================================================
    def _ensure_720p(self):
        """强制游戏窗口客户区为 1280x720（kdg 原版锁定分辨率）。
        用捕获帧尺寸做最终验证（帧尺寸=客户区真值，不受 DPI 干扰）。"""
        for attempt in range(3):
            method = getattr(self.executor, 'method', None)
            hwnd = getattr(getattr(method, 'hwnd_window', None), 'hwnd', 0)
            if not hwnd:
                self.log_info('⚠️ 未找到游戏窗口句柄，无法强制 1280x720')
                return False
            try:
                l, t, r, b = win32gui.GetClientRect(hwnd)
                cw, ch = r - l, b - t
                if cw != BASE_W or ch != BASE_H:
                    wl, wt, wr, wb = win32gui.GetWindowRect(hwnd)
                    border_w = (wr - wl) - cw  # 边框+标题栏占用的像素
                    border_h = (wb - wt) - ch
                    win32gui.MoveWindow(hwnd, wl, wt, BASE_W + border_w, BASE_H + border_h, True)
                    self.sleep(1.2)
            except Exception as e:
                if isinstance(e, TaskDisabledException):
                    raise  # 停止信号不可吞（12-27 用户反馈按停止不停）
                self.log_info(f'⚠️ 调整游戏窗口尺寸失败: {e}')
                return False
            self.next_frame()
            f = self.frame
            if f is not None and f.shape[1] == BASE_W and f.shape[0] == BASE_H:
                return True
            self.log_info(f'第 {attempt + 1}/3 次强制 1280x720 未生效'
                          f'（当前帧 {f.shape[1] if f is not None else "?"}x{f.shape[0] if f is not None else "?"}），重试')
        return False

    def _require_720p(self):
        if not self._ensure_720p():
            self.log_info('❌ 无法将游戏窗口调整为 1280x720（若游戏为独占全屏请切换为窗口化/无边框）')
            self.log_info_notify('自动迷津：无法强制 1280x720 分辨率，请将游戏设为窗口化后重试')
            self.soundBeep(3)
            raise TaskDisabledException('自动迷津需要 1280x720 分辨率，强制调整游戏窗口失败')

    def run(self):
        DNAOneTimeTask.run(self)
        self._require_720p()
        self.move_mouse_to_safe_position(save_current_pos=False)
        # 光标锁定（复用自动护送的定案方案，BaseDNATask.start_cursor_clip）：
        # 迷津全程用真实相对位移驱动镜头，游戏失焦/开 ESC 菜单瞬间会释放
        # 自己的光标约束，下一次镜头拖动就把物理光标推出窗口，后续点击失效。
        # ClipCursor 系统级锁死在游戏画面内（30ms 补锁 + 越界拽回），
        # 相机读相对位移不受影响；finally 必释放，防止用户鼠标被困
        self.start_cursor_clip()
        rounds_limit = int(self.config.get('刷几轮', 0) or 0)
        rounds = 0
        # 兜底线程（用户要求：24小时暴力巡屏，见 ESC 菜单即点退出结算）
        self._wd_suppress = False
        self._last_progress_ts = time.time()
        watchdog = _ForceExitWatchdog(self)
        watchdog.start()
        try:
            while True:
                rounds += 1
                self._require_720p()  # 每轮校验：中途改了窗口尺寸也能自动拉回
                self._last_progress_ts = time.time()
                # 2026-12-27：开局场景闸门——上一轮弃局失败留下的残局
                # （层间界面/挂着菜单/死亡画面）不许直接开跑，先救援到
                # 结算屏/深渊入口再开局（13:56 雪崩的根源之一）
                self._scene_rescue()
                self.log_info(f'========== 第 {rounds} 轮迷津开始 ==========')
                success = self.run_one_rogue()
                self._last_progress_ts = time.time()
                if rounds_limit and rounds >= rounds_limit:
                    self.log_info(f'已达到设定轮数 {rounds_limit}，任务完成')
                    self.soundBeep()
                    break
                if not success:
                    if self.critical_failure_:
                        self.critical_failure_ = False
                        # 【保险丝 2026-12-27】不再一次性躺平（昨夜 03:28 停止后
                        # 空转 6 小时到用户手动重启）。关键失败后自动重试：
                        # 等待(2 分钟起逐次翻倍) → 强制前台 → 输入活性测试 →
                        # 通过则重开新一轮；5 次全失败才响铃真正停止。
                        # 等待期间压制兜底线程（防止盲按 X 干扰活性测试）。
                        self._wd_suppress = True
                        recovered = False
                        try:
                            for retry in range(1, 6):
                                wait_min = 2 * (2 ** (retry - 1))  # 2/4/8/16/32
                                self.log_info(
                                    f'❌ 进入深渊关键失败（kdg 原版会重启游戏，'
                                    f'此处自动重试），{wait_min} 分钟后第 {retry}/5 次重试')
                                self.log_info_notify(
                                    f'自动迷津：关键失败，{wait_min} 分钟后自动重试 {retry}/5')
                                self.soundBeep(1)
                                self.sleep(wait_min * 60)
                                if self._input_alive_check():
                                    self.log_info('✓ 输入活性正常，自动恢复挂机')
                                    recovered = True
                                    break
                                self.log_info('   输入仍无响应，继续等待...')
                        finally:
                            self._wd_suppress = False
                        if recovered:
                            continue
                        self.log_info('❌ 5 次自动重试均失败，任务停止（需手动检查游戏界面）')
                        self.log_info_notify('自动迷津：5 次重试失败，请检查游戏界面后重新启动任务')
                        self.soundBeep(3)
                        break
                    self.log_info('❌ 本轮迷津失败，继续下一轮')
                    continue
                self.log_info(f'✅ 第 {rounds} 轮迷津完成！')
        finally:
            watchdog.stop()
            self.stop_cursor_clip()  # 任何退出路径都必须释放，否则用户鼠标被困

    # ==================================================================
    # 基础设施：帧 / 检测 / 输入（kdg core 层的对应物）
    # ==================================================================
    def _frame(self):
        """当前帧（BGR）。强制下一帧保证与 kdg 的"每次检测新帧"语义一致。"""
        self.next_frame()
        return self.frame[:, :, :3]

    def _find(self, name, roi=None, frame=None, reverse=False):
        """kdg find_color：返回 (matched, x, y)。roi 为 1280x720 基准 (x,y,w,h)。"""
        if frame is None:
            frame = self._frame()
        return self.abyss.find(frame, name, roi=roi, reverse=reverse)

    def _find_any(self, names, roi=None, frame=None, reverse=False):
        """kdg find_colors：一次帧批量多目标。返回 {name: (matched, x, y)}。"""
        if frame is None:
            frame = self._frame()
        return self.abyss.find_any(frame, names, roi=roi, reverse=reverse)

    def _wait_for(self, name, timeout, interval=0.2, roi=None):
        """kdg wait_for_color。返回 (matched, x, y)。"""
        start = time.time()
        while time.time() - start < timeout:
            m, x, y = self._find(name, roi=roi)
            if m:
                return True, x, y
            self.sleep(interval)
        return False, -1, -1

    def _sx(self, x):
        return int(round(x * self._frame_width() / BASE_W))

    def _sy(self, y):
        return int(round(y * self._frame_height() / BASE_H))

    def _frame_width(self):
        return self.frame.shape[1]

    def _frame_height(self):
        return self.frame.shape[0]

    def _click(self, x, y, times=1, key='left', down_time=0.02, after_sleep=0.0):
        """kdg click_rel / click_position：基准坐标点击（times=双击等）。"""
        ax, ay = self._sx(x), self._sy(y)
        for i in range(max(1, times)):
            self.click(ax, ay, key=key, down_time=down_time)
            if after_sleep > 0:
                self.sleep(after_sleep)

    def _click_middle(self):
        self.click(self._sx(640), self._sy(360), key='middle')

    def _click_right(self, times=1):
        for _ in range(max(1, times)):
            self.click(self._sx(640), self._sy(360), key='right', down_time=0.05)
            self.sleep(0.05)

    def _press(self, key, hold=0.1):
        """kdg press_key(key, duration)：按住 hold 秒后松开。"""
        self.send_key(key, down_time=hold)

    def _key_down(self, key):
        self.send_key_down(key)

    def _key_up(self, key):
        self.send_key_up(key)

    def _tap(self, key):
        """kdg key_send：快速点按。"""
        self.send_key(key, down_time=0.02)

    def _move_mouse(self, dx, dy):
        """kdg move_mouse：相机相对移动（dnaga 带灵敏度换算 + 拉前台）。"""
        self.move_mouse_relative(int(dx), int(dy))

    def _move_mouse_abs(self, x, y):
        """kdg move_mouse_abs：光标移到窗口内基准坐标（不点击）。"""
        ax, ay = self._sx(x), self._sy(y)
        try:
            abs_x, abs_y = self.executor.interaction.capture.get_abs_cords(ax, ay)
            win32api.SetCursorPos((int(abs_x), int(abs_y)))
        except Exception:
            pass

    def _to_abs(self, x, y):
        """kdg to_absolute：基准坐标 → 帧坐标（再交给 _click）。"""
        return self._sx(x), self._sy(y)

    def _ensure_window_active(self):
        """kdg ensure_window_active。"""
        try:
            if not self.hwnd.is_foreground():
                self.log_info('>>> 检测到窗口未激活，正在激活...')
                self.hwnd.bring_to_front()
                self.sleep(0.15)
        except Exception as e:
            if isinstance(e, TaskDisabledException):
                raise  # 停止信号不可吞
            pass

    def _window_gone(self):
        """kdg window_gone：窗口销毁/最小化/隐藏。"""
        try:
            h = getattr(self.hwnd, 'hwnd', None)
            if not h:
                return False
            if not win32gui.IsWindow(h):
                return True
            return bool(win32gui.IsIconic(h)) or not bool(win32gui.IsWindowVisible(h))
        except Exception:
            return False

    def _is_suyi(self):
        return str(self.config.get('角色模式', '夫人')) == '苏乙'

    def _door_priority(self):
        order = []
        for i in range(1, 5):
            v = str(self.config.get(f'门优先度{i}', '') or '').strip()
            if v and v not in order:
                order.append(v)
        return order or list(DEFAULT_DOOR_PRIORITY)

    # ==================================================================
    # 单轮主流程（kdg run_one_rogue）
    # ==================================================================
    def run_one_rogue(self):
        # kdg reset_stats
        self.critical_failure_ = False
        self.q_active_ = False
        self.q_active_since_ = 0.0
        self.space_held_ = False
        self.move_4_ = False
        self.move_shift_ = False

        self._ensure_window_active()

        self.log_info('>>> 检查是否在进入深渊')
        if not self.return_to_main_interface():
            self.log_info('>>> 回到主界面失败')
            self.critical_failure_ = True
            return False

        self.log_info('>>> 步骤1: 进入深渊')
        if not self.enter_abyss():
            self.log_info('进入深渊，关键错误，停止')
            self.critical_failure_ = True
            return False
        self.log_info('>>> 步骤1完成，进入深渊成功')

        self.door_count_ = 0
        if not self.handle_red_door():
            return False
        self.log_info('✓ 首次阶段完成，准备进入主循环')

        while True:
            self.door_count_ += 1
            self.log_info(f'\n>>> 第 {self.door_count_} 个门：开始寻找...')

            door_found = False
            door_color = ''
            door_deadline = time.time() + 180  # 单门搜索硬预算：防止视角反复旋转无限循环
            for attempt in range(2):
                if time.time() > door_deadline:
                    self.log_info('⏰ 单门搜索超预算（180s），放弃本轮并退出结算')
                    self.abandon_run_exit()
                    return False
                self._press('z', 0.1)

                plan = None
                for i in range(3):
                    self.log_info(f'   [找门] 第{i + 1}次 decide_door_plan 尝试')
                    plan = self.decide_door_plan()
                    self.log_info(f"   [找门] 计划结果 valid={plan['valid']} target={plan['target']} "
                                  f"expected={plan['expected']} stop={plan['stop_image']}")
                    if plan['valid']:
                        break
                    if i == 0:
                        # 【层间过渡 2026-12-27】33/33 收集完进入下层时，门要等几秒
                        # 才刷出（昨夜 03:02/03:26 存证画面无门即弃局，每轮浪费
                        # 2-3 分钟）。首次未命中先等 5 秒原角度重扫，不动视角。
                        self.log_info('   [找门] 未命中，等 5 秒（层间过渡可能未刷门）后重扫')
                        self.sleep(5)
                    else:
                        self.log_info('   [找门] 计划无效，尝试 右转')
                        self.show_z()
                        self._move_mouse(100, 0)
                if not plan['valid']:
                    self.log_info('❌ 未识别到目标，找门失败')
                    door_color = ''
                else:
                    for i in range(3):
                        door_color = self.find_and_move_to_target(
                            plan['target'], plan['stop_image'], plan['expected'])
                        if not door_color:
                            self.log_info('尝试 右转')
                            self.show_z()
                            self._move_mouse(100, 0)
                            new_plan = self.decide_door_plan()
                            # 【防振荡】新旧目标同为红门时锁定原目标：
                            # 大红/小红进入结果相同（战斗），在两扇红门间换目标
                            # 只会让视角来回摆动无法锁定（用户实测问题）
                            if (new_plan['valid'] and plan['valid']
                                    and plan['target'] in ('大红', '小红')
                                    and new_plan['target'] in ('大红', '小红')):
                                new_plan = plan
                            plan = new_plan
                        else:
                            break

                if door_color:
                    # 【第19门即走】用户要求：进入第 19 门后不再处理门内内容、
                    # 不许再移动，立即退出并结算重开（原第 20 门大 Boss 已取消）
                    if self.door_count_ >= 19:
                        self.log_info('✅ 已进入第 19 门，按要求不再移动，直接退出并结算...')
                        self._last_progress_ts = time.time()
                        if not self.abandon_run_exit():
                            return False
                        return True
                    ok = False
                    if door_color == 'red':
                        self.log_info('✓ 找到红门进入...')
                        ok = self.handle_red_door()
                    elif door_color == 'yellow':
                        self.log_info('✓ 找到黄门进入...')
                        ok = self.handle_yellow_door()
                    elif door_color == 'blue':
                        self.log_info('✓ 找到蓝门进入...')
                        ok = self.handle_blue_door()
                    if not ok:
                        return False
                    self._last_progress_ts = time.time()
                    door_found = True
                    break
                else:
                    self.log_info('❌ 找门完全失败！')
                    self._save_door_fail_evidence('first')
                    if attempt < 1:
                        self.log_info('>>> 右转后重试找门...')
                        self.show_z()
                        self._move_mouse(100, 0)
            if not door_found:
                self.log_info('两次找门失败，退出并结算后重开...')
                self._save_door_fail_evidence('final')
                self.abandon_run_exit()
                return False

    # ==================================================================
    # 进入深渊（kdg enter_abyss）
    # ==================================================================
    def _save_door_fail_evidence(self, tag):
        """找门失败存证：保存当前帧，供事后分析门的实际位置/可见性。"""
        try:
            p = self.save_debug_frame('doorfail_%s_%s.png' % (time.strftime('%H%M%S'), tag), subdir='map_debug')
            if p:
                self.log_info('📸 找门失败已存证: %s' % p)
            else:
                self.log_info('📸 存证失败：无可用帧')
        except Exception as e:
            self.log_info('📸 存证异常: %s' % e)

    def _save_popup_evidence(self):
        """弹窗关闭失败存证：看清这个关不掉的弹窗到底是什么。"""
        try:
            p = self.save_debug_frame('popupfail_%s.png' % time.strftime('%H%M%S'), subdir='map_debug')
            if p:
                self.log_info('📸 弹窗已存证: %s' % p)
            else:
                self.log_info('📸 弹窗存证失败：无可用帧')
        except Exception as e:
            self.log_info('📸 弹窗存证异常: %s' % e)

    def enter_abyss(self):
        self.log_info('>>> 识别并点击深渊入口')
        m, _, _ = self._wait_for('深渊', 2.0, 0.3)
        if m:
            self._click(1150, 590)
            self.sleep(0.1)
        else:
            self.log_info('❌ 未找到深渊入口')

        m, _, _ = self._wait_for('开始', 2.0, 0.3)
        if m:
            self._click(1100, 630)
            self.sleep(0.1)
            self._click(1110, 630)
        else:
            self.log_info('❌ 未找到开始按钮')
            q, qx, qy = self._wait_for('结束', 1.0, 0.3)
            if not q:
                self.log_info('❌ 结束')
                return False
            self._click(qx, qy)
            self.sleep(0.3)
            q, qx, qy = self._wait_for('确定', 2.0, 0.3)
            self._click(qx, qy)
            recover_start = time.time()
            recovered = False
            while time.time() - recover_start < 10.0:
                self._click(150, 600)
                r, _, _ = self._find('开始')
                if r:
                    self.log_info('✓ 重试找到开始按钮')
                    self._click(1100, 630)
                    self.sleep(0.1)
                    self._click(1110, 630)
                    recovered = True
                    break
                self.sleep(1.0)
            if not recovered:
                self.log_info('❌ 10秒内未重新找到开始按钮')
                return False

        # 等待进图（20 秒内出现 Z 或空白弹窗）
        wait_start = time.time()
        check_count = 0
        last_log_time = 0.0
        while time.time() - wait_start < 20.0:
            check_count += 1
            elapsed = time.time() - wait_start
            if elapsed - last_log_time >= 5.0:
                self.log_info(f'>>> 等待中... {elapsed:.1f}s/20.0s（已检测{check_count}次）')
                last_log_time = elapsed
            e, _, _ = self._find('Z')
            if e:
                self.log_info('✓ 检测到Z，等待1.5秒检查弹窗')
                self.sleep(1.5)
                self.show_z()
                return True
            if self.handle_popup():
                self.log_info('✓ 检测到空白弹窗，处理弹窗准备战斗')
                return True
            self.sleep(0.2)
        self.log_info('⚠️ 20秒内未检测到明确标志，继续执行')
        return True

    # ==================================================================
    # 小退复位（kdg small_logout_reset）——已停用：当前游戏版本 ESC 菜单
    # 「暂离」色点失效（kdg 原版 5 份日志 0 次成功），恢复流程改走
    # abandon_run_exit（退出并结算）。方法保留供参考/回滚。
    # ==================================================================
    def small_logout_reset(self):
        self.log_info('>>> 开始小退复位流程...')
        for _ in range(3):
            self.log_info('>>> 按ESC键...')
            self._press('esc', 0.1)
            self.log_info('>>> 查找暂离...')
            m, mx, my = self._wait_for('暂离', 3.0, 0.2)
            if m:
                self._click(mx, my, times=2)
        self.log_info('>>> 等待深渊按钮...')
        m, _, _ = self._wait_for('深渊', 60.0, 0.2)
        if m:
            self._click(1150, 620)
            self.sleep(0.1)
        else:
            self.log_info('>>> 未找到深渊按钮')
            return False
        self.log_info('>>> 查找继续按钮...')
        m, mx, my = self._wait_for('继续', 3.0, 0.2)
        if not m:
            self.log_info('❌ 未找到继续按钮')
            return False
        self.log_info('✓ 找到继续按钮，点击...')
        self._click(mx, my, times=2)
        self._wait_for('Z', 16.0, 0.2)
        self.log_info('✓ 小退复位流程完成')
        return True

    # ==================================================================
    # 退出并结算（超时/失败恢复 + 19 门即结算共用）
    # ==================================================================
    def _overlay_present(self):
        """屏幕出现暗色覆盖层（ESC 菜单/确认框/结算屏）：底部按钮条区域显著变暗。"""
        frame = self._frame()
        if frame is None or frame.size == 0:
            return False
        h, w = frame.shape[:2]
        y0, y1 = int(round(620 * h / BASE_H)), int(round(695 * h / BASE_H))
        x0, x1 = int(round(600 * w / BASE_W)), int(round(1280 * w / BASE_W))
        return float(frame[y0:y1, x0:x1].mean()) < 75.0

    def _reward_popup_present(self):
        """奖励展示弹窗（获得烛芯/遗物/组合等，用户定案 2026-12-27 全都要清）：
        全屏暗化遮罩盖住局内 HUD，中央区域显著变暗。
        实测（2026-12-27 存证帧）：烛芯 75 / ESC菜单 87 / 正常局内 127，
        阈值取 105（用户定案调低）覆盖暗色卡片弹窗；
        ESC 菜单由调用方用 _overlay_present 排除（菜单走点退出结算路径，不能猛击）。"""
        frame = self._frame()
        if frame is None or frame.size == 0:
            return False
        h, w = frame.shape[:2]
        y0, y1 = int(round(200 * h / BASE_H)), int(round(520 * h / BASE_H))
        x0, x1 = int(round(420 * w / BASE_W)), int(round(860 * w / BASE_W))
        return float(frame[y0:y1, x0:x1].mean()) < 105.0

    def _confirm_dialog_visible(self):
        """退出确认框红幅「提前结算将…」：红色通道显著高于绿色。"""
        frame = self._frame()
        if frame is None or frame.size == 0:
            return False
        h, w = frame.shape[:2]
        y0, y1 = int(round(400 * h / BASE_H)), int(round(418 * h / BASE_H))
        x0, x1 = int(round(350 * w / BASE_W)), int(round(950 * w / BASE_W))
        reg = frame[y0:y1, x0:x1]
        return float(reg[:, :, 2].mean()) - float(reg[:, :, 1].mean()) > 30.0

    def _force_foreground(self):
        """把游戏窗口拉到前台。游戏在后台时渲染节流、输入延迟，
        所有基于帧的检测都会失真（2026-12-26 实机实验确认）。"""
        try:
            if not self.hwnd.is_foreground():
                self.log_info('>>> 游戏窗口不在前台，激活...')
                self.hwnd.bring_to_front()
                self.sleep(1.0)
        except Exception as e:
            if isinstance(e, TaskDisabledException):
                raise  # 停止信号不可吞
            pass

    def _exit_from_open_menu(self):
        """菜单已开状态下直接撤离：点「退出并结算」→确认框「确定」→等结算屏。
        （2026-12-27 教训：菜单开着时再按 ESC 是把菜单关掉——ESC 是翻转开关，
        上午 11:12-11:40 活性测试 5 连败正是反复按 ESC 翻烧饼导致的。）"""
        self._click(*POS_EXIT_SETTLE)
        for _ in range(16):
            self.sleep(0.5)
            if self._find('结算')[0] or self._find('深渊')[0]:
                self.log_info('✓ 撤离成功，已回结算/主城')
                self._last_progress_ts = time.time()
                return True
            if self._confirm_dialog_visible():
                m, mx, my = self._find('确定')
                if m:
                    self._click(mx, my)
                else:
                    self._click(*POS_CONFIRM_OK)
        self.log_info('⚠️ 菜单已开但撤离未确认，交由主流程处理')
        return False

    def _input_alive_check(self):
        """输入活性测试（2026-12-27 保险丝配套，同日二次修正）：
        - 画面已在结算屏/深渊主界面 → 直接通过；
        - 先猛击清掉奖励弹窗（烛芯/遗物/组合），杜绝 ESC 被弹窗吞掉；
        - 菜单已开 = 之前 ESC 生效的直接证据 → 不再按 ESC 翻转，直接点
          「退出并结算」撤离回主城（顺便为重开新一轮铺路）；
        - 菜单没开才发一次 ESC，弹出后同样直接撤离。"""
        try:
            self._force_foreground()
            self.sleep(1.5)
            if self._find('结算')[0] or self._find('深渊')[0]:
                self.log_info('   [活性] 检测到主界面/结算屏，游戏画面正常')
                return True
            if self._reward_popup_present():
                self.log_info('   [活性] 检测到奖励弹窗（烛芯/遗物等），猛击清理...')
                self.handle_popup()
            if self._overlay_present():
                self.log_info('   [活性] ESC 菜单已处于打开状态（之前的按键生效了），直接撤离')
                return self._exit_from_open_menu()
            self._press('esc', 0.1)
            self.sleep(2.0)
            if self._overlay_present():
                self.log_info('   [活性] ESC 菜单正常弹出，输入通道存活；顺手撤离回主城')
                return self._exit_from_open_menu()
            self.log_info('   [活性] ESC 未打开菜单（输入可能失效或处于特殊界面）')
            return False
        except Exception as e:
            if isinstance(e, TaskDisabledException):
                raise  # 停止信号不可吞（活性测试裹着撤离全流程，最容易吞停止）
            self.log_info(f'   [活性] 测试异常: {e!r}')
            return False

    def _try_exit_settle_click(self):
        """点「退出并结算」→ 确认框「确定」→ 等结算屏。返回 True=已触发/到位。

        2026-12-27 14:2x 教训（13:56 弃局 4 连败事故）：弃局循环里"判定菜单
        没开就 continue"会翻烧饼——菜单实际开着但判定漏掉时，永远走不到
        点按钮那步。现在无论菜单判定结果如何都执行本点击：菜单没开时
        点的是场景空地（无害），开着则直接命中。
        防误点保护：走到本流程的前提是「结算/深渊」均未检测到——主城必有
        深渊入口，检测不到即说明在局内/层间，盲点「退出并结算」安全；
        主城场景在救援入口处就会被深渊检测拦截，不会走到这里。"""
        self._click(*POS_EXIT_SETTLE)
        dialog = False
        for w in range(10):
            self.sleep(0.5)
            if self._find('结算')[0] or self._find('深渊')[0]:
                self.log_info('✓ 已触发退出并结算')
                self._last_progress_ts = time.time()
                return True
            if self._confirm_dialog_visible():
                dialog = True
                break
            if w == 5 and self._overlay_present():
                self.log_info('   确认框未出现且菜单仍开，补点一次退出按钮')
                self._click(*POS_EXIT_SETTLE)
        if not dialog:
            return False
        self.log_info('>>> 检测到退出确认框，点击确定')
        m3, mx3, my3 = self._find('确定')
        if m3:
            self._click(mx3, my3)
        else:
            self._click(*POS_CONFIRM_OK)
        start = time.time()
        while time.time() - start < 20.0:
            if self._find('结算')[0] or self._find('深渊')[0]:
                self.log_info('✓ 已触发退出并结算')
                self._last_progress_ts = time.time()
                return True
            if self._confirm_dialog_visible():
                self._click(*POS_CONFIRM_OK)
            self.sleep(0.5)
        return False

    def _scene_rescue(self, max_attempts=3):
        """开局前场景闸门（2026-12-27 13:56 教训：弃局失败后带病开下一轮，
        层间残局被误判成主城 → 世界流程 → 找不到深渊入口 → 关键失败雪崩）。
        每轮开始确认处于 结算屏/深渊入口 可开局状态；不干净则救援：
        弹窗猛击 → ESC 菜单区分处理（相机=主城收起；退出=局内撤离）→
        无菜单响应按 X（死亡画面）。返回 True=场景可开局。"""
        for attempt in range(1, max_attempts + 1):
            self._force_foreground()
            self.sleep(1.0)
            if self._find('结算')[0] or self._find('深渊')[0]:
                if attempt > 1:
                    self.log_info('✓ [开局检查] 场景救援成功，已回到可开局状态')
                    self._last_progress_ts = time.time()
                return True
            self.log_info(f'   [开局检查] 场景不干净（第{attempt}/{max_attempts}次），执行救援')
            if self._reward_popup_present():
                self.log_info('   [开局检查] 有奖励弹窗（烛芯/遗物等），猛击清理')
                self.handle_popup()
                if self._find('结算')[0] or self._find('深渊')[0]:
                    return True
            if self._overlay_present():
                # 「退出」/「相机」模板在当前游戏版本已失效（实测+FSM 注释佐证），
                # 改用场景语义区分：走到这里说明结算/深渊都没检测到——主城必有
                # 深渊入口，检测不到即在局内/层间，菜单必含「退出并结算」→ 撤离
                self.log_info('   [开局检查] ESC菜单开着且非主城（无深渊入口），撤离回结算')
                self._exit_from_open_menu()
                continue
            self._press('esc', 0.1)
            self.sleep(2.0)
            if self._overlay_present():
                self.log_info('   [开局检查] ESC打开菜单（局内），撤离回结算')
                self._exit_from_open_menu()
                continue
            self.log_info('   [开局检查] ESC无菜单响应（死亡画面/加载中），盲按 X 后重试')
            self._press('x', 1.0)
            self.sleep(2.0)
        self.log_info('⚠️ [开局检查] 救援未确认成功，仍尝试开局（失败由保险丝兜底）')
        return False

    def abandon_run_exit(self):
        """放弃本轮迷津：ESC → 确认菜单已开 → 点「退出并结算」→ 确认框点「确定」→ 等结算屏。

        2026-12-26 二次实机修正（整链路实机实验验证通过）：
        - 成功判据只用 结算/深渊——Z 是局内常驻技能图标，用它判成功会把"还在局内"
          误判为"已回到世界"，正是上一版卡死的根源之一；
        - 游戏在后台时渲染延迟可达数秒，每步等待加长，点退出后若确认框未出现
          且菜单仍开则补点一次；
        - 开始前把游戏窗口拉到前台，杜绝后台节流导致的检测失真。"""
        self.log_info('>>> 退出并结算：放弃本轮迷津')
        self._wd_suppress = True   # 本函数自己管理菜单，兜底线程让位
        try:
            self._force_foreground()
            self.sleep(2.0)  # 等进门加载/过场结束（此时段输入会被游戏忽略）
            # 2026-12-27：先猛击清掉奖励弹窗（烛芯/遗物/组合）——上午 11:09 弃局
            # ESC×4 全被挂着的烛芯界面吞掉，连判 4 次「菜单未打开」后放弃本轮
            if self._reward_popup_present():
                self.log_info('   检测到奖励弹窗，先猛击清理再开菜单')
                self.handle_popup()
            for i in range(4):
                if self._find('结算')[0] or self._find('深渊')[0]:
                    self.log_info('✓ 检测到结算屏/大世界，退出已生效')
                    self._last_progress_ts = time.time()
                    return True
                # 2026-12-27：ESC 是翻转开关——菜单已开时再按会把菜单关掉，
                # 必须先查状态再决定按不按（上午活性测试 5 连败的根源）
                if self._overlay_present():
                    self.log_info(f'   ESC菜单已开（第{i + 1}轮检查），直接点退出并结算')
                else:
                    self._press('esc', 0.1)
                    self.sleep(2.0)
                # 2026-12-27 14:2x：无论菜单判定结果如何都执行退出点击
                # （盲点兜底）。13:56 事故：菜单实际开着但判定连续漏掉，
                # 4 轮循环全在按 ESC 翻烧饼，从未走到点按钮那步 → 弃局
                # 失败 → 带病开下一轮 → 雪崩。
                if self._try_exit_settle_click():
                    return True
                self.log_info(f'   第{i + 1}/4 次退出未生效，清弹窗后重试')
                self.handle_popup()  # 新弹出的奖励弹窗（烛芯/遗物等）会吞 ESC，先清掉
            self._press('esc', 0.1)
            self.log_info('⚠️ 退出并结算未生效（菜单/确认框均未按预期出现，请截图游戏画面）')
            return False
        finally:
            self._wd_suppress = False

    # ==================================================================
    # 地图识别（kdg identify_yellow/blue_map_type）
    # ==================================================================
    def identify_yellow_map_type(self):
        m, mx, my = self._find('黄点')
        if not m:
            return ''
        regions = [('短路', 550, 110, 120, 120), ('远路', 315, 145, 120, 120)]
        return self._match_region(regions, mx, my)

    def identify_blue_map_type(self):
        m, mx, my = self._find('黄点')
        if not m:
            return ''
        regions = [('短路', 610, 165, 120, 120), ('远路', 275, 165, 120, 120),
                   ('蓝门-快路', 560, 420, 120, 120), ('蓝门-炮台', 210, 360, 120, 120)]
        return self._match_region(regions, mx, my)

    def _match_region(self, regions, mx, my):
        """黄点命中位置 → 地图名（区域为基准坐标）。"""
        sx, sy = self._frame_width() / BASE_W, self._frame_height() / BASE_H
        for name, l, t, w, h in regions:
            if l * sx <= mx < (l + w) * sx and t * sy <= my < (t + h) * sy:
                self.log_info(f'✓ 识别到地图: {name}')
                return name
        return ''

    # ==================================================================
    # 地图动作 + 走法宏（kdg execute_map_action + app/actions.cpp）
    # ==================================================================
    def execute_map_action(self, map_type):
        self.sleep(0.5)
        if map_type == '远路':
            self.move_shift_ = True
            self.log_info('执行 蓝黄门-远路')
            self._move_mouse(-200, -180)
            if not self.blue_yellow_door_long():
                return False
            self._click_middle()
        elif map_type == '短路':
            self.move_shift_ = True
            if not self.blue_yellow_door_short():
                return False
        elif map_type == '蓝门-快路':
            self.move_4_ = True
            if not self.blue_door_fast():
                return False
        elif map_type == '蓝门-炮台':
            self.move_4_ = True
            if not self.blue_door_turret():
                return False
        else:
            self.log_info('未识别地图，使用通用方法')
            self.move_4_ = True
            r, _, _ = self._find('黄点')
            if not r:
                self.log_info('未识别地图：屏幕找不到黄点，小地图辅助扫圈')
                if self.minimap_sweep_recover('黄点'):
                    self.track_color(ROI_FULL, 640, 360, '黄点', 3, 'both')
            if r or self._find('黄点')[0]:
                self.move_towards_target('黄点', 3, 1, 'F', 6)
        return True

    def boss_macro(self):
        """kdg boss()：三连 4+左键下落攻击。"""
        try:
            for _ in range(3):
                self._press('4', 0.1)
                self.sleep(0.5)
                self._click(640, 360)
                self.sleep(0.8)
            self.sleep(0.1)
            return True
        except Exception as e:
            if isinstance(e, TaskDisabledException):
                raise  # 停止信号不可吞
            return False

    def blue_yellow_door_short(self):
        self._press('4', 0.1)
        self.sleep(1)
        self._press('4', 0.1)
        self.sleep(1)
        self._key_down('w')
        self.sleep(0.5)
        self._key_up('w')
        return True

    def blue_yellow_door_long(self):
        self._key_down('w')
        self.sleep(0.4)
        self._key_down('shift')
        self.sleep(0.3)
        self._key_up('shift')
        self.sleep(0.2)
        self._press('4', 0.1)
        self.sleep(0.5)
        self._press('space', 0.2)
        self.sleep(0.1)
        self._key_down('shift')
        self.sleep(0.1)
        self._key_up('shift')
        self.sleep(0.1)
        self._key_up('w')
        self.sleep(0.1)
        self._click(640, 360)
        return True

    def blue_door_fast(self):
        self._key_down('w')
        self.sleep(0.3)
        self._key_down('shift')
        self.sleep(0.2)
        self._key_up('shift')
        self.sleep(0.1)
        self._key_up('w')
        self.sleep(0.2)
        self._click(640, 360)
        self.sleep(0.3)
        return True

    def blue_door_turret(self):
        self._key_down('a')
        self.sleep(0.9)
        self._key_up('a')
        self.sleep(0.1)
        self._key_down('w')
        self.sleep(0.8)
        self._key_up('w')
        return True

    # ==================================================================
    # 购买流程（kdg purchase_flow）
    # ==================================================================
    def purchase_flow(self):
        self.log_info('>>> 执行购买流程')
        self._wd_suppress = True   # 购买界面会盖住菜单判定区，兜底线程让位
        try:
            m, bx, by = self._find('购买')
            if m:
                for _ in range(40):
                    self._click(bx, by)
                    mm, _, _ = self._find('没货', roi=(1010, 500, 120, 120))
                    if mm:
                        break
                    self.sleep(0.2)
            self.log_info('>>> 退出购买界面...')
            for esc_attempt in range(8):
                self.log_info(f'>>> 按ESC退出（第{esc_attempt + 1}次）...')
                self._press('esc', 0.1)
                m, _, _ = self._wait_for('Z', 1.5, 0.2)
                if m:
                    self.log_info('✓ 成功退出购买界面')
                    return True
            self.log_info('⚠️ 尝试6次ESC后仍未完全退出购买界面')
            self.log_info('✓ 购买流程退出完成')
            return True
        finally:
            self._wd_suppress = False

    # ==================================================================
    # 三类门处理（kdg handle_red/yellow/blue_door + handle_cannon_door）
    # ==================================================================
    def handle_red_door(self, retry_count=0):
        self.move_4_ = True
        if retry_count >= 2:
            self.log_info('❌ 红门流程重试次数已达上限，失败重开')
            return False
        if retry_count > 0:
            self.log_info('>>> 执行红门流程重试尝试）')
        else:
            self.log_info('>>> 执行红门流程')
        combat_result = ''
        if self.door_count_ in (6, 13, 20):
            self.log_info(f'第{self.door_count_}个门，强制判定为Boss地图')
            combat_result = self.handle_boss_map()
        else:
            combat_result = self.normal_combat()
        if combat_result == 'timeout':
            self.log_info(f'⚠️ 红门战斗超时结束（第{retry_count + 1}次尝试）')
            if retry_count == 0:
                self.log_info('>>> 第一次超时，退出并结算后重开本轮...')
                if self.abandon_run_exit():
                    self.log_info('✓ 已退出并结算，将重开新一轮迷津')
                else:
                    self.log_info('⚠️ 退出结算流程未完全成功，仍尝试重开')
                return False
            self.log_info('>>> 第二次超时，返回失败')
            return False
        elif combat_result == 'failed':
            self.log_info('>>> 战斗失败，准备开始下一局...')
            return False
        return True

    def handle_yellow_door(self):
        self.log_info('>>> 处理黄门')
        map_type = ''
        for _ in range(5):
            map_type = self.identify_yellow_map_type()
            if map_type:
                break
            self.sleep(0.3)
        if map_type:
            self.execute_map_action(map_type)
        else:
            self.move_4_ = True
        if self.door_count_ == 19:
            for _ in range(6):
                self._tap('f')
                self.sleep(0.3)
            m, _, _ = self._wait_for('购买', 2, 0.2)
            if m:
                self.log_info('✓ 检测到购买按钮，进入购买模式')
                self.purchase_flow()
            else:
                self.log_info('未检测购买，直接走门')
        return True

    def handle_blue_door(self):
        self.log_info('>>> 处理蓝门')
        map_type = ''
        for _ in range(5):
            map_type = self.identify_blue_map_type()
            if map_type:
                break
            self.sleep(0.3)
        self.execute_map_action(map_type)

        m, _, _ = self._wait_for('火焰', 2, 0.2, roi=(800, 333, 200, 53))
        if m:
            for _ in range(4):
                self._tap('f')
                self.sleep(0.2)
            self.handle_fire()
        else:
            self.log_info('备用方案走路调整')
            max_attempts = 2
            max_resets = 3
            total_tries = 0
            roi = (215, 90, 909, 533)
            while total_tries < max_attempts * (max_resets + 1):
                attempt = total_tries % max_attempts
                if attempt == 1 and total_tries >= max_attempts:
                    self.log_info('>>> 尝试失败，使用跳过障碍功能')
                    self.skip_obstacle('黄点')
                r = self.track_color(roi, 640, 360, '黄点', 30, 'horizontal')
                if r[0]:
                    if self.move_towards_target('黄点', 3, 1, '火焰', 6):
                        self.log_info('找到火焰，执行交互')
                        for _ in range(4):
                            self._tap('f')
                            self.sleep(0.2)
                        self.handle_fire()
                        break
                else:
                    self.log_info('>>> 黄点屏幕丢失，小地图辅助扫圈')
                    if self.minimap_sweep_recover('黄点'):
                        total_tries += 1
                        continue
                    self.log_info('>>> 小地图也没有黄点，向左转')
                    self._move_mouse(-267, 0)
                    self.sleep(0.1)
                total_tries += 1
                if total_tries % max_attempts == 0 and total_tries > 0:
                    reset_count = total_tries // max_attempts
                    self.log_info(f'>>> 第 {reset_count} 轮尝试完成')
                    if reset_count > max_resets:
                        self.log_info('>>> 已达到最大重置次数，失败')
                        return False

        if map_type == '蓝门-炮台':
            self.handle_cannon_door()
        return True

    def handle_cannon_door(self):
        self.log_info('🎯 >>> 开始处理蓝门-炮台流程')
        self.log_info('>>> 尝试主要路径（向右移动后交互）')
        self._key_down('d')
        self.sleep(0.3)
        self._key_down('space')
        self.sleep(0.2)
        self._key_up('space')
        self.sleep(0.3)
        self._key_up('d')

        for _ in range(2):
            m, _, _ = self._wait_for('F', 1.0, 0.2, roi=ROI_CANNON_F)
            if m:
                self.log_info('>>> 执行炮台交互')
                for _ in range(4):
                    self._tap('f')
                    self.sleep(0.5)
                    if not self._find('F')[0]:
                        break
                break
            self.log_info('>>> 备用路径复位')
            self.log_info('>>> 执行复位操作...')
            if not self.reset_position():
                self.log_info('❌ 复位失败')
                return False
            self.log_info('✓ 复位完成')

        self._move_mouse_abs(10, 700)
        for _ in range(4):
            self._tap('f')
            m, mx, my = self._wait_for('确定', 1.5, 0.2, roi=ROI_CANNON_F)
            if m:
                self._click(mx, my, times=2)
                break
        self.show_z()
        return True

    def handle_boss_map(self):
        self.log_info('🔥 >>> Boss地图流程')
        self.track_color(ROI_FULL, 640, 500, '黄点', 30, 'both')
        if not self.boss_macro():
            return 'failed'
        # v13.7：中央带找黄点（防小地图误命中），按 4 飞接近
        for _ in range(3):
            e, _, _ = self._find('黄点', roi=ROI_BOSS_CENTER)
            if not e:
                self.log_info('Boss房：黄点不在视野，小地图辅助扫圈')
                if self.minimap_sweep_recover('黄点'):
                    e, _, _ = self._find('黄点', roi=ROI_BOSS_CENTER)
                    self.log_info('Boss房：小地图辅助成功，继续接近')
                if not e:
                    self.log_info('Boss房：小地图也没有黄点，跳过接近直接开打')
                    break
            self._tap('4')
            self.sleep(0.5)
            self._click(640, 360)
            self.sleep(0.8)
        combat_result = self.boss_combat()
        if combat_result == 'timeout':
            return 'timeout'
        if combat_result == 'Success':
            return 'ok'
        self.log_info('>>> boss战失败，准备开始下一局...')
        return 'failed'

    # ==================================================================
    # 战斗（kdg normal_combat / boss_combat）
    # ==================================================================
    def normal_combat(self):
        self.log_info('>>> 开始普通战斗')
        combat_start = time.time()
        last_e_time = 0.0
        last_rotation_time = 0.0
        last_z_time = 0.0
        last_bow_time = 0.0
        rotation_number = 0
        q_ready_streak = 0
        combat_timeout = 60
        last_win_check = combat_start
        # 复苏兜底：色点失配（如暂离同款 UI 改版）时，10 秒无识别进展盲按 X
        last_progress = combat_start
        last_blind_x = 0.0
        blind_x_saved_ = False     # 死亡画面存证（每场战斗一张）
        self._combat_revive_retry_ = False  # 超时复苏重打（每场战斗限一次）
        zx, zy = self._to_abs(400, 700)

        base_targets = ['复苏', '结算', '深渊', 'Z', '完成', '消散了']
        while time.time() - combat_start < combat_timeout:
            current_time = time.time()
            results = self._find_any(base_targets, frame=self._frame())
            got = {k: v[0] for k, v in results.items()}

            if time.time() - last_win_check >= 1.0:
                last_win_check = time.time()
                if self._window_gone():
                    self.log_info('🪟 窗口不可见，停止任务')
                    return 'failed'

            if any(v for k, v in got.items() if k != 'Z'):
                last_progress = current_time

            if got.get('复苏'):
                self.log_info('💀 普通战斗中检测到角色死亡（复苏），开始复苏...')
                self._press('x', 1.0)
                self.sleep(3)
                self.log_info('✓ 复苏完成，继续战斗')
                continue
            if got.get('结算') and not got.get('Z'):
                self.sleep(0.1)
                results = self._find_any(base_targets, frame=self._frame())
                got = {k: v[0] for k, v in results.items()}
                if got.get('结算') and not got.get('Z'):
                    self.log_info('💀 普通战斗中检测到失败')
                    self.exit_settlement()
                    return 'failed'
            if got.get('深渊') and not got.get('Z'):
                self.log_info('未知情况回到深渊')
                self.log_info('>>> 准备开始下一局肉鸽...')
                return 'failed'
            if got.get('完成'):
                self.log_info('✓ 检测到战斗完成')
                self.sleep(0.5)
                self.show_z()
                return 'ok'
            if got.get('消散了'):
                self.log_info('✓ 检测到消散了')
                self.sleep(1)
                self.show_z()
                return 'ok'
            if self.handle_popup():
                self.skip_q_until_ = time.time() + 0.5

            if self._is_suyi():
                # ===== 苏乙：JS battleLoop 逻辑 =====
                st = self.check_state()
                now_t = time.time()
                if st == 'dead':
                    self.log_info('💀 普通战斗：检测到角色死亡（复苏机会仍在），按 X 复苏')
                    self._press('x', 1.0)
                    self.sleep(3)
                    continue
                if st == 'esc_menu':
                    self.log_info('   普通战斗：ESC菜单意外打开，收掉')
                    self._press('esc', 0.1)
                    self.sleep(0.8)
                    continue
                if st == 'buff':
                    self.q_buff_streak_ += 1
                    if self.q_buff_streak_ >= 3 and now_t >= self.last_buff_handled_:
                        self.log_info('苏乙：检测到 buff 状态，esc + 点击关闭')
                        self._press('esc', 0.1)
                        self._click(1165, 646)
                        self.last_buff_handled_ = now_t + 5.0
                        self.q_buff_streak_ = 0
                        self.sleep(0.3)
                        continue
                else:
                    self.q_buff_streak_ = 0
                if st == 'unknown':
                    self._click(1165, 646)
                    self.sleep(1.0)

                if time.time() < self.skip_q_until_:
                    pass
                elif self.skill_icon_ready():
                    q_ready_streak += 1
                    q_need = 2 if self.q_active_ else 1
                    q_debounce = 1.2
                    if q_ready_streak >= q_need and time.time() - self.q_active_since_ >= q_debounce:
                        self._press('q', 0.1)
                        self.log_info(f'苏乙：按 Q 开大招（streak={q_ready_streak}）')
                        self.sleep(0.5)
                        self.q_active_ = not self.skill_icon_ready()
                        self.q_active_since_ = time.time()
                        q_ready_streak = 0
                else:
                    q_ready_streak = 0
                self._click(640, 360)
            else:
                # ===== 夫人：原逻辑 =====
                if current_time - last_z_time >= 1.5 and not got.get('Z'):
                    self.click(zx, zy)
                    last_z_time = current_time
                if current_time - last_e_time >= 1:
                    self._press('e', 0.1)
                    last_e_time = current_time
                if current_time - last_rotation_time >= 1 and got.get('Z'):
                    dx = (400, -400, -400, 400)[rotation_number]
                    self._move_mouse(dx, 0)
                    rotation_number = (rotation_number + 1) % 4
                    last_rotation_time = current_time
                if self.door_count_ >= 10 and current_time - last_bow_time >= 0.5 and got.get('Z'):
                    self._move_mouse_abs(640, 360)
                    self._click_right(2)
                    last_bow_time = current_time

            if current_time - last_progress >= 10.0 and current_time - last_blind_x >= 10.0:
                self.log_info('💀 10 秒无任何识别进展（疑似角色死亡但复苏点未命中），盲按 X 尝试复苏')
                # 2026-12-27：死亡画面存证——13:55/12:54 两次"复苏点未命中"
                # 都没有留下画面样本，无法校准复苏色点。每场战斗只存第一张。
                if not blind_x_saved_:
                    self.save_debug_frame('blindx_%s.png' % time.strftime('%H%M%S'), subdir='map_debug')
                    blind_x_saved_ = True
                self._press('x', 1.0)
                self.sleep(2.0)
                last_blind_x = current_time
                last_progress = time.time()

            self.sleep(0.05)
        # 2026-12-27：超时先重识别再弃局——死亡画面 ESC 无效，直接弃局
        # 会浪费整轮（13:55 第 5 门超时 → 弃局失败 → 带病开局 → 雪崩）。
        # 死亡且复苏机会仍在 → 按 X 复苏后重打一轮（限一次，防无限递归）；
        # 其他情况照常超时，交弃局流程。
        self.sleep(3.0)
        st_timeout = self.check_state()
        if st_timeout == 'dead' and not self._combat_revive_retry_:
            self.log_info('   [超时重识别] 死亡画面且复苏机会仍在，按 X 复苏后重打本轮战斗')
            self._press('x', 1.0)
            self.sleep(2.0)
            self._combat_revive_retry_ = True
            return self.normal_combat()
        self.log_info('⚠️ 普通战斗超时（60秒），结束战斗')
        return 'timeout'

    def boss_combat(self):
        self.log_info('>>> 开始Boss战斗')
        # v13.6 SpaceReleaseGuard：任何退出路径都保证松开 space
        try:
            return self._boss_combat_inner()
        finally:
            if self.space_held_:
                self._key_up('space')
                self.space_held_ = False
                self.log_info('✓ SpaceReleaseGuard：松开 space')

    def _boss_combat_inner(self):
        combat_start = time.time()
        last_q_time = 0.0
        last_e_time = 0.0
        last_bow_time = 0.0
        last_spirit_time = 0.0
        last_z_time = 0.0
        last_w_shift_time = time.time()
        last_rotation_time = time.time()
        last_lock_time = time.time()
        q_ready_streak = 0
        crystal = False
        blind_x_saved_ = False              # 死亡画面存证（每场战斗一张）
        self._combat_revive_retry_ = False  # 超时复苏重打（每场战斗限一次）
        # 复苏兜底：10 秒无识别进展盲按 X（与 normal_combat 同款）
        last_progress = combat_start
        last_blind_x = 0.0
        crystal_2 = False
        crystal_number = 0
        last_crystal_time = 0.0
        dodge_mode = False
        dodge_start_time = 0.0
        zx, zy = self._to_abs(400, 700)

        combat_timeout = 480 if self.door_count_ == 20 else 120
        last_win_check = combat_start

        # v13.6：Boss 战入口立即开 Q（苏乙）
        if self._is_suyi():
            for _ in range(20):
                if self.skill_icon_ready():
                    self._press('q', 0.1)
                    self.log_info('苏乙：Boss战入口立即开大招 Q')
                    self.sleep(0.5)
                    self.q_active_ = not self.skill_icon_ready()
                    self.q_active_since_ = time.time()
                    break
                self.sleep(0.1)

        big = self.door_count_ == 20
        target_names = (['复苏', '结算', '深渊', 'Z', '夫人开了', '红条', '白条'] if big
                        else ['复苏', '结算', '深渊', 'Z', '消散了', '完成', '夫人开了'])

        while time.time() - combat_start < combat_timeout:
            current_time = time.time()
            results = self._find_any(target_names, frame=self._frame())
            got = {k: v[0] for k, v in results.items()}

            if time.time() - last_win_check >= 1.0:
                last_win_check = time.time()
                if self._window_gone():
                    self.log_info('🪟 窗口不可见，停止任务')
                    return 'failed'

            if any(v for k, v in got.items() if k != 'Z'):
                last_progress = current_time

            # 蓄力（分角色）
            if self._is_suyi():
                if current_time - last_spirit_time >= 2.0:
                    self._press('x', 0.1)
                    last_spirit_time = current_time
            else:
                if current_time - last_spirit_time >= 6.0:
                    self._press('z', 0.1)
                    self._press('x', 0.1)
                    self._click_middle()
                    last_spirit_time = current_time

            if got.get('复苏'):
                self.log_info('💀 Boss战斗中检测到角色死亡（复苏），开始复苏...')
                self._press('x', 1.0)
                self.sleep(3)
                continue
            if got.get('结算') and not got.get('Z'):
                self.exit_settlement()
                if big:
                    return 'Success'
                return 'failed'
            if got.get('深渊') and not got.get('Z'):
                self.log_info('未知情况回到深渊')
                self.log_info('>>> 准备开始下一局肉鸽...')
                return 'failed'

            if not big:
                if self.handle_popup():
                    self.skip_q_until_ = time.time() + 0.5
                if got.get('完成'):
                    self.log_info('✓ 检测到战斗完成')
                    self.sleep(0.5)
                    self.show_z()
                    return 'Success'
                if got.get('消散了'):
                    self.log_info('✓ 检测到消散了')
                    self.sleep(0.5)
                    self.show_z()
                    return 'Success'
                if not self._is_suyi() and current_time - last_rotation_time >= 15.0:
                    self.log_info('>>> 15秒转下视角防止卡怪')
                    self._move_mouse(667, 0)
                    last_rotation_time = current_time
                if current_time - last_z_time >= 1.5 and not got.get('Z'):
                    self.click(zx, zy)
                    last_z_time = current_time

            # 第 20 门嗜晶者机制
            if big:
                has_red = got.get('红条', False)
                has_white = got.get('白条', False)
                if has_red:
                    dodge_mode = False
                elif has_white:
                    if not dodge_mode:
                        dodge_start_time = time.time()
                    dodge_mode = True
                if crystal_number != 20 and current_time - last_crystal_time >= 0.2:
                    m, _, _ = self._find('嗜晶者', roi=(550, 10, 200, 100))
                    if m:
                        crystal_number = 20
                        crystal = True
                    else:
                        crystal_number += 1
                    last_crystal_time = current_time
                if crystal and not crystal_2 and current_time - last_crystal_time >= 0.2:
                    m1, _, _ = self._find('破防1', roi=(540, 30, 200, 100))
                    m2, _, _ = self._find('破防2', roi=(540, 30, 200, 100))
                    if m1 or m2:
                        crystal_2 = True
                    last_crystal_time = current_time
                if dodge_mode:
                    if crystal:
                        if crystal_2:
                            # 破防后：26s 计时闪避
                            self.crystal_dodge_mode(dodge_start_time)
                            self.sleep(0.05)
                    elif self._is_suyi():
                        if not self.space_held_:
                            self._key_down('space')
                            self.space_held_ = True
                            self.log_info('🛡️ 苏乙：BOSS 无敌期按住 space 升空躲避')
                        self.sleep(0.05)
                    else:
                        self._press('space', 1.0)
                        self.sleep(0.05)
                if self.space_held_:
                    self._key_up('space')
                    self.space_held_ = False
                    self.log_info('✓ 苏乙：松开 space')

            if self._is_suyi():
                # ===== 苏乙 Boss 战（JS battleLoop 对齐）=====
                st = self.check_state()
                now_t = time.time()
                if st == 'dead':
                    self.log_info('💀 Boss战：检测到角色死亡（复苏机会仍在），按 X 复苏')
                    self._press('x', 1.0)
                    self.sleep(3)
                    continue
                if st == 'esc_menu':
                    self.log_info('   Boss战：ESC菜单意外打开，收掉')
                    self._press('esc', 0.1)
                    self.sleep(0.8)
                    continue
                if st == 'buff':
                    self.q_buff_streak_ += 1
                    if self.q_buff_streak_ >= 3 and now_t >= self.last_buff_handled_:
                        self.log_info('苏乙：检测到 buff 状态，esc + 点击关闭')
                        self._press('esc', 0.1)
                        self._click(1165, 646)
                        self.last_buff_handled_ = now_t + 5.0
                        self.q_buff_streak_ = 0
                        self.sleep(0.3)
                        continue
                else:
                    self.q_buff_streak_ = 0
                if st == 'unknown':
                    self._click(1165, 646)
                    self.sleep(1.0)
                if not big and st == 'battle_boss_inv':
                    self.log_info('🛡️ BOSS 无敌期（血条非红），长按 space 爬升')
                    self._press('space', 1.0)

                if time.time() < self.skip_q_until_:
                    pass
                elif self.skill_icon_ready():
                    q_ready_streak += 1
                    q_need = 2 if self.q_active_ else 1
                    q_debounce = 1.2
                    if q_ready_streak >= q_need and time.time() - self.q_active_since_ >= q_debounce:
                        self._press('q', 0.1)
                        self.log_info(f'苏乙：按 Q 开大招（streak={q_ready_streak}）')
                        self.sleep(0.5)
                        self.q_active_ = not self.skill_icon_ready()
                        self.q_active_since_ = time.time()
                        q_ready_streak = 0
                else:
                    q_ready_streak = 0

                if not (big and dodge_mode):
                    self._click(640, 360)
                    if current_time - last_lock_time >= 1.5:
                        self._click_middle()
                        last_lock_time = current_time
            else:
                # ===== 夫人：原逻辑 =====
                if (self.door_count_ in (13, 20) and current_time - last_q_time >= 2.0
                        and got.get('Z') and not got.get('夫人开了')):
                    self._press('q', 0.1)
                    self.sleep(0.1)
                    self._press('q', 0.1)
                    last_q_time = current_time
                if current_time - last_w_shift_time >= 8.0:
                    self._key_down('w')
                    self.sleep(0.1)
                    self._key_down('shift')
                    self.sleep(0.1)
                    self._key_up('shift')
                    self.sleep(0.1)
                    self._key_up('w')
                    last_w_shift_time = current_time
                if current_time - last_e_time >= 1.3:
                    self._press('e', 0.1)
                    self.sleep(0.2)
                    last_e_time = current_time
                self._click_middle()
                if current_time - last_bow_time >= 0.5 and got.get('Z'):
                    self._move_mouse_abs(640, 360)
                    self._click_right(2)
                    last_bow_time = current_time

            if current_time - last_progress >= 10.0 and current_time - last_blind_x >= 10.0:
                self.log_info('💀 10 秒无任何识别进展（Boss战，疑似死亡但复苏点未命中），盲按 X 尝试复苏')
                if not blind_x_saved_:
                    self.save_debug_frame('blindx_boss_%s.png' % time.strftime('%H%M%S'), subdir='map_debug')
                    blind_x_saved_ = True
                self._press('x', 1.0)
                self.sleep(2.0)
                last_blind_x = current_time
                last_progress = time.time()

            self.sleep(0.05)
        # 2026-12-27：与普通战斗同款——超时先重识别，死亡且复苏仍在则
        # 复苏后重打一轮（限一次），其他照常超时交弃局流程。
        self.sleep(3.0)
        st_timeout = self.check_state()
        if st_timeout == 'dead' and not self._combat_revive_retry_:
            self.log_info('   [超时重识别] Boss战死亡画面且复苏机会仍在，按 X 复苏后重打')
            self._press('x', 1.0)
            self.sleep(2.0)
            self._combat_revive_retry_ = True
            return self.boss_combat()
        return 'timeout'

    # ==================================================================
    # 苏乙辅助（kdg check_state / skill_icon_ready / force_close_q / crystal_dodge）
    # ==================================================================
    def check_state(self):
        """【JS battleLoop 移植】单帧状态识别（坐标按分辨率缩放）。"""
        frame = self._frame()
        if frame is None or frame.size == 0:
            return 'unknown'
        sx, sy = self._frame_width() / BASE_W, self._frame_height() / BASE_H

        # 死亡优先判定（2026-12-27 实锤修复）：死亡画面带暗化遮罩，
        # 会同时满足 buff 分支的黑点组合 → 误判 buff → 按 ESC 打开菜单
        # → 菜单盖住复苏按钮 → 盲按 X 全部无效 → 卡几十秒到结算退出
        # （12:54 事故全程）。复苏命中必须最先返回，压过一切状态。
        if self.abyss.find(frame, '复苏')[0]:
            return 'dead'

        def px(x, y):
            ix, iy = int(round(x * sx)), int(round(y * sy))
            if 0 <= ix < frame.shape[1] and 0 <= iy < frame.shape[0]:
                return tuple(int(v) for v in frame[iy, ix])
            return None

        def near(x, y, hexcolor, tol):
            p = px(x, y)
            if p is None:
                return False
            b, g, r = _hex_bgr(hexcolor)
            return (abs(p[0] - b) <= tol and abs(p[1] - g) <= tol and abs(p[2] - r) <= tol)

        # 主状态组 1：顶部黄/浅绿 → 门/事件/Boss
        if near(39, 222, '#FFFFAF', 33) or near(39, 222, '#D6EEB8', 33):
            if near(422, 51, '#000000', 10):
                if near(433, 49, '#FF3E3E', 10):
                    return 'battle_boss'
                return 'battle_boss_inv'
            if near(36, 201, '#FFFFFF', 10):
                return 'event'
            return 'door'
        # 主状态组 2：红条 → 普通战斗/事件
        if (near(35, 218, '#FF5058', 33) or near(36, 219, '#FF4D55', 33)
                or near(39, 222, '#D56874', 33)):
            if near(70, 248, '#FCFCFC', 10):
                return 'battle'
            return 'event'
        # 辅助 UI
        if near(892, 300, '#CD9999', 10):
            return 'esc_menu'
        if near(18, 20, '#FFF2AD', 10):
            if near(1061, 22, '#FFFFFF', 10):
                return 'buy'
            if near(1126, 699, '#000000', 10):
                return 'esc'
            return 'enter'
        if near(550, 379, '#000000', 10):
            if not near(1230, 697, '#000000', 10):
                return 'buff'
        else:
            if near(512, 680, '#8FD19E', 10):
                return 'esc'
            if near(993, 34, '#090A17', 10):
                if near(984, 36, '#FFFFFF', 10):
                    return 'shop'
            if near(892, 654, '#FAFAFA', 10):
                return 'esc'
            if near(594, 75, '#F2E69D', 20):
                return 'finish'
            if near(638, 599, '#000000', 10):
                return 'buff'
            if near(1093, 285, '#FFFFD6', 10):
                return 'buff'
        if near(38, 31, '#FFFFFF', 10) and near(38, 167, '#FEFEFE', 10):
            return 'home'
        return 'unknown'

    def skill_icon_ready(self, ratio_threshold=0.15):
        """Q 图标就绪：图标区浅灰白像素占比（就绪 ~24%，已开启 ~4%）。"""
        frame = self._frame()
        if frame is None or frame.size == 0:
            return False
        x0, y0 = self._sx(1135), self._sy(625)
        w = max(1, int(round(36 * self._frame_width() / BASE_W)))
        h = max(1, int(round(36 * self._frame_height() / BASE_H)))
        if x0 < 0 or y0 < 0 or x0 + w > frame.shape[1] or y0 + h > frame.shape[0]:
            return False
        roi = frame[y0:y0 + h, x0:x0 + w, :3]
        # kdg: R∈[224,248] G∈[224,248] B∈[222,250] → BGR 序
        mask = ((roi[:, :, 2] >= 224) & (roi[:, :, 2] <= 248)
                & (roi[:, :, 1] >= 224) & (roi[:, :, 1] <= 248)
                & (roi[:, :, 0] >= 222) & (roi[:, :, 0] <= 250))
        return float(mask.sum()) / (w * h) >= ratio_threshold

    def force_close_q_at_combat_end(self):
        """战斗结束关大招（仅苏乙）。"""
        if not self._is_suyi():
            return
        if self.skill_icon_ready():
            self.q_active_ = False
            self.q_active_since_ = 0.0
            return
        self.sleep(0.05)
        if self.skill_icon_ready():
            self.q_active_ = False
            self.q_active_since_ = 0.0
            return
        self.sleep(0.2)
        now = time.time()
        since_last_q = now - self.q_active_since_
        if since_last_q < 1.5:
            self.sleep(1.5 - since_last_q)
        if self.skill_icon_ready():
            self.q_active_ = False
            self.q_active_since_ = 0.0
            return
        self.log_info('苏乙：关闭大招 Q（大招态会阻塞寻路）')
        self._press('q', 0.1)
        self.q_active_ = False
        self.q_active_since_ = 0.0
        self.sleep(0.6)

    def crystal_dodge_mode(self, dodge_start_time):
        elapsed = time.time() - dodge_start_time
        if elapsed <= 26:
            self._press('space', 1.0)
            return True
        elif elapsed > 26 and elapsed < 28.5:
            self.sleep(0.2)
            return True
        elif elapsed < 30:
            self._press('q', 0.1)
            return True
        self.sleep(0.2)
        return True

    # ==================================================================
    # 寻路（kdg find_and_move_to_target / move_towards_target(_4) / track_color）
    # ==================================================================
    def track_color(self, roi_window, target_x, target_y, target_name, max_attempts, move_mode):
        """kdg track_color：转视角对准目标。返回 (matched, x, y)。

        像素偏移→鼠标位移换算按 720p 基准缩放（同角误差在高分辨率下像素更多，
        不缩放会过冲）。"""
        if not target_name:
            return False, -1, -1
        sx, sy = self._frame_width() / BASE_W, self._frame_height() / BASE_H
        tx, ty = self._sx(target_x), self._sy(target_y)
        last_offset_x = 0
        last_offset_y = 0
        has_offset = False
        miss_count = 0
        shrink = 720.0 / self._frame_height()

        def step_for(offset):
            a = abs(offset)
            if a > 150:
                return int(offset * 0.8)
            if a > 75:
                return int(offset * 0.5)
            return int(offset * 0.3)

        for _ in range(max_attempts):
            m, mx, my = self._find(target_name, roi=roi_window)
            if not m:
                if has_offset:
                    miss_count += 1
                    if miss_count >= 5:
                        return False, tx, ty
                    if move_mode == 'horizontal':
                        self._move_mouse(100 if last_offset_x > 0 else -100, 0)
                    elif move_mode == 'vertical':
                        self._move_mouse(0, 100 if last_offset_y > 0 else -100)
                    else:
                        self._move_mouse(100 if last_offset_x > 0 else -100,
                                         100 if last_offset_y > 0 else -100)
                self.sleep(0.05)
                continue
            offset_x = int((mx - tx) * shrink)
            offset_y = int((my - ty) * shrink)
            miss_count = 0
            has_offset = True
            last_offset_x, last_offset_y = offset_x, offset_y
            if move_mode == 'horizontal':
                done = abs(offset_x) <= 5
            elif move_mode == 'vertical':
                done = abs(offset_y) <= 5
            else:
                done = abs(offset_x) <= 5 and abs(offset_y) <= 5
            if done:
                return True, mx, my
            if move_mode == 'horizontal':
                if abs(offset_x) > 5:
                    self._move_mouse(step_for(offset_x), 0)
            elif move_mode == 'vertical':
                if abs(offset_y) > 5:
                    self._move_mouse(0, step_for(offset_y))
            else:
                if abs(offset_x) > 5:
                    self._move_mouse(step_for(offset_x), 0)
                elif abs(offset_y) > 5:
                    self._move_mouse(0, step_for(offset_y))
            self.sleep(0.05)
        return False, tx, ty

    def find_and_move_to_target(self, target_name, stop_image, return_value):
        # 苏乙：寻路前关大招
        if self._is_suyi():
            self.force_close_q_at_combat_end()
        if target_name == '金柱':
            return self._enter_gold_pillar()
        r = self.track_color(ROI_FULL, 640, 320, target_name, 30, 'both')
        if not r[0]:
            self.log_info('   [移动] 屏幕找不到目标，小地图辅助扫圈')
            if self.minimap_sweep_recover(target_name):
                r = self.track_color(ROI_FULL, 640, 320, target_name, 3, 'both')
            if not r[0]:
                self.log_info(f'   [移动] 小地图也没有，未找到目标: {target_name}')
                return ''

        if self.move_shift_:
            self._key_down('w')
            self.sleep(0.3)
            self._key_down('shift')
            self.sleep(0.1)
            self._key_up('shift')
            self.sleep(0.1)
            self._key_up('w')
            self.sleep(0.1)
            self.move_shift_ = False

        if self.move_4_:
            if not self.move_towards_target_4(target_name, stop_image, 15):
                self.log_info('   [移动] 4 失败')
                self.move_4_ = False
                return ''
            self.move_4_ = False
        else:
            if not self.move_towards_target(target_name, 5, 1, stop_image, 15):
                self.log_info('   [移动] 失败')
                return ''

        for _ in range(5):
            self._tap('f')
            self.sleep(0.2)

        stop_map = {'战斗': 'red', '奇遇': 'blue', '休整': 'yellow'}
        expected = stop_map.get(stop_image, '')
        big = self.door_count_ == 20
        door_list = ['黄门', '蓝门', '小红', '大红', '小boss', '大boss']

        def is_red():
            if big:
                return self._find('确定战斗')[0] or self._find('黄点')[0]
            return self._find('确定战斗')[0] or self._find('小红点', roi=ROI_RED_DOT)[0]

        def is_blue():
            return self._find('确定奇遇')[0] or self._find('黄点')[0]

        def is_yellow():
            if self._find('确定休整')[0]:
                return True
            results = self._find_any(door_list)
            any_door = any(v[0] for v in results.values())
            return any_door and self._find('黄点')[0]

        for i in range(15):
            if i == 14:
                if is_red():
                    return 'red'
                if is_yellow():
                    return 'yellow'
                if is_blue():
                    return 'blue'
            elif expected == 'red':
                if is_red():
                    return 'red'
            elif expected == 'yellow':
                if is_yellow():
                    return 'yellow'
            else:
                if is_blue():
                    return 'blue'
            self.sleep(0.2)
        self.log_info('   [移动] 按F后未识别到(战斗/奇遇/休整)')
        return ''

    def _enter_gold_pillar(self):
        """金柱进入（2026-12-26 新增）：锁定光柱→走近→F 进入→识别实际门型。
        F 进入后门型确认标记与普通门一致（确定战斗/奇遇/休整）。
        识别不出类型时返回 ''（外层按找门失败重试，代价远小于原弃局重开）。"""
        r = self.track_color(ROI_GATE, 640, 320, '金柱', 30, 'both')
        if not r[0]:
            self.log_info('   [金柱] 屏幕内未锁定光柱')
            return ''
        self.log_info('   [金柱] 已锁定光柱，走近进入...')
        if not self.move_towards_target('金柱', 5, 1, '', 8):
            self.log_info('   [金柱] 走近超时，仍尝试 F 进入')
        for _ in range(5):
            self._tap('f')
            self.sleep(0.2)
        for _ in range(15):
            if self._find('确定战斗')[0] or self._find('小红点', roi=ROI_RED_DOT)[0]:
                return 'red'
            if self._find('确定休整')[0]:
                return 'yellow'
            if self._find('确定奇遇')[0] or self._find('黄点')[0]:
                return 'blue'
            self.sleep(0.2)
        self.log_info('⚠️ [金柱] 进入后未识别出门类型')
        return ''

    def move_towards_target(self, target_name, jump_start_time, jump_cooldown,
                            stop_image, timeout):
        self.log_info(f'>>> 向目标前进: {target_name}')
        start = time.time()
        last_jump = 0.0
        last_angle = 0.0

        def stopped():
            if stop_image:
                m, _, _ = self._find(stop_image, roi=ROI_STOP)
                if m:
                    self._key_up('w')
                    self.log_info('🛑 检测到停止图片')
                    return True
            return False

        def jump():
            self._press('space', 0.1)
            for _ in range(5):
                if stopped():
                    return True
                self.sleep(0.1)
            self._press('space', 0.1)
            return True

        if not stopped():
            self._key_down('w')
        try:
            while time.time() - start < timeout:
                t = time.time() - start
                if stopped():
                    return True
                if t > jump_start_time and t - last_jump >= jump_cooldown:
                    jump()
                    last_jump = t
                if t > 1 and t - last_angle >= 0.5 and not stopped():
                    # 金柱转向用专用 ROI，防止锁定左上角金色 HUD 文字
                    steer_roi = ROI_GATE if target_name == '金柱' else ROI_FULL
                    self.track_color(steer_roi, 640, 360, target_name, 2, 'horizontal')
                    last_angle = t
                self.sleep(0.02)
        finally:
            self._key_up('w')
        self.log_info('⏰ 移动超时')
        return False

    def move_towards_target_4(self, target_name, stop_image, timeout):
        self.log_info(f'>>> 向目标前进: {target_name}')
        start = time.time()
        last_4 = -1.2
        last_angle = 0.0
        last_w = 0.0
        mo_w = False

        def stopped():
            if stop_image:
                m, _, _ = self._find(stop_image, roi=ROI_STOP)
                if m:
                    self._key_up('w')
                    self.log_info('🛑 检测到停止图片')
                    return True
            return False

        try:
            while time.time() - start < timeout:
                t = time.time() - start
                if stopped():
                    return True
                if t - last_w >= 1.0:
                    if self.check_circle_target(target_name):
                        if not mo_w:
                            self.log_info('🛑 检测到接近目标，切换为普通移动')
                            self._key_down('w')
                            last_w = t
                        mo_w = True
                    else:
                        self._key_up('w')
                        mo_w = False
                if not mo_w and (t - last_4 >= 1.2):
                    if not self.check_circle_target(target_name):
                        self._tap('4')
                    last_4 = t
                if t > 1 and t - last_angle >= 0.5:
                    self.track_color(ROI_FULL, 640, 360, target_name, 2, 'horizontal')
                    last_angle = t
                self.sleep(0.02)
        finally:
            self._key_up('w')
        self.log_info('⏰ 移动超时')
        return False

    # ==================================================================
    # 圆盘/小地图辅助（kdg check_circle_target / find_door_on_minimap / sweep）
    # ==================================================================
    def find_target_in_circle(self, x, y, r, targets):
        """圆形区域内批量查找（kdg find_target_in_circle）。"""
        roi = (x - r, y - r, 2 * r, 2 * r)
        results = self._find_any(targets, roi=roi)
        sx, sy = self._frame_width() / BASE_W, self._frame_height() / BASE_H
        cx, cy, cr = x * sx, y * sy, r * sy
        for n in targets:
            m, mx, my = results.get(n, (False, -1, -1))
            if m:
                dx, dy = mx - cx, my - cy
                if dx * dx + dy * dy <= cr * cr:
                    return True
        return False

    def check_circle_target(self, target_name):
        """顶部圆盘目标检测（kdg check_circle_target）。"""
        m, _, _ = self._find('标题栏', roi=(1090, 2, 50, 30))
        x = 95
        y = 130 if m else 100
        if target_name == '黄点':
            return self.find_target_in_circle(x, y, 8, ['黄1', '黄2'])
        if target_name == '黄门':
            return self.find_target_in_circle(x, y, 8, ['黄门点1', '黄门点2'])
        if target_name in ('小红', '大红', '大boss', '小boss'):
            return self.find_target_in_circle(x, y, 8, ['红门点1', '红门点2'])
        if target_name == '蓝门':
            return self.find_target_in_circle(x, y, 8, ['蓝门点1', '蓝门点2'])
        return False

    def find_door_on_minimap(self, door_name):
        """小地图上找门标记。返回 (found, x, y, dist)。"""
        mapping = {
            '小红': ['小红点', '红门点1', '红门点2'],
            '大红': ['小红点', '红门点1', '红门点2'],
            '大boss': ['小红点', '红门点1', '红门点2'],
            '小boss': ['小红点', '红门点1', '红门点2'],
            '黄门': ['黄门点1', '黄门点2'],
            '蓝门': ['蓝门点1', '蓝门点2'],
        }
        pts = mapping.get(door_name)
        if not pts:
            return False, -1, -1, 0
        results = self._find_any(pts, roi=ROI_MINIMAP)
        for p in pts:
            m, mx, my = results.get(p, (False, -1, -1))
            if m:
                sx, sy = self._frame_width() / BASE_W, self._frame_height() / BASE_H
                cx, cy = MINIMAP_CX * sx, MINIMAP_CY * sy
                rx, ry = mx - cx, my - cy
                dist = int(math.sqrt(rx * rx + ry * ry))
                return True, mx, my, dist
        return False, -1, -1, 0

    def minimap_sweep_recover(self, target_name):
        """屏幕识别失败时：查小地图 → 转视角扫 8 档（约 360°）。"""
        found, _, _, _ = self.find_door_on_minimap(target_name)
        if not found:
            return False
        for _ in range(8):
            self._move_mouse(400, 0)
            self.sleep(0.15)
            m, _, _ = self._find(target_name)
            if m:
                return True
        return False

    # ==================================================================
    # 复位/跳障碍/展示Z（kdg reset_position / skip_obstacle / show_z）
    # ==================================================================
    def reset_position(self):
        self.log_info('🔄 >>> 执行复位流程...')
        menu_opened = False
        set_x = set_y = 0
        for esc_attempts in range(3):
            self.log_info('>>> 按ESC打开菜单...')
            self._press('esc', 0.1)
            m, mx, my = self._wait_for('设置', 1.5, 0.2)
            if m:
                self.log_info(f'✓ ESC菜单已打开（第{esc_attempts + 1}次尝试成功）')
                set_x, set_y = mx, my
                menu_opened = True
                break
            self.log_info('   未检测到设置按钮，准备重试...')
        if not menu_opened:
            self.log_info('❌ 3次尝试后仍未打开ESC菜单，复位失败')
            return False

        for _ in range(3):
            self.log_info('>>> 点击设置...')
            self._click(set_x, set_y)
            self.log_info('>>> 查找并点击更多...')
            m, mx, my = self._wait_for('更多', 3.0, 0.2)
            if m:
                self._click(mx, my, times=2)
                break

        for _ in range(3):
            self.log_info('>>> 查找并点击复位...')
            m, mx, my = self._wait_for('复位', 3.0, 0.2)
            if m:
                self._click(mx, my)
                self.log_info('✓ 已点击复位')
            m, mx, my = self._wait_for('确定', 3.0, 0.2)
            if m:
                self._click(mx, my)
                self.log_info('✓ 已点击确定')
                break

        for _ in range(3):
            self.log_info('>>> 检测Z')
            m, _, _ = self._wait_for('Z', 3.0, 0.2)
            if m:
                self.log_info('✓ Z存在')
                break
            self._move_mouse_abs(10, 700)
            m, mx, my = self._wait_for('确定', 3.0, 0.2)
            if m:
                self._click(mx, my)
                self.log_info('✓ 点击确定')
            else:
                self.log_info('⚠️ 确定也没有')
                return False

        self._press('space', 0.1)
        self.sleep(0.3)
        self.log_info('✓ 复位流程完成')
        return True

    def skip_obstacle(self, target_name):
        self.log_info(f'>>> 开始跳过障碍流程，目标图像: {target_name}')
        self.log_info('>>> 步骤1: 按s键1秒')
        self._press('s', 1.0)
        if target_name:
            self.log_info(f'>>> 步骤2: 寻找目标图像: {target_name}')
            r = self.track_color(ROI_FULL, 640, 500, target_name, 15, 'both')
            if not r[0]:
                self.log_info('❌ 未能找到或对准目标图像')
                return False
            self.log_info('✓ 成功对准目标图像')
        else:
            self.log_info('>>> 步骤2: 目标图像为空，执行视角调整')
            self._move_mouse(0, -700)
            self.sleep(0.2)
            self._move_mouse(0, 200)
            self.log_info('✓ 视角调整完成')
        self.log_info('>>> 步骤3: 螺旋跳跃')
        self._press('4', 0.1)
        self.sleep(0.2)
        self._press('w', 1.5)
        self.sleep(3)
        self.log_info('✓ 跳过障碍流程完成')
        return True

    def show_z(self):
        """kdg show_z：确认 Z 标志在画面上（必要时点空地处唤出）。"""
        for _ in range(5):
            m, _, _ = self._find('Z')
            if m:
                self.sleep(0.5)
                m, _, _ = self._find('Z')
                if m:
                    return True
                continue
            self._click(400, 700)
            m, _, _ = self._wait_for('Z', 0.5, 0.1)
            if m:
                self.sleep(0.2)
                return True
        return False

    # ==================================================================
    # 找门决策（kdg decide_door_plan）
    # ==================================================================
    def decide_door_plan(self):
        plan = {'target': '', 'expected': '', 'stop_image': '', 'valid': False}
        if self.door_count_ in (6, 13):
            self.log_info('   - 目标: 小boss')
            plan.update(target='小boss', expected='red', stop_image='战斗', valid=True)
            return plan
        if self.door_count_ == 20:
            self.log_info('   - 目标: 大boss')
            plan.update(target='大boss', expected='red', stop_image='战斗', valid=True)
            return plan
        meta = {'黄门': ('yellow', '休整'), '蓝门': ('blue', '奇遇'),
                '大红': ('red', '战斗'), '小红': ('red', '战斗')}
        order = self._door_priority()
        self.log_info('   找门优先度: ' + ' > '.join(order))
        names = list(meta.keys())
        for attempt in range(3):
            results = self._find_any(names)
            for name in order:
                m = results.get(name, (False, -1, -1))[0]
                if m:
                    self.sleep(0.05)
                    results2 = self._find_any(names)
                    if results2.get(name, (False, -1, -1))[0]:
                        exp, stop = meta[name]
                        plan.update(target=name, expected=exp, stop_image=stop, valid=True)
                        return plan
                    break
            if attempt < 2:
                self.log_info('   [找门] 优先度扫描未命中，重试')
        # 金柱兜底（2026-12-26 17:59 弃局修复）：门贴脸时呈金色光柱，四门色点
        # 全部失配。仅在四门扫描 3 次全失败后启用，不影响 kdg 原优先度行为。
        self.log_info('   [找门] 四门未命中，尝试金柱兜底')
        for _ in range(2):
            results = self._find_any(['金柱'], roi=ROI_GATE)
            if results.get('金柱', (False, -1, -1))[0]:
                self.sleep(0.05)
                results2 = self._find_any(['金柱'], roi=ROI_GATE)
                if results2.get('金柱', (False, -1, -1))[0]:
                    self.log_info('   - 识别到金柱（近距门体光柱）')
                    plan.update(target='金柱', expected='red', stop_image='战斗',
                                valid=True)
                    return plan
            self.sleep(0.1)
        self.log_info('   - 未识别到任何门')
        return plan

    # ==================================================================
    # 弹窗 / 火焰对话（kdg popup_handler / fire_handler）
    # ==================================================================
    def handle_popup(self):
        """空白弹窗处理。返回 True 表示本帧处理过弹窗。
        关闭方式：左键点击空白处即可（激活套装/获得烛芯/遗物等展示页）。
        猛击策略（用户定案 16:38）：连点不停手——每轮 6 连击（间隔仅 0.15s，
        约 0.9 秒一轮）后才做一次快速复查，弹窗消失即停，否则继续下一轮
        猛击。后台帧延迟 2-5 秒，逐击复查毫无意义且拖慢节奏；多补的点击
        落在空白处/局内地面均无害。30 秒预算兜底+存证。
        2026-12-27：ESC 菜单开着时必须让位（中央暗化亮度 87 同样 <105，
        会误入猛击分支）——菜单走「点退出并结算」路径，猛击点空白只会把
        菜单点没，让撤离流程找不到菜单。"""
        if self._overlay_present():
            return False  # ESC 菜单开着：不猛击，交给退出结算流程处理
        results = self._find_any(['空白1', '空白2', 'Z', '复苏'])
        m1 = results.get('空白1', (False,))[0]
        m2 = results.get('空白2', (False,))[0]
        m3 = results.get('Z', (False,))[0]
        m_rev = results.get('复苏', (False,))[0]
        # 2026-12-27：烛芯/遗物/组合等暗色卡片弹窗上「空白1/空白2」色点不命中
        # （实测全 False），补中央暗化遮罩亮度判定（阈值 105，用户定案）。
        # 复苏（死亡画面）同样是暗化遮罩，猛击对死亡无效——交给复苏流程
        if not (((m1 or m2) or self._reward_popup_present()) and not m3 and not m_rev):
            return False
        self.log_info('>>> 检测到弹窗')
        t0 = time.time()
        # 空白点轮换（避开中央卡片，边角+底部）
        points = ((150, 660), (1130, 660), (150, 360), (1130, 360), (490, 685), (705, 700))
        deadline = time.time() + 30.0
        i = 0
        while time.time() < deadline:
            # 一轮猛击：6 连击不停手
            for _ in range(6):
                if time.time() >= deadline:
                    break
                p = points[i % len(points)]
                i += 1
                self._click(p[0], p[1])
                self.sleep(0.15)
            # 快速复查（帧有 2-5 秒延迟，复查只决定是否继续猛击）
            results = self._find_any(['空白1', '空白2', 'Z', '复苏'])
            m1 = results.get('空白1', (False,))[0]
            m2 = results.get('空白2', (False,))[0]
            m3 = results.get('Z', (False,))[0]
            m_rev = results.get('复苏', (False,))[0]
            if not (((m1 or m2) or self._reward_popup_present()) and not m3 and not m_rev):
                self.log_info('✓ 空白弹窗已关闭（耗时 %.1f 秒，共 %d 击）'
                              % (time.time() - t0, i))
                return True
        self.log_info('⚠️ 30 秒内弹窗未能关闭（共 %d 击），存证后放弃' % i)
        self._save_popup_evidence()
        return True

    def detect_fire(self):
        results = self._find_any(FIRE_DETECT_TARGETS + ['Z'], roi=ROI_FIRE, reverse=True)
        in_fire = any(results.get(n, (False,))[0] for n in FIRE_DETECT_TARGETS)
        z_shown = results.get('Z', (False,))[0]
        return in_fire and not z_shown

    def handle_fire(self):
        self.log_info('🔥 进入火焰流程')
        start = time.time()
        fire_timeout = 30.0
        while time.time() - start < fire_timeout:
            self._click(500, 650, times=2)
            self._press('space', 0.1)
            results = self._find_any(FIRE_CLICK_TARGETS + ['空格', 'Z'],
                                     roi=ROI_FIRE, reverse=True)
            for n in FIRE_CLICK_TARGETS:
                m, mx, my = results.get(n, (False, -1, -1))
                if m:
                    self._click(mx, my, times=2)
                    break
            space_gone = not results.get('空格', (False,))[0]
            z_shown = results.get('Z', (False,))[0]
            if space_gone and z_shown:
                self.log_info('✓ 火焰对话结束')
                return True
        self.log_info('⚠️ 火焰流程超时未结束')
        return False

    # ==================================================================
    # 结算退出（kdg exit_settlement）
    # ==================================================================
    def exit_settlement(self):
        self.log_info('>>> 处理结算...')
        p1 = self._to_abs(150, 600)
        p2 = self._to_abs(500, 650)
        for _ in range(3):
            for _ in range(2):
                self.click(p1[0], p1[1])
                self.sleep(0.2)
                self.click(p2[0], p2[1])
                self.sleep(0.2)
            if self._find('结算')[0]:
                continue
            break
        m, _, _ = self._wait_for('深渊', 60.0, 1.0)
        return m

    # ==================================================================
    # 回主界面 FSM（kdg return_to_main_interface.cpp 完整移植）
    # ==================================================================
    def return_to_main_interface(self):
        self._wd_suppress = True   # FSM 流程自己管理菜单，兜底线程让位
        try:
            self.log_info('>>> 检测当前场景...')
            # 2026-12-27：先清奖励弹窗（烛芯/遗物/组合）——暗化遮罩盖屏时
            # Z/完成等色点判定全部失真，11:09 曾把局内误判成主城走错流程
            if self._reward_popup_present():
                self.log_info('   检测到奖励弹窗遮罩，先猛击清理')
                self.handle_popup()
            for _ in range(3):
                m, _, _ = self._find('深渊')
                if m:
                    self.log_info('✓ 检测到深渊按钮，已在主界面')
                    return True
                self.sleep(0.2)
            if self._find('开始')[0]:
                self.log_info('✓ 检测到开始按钮，已在主界面')
                return True
            if self._find('结算')[0]:
                self.log_info('>>> 检测到结算按钮，执行结算流程')
                if self._fsm_settlement():
                    return True
                return False
            if self._find('Z')[0]:
                # 区分迷津局内与主城：'完成'（探索进度文字，浅黄）只在局内命中，
                # 主城/迷津大厅/ESC菜单帧均不命中（15:24 实拍帧离线标定）。
                # 走到 Z 分支时深渊按钮必然不可见（上面已查过 3 次），
                # 因此 Z+完成 即局内 → 直接退出结算重开，堵死"局内启动无恢复"
                # 导致的两次关键失败停机（11:55 / 15:21）。
                if self._find('完成')[0]:
                    self.log_info('>>> 检测到迷津局内特征（Z+完成），先退出并结算再重开')
                    self.abandon_run_exit()
                    deadline = time.time() + 90
                    while time.time() < deadline:
                        if self._find('深渊')[0] or self._find('开始')[0]:
                            self.log_info('✓ 局内恢复成功，已回到主界面')
                            return True
                        if self._find('结算')[0]:
                            self.log_info('>>> 局内恢复：执行结算流程')
                            self._fsm_settlement()
                            continue
                        self.sleep(1.0)
                    self.log_info('❌ 局内恢复失败：90 秒未回到主界面')
                    return False
                self.log_info('>>> 检测到Z按钮（主城），执行世界流程')
                return self._fsm_world_scene()
            if self._find('复苏')[0]:
                self.log_info('>>> 检测到复苏，执行复苏流程')
                return self._fsm_revive()
            if self.detect_fire():
                self.log_info('✓ 检测到火焰对话，执行火焰流程')
                if self.handle_fire():
                    self.log_info('>>> 火焰流程成功，进入副本退出流程')
                    return self._fsm_inst_exit()
                return False
            self.log_info('>>> 未检测到已知场景，进入ESC重试（最多6次）')
            return self._fsm_esc_retry()
        finally:
            self._wd_suppress = False

    def _fsm_settlement(self):
        """结算流程：两个固定坐标来回各点 2 遍 → 等深渊 60 秒。"""
        self.log_info('>>> 结算流程：点击(150,600)(500,650)来回2遍')
        p1 = self._to_abs(150, 600)
        p2 = self._to_abs(500, 650)
        for _ in range(2):
            self.click(p1[0], p1[1])
            self.sleep(0.2)
            self.click(p2[0], p2[1])
            self.sleep(0.2)
        self.log_info('>>> 结算点击完成，等待深渊出现（最多60秒）')
        m, _, _ = self._wait_for('深渊', 60.0, 1.0)
        if m:
            self.log_info('✓ 结算流程成功：找到深渊按钮')
            return True
        self.log_info('❌ 结算流程失败：60秒内未找到深渊按钮')
        return False

    def _fsm_world_scene(self):
        """世界场景：按 ESC → 相机（大世界）或退出（副本）。"""
        self.log_info('>>> 世界场景：按ESC，检测相机或退出')
        self._press('esc', 0.1)
        self.sleep(0.8)
        for _ in range(5):
            if self._find('相机')[0]:
                self.log_info('>>> 检测到相机，执行大世界流程')
                self.sleep(0.5)
                return self._fsm_big_world()
            if self._find('退出')[0]:
                self.log_info('>>> 检测到退出，执行副本退出流程')
                return self._fsm_inst_exit()
            self.sleep(0.2)
        # 相机/退出 色点在当前游戏版本疑似失效（同「暂离」）。此前在此硬失败
        # 会直接停任务；改为收掉菜单后乐观继续——后续 enter_abyss 的场景检测
        # 与 ESC 重试有自己的兜底，真异常时也会有明确日志。
        self.log_info('>>> 未检测到相机或退出按钮，收掉菜单后按世界场景继续')
        self._press('esc', 0.1)
        self.sleep(0.8)
        return True

    def _fsm_big_world(self):
        cycles = 0
        a_retry = 0
        stage = 'A'
        while cycles <= 12:
            cycles += 1
            if stage == 'A':
                self.log_info(f'>>> 大世界A：按ESC找Z（第{a_retry + 1}次）')
                self._press('esc', 0.1)
                m, _, _ = self._wait_for('Z', 2.0, 0.1)
                if m:
                    self.sleep(0.5)
                    self.log_info('✓ 检测到Z，进入B')
                    stage = 'B'
                    continue
                a_retry += 1
                if a_retry < 4:
                    continue
                self.log_info('❌ 大世界A重试4次均未检测到Z')
                return False
            if stage == 'B':
                self.log_info('>>> 大世界B：按L，找副本')
                self._press('l', 0.1)
                m, mx, my = self._wait_for('副本', 3.0, 0.1)
                if m:
                    self.log_info('✓ 检测到副本，点击2次')
                    self._click(mx, my, times=2)
                    self.sleep(0.5)
                    stage = 'C'
                    continue
                self.log_info('>>> 未检测到副本，回到A')
                stage = 'A'
                continue
            if stage == 'C':
                self.log_info('>>> 大世界C：找进入')
                m, mx, my = self._wait_for('进入', 2.0, 0.1)
                if m:
                    self.log_info('✓ 检测到进入，点击2次')
                    self._click(mx, my, times=2)
                    self.sleep(0.5)
                    stage = 'D'
                    continue
                self.log_info('>>> 未检测到进入，回到A')
                stage = 'A'
                continue
            if stage == 'D':
                self.log_info('>>> 大世界D：找深渊')
                m, _, _ = self._wait_for('深渊', 2.0, 0.1)
                if m:
                    self.log_info('✓ 大世界流程成功：找到深渊按钮')
                    return True
                self.log_info('>>> 未检测到深渊，回到C')
                stage = 'C'
                continue
        self.log_info('❌ 大世界流程循环超过 12 次仍无结果，终止')
        return False

    def _fsm_inst_exit(self):
        """副本退出：退出 → 确定 → 结算。"""
        cycles = 0
        a_retry = 0
        stage = 'A'
        while cycles <= 12:
            cycles += 1
            if stage == 'A':
                self.log_info(f'>>> 副本退出A：找退出（第{a_retry + 1}次）')
                m, mx, my = self._wait_for('退出', 2.0, 0.1)
                if m:
                    self.log_info('✓ 检测到退出，点击')
                    self.sleep(0.1)
                    self._click(mx, my)
                    self.sleep(0.1)
                    self._move_mouse_abs(640, 360)
                    stage = 'B'
                    continue
                self.log_info('>>> 未检测到退出，按ESC后重试')
                self._press('esc', 0.1)
                a_retry += 1
                if a_retry < 4:
                    continue
                self.log_info('❌ 副本退出A重试4次均未检测到退出')
                return False
            if stage == 'B':
                self.log_info('>>> 副本退出B：找确定')
                m, mx, my = self._wait_for('确定', 2.0, 0.1)
                if m:
                    self.log_info('✓ 检测到确定，点击2次')
                    self._click(mx, my, times=2)
                    self.sleep(0.5)
                    stage = 'C'
                    continue
                self.log_info('>>> 未检测到确定，回到A')
                stage = 'A'
                continue
            if stage == 'C':
                self.log_info('>>> 副本退出C：找结算（最多10秒）')
                m, _, _ = self._wait_for('结算', 10.0, 0.5)
                if m:
                    self.log_info('✓ 检测到结算，进入结算流程')
                    return self._fsm_settlement()
                self.log_info('>>> 未检测到结算，回到A')
                stage = 'A'
                continue
        self.log_info('❌ 副本退出流程循环超过 12 次仍无结果，终止')
        return False

    def _fsm_revive(self):
        """复苏：按 X → 找 Z → ESC 进副本退出。"""
        for retry in range(2):
            self.log_info(f'>>> 复苏A：按X，等待2秒（第{retry + 1}次）')
            self._press('x', 1.0)
            self.sleep(2)
            self.log_info(f'>>> 复苏B：找Z（第{retry + 1}次）')
            m, _, _ = self._wait_for('Z', 2.0, 0.1)
            if m:
                self.log_info('✓ 检测到Z，按ESC进入副本退出流程')
                self._press('esc', 0.1)
                self.sleep(0.5)
                return self._fsm_inst_exit()
        self.log_info('❌ 复苏B重试2次均未检测到Z')
        return False

    def _fsm_esc_retry(self):
        """未知场景兜底：ESC 重试找 Z（最多 6 次）。"""
        for retry in range(6):
            self.log_info(f'>>> ESC重试：按ESC找Z（第{retry + 1}次）')
            self._press('esc', 0.1)
            m, _, _ = self._wait_for('Z', 2.0, 0.1)
            if m:
                self.log_info('✓ 检测到Z，进入世界流程')
                self.sleep(1)
                return self._fsm_world_scene()
        self.log_info('❌ ESC重试6次均未检测到Z')
        return False


def _hex_bgr(value):
    """#RRGGBB → (b, g, r)。"""
    v = value.strip().lstrip('#')
    r = int(v[0:2], 16)
    g = int(v[2:4], 16)
    b = int(v[4:6], 16)
    return (b, g, r)
