# -*- coding: utf-8 -*-
"""自动扼守（新地图）（2026-12-10 新任务；12-15 原名「自动无尽扼守」）。

流程（用户 12-10 口述定案）：
    夜航手册选中「扼守/无尽」→ 确认选择进图
    → 局内左上任务文本「前往目标点」= 未到目标 → 持续 W 前进+跳跃
    → 文本变「保护探险家…」= 到达防御点 → 按键宏放技能打怪
    → 打完一轮弹「行动抉择」→ 点「继续挑战」进下一轮（移动+战斗）
    → 打满「每局轮次」→ 点「撤离」→ 委托完成点「再次进行」→ 下一局循环

输入通道：移动/技能全部走框架 send_key（PostMessage 后台消息，纯单键）。
复用 CommissionsTask 共享助手：行动抉择继续/撤离、再次进行、密函轮盘、
放弃挑战、任务界面识别——与自动驱离同源骨架。
"""
import ctypes
import json
import os
import re
import time

import cv2
from qfluentwidgets import FluentIcon

from ok import Logger, TaskDisabledException, Box
from src.tasks.DNAOneTimeTask import DNAOneTimeTask
from src.tasks.CommissionsTask import CommissionsTask, Mission
from src.tasks.BaseCombatTask import BaseCombatTask

logger = Logger.get_logger(__name__)

SLOTS = 4
KEY_OPTIONS = ['不使用', 'Q', 'W', 'E', 'R', 'F', 'Space', '1', '2', '3', '4', 'Shift', 'Tab']

# 左上任务追踪文本区（1600x900 基准：扼守 当前轮次 / 前往目标点 / 保护探险家 欧兹波茨）
TASK_TEXT_FRAC = (0.01, 0.27, 0.30, 0.42)   # (x0, y0, x1, y1) 相对帧比例

# 「保护目标」黄标 + 距离数字（18:54 用户 1600x900 截图实测）：
# 黄标带「保护目标」文字浮在目标上方，距离数字「N米」在其正下方，越近越靠上——
# 11米时数字中心 ≈ (884,476)，4米时 ≈ (892,420)，标牌一般在屏幕中央附近。
# 搜索区 0.15~0.85 × 0.15~0.80（用户定案：X/Y 都放宽）：黄标随距离/视角在中央区域浮动；
# 排除区：顶部「目标 371/613207」血条 y<140（0.15*900=135 以内基本不含）、
# 右侧掉落列表 x≥1290、底部技能栏 y>720
PROTECT_MARKER_FRAC = (0.15, 0.15, 0.85, 0.80)
MARKER_DIST_RE = re.compile(r'^(\d+(?:\.\d+)?)\s*米$')

# 游戏左上角真实轮次读数（12-23 17:02-17:16 日志实证：行动抉择弹窗模板偶发
# 漏检时，弹窗被误判局外走「委托手册」重进流程误点「确认选择」，游戏轮次+1
# 而脚本未计数，且回程 Mission.START 走 init_all 清零 round_done——
# 游戏 29 轮脚本只显示 2 轮。以游戏自带「扼守 当前轮次: N」为权威值单向同步）
GAME_ROUND_RE = re.compile(r'当前轮次\s*[:：]?\s*(\d{1,3})')

# ---- 新地图识别 + 专属路线回放（12-20 用户定案）----
# 特征：进图移动阶段「前往目标点」黄标下方距离读数 = 80米（用户截图实测）。
# 80米 → 新地图，回放路线录制器录的专属走法；非 80米 / 读不到 → 不触发，走原盲走。
# 路线文件：mod/endless_routes/自动扼守-新地图-80米距离.json
# （路线录制器选「自动扼守-新地图-80米距离」录制保存，回放通道自动判定：
#   纯单键=后台消息可挂后台；含 shift/ctrl 组合键=真实按键需前台）
NEW_MAP_ROUTE_NAME = '自动扼守-新地图-80米距离'
NEW_MAP_ROUTE_DIR = os.path.normpath(os.path.join(
    os.path.dirname(__file__), '..', '..', 'mod', 'endless_routes'))
NEW_MAP_SPAWN_DIST = 80     # 新地图出生点特征距离（米）
NEW_MAP_DETECT_S = 4.0      # 进图特征识别窗口秒（读不到距离按其他地图处理）


