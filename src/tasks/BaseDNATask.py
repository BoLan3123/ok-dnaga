import time
import re
from typing import Protocol, Callable, Union
import json
import os
import numpy as np
import cv2
import winsound
import win32api
import win32con
import random
from collections import deque

from datetime import datetime, timedelta
from concurrent.futures import ThreadPoolExecutor
from functools import cached_property

from ok import BaseTask, Box, Logger, color_range_to_bound, og
from ok.device.intercation import GenshinInteraction, PyDirectInteraction
from ok.util.process import run_in_new_thread

from src.dna_ui.Defs import DISCRIMINATORS, REF_WIDTH, REF_HEIGHT, SCREEN_BOX

logger = Logger.get_logger(__name__)
f_black_color = {
    'r': (0, 20),  # Red range
    'g': (0, 20),  # Green range
    'b': (0, 20)  # Blue range
}

class Ticker(Protocol):
    """
    技能循环计时器接口。
    
    这是一个可调用的对象（类似函数），用于控制动作的执行频率，
    并提供了额外的方法来手动干预计时器的状态。
    """
    
    def __call__(self) -> None:
        """
        尝试执行动作（Tick）。
        
        如果距离上次执行的时间超过了设定的间隔（Interval），
        则执行绑定的 Action，并更新最后执行时间。
        """
        ...

    def reset(self) -> None:
        """
        重置计时器状态。
        
        将“上次执行时间”归零。这意味着下一次调用 tick() 时，
        几乎肯定会立即触发动作（视为初次运行）。
        """
        ...

    def touch(self) -> None:
        """
        刷新计时器（将最后执行时间设为当前时间）。
        
        用于“欺骗”计时器刚刚执行过动作。
        效果：强制动作进入冷却，直到经过一个完整的 interval 周期。
        """
        ...

    def start_next_tick(self) -> None:
        """
        重置下一帧的计时起点（同步延迟）。
        
        标记计时器。下一次调用 tick() 时，不会检查间隔，也不会执行动作，
        而是直接将“上次执行时间”对齐到那一刻的时间。
        
        用途：通常用于在手动释放技能后，告诉计时器从下一帧开始重新倒计时。
        """
        ...

