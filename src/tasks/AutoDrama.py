"""自动戏剧（不朽剧目）（2026-12-24 用户口述定案；同日导路定稿为一次性固定走法）。

流程：
    底部出现「前往」（阵容界面 / 挑战完成·进下一幕）或「再次挑战」（挑战完成·重打本幕）
    → 点击进入 → 等进图
    → 导路只执行一次：先按住 W 前进「前进秒」（默认 1.3），再按住 D 右转「右转秒」（默认 1.0）
      （用户定案：装置在出生点右前方，走完这一段即到装置旁；不跳跃、不循环、
        不用标记位置动态修正；两个时间都在面板上可调）
    → 屏幕右侧出现「F 操作」提示 → 按 F 交互 → 再按 Q（技能槽 1）
    → 之后原地战斗/等提示，技能槽按节奏释放；结算页再点「前往/再次挑战」→ 循环

输入通道：移动/技能全部走框架 send_key（PostMessage 后台消息，纯单键）。
技能槽沿用「自动扼守（新地图）」同款语义：技能1~4 自定义键位 + 释放频率 + 按几次，
技能1 默认 Q（= 用户要求的「按完 F 再按 Q」），可自行改成任意键。
"""
import os
import re
import time

import cv2
from qfluentwidgets import FluentIcon

from ok import Logger, TaskDisabledException
from src.tasks.DNAOneTimeTask import DNAOneTimeTask
from src.tasks.BaseCombatTask import BaseCombatTask

logger = Logger.get_logger(__name__)

SLOTS = 4
KEY_OPTIONS = ['不使用', 'Q', 'W', 'E', 'R', 'F', 'Space', '1', '2', '3', '4', 'Shift', 'Tab', 'Z']

# 「F 操作」交互提示（图3 实测与探险同款 HUD）：模板快检远快于 OCR，
# 按住方向键走路期间逐帧查，提示一出现立即松键，避免走过去。
# 模板 mod/explore/prompt_f.png 取自 1600x900 原图，
# 离线验证：图3 正样本 0.917 / 图2 负样本 0.03。
# 阈值取 0.80（正样本仍有余量）：进图场景特效多，压场景误报；
# 命中时会打出匹配分，再误判可直接从日志分辨是哪一路。
PROMPT_TEMPLATE_FILE = os.path.join(os.path.dirname(__file__), '..', '..',
                                    'mod', 'explore', 'prompt_f.png')
PROMPT_TMPL_THRESHOLD = 0.80

# 左上任务追踪文本区：in_team 模板在特效高峰会失准时的局内兜底判据
QUEST_TEXT_FRAC = (0.1250, 0.1333, 0.3250, 0.5000)      # 1600x900: (200,120)-(520,450)