class AutoEndlessHold(DNAOneTimeTask, CommissionsTask, BaseCombatTask):

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.icon = FluentIcon.FLAG
        self.name = "自动扼守（新地图）"
        self.group_name = "全自动"
        self.group_icon = FluentIcon.CAFE

        self.setup_commission_config()
        self.setup_mission_start_config()
        # 隐藏与本任务无关/语义重复的共享配置（与自动驱离同款处理）：
        # 「轮次」与「每局轮次」重复；「超时时间」由「每轮超时秒」替代
        for key in ("随机游走", "挂机模式", "开局向前走", "轮次", "超时时间"):
            self.default_config.pop(key, None)
            self.config_description.pop(key, None)
            self.config_type.pop(key, None)

        self.default_config['每局轮次'] = 15
        self.config_description['每局轮次'] = '每局打多少轮后点撤离重开（每轮=移动+防守战+行动抉择）'
        self.default_config['刷几局'] = 0
        self.config_description['刷几局'] = '刷多少局后停止；0 = 无限循环刷'
        self.default_config['每轮超时秒'] = 150.0
        self.config_description['每轮超时秒'] = '单轮（移动+防守）超过此秒数判定卡死，放弃本局重开'
        self.default_config['进关延迟秒'] = 2.0
        self.config_description['进关延迟秒'] = '进入关卡后先等几秒再开始移动（角色落地需要时间）'
        self.default_config['到达距离米'] = 4.0
        self.config_description['到达距离米'] = ('到达防御点后继续贴近目标，距离小于该值(米)才停（'
                                                 '游戏文本切「保护探险家」时通常还有 7-8 米）；0=不贴近')
        self.default_config['跳跃间隔秒'] = 1.5
        self.config_description['跳跃间隔秒'] = '移动途中跳跃间隔秒（0=不跳，遇障碍可调小）'
        for i in range(1, SLOTS + 1):
            self.default_config[f'技能{i}'] = 'Q' if i == 1 else '不使用'
            self.default_config[f'技能{i}.释放频率'] = 5.0
            self.default_config[f'技能{i}.按几次'] = 0
            self.config_description[f'技能{i}.释放频率'] = '到达防御点后每几秒按一次'
            self.config_description[f'技能{i}.按几次'] = '0=一直循环按；N=本局只按 N 次'
            self.config_type[f'技能{i}'] = {'type': 'drop_down', 'options': KEY_OPTIONS}

        self.action_timeout = 20

        # 运行态
        self.completed_levels = 0     # 已完成局数
        self.round_done = 0           # 本局已打完的轮次（行动抉择出现计 1）
        self._phase = None            # 当前阶段：move / protect
        self._round_start = 0.0       # 本轮开始时刻（超时看门狗）
        self._armed = False           # 技能延迟是否已武装
        self._pressed = [0] * SLOTS
        self._next_time = [0.0] * SLOTS
        self._last_jump = 0.0
        self._result_counted = False
        self._keep_state = False       # True=轮次过渡中：保留轮次计数与技能配额
        self._ever_positioned = False  # 12-21 站位锁存：第一次站上防御点后跨 init_all 存活；
                                       # 锁存期每轮结算不识别距离/不移动，只有真重开才复位
        self._dialog_latched = False   # 行动抉择弹窗存续锁存（防同一弹窗重复计数）
        self._round_sync_last = 0.0    # 轮次同步 OCR 节流
        self._round_sync_pending = None  # 轮次同步候选值（连续 2 拍一致才采纳）
        self._round_sync_streak = 0
        # 到达后贴近目标（距离 refinement）运行态
        self._approach_done = False    # 贴近是否已结束（达成/超时/越过即置位）
        self._refine_started = 0.0     # 贴近开始时刻
        self._refine_min = None        # 贴近期间见过的最近距离（防走过头）
        self._refine_last_seen = 0.0   # 最近一次读到距离的时刻
        self._stuck_count = 0          # 未知界面连续等待计数（每 ~20 秒 +1）

    # ------------------------------------------------------------------
    def run(self):
        DNAOneTimeTask.run(self)
        self.move_mouse_to_safe_position(save_current_pos=False)
        self.set_check_monthly_card()
        try:
            return self.do_run()
        except TaskDisabledException:
            raise
        except Exception as e:
            logger.error("AutoEndlessHold error", e)
            raise

    def init_all(self):
        """新一局：轮次/阶段/技能槽全部复位。

        12-22 技能配额锁存：站位锁存期（=轮次过渡误走 init_all，朋友
        v1.0.5 日志实证）保留 _pressed——否则「只放 1 次」的开关型技能
        每轮被重新按一遍（用户反馈：每轮重复开关技能）。真重开点都会
        先复位 _ever_positioned 再进来，配额正常清零。
        """
        keep_quota = getattr(self, '_ever_positioned', False)
        self.round_done = 0
        self._phase = None
        self._round_start = 0.0
        self._armed = False
        self._result_counted = False
        if not keep_quota:
            self._pressed = [0] * SLOTS
        self._next_time = [0.0] * SLOTS
        self.runtime_state = {"start_time": 0}
        self._mission_started = False
        self._dialog_latched = False
        # 12-21 站位锁存：朋友 v1.0.5 日志实证部分轮次过渡不走 keep_state
        # 路径而走 init_all——锁存期不重置到达/识别/冻结标志，原地继续挂机
        if getattr(self, '_ever_positioned', False):
            self._map_route_done = True
            self._map_route_arrived = True
            self._new_map_no_move = True
        else:
            self._map_route_done = False  # 新地图特征识别：每局首个移动阶段做一次
            self._map_route_arrived = False  # 专属路线放完=已在防御点（直接进挂机）
            self._new_map_no_move = False
        self._transition_at = 0.0     # 轮次过渡完成时刻（宽限期内不盲走）
        self._arrive_streak = 0       # 到达判定连击计数（防 OCR 瞬时漏读误判到达）
        self._reset_approach()

    def _reset_approach(self):
        self._approach_done = False
        self._refine_started = 0.0
        self._refine_min = None
        self._refine_last_seen = 0.0
        self._stuck_count = 0

    def _dump_unknown_frame(self):
        """未知界面卡住时留证据：存整帧到 logs/hold_debug/ + 全屏 OCR 文本入日志。

        （18:24~18:41 实证：放弃本局后游戏停在脚本不认识的界面，主循环空转
        17 分钟无法自愈——先拿事实再修，证据帧用于复盘是哪张界面。）"""
        tag = time.strftime('%H%M%S')
        try:
            frame = self.frame
            if frame is not None:
                d = os.path.join('logs', 'hold_debug')
                os.makedirs(d, exist_ok=True)
                cv2.imwrite(os.path.join(d, f'unknown_{tag}.png'), frame)
        except Exception as e:
            self.log_warning(f'诊断帧保存失败：{e}')
        try:
            hits = self.ocr()
            texts = ' | '.join((getattr(h, 'name', '') or '') for h in hits[:30])
            self.log_info(f'未知界面OCR: {texts}')
        except Exception as e:
            self.log_warning(f'未知界面OCR失败：{e}')

    def _task_text_box(self):
        """左上任务追踪文本区的相对比例框（分辨率自适应）。"""
        h, w = self.frame.shape[:2]
        x0, y0, x1, y1 = TASK_TEXT_FRAC
        return Box(int(w * x0), int(h * y0), int(w * (x1 - x0)), int(h * (y1 - y0)),
                   0, 'hold_task_text')

    def _ocr_task_text(self, keyword):
        """OCR 左上任务文本区，命中关键词返回命中结果，未命中返回 None。"""
        box = self._task_text_box()
        try:
            hits = self.ocr(box=box, match=re.compile(keyword), threshold=0.7)
        except Exception:
            return None
        if hits:
            return hits[0] if isinstance(hits, list) else hits
        return None

    def _slot_configs(self):
        slots = []
        for i in range(1, SLOTS + 1):
            key = str(self.config.get(f'技能{i}', '不使用')).strip().lower()
            interval = float(self.config.get(f'技能{i}.释放频率', 5.0))
            count = int(self.config.get(f'技能{i}.按几次', 0))
            if key and key != '不使用':
                slots.append((key, max(0.0, interval), count))
        return slots

    def _fire_skill_slots(self):
        now = time.time()
        for i, (key, interval, count) in enumerate(self._slot_configs()):
            if count > 0 and self._pressed[i] >= count:
                continue
            if now >= self._next_time[i]:
                self.send_key(key)
                self._pressed[i] += 1
                if interval > 0:
                    self._next_time[i] = now + interval

    def _move_forward(self):
        """朝目标点前进：W 脉冲 + 定时跳跃（后台消息单键，可挂后台）。"""
        self.send_key('w', down_time=0.45)
        gap = max(0.0, float(self.config.get('跳跃间隔秒', 1.5)))
        if gap > 0 and time.time() - self._last_jump >= gap:
            self.send_key('space')
            self._last_jump = time.time()

    def _try_new_map_route(self):
        """进图特征识别（每局首个移动阶段做一次）：黄标下距离=80米 → 新地图。

        80米 → 回放路线录制器录的专属走法；非 80米 / 读不到距离 → 其他地图，
        本局不再触发（识别期间照常盲走，不阻塞推进）。
        返回 True=已回放专属路线（本拍不再 _move_forward）。
        """
        # 12-21 站位锁存：站好位后连距离识别都跳过（不 OCR 不回放）
        if getattr(self, '_ever_positioned', False):
            self._map_route_done = True
            return False
        self._map_route_done = True
        deadline = time.time() + NEW_MAP_DETECT_S
        dist = None
        while time.time() < deadline:
            if not (self.in_team() or self._hold_text_visible()):
                return False          # 识别期间脱队，交还主循环
            dist = self._read_protect_distance()
            if dist is not None:
                break
            self.sleep(0.3)
        if dist is None or int(dist) != NEW_MAP_SPAWN_DIST:
            self.log_info(f'进图特征距离 '
                          f'= {"未读到" if dist is None else f"{int(dist)}米"}'
                          f'（≠{NEW_MAP_SPAWN_DIST}米特征）→ 其他地图，不触发专属路线')
            return False
        self.log_info_notify(f'进图距离 {int(dist)} 米 = 新地图特征 → 回放专属走法')
        if not self._play_new_map_route():
            self.log_warning(f'无「{NEW_MAP_ROUTE_NAME}」录制路线'
                             f'（mod/endless_routes/{NEW_MAP_ROUTE_NAME}.json），'
                             f'退回原盲走直行；用路线录制器选同名地图录制后自动生效')
            return False
        # 用户 03:30 定案：这张图路线放完（18.2 秒）一般就到防御点了，
        # 不做贴近、不等到达判定，下一拍直接进技能宏挂机。
        # 12-21 站位锁存：从这一刻起每轮结算不识别距离不移动，直到真重开
        self._map_route_arrived = True
        self._new_map_no_move = True
        self._ever_positioned = True
        return True

    _VK = {'w': 0x57, 'a': 0x41, 's': 0x53, 'd': 0x44, 'space': 0x20, 'shift': 0x10,
           'q': 0x51, 'e': 0x45, 'f': 0x46, 'r': 0x52, 'z': 0x5A, 'ctrl': 0x11,
           'enter': 0x0D, 'tab': 0x09, 'up': 0x26, 'down': 0x28,
           'left': 0x25, 'right': 0x27}

    @staticmethod
    def _post_key(hwnd, vk, down):
        scan = ctypes.windll.user32.MapVirtualKeyW(vk, 0)
        lp = 1 | ((scan & 0xFF) << 16) | ((0 if down else 3) << 30)
        ctypes.windll.user32.PostMessageW(hwnd, 0x0100 if down else 0x0101, vk, lp)

    @staticmethod
    def _bring_game_to_front(hwnd):
        """把游戏窗口带到前台并给焦点（真实按键回放需要）。"""
        u = ctypes.windll.user32
        u.ShowWindow(hwnd, 9)  # SW_RESTORE
        fg = u.GetForegroundWindow()
        fg_thread = u.GetWindowThreadProcessId(fg, None)
        my_thread = ctypes.windll.kernel32.GetCurrentThreadId()
        u.AttachThreadInput(my_thread, fg_thread, True)
        u.SetFocus(hwnd)
        u.SetForegroundWindow(hwnd)
        u.AttachThreadInput(my_thread, fg_thread, False)

    def _play_new_map_route(self):
        """回放新地图专属路线（与探险 _play_recorded_route 同款时序回放）。

        输入通道：路线含 shift/ctrl/alt 组合键 → 真实按键（自动置前台）；
        纯单键 → 后台消息（可挂后台）。回放期间每 0.5 秒快检任务文本，
        已切「保护探险家」= 走到位，提前收尾交给挂机阶段。
        """
        path = os.path.join(NEW_MAP_ROUTE_DIR, f'{NEW_MAP_ROUTE_NAME}.json')
        if not os.path.exists(path):
            return False
        try:
            data = json.load(open(path, encoding='utf-8'))
        except Exception as e:
            self.log_warning(f'[专属路线] 路线文件读取失败：{e}')
            return False
        events = data.get('events') or []
        if not events:
            return False
        hwnd_w = self.hwnd
        hwnd = hwnd_w.hwnd if hwnd_w else 0
        if not hwnd:
            self.log_warning('[专属路线] 游戏窗口未连接，跳过回放')
            return False
        gap_max = float(self.config.get('回放压缩空隙秒', 0.0))
        # 自动判定通道（与探险一致）：组合键必须真实前台，纯单键后台可挂
        has_mod = any(any(m in str(e.get('key', '')).lower()
                          for m in ('shift', 'ctrl', 'alt')) for e in events)
        real_input = has_mod
        if real_input:
            self._bring_game_to_front(hwnd)
            time.sleep(0.6)
        self.log_info(f'[专属路线] 回放 {NEW_MAP_ROUTE_NAME}：{len(events)} 个事件，'
                      f'录制时长 {events[-1]["t"] / 1000:.1f} 秒'
                      f'（{data.get("created", "?")} 录制，输入通道='
                      f'{"真实按键前台" if real_input else "后台消息可挂后台"}）')
        u = ctypes.windll.user32
        held = set()          # 12-20 卡键保险：跟踪仍按着的键，任何出口强制补发 keyup
                              # （提前收尾直接 return 曾漏发 up → W 卡住 → 角色持续
                              # 前走/自动奔跑，看起来像被按了冲刺键）

        def _release_held():
            for k in list(held):
                scan2 = u.MapVirtualKeyW(k, 0)
                if real_input:
                    u.keybd_event(k, scan2, 2, 0)
                else:
                    self._post_key(hwnd, k, False)
            held.clear()

        def _finish_arrived():
            _release_held()
            self._map_route_arrived = True
            self._new_map_no_move = True
            self._ever_positioned = True

        t0 = time.time()
        for ev in events:
            t = ev['t'] / 1000.0
            wait = t - (time.time() - t0)
            if wait > 0:
                if gap_max > 0 and wait > gap_max:
                    wait = gap_max
                end = time.time() + wait
                next_check = 0.0
                arrive_streak = 0
                while time.time() < end:
                    if time.time() >= next_check:
                        next_check = time.time() + 0.5
                        # 双行对照防假到达（同 _handle_hold_phase：新地图移动途中
                        # 两行并存，只认「保护探险家」会提前误收尾）
                        if (self._ocr_task_text('保护探险家') is not None
                                and self._ocr_task_text('前往目标点') is None):
                            arrive_streak += 1
                            if arrive_streak >= 2:
                                self.log_info('[专属路线] 走位途中已到防御点，提前收尾进挂机')
                                _finish_arrived()
                                return True
                        else:
                            arrive_streak = 0
                    self.sleep(0.02)
            vk = self._VK.get(str(ev.get('key', '')).lower())
            if vk:
                down = ev.get('type') == 'down'
                scan = u.MapVirtualKeyW(vk, 0)
                if real_input:
                    u.keybd_event(vk, scan, 0 if down else 2, 0)
                else:
                    self._post_key(hwnd, vk, down)
                if down:
                    held.add(vk)
                else:
                    held.discard(vk)
        _finish_arrived()
        self.log_info('[专属路线] 回放完成，接入挂机流程')
        return True

    def _ocr_button(self, keyword, frac_box):
        """在指定比例区域内 OCR 找按钮文字，返回可点击的 Box，未找到返回 None。"""
        h, w = self.frame.shape[:2]
        x0, y0, x1, y1 = frac_box
        box = Box(int(w * x0), int(h * y0), int(w * (x1 - x0)), int(h * (y1 - y0)),
                  0, f'ocr_btn_{keyword}')
        try:
            hits = self.ocr(box=box, match=re.compile(keyword), threshold=0.7)
        except Exception:
            return None
        if hits:
            return hits[0] if isinstance(hits, list) else hits
        return None

    def _ocr_action_dialog(self):
        """行动抉择弹窗 OCR 兜底：两套模板都漏检时按「继续挑战」文字定位。

        12-23 日志实证：模板漏检的弹窗会一路漏到主循环局外分支，被
        handle_mission_interface 的委托手册分支误点「确认选择」跳轮。
        「继续挑战」四字全游戏只在行动抉择弹窗出现，OCR 命中即可靠。
        命中返回按钮 Box，未命中返回 None。
        """
        h, w = self.frame.shape[:2]
        box = Box(int(w * 0.30), int(h * 0.55), int(w * 0.45), int(h * 0.35),
                  0, 'action_dialog_ocr')
        try:
            hits = self.ocr(box=box, match=re.compile('继续挑战'), threshold=0.6)
        except Exception:
            return None
        if not hits:
            return None
        return hits[0] if isinstance(hits, list) else hits

    def _sync_round_from_game(self):
        """以游戏左上角「扼守 当前轮次: N」为准单向修正脚本计数。

        只增不减 + 连续 2 拍一致才采纳（防 OCR 漏读一位数字 29→2 之类的误读）。
        游戏轮次 N = 已完成 N-1 轮；OCR 读不到时不动作。节流 3 秒。
        """
        now = time.time()
        if now - self._round_sync_last < 3.0:
            return
        self._round_sync_last = now
        text = ' | '.join((getattr(h, 'name', '') or '') for h in self._task_text_hits())
        m = GAME_ROUND_RE.search(text)
        if not m:
            return
        try:
            game_round = int(m.group(1))
        except ValueError:
            return
        if not 1 <= game_round <= 199:
            return
        candidate = game_round - 1
        if candidate <= self.round_done:
            self._round_sync_pending = None
            self._round_sync_streak = 0
            return
        if self._round_sync_pending == candidate:
            self._round_sync_streak += 1
        else:
            self._round_sync_pending = candidate
            self._round_sync_streak = 1
        if self._round_sync_streak >= 2:
            self.log_warning(
                f'轮次计数漏计已修正：脚本原计 {self.round_done} 轮，'
                f'游戏左上角显示第 {game_round} 轮 → 修正为已完成 {candidate} 轮')
            self.round_done = candidate
            self._round_sync_pending = None
            self._round_sync_streak = 0

    def _handle_round_dialog(self):
        """行动抉择：弹窗出现=本轮打完。轮次未满点「继续挑战」，打满点「撤离」。

        计数口径修正（20:07 实测）：弹窗出现即代表已完成一轮，先自增再判断，
        否则会多打一轮（打满 3 轮时实际打了 4 轮才撤离）。
        存续期防重复计数（12-11 00:11 日志+用户截图实证）：点完「继续挑战」后
        弹窗残留 ~2 秒才淡出，残留期每帧检测都命中 → 同一弹窗重复 +1（脚本
        计 94 轮时游戏实际才 57 波）。改为跳变沿计数：只认弹窗「从无到有」的
        第一次检测；同一弹窗存续期只补点不计数。
        """
        retreat = self.find_action_dialog_retreat()
        cont = self.find_action_dialog_continue()
        if not retreat and not cont:
            # 12-23 日志实证：模板偶发漏检时弹窗裸露在主循环里被误判局外，
            # 走委托手册流程误点「确认选择」跳轮+清零计数。OCR 兜底按
            # 「继续挑战」文字定位（该词全游戏只在行动抉择弹窗出现）
            cont = self._ocr_action_dialog()
            if cont is None:
                self._dialog_latched = False
                return False
        limit = int(self.config.get('每局轮次', 15))
        # 同一弹窗还挂着（已计过数）：只补点防点击没生效，不再 +1
        if self._dialog_latched:
            if self.round_done >= limit:
                target = retreat or self._ocr_button('撤离', (0.20, 0.68, 0.55, 0.85))
                if target:
                    self.click_box(target, after_sleep=1.5)
            elif cont:
                self.click_box(cont, after_sleep=1.5)
            return True
        self._dialog_latched = True
        self.round_done += 1
        if self.round_done >= limit:
            self.log_info(f'已打满 {limit} 轮，点「撤离」')
            self._ever_positioned = False  # 撤离=真重开：解锁站位锁存
            self._keep_state = False   # 撤离后=新的一局，下次完整重置
            self._round_start = 0.0    # 看门狗清零（14:01 日志实证：点撤离后
            # in_team 还有几秒 True，旧计时到点会在结算过渡期误触发放弃流程，
            # 把结算页的「退出委托」点了而非「再次进行」）
            # 模板优先，OCR 兜底（20:16 实测：撤离模板在第 3 轮弹窗上不匹配）
            target = retreat or self._ocr_button('撤离', (0.20, 0.68, 0.55, 0.85))
            if target:
                self.click_box(target, after_sleep=1.5)
            else:
                self.log_warning('「撤离」按钮未找到（模板+OCR 均未命中），等待下轮识别')
            return True
        if cont:
            self._keep_state = True
            self.log_info(f'第 {self.round_done} 轮完成，点「继续挑战」进入下一轮'
                          f'（目标 {limit} 轮）')
            self.click_box(cont, after_sleep=1.5)
            self._phase = None
            self._round_start = 0.0
            return True
        # 轮次未满但只有撤离可见（继续挑战未识别）：点撤离兜底防卡死
        self.log_warning(f'第 {self.round_done} 轮完成但未识别「继续挑战」，点「撤离」防卡死')
        self._ever_positioned = False  # 撤离兜底=真重开：解锁站位锁存
        self._keep_state = False
        self._round_start = 0.0    # 同上：撤离后看门狗清零，防结算过渡期误触发
        self.click_box(retreat, after_sleep=1.5)
        return True

    def _task_text_hits(self):
        """OCR 左上任务文本区原始结果（不过滤），用于读距离数字。"""
        box = self._task_text_box()
        try:
            hits = self.ocr(box=box, threshold=0.5)
        except Exception:
            return []
        if not hits:
            return []
        return hits if isinstance(hits, list) else [hits]

    def _marker_box(self):
        """「保护目标」黄标搜索区的相对比例框（分辨率自适应）。"""
        h, w = self.frame.shape[:2]
        x0, y0, x1, y1 = PROTECT_MARKER_FRAC
        return Box(int(w * x0), int(h * y0), int(w * (x1 - x0)), int(h * (y1 - y0)),
                   0, 'protect_marker')

    def _read_protect_distance(self):
        """读「保护目标/前往目标点」黄标下方的距离数字（米），读不到返回 None。

        标牌与数字是两个 OCR 框：优先取与标牌文字（保护目标/前往目标点）最近的
        N米 框，无标签时取区域内唯一的 N米 读数兜底。"""
        try:
            hits = self.ocr(box=self._marker_box(), threshold=0.5)
        except Exception:
            return None
        if not hits:
            return None
        if not isinstance(hits, list):
            hits = [hits]
        label = None
        dists = []
        for h in hits:
            name = (getattr(h, 'name', '') or '').strip()
            cx, cy = h.x + h.width / 2, h.y + h.height / 2
            if '保护目标' in name or '前往目标点' in name:
                label = (cx, cy)
            m = MARKER_DIST_RE.match(name)
            if m:
                dists.append((cx, cy, float(m.group(1))))
        if not dists:
            return None
        if label is None:
            return min(dists, key=lambda d: d[2])[2]
        cx, cy = label
        return min(dists, key=lambda d: (d[0] - cx) ** 2 + (d[1] - cy) ** 2)[2]

    def _refine_approach(self):
        """到达防御点后继续贴近：黄标距离 > 「到达距离米」时继续 W 脉冲。

        保护目标位置固定（用户 23:12 定案：第一波站稳后全程不用动）。
        铁律：**读不到距离数字绝不移动**——23:02 实证轮 5-9 黄标不渲染数字，
        旧逻辑宽限期内盲走 W 累计把角色推出 ~40 米（用户看到"跑出去"），
        第 10 波才又追回来。只有读到数字且 >阈值才走；越过后 2 米即停防走过头。
        """
        if self._approach_done:
            return
        # 12-21 站位锁存双保险：站好位后绝不贴近移动（过渡后 _reset_approach
        # 会把 _approach_done 清 False，靠本守卫挡住）
        if getattr(self, '_new_map_no_move', False):
            return
        limit = float(self.config.get('到达距离米', 4.0))
        if limit <= 0:   # 0=不贴近，保持旧行为
            self._approach_done = True
            return
        now = time.time()
        if self._refine_started == 0.0:
            self._refine_started = now
            self._refine_last_seen = now   # 首帧先给宽限，否则 now-0>3 会立即误判「读不到」
        dist = self._read_protect_distance()
        if dist is not None:
            self._refine_last_seen = now
            if self._refine_min is None or dist < self._refine_min:
                self._refine_min = dist
                if dist > limit:
                    self.log_info(f'目标距离 {dist:g} 米，开始贴近（目标 ≤{limit:g} 米）')
            if dist <= limit:
                self._approach_done = True
                self.log_info(f'已贴近目标（距离 {dist:g} 米 ≤ {limit:g} 米），停止移动开始挂机')
                return
            if dist > self._refine_min + 2:
                self._approach_done = True
                self.log_warning(f'贴近移动越过最近点（最近 {self._refine_min:g} 米，'
                                 f'当前 {dist:g} 米），停止移动防走出范围')
                return
            self._move_forward()
            return
        # 距离读不到：黄标与任务关键词都消失（新一轮/界面切换）→ 立即结束贴近
        hits = self._task_text_hits()
        if not any(('目标点' in (getattr(h, 'name', '') or '')
                    or '探险家' in (getattr(h, 'name', '') or '')
                    or '保护目标' in (getattr(h, 'name', '') or '')) for h in hits):
            self._approach_done = True
            return
        # 读不到距离：**原地防守，绝不盲走**（23:02 实证：黄标常不渲染数字，
        # 盲走 W 会把角色推离固定目标）。宽限 10 秒后本波放弃贴近；
        # 数字稍后才渲染也没关系，下一帧读到会继续走
        if now - self._refine_last_seen > 10.0:
            self._approach_done = True
            self.log_info('目标距离未读到，原地防守（不盲走）')
            self._dump_unknown_frame()
            return

    def _hold_text_visible(self):
        """左上任务文本区可见扼守关键词 = 局内（比 in_team 模板更稳的局内信号）。

        12-14 00:02 证据帧实证：第 54~56 波高强度特效下 in_team() 持续误判
        False（lv_text/ultimate 模板失配），主循环把局内当未知界面干等 7 分钟，
        技能宏停摆。任务追踪文本「扼守/保护探险家/击败场上剩余敌人」只在局内
        存在，OCR 命中即可靠判定局内。

        12-15 00:28 修正：夜航手册的扼守**详情页**左上角同样有「扼守/无尽」
        标题（离线实证 task_text_hits = ['扼守/无尽', 'Lv.75']），关键词裸命中
        会把详情页误判成局内 → 主循环跳过「开始任务」静默按 W 空转（用户视角
        = 点开关没反应）。详情页独有「Lv.等级」字样，局内追踪文本没有——
        见到 Lv. 即判详情页，不进局内阶段机。
        12-17 13:56 修正：委托密函详情页 OCR 把等级读成大写「LV.40」（conf 0.97，
        实证帧），旧正则区分大小写只认 Lv → 误判复发（用户视角同样是点开关没反应，
        且主循环一条日志不打）。改 re.IGNORECASE，Lv/LV/lv 一律视为详情页等级。
        """
        hits = [getattr(h, 'name', '') or '' for h in self._task_text_hits()]
        if any(re.search(r'Lv\.?\s*\d+', t, re.IGNORECASE) for t in hits):
            return False
        for t in hits:
            if '扼守' in t or '探险家' in t or '击败' in t:
                return True
        return False

    def _handle_hold_phase(self):
        """局内阶段机：移动 → 到达防御 → 技能挂机；含每轮超时看门狗。"""
        # 游戏左上角真实轮次同步（漏计/清零后按游戏读数单向修正）
        self._sync_round_from_game()
        if self._round_start == 0:
            self._round_start = time.time()
        timeout = float(self.config.get('每轮超时秒', 150.0))
        if time.time() - self._round_start > timeout:
            self.log_warning(f'本轮超过 {timeout:.0f} 秒未完成，放弃本局重开')
            self._ever_positioned = False  # 真重开：解锁站位锁存，下一局重新识别+回放
            self._round_start = time.time()
            # 不用共享 give_up_mission（阻塞等详情页 60 秒，失败结算页 25 秒自动
            # 退出没人点「再次进行」→ 干等，12-11 18:24 扼守实证）。
            # 改用共享 settle_after_giveup：exit_mission + 主动盯结算窗口
            try:
                self.exit_mission()
            except TaskDisabledException:
                raise
            except Exception as e:
                self.log_warning(f'放弃动作未完全成功（继续流程）：{e}')
            self.settle_after_giveup()
            # 失败局不计数（结算页已由专用流程处理，循环里的结算分支不会再见到）
            self.init_all()
            return

        # 防御状态锁存：一旦确认到达，本轮内不再回退到移动
        # （20:16 实测：防守战斗动画会导致 OCR 瞬时失败，若不锁存会在战斗中误走）
        if self._phase == 'protect':
            self._refine_approach()   # 文本切「保护探险家」时通常还有 7-8 米，继续贴近到「到达距离米」内
            self._fire_skill_slots()
            return

        # 新地图专属路线已放完（用户 03:30 定案：放完 18.2 秒一般就在防御点，
        # 不贴近、不等到达判定）→ 直接进技能宏挂机
        if self._map_route_arrived:
            self._phase = 'protect'
            self._approach_done = True   # 免贴近：后续 protect 拍不再 refine
            self.log_info('[专属路线] 回放完成已在防御点 → 直接开始按键宏挂机（跳过贴近）')
            if not self._armed:
                delay = max(0.0, float(self.config.get('进关延迟秒', 2.0)))
                self._next_time = [time.time() + delay] * SLOTS
                self._armed = True
            self._fire_skill_slots()
            return

        # 到达判定（03:21 日志实证：新地图任务列表移动途中同时挂「前往目标点」+
        # 「保护探险家皎皎波次0/3」两行，单关键词「保护探险家」会把移动中误判
        # 到达 → 提前收尾/贴近乱走）。改为：保护行在 且 前往行消失，连续两拍
        # 才算到达（防 OCR 瞬时漏读「前往目标点」造成假到达）
        arrive_raw = (self._ocr_task_text('保护探险家') is not None
                      and self._ocr_task_text('前往目标点') is None)
        self._arrive_streak = self._arrive_streak + 1 if arrive_raw else 0
        arrive = arrive_raw and self._arrive_streak >= 2

        if arrive:
            self._phase = 'protect'
            # 12-22 锁存推广：任何图只要到达过防御点就锁存——过渡后不识别
            # 距离、不盲走、不重放（用户 12-21 定案：站好位置后就不要动了）。
            # 真重开点会复位；修复「每轮结束向前抖一步」（过渡后到达判定
            # 未确认时盲走 W 一步）的根源
            self._ever_positioned = True
            self.log_info('已到达防御点（保护探险家），开始按键宏挂机')
            texts = ' | '.join((getattr(h, 'name', '') or '') for h in self._task_text_hits())
            if texts:
                self.log_info(f'任务文本: {texts}')
            if not self._armed:
                delay = max(0.0, float(self.config.get('进关延迟秒', 2.0)))
                self._next_time = [time.time() + delay] * SLOTS
                self._armed = True
            self._fire_skill_slots()
        else:
            # 未到达：持续前进；每局首个移动拍先做新地图特征识别（80米→专属路线）
            self._phase = 'move'
            if not self._map_route_done and self._try_new_map_route():
                return
            # 轮次过渡宽限：过渡后角色原地保留在防御点（03:38 实测过渡后
            # 3.5 秒内到达判定还在等连击确认，此间盲走 W+跳 = 无故向前跳一下），
            # 5 秒内不盲走，原地等到达判定确认
            if time.time() - getattr(self, '_transition_at', 0.0) < 5:
                return
            # 12-21 站位锁存：站好位后到达判定没确认也绝不盲走（原地等 OCR）
            if getattr(self, '_new_map_no_move', False):
                return
            self._move_forward()

    # ------------------------------------------------------------------
    def do_run(self):
        self.init_all()
        self.load_char()
        last_hint = 0
        last_capture_hint = 0.0
        while True:
            # 0) 窗口不可见提示：最小化时框架不出帧、按键不生效，主循环会静默
            #    空转（12-15 00:02 实证：游戏最小化 38 秒零日志，用户以为没反应）。
            #    每隔 10 秒打一条，让「没反应」变成一眼可诊断
            try:
                if self.interaction is not None and not self.interaction.should_capture():
                    if time.time() - last_capture_hint > 10:
                        self.log_info('游戏窗口不可见或已最小化，脚本暂停识别与按键；'
                                      '请保持游戏窗口不最小化（被其他窗口遮挡没关系）')
                        last_capture_hint = time.time()
            except Exception:
                pass
            # 1) 行动抉择最高优先级（轮次结算）
            if self._handle_round_dialog():
                self.sleep(0.2)
                continue

            # 2) 委托完成结算：再次进行 → 下一局
            if not self.in_team():
                again = self.find_result_again_btn()
                if not again:
                    try:
                        hits = self.ocr(box=self.screen_box('RESULT_AGAIN_AREA'),
                                        match=re.compile("再次进行"), threshold=0.8)
                        again = (hits[0] if isinstance(hits, list) else hits) if hits else None
                    except Exception:
                        again = None
                if again:
                    # 必须实际点击「再次进行」（20:24 实测：只计数不点击会
                    # 停在委托完成页反复计数，局数爆涨）
                    self.click_box(again, after_sleep=1.0)
                    self.completed_levels += 1
                    levels = int(self.config.get('刷几局', 0))
                    limit = int(self.config.get('每局轮次', 15))
                    if self.round_done < limit:
                        # 中途出局就见到结算页：不是脚本点的撤离——脚本从未点
                        # 撤离时游戏不会自己结束，唯一来源=防守失败被强制结算
                        # （12-11 11:57 实证：计 98 轮、第 99 波防守中 in_team
                        # 突然 False，旧日志误标「撤离→再次进行」误导排查）
                        self.log_warning(
                            f'第 {self.completed_levels} 局结束于第 {self.round_done + 1} 波：'
                            f'未打满即结算，疑似防守失败（探险家阵亡/目标失守），'
                            f'已点「再次进行」重开。后期波次强度高，可在技能槽多配几个技能')
                    else:
                        self.log_info(f'第 {self.completed_levels} 局完成（撤离→再次进行）')
                    if levels > 0 and self.completed_levels >= levels:
                        self.soundBeep()
                        self.log_info_notify(f'已刷满 {levels} 局扼守，任务结束')
                        self.disable()
                        raise TaskDisabledException
                    self._ever_positioned = False  # 结算重开=真重开：解锁站位锁存
                    self.init_all()
                    self.sleep(1.0)
                    continue

            # 3) 密函轮盘优先（与驱离同款：两种布局直接点确认）
            if self.try_confirm_letter_wheel():
                self.sleep(0.2)
                continue

            # 4) 局内：扼守阶段机（in_team 模板在特效高峰会持续失准，
            #    任务文本兜底——12-14 00:02 实证轮次 54-56 被误判局外干等）
            if self.in_team() or self._hold_text_visible():
                self._stuck_count = 0
                self._handle_hold_phase()
            else:
                # 共享放弃流程内部 OCR 等待可能超时抛异常（20:07 实测：
                # 探险家死亡→放弃确认弹窗未出现→give_up_mission 炸），
                # 不能让单次放弃失败杀死整个任务
                try:
                    _status = self.handle_mission_interface(stop_func=self.stop_func)
                except TaskDisabledException:
                    raise
                except Exception as e:
                    self.log_warning(f'共享界面处理异常（忽略并重试）：{e}')
                    self.sleep(1)
                    continue
                if _status == Mission.START:
                    self.wait_until(self.in_team, time_out=30)
                    if getattr(self, '_keep_state', False):
                        # 同一局的轮次过渡（继续挑战→委托手册→再进图）：
                        # 保留轮次计数与技能配额，只复位阶段状态
                        self._keep_state = False
                        self._phase = None
                        self._round_start = 0.0
                        self._armed = False
                        self._arrive_streak = 0
                        # 12-21 站位锁存：站好位后轮次过渡不重置到达标志，
                        # 每轮直接回 protect 挂机（不贴近/不盲走/不重放）
                        if not getattr(self, '_ever_positioned', False):
                            self._map_route_arrived = False
                        self._transition_at = time.time()
                        self._reset_approach()
                        self.log_info('轮次过渡完成，继续本局（保留轮次计数与技能配额）')
                    else:
                        self.init_all()
                    self.sleep(2)
                elif _status == Mission.STOP or _status == Mission.CONTINUE:
                    pass
                else:
                    now = time.time()
                    if now - last_hint > 20:
                        self.log_info('等待任务界面中：请把游戏停在「扼守/无尽」的任务详情页'
                                      '（夜航手册选中扼守任务），脚本会自动接管；'
                                      '游戏窗口请保持 16:9 比例（如 1600x900）且不要最小化')
                        last_hint = now
                        self._stuck_count += 1
                        if self._stuck_count % 3 == 0:
                            # 未知界面连续卡住 ~60 秒：先存证据帧，再按 Esc 尝试脱困
                            # （18:24~18:41 实证：空转 17 分钟直到用户手动停止）
                            self._dump_unknown_frame()
                            self.send_key('esc')

            # 5) 防御阶段技能开火与 in_team 解耦（沿用驱离 21:29 修复经验）
            if self._phase == 'protect' and self._armed:
                self._fire_skill_slots()

            self.sleep(0.1)

    def handle_mission_start(self):
        self.sleep(2)
        self.log_info("任务开始")

    def stop_func(self):
        pass