class BaseDNATask(BaseTask):

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.key_config = self.get_global_config('Game Hotkey Config')  # 游戏热键配置
        self.monthly_card_config = self.get_global_config('Monthly Card Config')
        self.afk_config = self.get_global_config('挂机设置')
        self.old_mouse_pos = None
        self.next_monthly_card_start = 0
        self._logged_in = False
        # 16:59 用户实证修复：fidget 防检测线程会每 3~5.7 秒随机按
        # [Geniemon Key(Z 魔灵支援) + 数字键1-6]（见 setup_fidget_action 的
        # random_key_list），调停/探险等任务开局"自动放支援技"就是它干的。
        # 原作者反检测彩蛋默认开启（AutoGeneral 是唯一关闭的），对我们
        # 的委托类任务全是误操作干扰，改为默认关闭。
        self.enable_fidget_action = False
        self.fidget_params = {"hold_lalt": False, "skip_jitter": False}
        self.sensitivity_config = self.get_global_config('Game Sensitivity Config')  # 游戏灵敏度配置
        self.onetime_seen = set()
        self.onetime_queue = deque()

    @property
    def f_search_box(self) -> Box:
        f_search_box = self.get_box_by_name('pick_up_f')
        # 覆盖新旧两版拾取 UI 的 F 提示位置：从标注框左侧 1.5 倍宽起，向右延展 8.5 倍宽
        f_search_box = f_search_box.copy(x_offset=-f_search_box.width * 1.5,
                                         width_offset=f_search_box.width * 8.5,
                                         height_offset=f_search_box.height * 8.7,
                                         y_offset=-f_search_box.height * 1.7,
                                         name='search_dialog')
        return f_search_box

    @property
    def thread_pool_executor(self) -> ThreadPoolExecutor:
        if og.my_app is None:
            return None
        return og.my_app.get_thread_pool_executor()

    def submit_periodic_task(self, delay, task, *args, **kwargs):
        if og.my_app is None:
            return None
        return og.my_app.submit_periodic_task(delay, task, *args, **kwargs)
    
    @property
    def shared_frame(self) -> np.ndarray:
        return og.my_app.shared_frame
    
    @shared_frame.setter
    def shared_frame(self, value):
        og.my_app.shared_frame = value

    @cached_property
    def genshin_interaction(self):
        """
        缓存 Interaction 实例，避免每次鼠标移动都重新创建对象。
        需要确保 self.executor.interaction 和 self.hwnd 在此类初始化时可用。
        """
        # 确保引用的是正确的类
        return GenshinInteraction(self.executor.interaction.capture, self.hwnd)
    
    @cached_property
    def pydirect_interaction(self):
        """
        缓存 Interaction 实例，避免每次鼠标移动都重新创建对象。
        需要确保 self.executor.interaction 和 self.hwnd 在此类初始化时可用。
        """
        # 确保引用的是正确的类
        return PyDirectInteraction(self.executor.interaction.capture, self.hwnd)
    
    def enable(self):
        self.onetime_seen = set()
        super().enable()

    def log_onetime_info(self, msg: str, key=None|str):
        if key is None:
            key = msg
        if key in self.onetime_seen:
            return
        self.onetime_seen.add(key)
        self.log_info(msg)
        if len(self.onetime_queue) > 100:
            oldest_msg = self.onetime_queue.popleft()
            self.onetime_seen.discard(oldest_msg)

    def screen_box(self, name):
        """取 SCREEN_BOX 里集中定义的搜索框，按它自己的原始基准和 hcenter 缩放到实际分辨率。"""
        w, h, x0, y0, x1, y1, hcenter = getattr(SCREEN_BOX, name)
        return self.box_of_screen_scaled(w, h, x0, y0, x1, y1,
                                         name=name, hcenter=hcenter)

    def try_confirm_letter_wheel(self):
        """密函轮盘「确认选择」通用处理器（共享：自动探险/自动驱离都用）。

        12-25 21:52 用户定案：原版窄条（CONFIRM_BTN_STRIP）分支退役，统一改用
        12-24 补丁实测的优化比例识别区——按钮 rel (0.653,0.637)-(0.778,0.670)
        @1579x918（符石面板右下），四周留足余量防切字（历史坑：框压文字底边，
        OCR 只截上半截识别成「Snace确认选择」甚至失败）。子串匹配「确认选择」
        天然兼容 Space 键帽前缀与括号内倒计时数字。
        不引入补丁的 Space 补按：后台通道 Space 对轮盘实测无效（20:42 按 100 秒
        不动），且动画期按键落在局内角色身上=盲跳（21:05 定案已全面清理）；
        点击未生效时下一拍自然重扫重试，最终结果与旧流程一致。
        返回 True 表示本帧画面已被轮盘认领（调用方应跳过共享界面处理）：
        - 按钮可见：直接点击（after_sleep 0.3，提速）
        - 仅标题可见（淡入动画期）：认领画面等下一拍，不放行给共享 choose_letter
          （旧选格逻辑会抢方向盘并超时崩任务，13:04 实证）
        """
        hits = self.ocr(box=self.box_of_screen(0.55, 0.56, 0.92, 0.74,
                                               name='cipher_confirm_right'),
                        match=re.compile('确认选择'), threshold=0.7)
        if hits:
            box = hits[0] if isinstance(hits, list) else hits
            self.log_info('密函轮盘 -> 点「确认选择」（优化识别区）')
            self.click_box(box, after_sleep=0.3)
            # 12-25 23:52 用户定案（全部优化，覆盖所有共享模式）：轮盘确认成功
            # 即宣告保护窗使命完成——若存在 18 秒静态保护窗（探险侧
            # _expect_roulette 在继续挑战/再次进行后设置），压缩到 3 秒残留
            # 保护（对齐驱离侧 21:07 实证安全值），奖励弹窗/结算屏等后续界面
            # 提前接管，每轮最多省 ~15 秒空转。淡入期防护不变（13:04 教训：
            # 点击前仍由完整保护窗挡共享流程）。扼守/驱离无此属性，getattr
            # 兜底跳过，行为不变。
            guard = getattr(self, '_roulette_guard_until', 0.0)
            if guard > time.time() + 3:
                self._roulette_guard_until = time.time() + 3
                self.log_info('轮盘已确认 -> 保护窗压缩至 3 秒，后续界面提前接管')
            return True
        # 12-25 23:58 用户定案（全部优化覆盖所有共享模式）：原「选择密函」标题
        # 与「布局3双证据」各扫一次大区（2×~0.5s）合并为单次正则 OCR——每拍
        # 省 ~0.5s，探险/扼守/驱离的结算屏等所有后续检测都提前得到执行。
        # 子串匹配 box.name（键帽前缀/倒计时数字不影响命中；20:47 教训：
        # 精确比对是 19:25 事故根因，禁用）。分支判定与旧两分支逐项等价：
        # 「选择密函」标题 → 认领；「确认选择」+「开始挑战」双证据 → 布局3
        # 点「开始挑战」；其余命中（如奖励按钮单「确认选择」）→ 放行，与
        # 旧「仅标题分支 miss 后落到布局3分支也 miss」的行为完全一致。
        hits = self.ocr(box=self.screen_box('CONFIRM_SELECT_AREA'),
                        match=re.compile('确认选择|选择密函|开始挑战'), threshold=0.7)
        if hits:
            if not isinstance(hits, list):
                hits = [hits]
            pairs = list(zip((b.name or '' for b in hits), hits))
            if any('选择密函' in n for n, _ in pairs):
                # 轮盘标题可见但按钮没被右侧识别区抓到（淡入动画或轮盘关闭
                # 动画期）：认领画面不放行共享流程即可。Space 兜底按键已删
                # （21:05 用户实证盲跳根因；后台通道 Space 对轮盘本身无效
                # ——20:42 实证按 100 秒不动，确认从来靠 OCR 点按钮）
                self.log_info('密函轮盘标题可见，认领画面等待按钮 OCR')
                return True
            start_boxes = [b for n, b in pairs if '开始挑战' in n]
            if any('确认选择' in n for n, _ in pairs) and start_boxes:
                # 布局3（12-25 18:55 用户截图实证）：再次进行重开路径弹的密函
                # 确认框——标题「确认选择」+底部「Esc 取消 / Space 开始挑战」，
                # 无确认按钮。双证据防误触（详情页有「开始挑战」但无「确认
                # 选择」标题）。取最下方命中（按钮在标题行之下）
                box = max(start_boxes, key=lambda b: b.y)
                self.log_info('密函确认弹窗 -> 点「开始挑战」')
                self.click_box(box, after_sleep=0.3)
                return True
        return False

    def in_team(self, frame=None) -> bool:
        """是否在**局内**（回答"我在不在游戏里"，不是"我能不能打架"）。

        盖着 HUD 的界面（ESC 菜单、设置页）也算局内，因为上面的 lv_text 还在。
        """
        _frame = self.frame if frame is None else frame
        # 阈值 0.65：HDR 开启时 WGC 截图色彩偏移，lv_text 实测约 0.74，战斗特效下波动剧烈，
        # 0.7 阈值会导致局内判定反复翻转（表现为按键宏/拾取等任务反复重置）
        if self.find_one('lv_text', frame=_frame, threshold=0.65):
            return True
        # 补判：右下角「Q」终结技键图标（局内才有，开始界面同位置是委托报酬面板）
        return self.find_one('ultimate_key_icon', frame=_frame, threshold=0.65,
                             box=self.screen_box('ULTIMATE_KEY_ICON')) is not None

    def in_team_and_world(self):
        return self.in_team()

    def ensure_main(self, esc=True, time_out=30):
        self.info_set('current task', 'wait main')
        if not self.wait_until(lambda: self.is_main(esc=esc), time_out=time_out, raise_if_not_found=False):
            raise Exception('Please start in game world and in team!')
        self.info_set('current task', 'in main')

    def is_main(self, esc=True):
        if self.in_team():
            self._logged_in = True
            return True
        if self.handle_monthly_card():
            return True
        # if self.wait_login():
        #     return True
        if esc:
            self.back(after_sleep=1.5)

    # ------------------------------------------------------------------
    # 界面判据 / 坐标点击（唯一出处：src/ui/Defs.py）
    # ------------------------------------------------------------------
    def find_ui(self, label: str, threshold: float = 0, box: Box | None = None,
                template=None) -> Box | None:
        """找一个界面判据元素，搜索框取自 Defs.DISCRIMINATORS（调用方不需要知道坐标）。"""
        if box is None:
            spec = DISCRIMINATORS.get(label)
            if spec is not None:
                search = spec[0]
                box = self.box_of_screen_scaled(REF_WIDTH, REF_HEIGHT,
                                                search[0], search[1], search[2], search[3],
                                                name=label, hcenter=True)
        if isinstance(box, Box):
            self.draw_boxes(box.name, box, "blue")
        return self.find_one(label, threshold=threshold, box=box, template=template)

    def click_ui_coord(self, coord, name: str = None, after_sleep: float = 0, down_time: float = 0.02,
                       use_safe_move: bool = False, safe_move_box=None) -> None:
        """按 1600x900 基准坐标点一下（坐标出自 `src.dna_ui.Defs.COORD`）。"""
        x, y = coord
        box = self.box_of_screen_scaled(REF_WIDTH, REF_HEIGHT, x, y, x + 1, y + 1,
                                        name=name or ('ui_%d_%d' % (x, y)), hcenter=True,
                                        vcenter=True)
        self.click_box_random(box, after_sleep=after_sleep, down_time=down_time,
                              use_safe_move=use_safe_move, safe_move_box=safe_move_box)

    def click_ui_area(self, area, name: str = None, after_sleep: float = 0.25,
                      use_safe_move: bool = False, safe_move_box=None) -> None:
        """按 1600x900 基准的 (x0, y0, x1, y1) 区域框内随机点一下（坐标出自 `src.dna_ui.Defs.COORD`）。

        给"不能只点一个点、但也没有可裁图形"的控件用，框内随机取点保留下抖动。
        """
        x0, y0, x1, y1 = area
        box = self.box_of_screen_scaled(REF_WIDTH, REF_HEIGHT, x0, y0, x1, y1,
                                        name=name or ('ui_area_%d_%d' % (x0, y0)), hcenter=True)
        self.draw_boxes(box.name, box, 'green')
        self.click_box_random(box, after_sleep=after_sleep,
                              use_safe_move=use_safe_move, safe_move_box=safe_move_box)

    def _click_detected(self, box, name: str = None, after_sleep: float = 0.25,
                        use_safe_move: bool = False, safe_move_box=None) -> bool:
        """点检测到的那个 box（框内随机点一下）；box 为 None 时返回 False。"""
        if box is None:
            return False
        if name:
            box.name = name
        self.click_box_random(box, after_sleep=after_sleep,
                              use_safe_move=use_safe_move, safe_move_box=safe_move_box)
        return True

    # 原 find_cancel_btn / find_space_btn / find_esc_btn / find_retry_btn /
    # find_quit_btn / find_drop_item / find_not_use_letter_icon 已删除：
    # 它们对应的 label 在新版 UI 里不存在，或被界面判据取代。

    def safe_get(self, key, default=None):
        if hasattr(self, key):
            return getattr(self, key)
        return default

    def soundBeep(self, _n=None):
        if not self.afk_config.get("提示音", True):
            return
        if _n is None:
            n = max(1, self.afk_config.get("提示音次数", 1))
        else:
            n = _n
        run_in_new_thread(
            lambda: [winsound.Beep(523, 150) or time.sleep(0.3) for _ in range(n)]
        )

    def log_info_notify(self, msg):
        self.log_info(msg, notify=self.afk_config['弹出通知'])

    def move_mouse_to_safe_position(self, save_current_pos: bool = True, boxes: Union[list[Box], Box, None] = None):
        if self.afk_config["防止鼠标干扰"]:
            self.old_mouse_pos = win32api.GetCursorPos() if save_current_pos else None
            if self.rel_move_if_in_win(0.95, 0.6, boxes=boxes):
                pass
            else:
                self.old_mouse_pos = None

    def move_back_from_safe_position(self):
        if self.afk_config["防止鼠标干扰"] and self.old_mouse_pos is not None:
            win32api.SetCursorPos(self.old_mouse_pos)
            self.old_mouse_pos = None

    # def sleep(self, timeout):
    #     return super().sleep(timeout - self.check_for_monthly_card())

    def check_for_monthly_card(self):
        if self.should_check_monthly_card():
            start = time.time()
            ret = self.handle_monthly_card()
            cost = time.time() - start
            return ret, cost
            # start = time.time()
            # logger.info(f'check_for_monthly_card start check')
            # if self.in_combat():
            #     logger.info(f'check_for_monthly_card in combat return')
            #     return time.time() - start
            # if self.in_team():
            #     logger.info(f'check_for_monthly_card in team send sleep until monthly card popup')
            #     monthly_card = self.wait_until(self.handle_monthly_card, time_out=120, raise_if_not_found=False)
            #     logger.info(f'wait monthly card end {monthly_card}')
            #     cost = time.time() - start
            #     return cost
        return False, 0

    def should_check_monthly_card(self):
        if self.next_monthly_card_start > 0:
            if 0 < time.time() - self.next_monthly_card_start < 120:
                return True
        return False

    def set_check_monthly_card(self, next_day=False):
        if self.monthly_card_config.get('Check Monthly Card'):
            now = datetime.now()
            hour = self.monthly_card_config.get('Monthly Card Time')
            # Calculate the next 5 o'clock in the morning
            next_four_am = now.replace(hour=hour, minute=0, second=0, microsecond=0)
            if now >= next_four_am or next_day:
                next_four_am += timedelta(days=1)
            next_monthly_card_start_date_time = next_four_am - timedelta(seconds=30)
            # Subtract 1 minute from the next 5 o'clock in the morning
            self.next_monthly_card_start = next_monthly_card_start_date_time.timestamp()
            logger.info('set next monthly card start time to {}'.format(next_monthly_card_start_date_time))
        else:
            self.next_monthly_card_start = 0
            logger.info('set next monthly card start to {}'.format(self.next_monthly_card_start))

    def handle_monthly_card(self):
        monthly_card = self.find_one('monthly_card', threshold=0.8)
        if not hasattr(self, '_last_monthly_card_check_time'):
            self._last_monthly_card_check_time = 0
        now = time.time()
        if now - self._last_monthly_card_check_time >= 10:
            self._last_monthly_card_check_time = now
            self.screenshot('monthly_card1')
        ret = monthly_card is not None
        if ret:
            self.wait_until(self.in_team, time_out=10,
                            post_action=lambda: self.click_relative(0.50, 0.89, after_sleep=1))
            self.set_check_monthly_card(next_day=True)
        logger.info(f'check_monthly_card {monthly_card}, ret {ret}')
        return ret

    def find_track_point(self, threshold: float = 0, box: Box | None = None, template=None, frame_processor=None,
                         mask_function=None, filter_track_color=False) -> Box | None:
        frame = None
        if box is None:
            box = self.screen_box('FIND_TRACK_POINT')
        # if isinstance(box, Box):
        #     self.draw_boxes(box.name, box, "blue")
        if filter_track_color:
            if template is None:
                template = self.get_feature_by_name("track_point").mat
            template = color_filter(template, track_point_color)
            frame = color_filter(self.frame, track_point_color)
        return self.find_one("track_point", threshold=threshold, box=box, template=template, frame=frame,
                             frame_processor=frame_processor, mask_function=mask_function)

    def save_debug_frame(self, filename, subdir='hold_debug', keep=50):
        """保存诊断帧到 logs/<subdir>/，并修剪目录只保留最近 keep 张 PNG。

        防止排错存证无限堆积撑爆硬盘（hold_debug 曾 3 天堆到 655M）。
        返回保存路径，失败返回 None（存证是辅助功能，绝不抛异常打断任务）。
        """
        try:
            frame = self.frame
            if frame is None:
                return None
            d = os.path.join('logs', subdir)
            os.makedirs(d, exist_ok=True)
            p = os.path.join(d, filename)
            cv2.imwrite(p, frame)
            self._prune_debug_dir(d, keep)
            return p
        except Exception as e:
            try:
                self.log_warning(f'诊断帧保存失败：{e}')
            except Exception:
                pass
            return None

    @staticmethod
    def _prune_debug_dir(d, keep=50):
        """按修改时间保留目录里最新的 keep 张 PNG，其余删除。"""
        try:
            files = [os.path.join(d, f) for f in os.listdir(d)
                     if f.lower().endswith('.png')]
            if len(files) <= keep:
                return
            files.sort(key=lambda p: os.path.getmtime(p), reverse=True)
            for old in files[keep:]:
                try:
                    os.remove(old)
                except OSError:
                    pass
        except Exception:
            pass

    def is_mouse_in_window(self) -> bool:
        """
        检测鼠标是否在游戏窗口范围内。

        Returns:
            bool: 如果鼠标在窗口内则返回 True，否则返回 False。
        """
        mouse_x, mouse_y = win32api.GetCursorPos()
        hwnd_window = og.device_manager.hwnd_window
        win_x = hwnd_window.x - (hwnd_window.window_width - hwnd_window.width)
        win_y = hwnd_window.y - (hwnd_window.window_height - hwnd_window.height)

        return (win_x <= mouse_x < win_x + hwnd_window.window_width) and \
            (win_y <= mouse_y < win_y + hwnd_window.window_height)
    
    def set_mouse_in_window(self):
        """
        设置鼠标在游戏窗口范围内。
        """
        if self.is_mouse_in_window():
            return
        random_x = random.randint(self.width_of_screen(0.2), self.width_of_screen(0.8))
        random_y = random.randint(self.height_of_screen(0.2), self.height_of_screen(0.8))
        abs_pos = self.executor.interaction.capture.get_abs_cords(random_x, random_y)
        win32api.SetCursorPos(abs_pos)
    
    def _perform_random_click(self, x_abs, y_abs, use_safe_move=False, safe_move_box: Union[list[Box], Box, None]=None, down_time=0.0, post_sleep=0.0, after_sleep=0.0):
        x = int(x_abs)
        y = int(y_abs)

        _post_sleep = 0.0 if post_sleep <= 0 else post_sleep + random.uniform(0.05, 0.15)
        _down_time = random.uniform(0.06, 0.13) if down_time <= 0 else max(0.05, down_time + random.uniform(0.0, 0.13))
        _after_sleep = random.uniform(0.01, 0.04) if after_sleep <= 0 else after_sleep + random.uniform(0.02, 0.08)
        
        self.sleep(_post_sleep)

        if not self.hwnd.is_foreground():
            if use_safe_move:
                _down_time = 0.01 if down_time == 0.0 else down_time
                self.move_mouse_to_safe_position(boxes=safe_move_box)
            self.click(x, y, down_time=_down_time)
            if use_safe_move:
                self.move_back_from_safe_position()
        else:
            self.pydirect_interaction.move(x, y)
            self.sleep(random.uniform(0.08, 0.12))
            self.pydirect_interaction.click(down_time=_down_time)

        self.sleep(_after_sleep)

    def click_btn_random(self, box: Box, safe_move_box: Box = None, down_time=0.0, post_sleep=0.0, after_sleep=0.0):
        _safe_move_box = box.copy(x_offset=-box.width*0.20, width_offset=box.width * 8.1,
                                 y_offset=-box.height*0.30, height_offset=box.height * 0.7, name='safe_move_box')
        
        x_range = [box.x + box.width, box.x + self.width * 0.12]
        y_range = [box.y, box.y + box.height]
        random_x = random.uniform(x_range[0], x_range[1])
        random_y = random.uniform(y_range[0], y_range[1])

        random_box = self.box_of_screen_scaled(self.width, self.height, int(x_range[0]), int(y_range[0]), int(x_range[1]), int(y_range[1]), name="random_box", hcenter=True)
        self.draw_boxes(random_box.name, random_box, "blue")
        
        if safe_move_box is not None:
            if isinstance(safe_move_box, Box):
                safe_move_box = [safe_move_box]
            safe_move_box.append(_safe_move_box)
        else:
            safe_move_box = _safe_move_box

        self._perform_random_click(
            random_x, random_y, 
            use_safe_move=True,
            safe_move_box=safe_move_box, 
            down_time=down_time,
            post_sleep=post_sleep,
            after_sleep=after_sleep
        )
    
    def click_box_random(self, box: Box, down_time=0.0, post_sleep=0.0, after_sleep=0.0, use_safe_move=False, safe_move_box=None, left_extend=0.0, right_extend=0.0, up_extend=0.0, down_extend=0.0):
        le_px = left_extend * self.width
        re_px = right_extend * self.width
        ue_px = up_extend * self.height
        de_px = down_extend * self.height

        x_range = [box.x - le_px, box.x + box.width + re_px]
        y_range = [box.y - ue_px, box.y + box.height + de_px]
        random_x = random.uniform(x_range[0], x_range[1])
        random_y = random.uniform(y_range[0], y_range[1])

        random_box = self.box_of_screen_scaled(self.width, self.height, int(x_range[0]), int(y_range[0]), int(x_range[1]), int(y_range[1]), name="random_box", hcenter=True)
        self.draw_boxes(random_box.name, random_box, "blue")

        self._perform_random_click(
            random_x, random_y, 
            use_safe_move=use_safe_move,
            safe_move_box=safe_move_box, 
            down_time=down_time,
            post_sleep=post_sleep,
            after_sleep=after_sleep
        )

    def click_relative_random(self, x1, y1, x2, y2, down_time=0.0, post_sleep=0.0, after_sleep=0.0, use_safe_move=False, safe_move_box=None):
        r_x = random.uniform(x1, x2)
        r_y = random.uniform(y1, y2)

        abs_x = self.width_of_screen(r_x)
        abs_y = self.height_of_screen(r_y)

        self._perform_random_click(
            abs_x, abs_y, 
            use_safe_move=use_safe_move,
            safe_move_box=safe_move_box, 
            down_time=down_time,
            post_sleep=post_sleep,
            after_sleep=after_sleep
        )

    def sleep_random(self, timeout, random_range: tuple = (1.0, 1.0)):
        multiplier = random.uniform(random_range[0], random_range[1])
        final_timeout = timeout * multiplier
        self.sleep(final_timeout)

    def is_mouse_in_box(self, box: Box) -> bool:
        """
        检测鼠标是否在给定的 Box 内。

        Args:
            box (Box): 给定的 Box。

        Returns:
            bool: 如果鼠标在 Box 内则返回 True，否则返回 False。
        """
        if not isinstance(box, Box):
            return True
        mouse_x, mouse_y = win32api.GetCursorPos()
        hwnd_window = og.device_manager.hwnd_window
        coords = [
            (box.x, box.y),
            (box.x + box.width, box.y + box.height)
        ]
        (x1, y1), (x2, y2) = [hwnd_window.get_abs_cords(x, y) for x, y in coords]
        return x1 <= mouse_x < x2 and y1 <= mouse_y < y2

    def rel_move_if_in_win(self, x=0.5, y=0.5, boxes: Union[list[Box], Box, None] = None):
        """
        如果鼠标在窗口内，则将其移动到游戏窗口内的相对位置。

        Args:
            x (float): 相对 x 坐标 (0.0 到 1.0)。
            y (float): 相对 y 坐标 (0.0 到 1.0)。
        """
        if not self.is_mouse_in_window():
            return False
        if isinstance(boxes, Box):
            boxes = [boxes]
        if boxes is not None:
            self.draw_boxes("safe_move_box", boxes, "blue")
            for box in boxes:
                if self.is_mouse_in_box(box=box):
                    break
            else:
                return False
        abs_pos = self.executor.device_manager.hwnd_window.get_abs_cords(self.width_of_screen(x),
                                                                         self.height_of_screen(y))
        win32api.SetCursorPos(abs_pos)
        return True

    def create_ticker(self, action: Callable, interval: Union[float, int, Callable] = 1.0, interval_random_range: tuple = (1.0, 1.0)) -> Ticker:
        last_time = 0
        armed = False

        def get_interval():
            if callable(interval):
                return interval()
            if hasattr(interval, "value"):
                return interval.value
            return float(interval)

        def tick():
            nonlocal last_time, armed
            now = time.perf_counter()

            if armed:
                last_time = now
                armed = False
                return

            multiplier = random.uniform(interval_random_range[0], interval_random_range[1])
            current_interval = get_interval() * multiplier

            if last_time < 0 or now - last_time >= current_interval:
                last_time = now
                action()

        def reset():
            nonlocal last_time
            last_time = -1

        def touch():
            nonlocal last_time
            last_time = time.perf_counter()

        def start_next_tick():
            nonlocal armed
            armed = True

        tick.reset = reset
        tick.touch = touch
        tick.start_next_tick = start_next_tick
        return tick
    
    def create_ticker_group(self, tickers: list):
    
        def tick_all():
            for ticker in tickers:
                ticker()
                
        def reset_all():
            for ticker in tickers:
                if hasattr(ticker, "reset"):
                    ticker.reset()

        def touch_all():
            for ticker in tickers:
                if hasattr(ticker, "touch"):
                    ticker.touch()

        def start_next_tick_all():
            for ticker in tickers:
                if hasattr(ticker, "start_next_tick"):
                    ticker.start_next_tick()

        tick_all.reset = reset_all
        tick_all.touch = touch_all
        tick_all.start_next_tick = start_next_tick_all
        
        return tick_all

    def get_interact_key(self):
        """获取交互的按键。

        Returns:
            str: 交互的按键字符串。
        """
        return self.key_config['Interact Key']

    def get_dodge_key(self):
        """获取闪避的按键。

        Returns:
            str: 闪避的按键字符串。
        """
        return self.key_config['Dodge Key']

    def get_spiral_dive_key(self):
        """获取螺旋飞跃的按键。

        Returns:
            str: 螺旋飞跃的按键字符串。
        """
        return self.key_config['HelixLeap Key']
        
    def calculate_sensitivity(self, dx, dy, use_aim_sensitivity=False, original_Xsensitivity=1.0, original_Ysensitivity=1.0):
        """计算玩家水平鼠标移动值和垂直鼠标移动值,并且移动鼠标.

        Returns:
            int: 玩家水平鼠标移动值
            int: 玩家垂直鼠标移动值

        """
        # 判断设置中灵敏度开关是否打开
        if self.sensitivity_config['Game Sensitivity Switch']:
            # 获取设置中的游戏灵敏度
            if not use_aim_sensitivity:
                game_Xsensitivity = self.sensitivity_config['X-axis sensitivity']
                game_Ysensitivity = self.sensitivity_config['Y-axis sensitivity']
            else:
                game_Xsensitivity = self.sensitivity_config['Aim X-axis sensitivity']
                game_Ysensitivity = self.sensitivity_config['Aim Y-axis sensitivity']

            # 判断和计算
            if original_Xsensitivity == game_Xsensitivity and original_Ysensitivity == game_Ysensitivity:
                calculate_dx = dx
                calculate_dy = dy
            else:
                calculate_dx = round(dx / (game_Xsensitivity / original_Xsensitivity))
                calculate_dy = round(dy / (game_Ysensitivity / original_Ysensitivity))
        else:
            calculate_dx = dx
            calculate_dy = dy

        return calculate_dx, calculate_dy

    def move_mouse_relative(self, dx, dy, use_aim_sensitivity=False, original_Xsensitivity=1.0, original_Ysensitivity=1.0):
        dx, dy = self.calculate_sensitivity(dx, dy, use_aim_sensitivity, original_Xsensitivity, original_Ysensitivity)
        self.try_bring_to_front()
        self.genshin_interaction.move_mouse_relative(int(dx), int(dy))

    def try_bring_to_front(self):
        """把游戏窗口拉回前台并返回是否真的成功（12-20 五小时卡死教训：
        拉完必须验证 is_foreground，否则锁屏/RDP 断开下每次都白拉还不自知）。

        16:14 教训：先试直接拉前台，失败才用 Alt 技巧兜底——尽量少发合成
        Alt，避免与其他线程的真实按键拼成 Alt+Enter（Unreal 全屏切换热键，
        会把窗口化 1600x900 切成无边框全屏 1920x1080）。"""
        if not self.hwnd.is_foreground():
            def key_press(key, after_sleep=0):
                win32api.keybd_event(key, 0, 0, 0)
                win32api.keybd_event(key, 0, win32con.KEYEVENTF_KEYUP, 0)
                self.sleep(after_sleep)

            try:
                if self.hwnd.bring_to_front() and self.hwnd.is_foreground():
                    self.sleep(0.3)
                    return True
            except Exception:
                pass
            key_press(win32con.VK_MENU)
            try:
                self.hwnd.bring_to_front()
            except Exception:
                key_press(win32con.VK_LWIN, 0.1)
                key_press(win32con.VK_LWIN, 0.1)
                key_press(win32con.VK_MENU)
                self.hwnd.bring_to_front()
            self.sleep(0.5)
        return self.hwnd.is_foreground()

    def real_click(self, x, y, down_time=0.05):
        """真实鼠标点击兜底（12-20 13:31 结算页连点 50 次全落空实证：
        游戏失焦时忽略 PostMessage 鼠标消息，但真实点击=用户手动点一下，
        必然生效且顺带把游戏窗口激活）。坐标为游戏内 (x, y)。"""
        abs_x, abs_y = self.executor.interaction.capture.get_abs_cords(x, y)
        win32api.SetCursorPos((abs_x, abs_y))
        self.sleep(0.05)
        win32api.mouse_event(win32con.MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
        self.sleep(down_time)
        win32api.mouse_event(win32con.MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
        self.sleep(0.1)

    def start_cursor_clip(self):
        """把物理光标强制锁定在游戏窗口客户区内（用户 12-20 15:32 定案）。

        Windows ClipCursor 系统级约束：光标被推到边界就停，物理上出不去。
        每 0.5 秒重设一次（防游戏/其他程序重置）；相机视角不受影响——游戏
        读的是相对位移不是绝对位置。任务结束必须 stop_cursor_clip() 释放，
        否则用户鼠标会被困住。
        """
        import ctypes
        import threading
        import win32gui

        if getattr(self, '_clip_thread', None) and self._clip_thread.is_alive():
            return
        self._clip_stop = threading.Event()
        self._clip_ctypes = ctypes

        class _RECT(ctypes.Structure):
            _fields_ = [('left', ctypes.c_long), ('top', ctypes.c_long),
                        ('right', ctypes.c_long), ('bottom', ctypes.c_long)]

        self._clip_rect_cls = _RECT

        def _worker():
            while not self._clip_stop.is_set():
                try:
                    hwnd = self.hwnd.hwnd if self.hwnd else 0
                    if hwnd and win32gui.IsWindow(hwnd) and not win32gui.IsIconic(hwnd):
                        rect = win32gui.GetClientRect(hwnd)
                        if rect[2] > 0 and rect[3] > 0:
                            cx, cy = win32gui.ClientToScreen(hwnd, (0, 0))
                            # 用户 17:02 定案：整体收紧。16:59 实战翻车——光标
                            # 从顶部 30px 余量溜到标题栏（popupfail_165956.png
                            # 里光标卡在左上角），131 击全部落空卡死半分钟。
                            # 顶部下压到 80px（盖住标题栏+窗口按钮整排），
                            # 左右收 20px，底部收 10px——光标物理上够不到
                            # 游戏画面外的任何东西
                            r = self._clip_rect_cls(cx + 20, cy + 80,
                                                    cx + rect[2] - 20, cy + rect[3] - 10)
                            ctypes.windll.user32.ClipCursor(ctypes.byref(r))
                            # 游戏失焦/开菜单时会主动 ClipCursor(NULL) 清掉约束
                            # （15:47 实证 0.5s 间隔仍被钻空子）：30ms 补锁 +
                            # 光标在矩形外立刻拽回，逃脱窗口压到毫秒级
                            x, y = win32api.GetCursorPos()
                            if x < r.left or x > r.right or y < r.top or y > r.bottom:
                                win32api.SetCursorPos(
                                    ((r.left + r.right) // 2, (r.top + r.bottom) // 2))
                except Exception:
                    pass
                self._clip_stop.wait(0.03)

        self._clip_thread = run_in_new_thread(_worker)
        self.log_info('已开启光标锁定：物理光标被约束在游戏画面内（任务结束自动释放）')

    def stop_cursor_clip(self):
        """解除光标锁定（任务结束时必须调用，否则用户鼠标被困在游戏里）。"""
        ev = getattr(self, '_clip_stop', None)
        if ev:
            ev.set()
        try:
            import ctypes
            ctypes.windll.user32.ClipCursor(None)
        except Exception:
            pass
        self._clip_thread = None
        self._clip_stop = None

    def screen_locked(self):
        """检测屏幕是否处于锁屏/RDP 断开状态（锁屏下所有输入通道必死，
        真拉前台也无效——只能提醒用户解锁或保持远程连接）。"""
        try:
            import ctypes
            # DESKTOP_READOBJECTS = 0x0002：锁屏时 OpenInputDesktop 会失败
            h = ctypes.windll.user32.OpenInputDesktop(0, False, 0x0002)
            if h:
                ctypes.windll.user32.CloseDesktop(h)
                return False
            return True
        except Exception:
            return False
        
    def setup_fidget_action(self):
        if not self.enable_fidget_action:
            return

        lalt_pressed = False
        needs_resync = False

        def send_key_raw(key, is_down):
            interaction = self.executor.interaction
            vk_code = interaction.get_key_by_str(key)
            event = win32con.WM_KEYDOWN if is_down else win32con.WM_KEYUP
            lparam = interaction.make_lparam(vk_code)
            interaction.post(event, vk_code, lparam)

        def get_magic_sleep_time():
            """
            核心防检测逻辑：
            生成针对 Lua 0.3s 量化刻度的随机时间。
            目标刻度: 0.0s, 0.3s, 0.6s, 0.9s
            """
            return random.choice([
                random.uniform(0.005, 0.02),
                random.uniform(0.20, 0.28),
                random.uniform(0.50, 0.58),
                random.uniform(0.80, 0.88)
            ])

        def in_team():
            if self.shared_frame is None:
                return True
            return self.in_team(self.shared_frame)

        def check_alt_logic():
            nonlocal lalt_pressed, needs_resync
            
            if not self.afk_config.get("鼠标抖动", True):
                return

            if self.fidget_params.get("hold_lalt", False):
                if not lalt_pressed:
                    self.log_info("[LAlt保持] 激活: 按下 LAlt")
                    send_key_raw("lalt", True)
                    time.sleep(0.1)
                    lalt_pressed = True
                elif not needs_resync and lalt_pressed and not in_team():
                    wait_time = get_magic_sleep_time()
                    time.sleep(wait_time)
                    self.log_info("[LAlt保持] 暂停: 检测到不在队伍，暂时释放 LAlt")
                    needs_resync = True
                    send_key_raw("lalt", False)
                elif needs_resync and in_team():
                    self.log_info("[LAlt保持] 恢复: 检测到重回队伍，重新按下 LAlt")
                    needs_resync = False
                    time.sleep(0.2)
                    send_key_raw("lalt", True)
            else:
                if lalt_pressed:
                    self.log_info("[LAlt保持] 停止: 功能关闭，彻底释放 LAlt")
                    send_key_raw("lalt", False)
                    lalt_pressed = False
                    needs_resync = False

        def perform_mouse_jitter(current_drift):
            """执行鼠标微小抖动，返回更新后的漂移量"""
            if not self.afk_config.get("鼠标抖动", True) or self.fidget_params.get("skip_jitter", False):
                return current_drift

            if self.afk_config.get("鼠标抖动锁定在窗口范围", True):
                self.set_mouse_in_window()

            dist_sq = current_drift[0]**2 + current_drift[1]**2

            if dist_sq < 4:
                target_x = random.choice([-3, -2, 2, 3])
                target_y = random.choice([-3, -2, 2, 3])
            else:
                target_x = random.randint(-1, 1)
                target_y = random.randint(-1, 1)

            move_x = target_x - current_drift[0]
            move_y = target_y - current_drift[1]

            if move_x == 0 and move_y == 0:
                move_x = 1 if random.random() > 0.5 else -1

            self.genshin_interaction.do_move_mouse_relative(move_x, move_y)
            
            current_drift[0] += move_x
            current_drift[1] += move_y
            
            return current_drift

        def perform_random_key_press(key_list):
            """执行随机按键，包含核心的防检测时间逻辑"""

            key = random.choice(key_list)
            
            human_down_time = random.uniform(0.02, 0.09)
            
            magic_after_sleep = get_magic_sleep_time()

            send_key_raw(key, True)
            time.sleep(human_down_time)
            send_key_raw(key, False)
            
            time.sleep(magic_after_sleep)

        def smart_sleep(duration):
            deadline = time.time() + duration
            while time.time() < deadline:
                if self.executor.current_task is None or self.executor.exit_event.is_set():
                    return False

                check_alt_logic()
                time.sleep(0.1)
            return True

        def _fidget_worker():
            current_drift = [0, 0]

            excluded_keys = {
                self.get_spiral_dive_key(), 
                self.key_config.get('Ultimate Key'), 
                self.key_config.get('Combat Key')
            }
            numeric_keys = [str(i) for i in range(1, 7) if str(i) not in excluded_keys][:4]
            random_key_list = [self.key_config['Geniemon Key']] + numeric_keys

            if self.executor.current_task:
                self.log_info("fidget action started")

            while self.executor.current_task is not None and not self.executor.exit_event.is_set():
                if self.executor.paused:
                    time.sleep(0.1)
                    continue

                check_alt_logic()

                current_drift = perform_mouse_jitter(current_drift)

                perform_random_key_press(random_key_list)

                long_sleep = random.choice([
                    random.uniform(3.05, 3.20), # ~ 3.0 / 3.3
                    random.uniform(4.25, 4.40), # ~ 4.2 / 4.5
                    random.uniform(5.45, 5.60)  # ~ 5.4 / 5.7
                ])
                
                if not smart_sleep(long_sleep):
                    break
                    
            self.log_debug("fidget action stopped")

        self.thread_pool_executor.submit(_fidget_worker)

track_point_color = {
    "r": (121, 255),  # Red range
    "g": (116, 255),  # Green range
    "b": (34, 211),  # Blue range
}

lower_white = np.array([244, 244, 244], dtype=np.uint8)
lower_white_none_inclusive = np.array([243, 243, 243], dtype=np.uint8)
upper_white = np.array([255, 255, 255], dtype=np.uint8)
black = np.array([0, 0, 0], dtype=np.uint8)


def isolate_white_text_to_black(cv_image):
    """
    Converts pixels in the near-white range (244-255) to black,
    and all others to white.
    Args:
        cv_image: Input image (NumPy array, BGR).
    Returns:
        Black and white image (NumPy array), where matches are black.
    """
    match_mask = cv2.inRange(cv_image, black, lower_white_none_inclusive)
    output_image = cv2.cvtColor(match_mask, cv2.COLOR_GRAY2BGR)

    return output_image


def color_filter(img, color):
    lower_bound, upper_bound = color_range_to_bound(color)
    mask = cv2.inRange(img, lower_bound, upper_bound)
    img_modified = img.copy()
    img_modified[mask == 0] = 0
    return img_modified


def invert_max_area_only(mat):
    # 转灰度并二值化
    gray = cv2.cvtColor(mat, cv2.COLOR_BGR2GRAY)
    _, thresh = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY)

    # 连通组件分析
    num_labels, labels, stats, centroids = cv2.connectedComponentsWithStats(thresh)

    # 找最大连通区域（排除背景）
    areas = stats[1:, 4]
    if len(areas) == 0:
        return None, None, 0
    # max_area = np.max(areas)
    max_idx = np.argmax(areas) + 1

    # 生成只包含最大区域的掩码
    max_region = (labels == max_idx).astype(np.uint8) * 255

    # 对这个区域做黑白反转，其他部分全部置为0
    inverted_region = 255 - max_region

    # 再计算反转后的最大白色区域（一般只有一块）
    num_labels2, labels2, stats2, centroids2 = cv2.connectedComponentsWithStats(inverted_region)
    areas2 = stats2[1:, 4]
    if len(areas2) == 0:
        return None, None, 0
    max_area2 = np.max(areas2)
    max_idx2 = np.argmax(areas2) + 1

    # 提取最终掩码
    final_mask = (labels2 == max_idx2).astype(np.uint8) * 255

    return inverted_region, final_mask, max_area2