class AutoDrama(DNAOneTimeTask, BaseCombatTask):

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.icon = FluentIcon.FLAG
        self.name = "自动戏剧"
        self.description = ("底部「前往/再次挑战」自动点击进入————由群内大佬<黎明>提供")
        self.group_name = "全自动"
        self.group_icon = FluentIcon.CAFE

        self.default_config['刷几幕'] = 0
        self.config_description['刷几幕'] = '最多进入几次挑战后停止（前往/再次挑战各计 1 次）；0 = 无限循环'
        self.default_config['前往超时秒'] = 30.0
        self.config_description['前往超时秒'] = '点击进入后等进图的最长秒数（超时只提示，不会中断任务）'
        self.default_config['进图延迟秒'] = 2.0
        self.config_description['进图延迟秒'] = '进入挑战后的等待秒数（角色落地需要时间）'
        self.default_config['前进秒'] = 1.3
        self.config_description['前进秒'] = '进图后按住 W 前进的秒数（只走一次）；0 = 不前进'
        self.default_config['右转秒'] = 1.0
        self.config_description['右转秒'] = '前进后按住 D 右转的秒数（只转一次，装置在右前方）；0 = 不右转'
        self.default_config['无提示超时秒'] = 90.0
        self.config_description['无提示超时秒'] = '进图后这么多秒仍未出现「F 操作」提示时告警（只提示，不中断）'
        for i in range(1, SLOTS + 1):
            self.default_config[f'技能{i}'] = 'Q' if i == 1 else '不使用'
            self.default_config[f'技能{i}.释放频率'] = 5.0
            self.default_config[f'技能{i}.按几次'] = 0
            self.config_description[f'技能{i}.释放频率'] = '交互后每几秒按一次（战斗期也按这个节奏放）'
            self.config_description[f'技能{i}.按几次'] = '0=一直循环按；N=每次挑战只按 N 次'
            self.config_type[f'技能{i}'] = {'type': 'drop_down', 'options': KEY_OPTIONS}

        # 运行态
        self.acts_started = 0           # 已点击进入挑战次数（前往/再次挑战各计 1）
        self._armed = False             # 技能是否已武装（F 交互后才开始按节奏放）
        self._pressed = [0] * SLOTS    # 本次挑战已按次数
        self._next_time = [0.0] * SLOTS
        self._route_done = False        # 本次挑战的一次性导路是否已执行
        self._in_mission_since = 0.0    # 本次挑战开始时刻（无提示超时告警基准）
        self._f_cooldown_until = 0.0    # 按完 F 后的冷却：机关生效前不重复按
        self._last_enter_check = 0.0
        self._last_hint = 0.0           # 「等待中」提示节流
        self._last_stall_warn = 0.0     # 「长时间没提示」告警节流
        self._prompt_template = None
        self._prompt_tmpl_failed = False
        self._enter_hit = None          # 缓存的进入按钮 (box, 按钮文字)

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
            logger.error("AutoDrama error", e)
            raise

    def init_all(self):
        """一次挑战开始（或任务启动）：技能配额/导路状态全部复位。"""
        self._armed = False
        self._pressed = [0] * SLOTS
        self._next_time = [0.0] * SLOTS
        self._route_done = False
        self._in_mission_since = 0.0
        self._f_cooldown_until = 0.0

    # ------------------------------------------------------------------
    # 技能槽（与自动扼守/驱离同款按键宏语义）
    # ------------------------------------------------------------------
    def _slot_configs(self):
        slots = []
        for i in range(1, SLOTS + 1):
            key = str(self.config.get(f'技能{i}', '不使用')).strip().lower()
            interval = float(self.config.get(f'技能{i}.释放频率', 5.0))
            count = int(self.config.get(f'技能{i}.按几次', 0))
            if key and key != '不使用':
                slots.append((key, max(0.0, interval), count))
        return slots

    def _fire_skill_slots(self, force=False):
        """按节奏释放技能槽；force=True 时无视节奏立即各按一次（F 交互后的 Q）。"""
        now = time.time()
        for i, (key, interval, count) in enumerate(self._slot_configs()):
            if count > 0 and self._pressed[i] >= count:
                continue
            if force or now >= self._next_time[i]:
                self.send_key(key)
                self._pressed[i] += 1
                if interval > 0:
                    self._next_time[i] = now + interval

    # ------------------------------------------------------------------
    # 进入按钮：「前往」（阵容界面/进下一幕）与「再次挑战」（重打本幕）
    # ------------------------------------------------------------------
    def _find_enter(self):
        """节流扫描底部进入按钮，命中返回 (Box, 文字)，否则 None。"""
        now = time.time()
        if now - self._last_enter_check < 0.5:
            return self._enter_hit
        self._last_enter_check = now
        self._enter_hit = None
        try:
            hits = self.ocr(box=self.screen_box('DRAMA_ENTER_AREA'),
                            match=re.compile('前往|再次挑战'), threshold=0.7)
        except Exception:
            hits = None
        if hits:
            box = hits[0] if isinstance(hits, list) else hits
            self._enter_hit = (box, (box.name or '').strip())
        return self._enter_hit

    def _click_enter(self, box, text):
        limit = int(self.config.get('刷几幕', 0))
        if limit > 0 and self.acts_started >= limit:
            self.soundBeep()
            self.log_info_notify(f'已刷满 {limit} 次挑战，任务结束')
            self.disable()
            raise TaskDisabledException
        self.log_info(f'底部出现「{text}」→ 点击进入第 {self.acts_started + 1} 次挑战')
        self._enter_hit = None         # 清缓存：同一帧的按钮不能连点两次
        self._last_enter_check = 0.0
        self.click_box(box, after_sleep=1.0)
        self.acts_started += 1
        self.init_all()
        timeout = float(self.config.get('前往超时秒', 30.0))
        if not self.wait_until(self.in_team, time_out=timeout):
            self.log_warning(f'点「{text}」后 {timeout:.0f} 秒仍未识别到局内界面，'
                             f'继续等待（请确认游戏窗口未最小化、比例为 16:9）')
            return
        delay = max(0.0, float(self.config.get('进图延迟秒', 2.0)))
        forward = float(self.config.get('前进秒', 1.3))
        turn = float(self.config.get('右转秒', 1.0))
        self.log_info(f'第 {self.acts_started} 次挑战已进图，{delay:.0f} 秒后导路一次'
                      f'（前进 {forward} 秒 → 右转 {turn} 秒，不跳跃不循环）')
        if delay > 0:
            self.sleep(delay)

    # ------------------------------------------------------------------
    # 「F 操作」提示判定（模板快检 + OCR 兜底）
    # ------------------------------------------------------------------
    def _prompt_visible_fast(self):
        """模板快检（单次毫秒级），按住方向键期间也用它逐帧查。"""
        if self._prompt_template is None and not self._prompt_tmpl_failed:
            try:
                self._prompt_template = cv2.imread(PROMPT_TEMPLATE_FILE, 0)
            except Exception as e:
                self.log_warning(f'交互提示模板加载失败：{e}')
            if self._prompt_template is None:
                self._prompt_tmpl_failed = True
                self.log_warning(f'交互提示模板缺失：{PROMPT_TEMPLATE_FILE}（退回纯 OCR 判定）')
        if self._prompt_template is None or self.frame is None:
            return False
        zone = self.screen_box('PROMPT_HUD_AREA')
        frame = self.frame
        crop = frame[zone.y:zone.y + zone.height, zone.x:zone.x + zone.width]
        if crop.size == 0:
            return False
        gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
        res = cv2.matchTemplate(gray, self._prompt_template, cv2.TM_CCOEFF_NORMED)
        score = float(res.max())
        if score >= PROMPT_TMPL_THRESHOLD:
            self.log_info(f'模板判定到交互提示（匹配分 {score:.2f}，阈值 {PROMPT_TMPL_THRESHOLD}）')
            return True
        return False

    def _prompt_visible_ocr(self):
        """OCR 兜底：固定 HUD 小区内的「操作」提示（模板失配时的第二判据）。

        16:01 实测误判根因：世界标记「操作装置」也含「操作」二字，落进 HUD 区就被
        当成交互提示 → 进图不导路、每 4 秒空按一次 F+Q。所以含「装置」的一律排除，
        且提示本体很短，超过 4 个字的文本不认。
        """
        try:
            hits = self.ocr(box=self.screen_box('PROMPT_HUD_AREA'),
                            match=re.compile('操作'), threshold=0.6)
        except Exception:
            return False
        for b in hits or []:
            name = (b.name or '').replace(' ', '')
            if '操作' in name and '装置' not in name and len(name) <= 4:
                self.log_info(f'OCR 判定到交互提示：「{name}」')
                return True
        return False

    # ------------------------------------------------------------------
    # 一次性导路：W 前进「前进秒」→ D 右转「右转秒」，只执行一次
    # ------------------------------------------------------------------
    def _walk_key(self, key, seconds):
        """按住 key 最多 seconds 秒，期间逐帧快检「F 操作」提示。

        提示一出现立即松键返回 True（探险 12:33 实测教训：按住方向键期间绝不跑
        OCR，单拍 10-200ms+ 角色照跑，提示出现时人已经走过去了）。
        """
        self.send_key_down(key)
        try:
            end = time.time() + seconds
            while time.time() < end:
                self.next_frame()
                if self._prompt_visible_fast():
                    return True
                self.sleep(0.03)
            self.next_frame()
            return self._prompt_visible_fast()
        finally:
            self.send_key_up(key)

    def _walk_once(self):
        """进图后的唯一一段导路：先 W 前进，再 D 右转（装置在右前方）；见到提示即返回 True。"""
        forward = max(0.0, float(self.config.get('前进秒', 1.3)))
        turn = max(0.0, float(self.config.get('右转秒', 1.0)))
        self.log_info(f'开始一次性导路：W 前进 {forward} 秒 → D 右转 {turn} 秒')
        if forward > 0 and self._walk_key('w', forward):
            return True
        if turn > 0 and self._walk_key('d', turn):
            return True
        self.log_info('导路完成，原地等「F 操作」提示')
        return False

    def _interact(self):
        """出现「F 操作」提示：按 F，再按技能槽（技能1 默认 Q）。"""
        interact_key = self.get_interact_key()
        self.log_info(f'出现「F 操作」提示 → 按 {interact_key} 交互，随后按技能槽')
        self.send_key(interact_key, down_time=0.1, after_sleep=0.8)
        now = time.time()
        self._next_time = [now] * SLOTS
        self._fire_skill_slots(force=True)
        self._armed = True
        # 机关生效前提示可能还挂着，3 秒内不重复按 F（否则会连按一串）
        self._f_cooldown_until = now + 3.0

    def _handle_in_mission(self):
        """局内单拍：冷却等待 → 提示判定 → 一次性导路（仅一次）→ 原地等提示。"""
        now = time.time()
        if self._in_mission_since == 0:
            self._in_mission_since = now   # 进图后开始计时（超时告警的基准）
        if now < self._f_cooldown_until:
            self.sleep(0.3)
            return
        if self._prompt_visible_fast() or self._prompt_visible_ocr():
            self._interact()
            return
        if not self._route_done:
            # 导路只走一次：走中见到提示就直接交互；没见到也不再重走
            self._route_done = True
            if self._walk_once():
                self._interact()
            return
        timeout = float(self.config.get('无提示超时秒', 90.0))
        since = time.time() - self._in_mission_since
        if since > timeout and time.time() - self._last_stall_warn > 30:
            self._last_stall_warn = time.time()
            self.log_warning(f'进图已 {since:.0f} 秒仍未出现「F 操作」提示（阈值 {timeout:.0f} 秒）：'
                             f'可能正在战斗/过场，或前进/右转时间不合适，'
                             f'可调整「前进秒」「右转秒」；画面异常请检查游戏窗口')

    # 局内兜底判据：in_team 模板在特效高峰会失准，用左上任务文本补判
    def _quest_text_visible(self):
        if self.frame is None:
            return False
        try:
            hits = self.ocr(box=self.box_of_screen(*QUEST_TEXT_FRAC, name='drama_quest_text'),
                            match=re.compile('试炼|机关'), threshold=0.7)
        except Exception:
            return False
        return bool(hits)

    # ------------------------------------------------------------------
    def do_run(self):
        self.init_all()
        self.log_info('自动戏剧已启动：请把游戏停在「不朽剧目」界面（阵容界面或挑战完成界面），'
                      '脚本会点底部「前往/再次挑战」进入，进图后按「前进秒→右转秒」导路一次并自动交互')
        while True:
            # 1) 底部进入按钮最高优先级（前往 / 再次挑战 同一区域）
            enter = self._find_enter()
            if enter:
                self._click_enter(*enter)
                self.sleep(0.3)
                continue

            # 2) 局内推进
            if self.in_team() or self._quest_text_visible():
                self._last_hint = time.time()
                if self._armed:
                    self._fire_skill_slots()   # 交互后的战斗期按节奏放技能
                self._handle_in_mission()
            else:
                # 既没有进入按钮也不在局内：多半在加载/过场，给一句可诊断的提示
                now = time.time()
                if now - self._last_hint > 15:
                    self._last_hint = now
                    self.log_info('等待中：未找到底部「前往/再次挑战」，也不在局内——'
                                  '请确认游戏停在剧目阵容界面或挑战完成界面，窗口不要最小化')
                self.sleep(0.5)

            self.sleep(0.1)
