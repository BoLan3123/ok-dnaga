"""灾厄自动下一关（实时触发）（2026-12-24 用户定案）。

开启后持续盯「行动抉择」轮次结算弹窗：灾厄打完当前轮次弹出
「撤离 / 继续挑战」时，自动点「继续挑战」进入下一轮（= 自动再次进行）。

判据双保险：
    1. 底部按钮条 OCR 命中「继续挑战」（区域 WAVE_SETTLE_AREA 与扼守/探险共用，
       上边界 602 已避开「选择撤离则直接结算当前奖励」提示行，不会误点「撤离」）
    2. 顶部标题区 OCR 命中「行动抉择」——只在弹窗真的出现时才会点，
       避免局内其它界面出现同名字样被误点
"""
import re
import time

from ok import TriggerTask, Logger
from src.tasks.BaseDNATask import BaseDNATask

logger = Logger.get_logger(__name__)

# 弹窗顶部标题「行动抉择」（用户截图实测约 (758,42)-(852,67) @1600x900，给足余量）
TITLE_FRAC = (0.40, 0.02, 0.65, 0.10)

CONTINUE_PATTERN = re.compile('继续挑战')
TITLE_PATTERN = re.compile('行动抉择')


class AutoCalamityNextTask(BaseDNATask, TriggerTask):

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = "灾厄自动下一关"
        self.description = "灾厄打完当前轮次，自动再次进行：识别到「继续挑战」自动点击—————由群内大佬<黎明>提供"
        self.trigger_interval = 0.5   # 每 0.5 秒扫一次弹窗
        self._last_click = 0.0        # 点击节流：等画面切换，避免同一弹窗连点

    def run(self):
        if self.frame is None:
            return
        now = time.time()
        if now - self._last_click < 1.5:
            return
        hits = self.ocr(box=self.screen_box('WAVE_SETTLE_AREA'),
                        match=CONTINUE_PATTERN, threshold=0.7)
        if not hits:
            return
        # 二次确认：必须是「行动抉择」弹窗，才允许点
        if not self.ocr(box=self.box_of_screen(*TITLE_FRAC, name='calamity_dialog_title'),
                        match=TITLE_PATTERN, threshold=0.6):
            return
        box = hits[0] if isinstance(hits, list) else hits
        self.log_info('[灾厄] 当前轮次已打完，识别到「继续挑战」→ 自动点击进入下一轮')
        self.click_box(box, after_sleep=0.5)
        self._last_click = time.time()
