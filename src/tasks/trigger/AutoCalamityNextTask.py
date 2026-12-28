"""灾厄自动下一关（实时触发）（2026-12-24 用户定案）。

开启后持续盯「行动抉择」轮次结算弹窗：灾厄打完当前轮次弹出
「撤离 / 继续挑战」时，自动点「继续挑战」进入下一轮（= 自动再次进行）。

判据双保险：
    1. 底部按钮行 OCR 命中「继续挑战」
    2. 必须确认这是轮次结算弹窗，两种形态任一命中即可：
       单人弹窗：顶部标题「行动抉择」
       组队弹窗：顶部没有「行动抉择」，只有轮次数字 +「若未做选择，倒计时结束后
                 将自动撤离」；此时退化为结构性判据——「撤离」与「继续挑战」
                 按钮成对出现在同一行。

2026-12-28 组队 bug 修复：组队弹窗整体下移，实测「继续挑战」文字在
x1011-1118 / y662-684 @1600x900，而原先共用的 WAVE_SETTLE_AREA 下边界是 665，
文字被裁掉 95%，组队时 OCR 永远识别不到；同时顶部也没有「行动抉择」标题，
二次确认必然失败。故改为本任务自己的比例框，纵向覆盖两种布局。
"""
import re
import time

from ok import TriggerTask, Logger
from src.tasks.BaseDNATask import BaseDNATask

logger = Logger.get_logger(__name__)

# 结算弹窗顶部标题区（两种形态一起覆盖）：
#   单人「行动抉择」实测 (758,42)-(852,67) @1600x900
#   组队「若未做选择，倒计时结束后将自动撤离」实测 x657-943 / y130-146
HEADER_FRAC = (0.33, 0.03, 0.68, 0.19)

# 按钮行搜索框：「撤离」在左、「继续挑战」在右。
# 单人按钮行 y≈629；组队弹窗整体下移，「继续挑战」文字实测 x1011-1118 / y662-684。
# 纵向 558-720 把两种布局的文字都完整框住（上方的「选择撤离则直接结算当前奖励」
# 提示行不含「继续挑战」字样，框进来不会误命中）。
BTN_FRAC = (0.15, 0.62, 0.85, 0.80)
# 仅按钮行本体的窄框（组队布局 y648-711）：用于「撤离」成对判定，
# 避开上方提示行的「撤离」字样，避免二次确认形同虚设。
BTN_ROW_FRAC = (0.15, 0.715, 0.85, 0.80)

CONTINUE_PATTERN = re.compile('继续挑战')
LEAVE_PATTERN = re.compile('撤离')
HEADER_PATTERN = re.compile('行动抉择|自动撤离')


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
        hits = self.ocr(box=self.box_of_screen(*BTN_FRAC, name='calamity_settle_btn'),
                        match=CONTINUE_PATTERN, threshold=0.7)
        if not hits:
            return
        # 二次确认：必须是轮次结算弹窗，才允许点
        if not self._confirm_settle_dialog():
            return
        box = hits[0] if isinstance(hits, list) else hits
        self.log_info('[灾厄] 当前轮次已打完，识别到「继续挑战」→ 自动点击进入下一轮')
        self.click_box(box, after_sleep=0.5)
        self._last_click = time.time()

    def _confirm_settle_dialog(self):
        """确认当前画面确实是轮次结算弹窗，避免局内同名字样被误点。

        单人：顶部有「行动抉择」；
        组队：顶部无该标题，改用「撤离 / 继续挑战」成对出现判定。
        """
        if self.ocr(box=self.box_of_screen(*HEADER_FRAC, name='calamity_dialog_title'),
                    match=HEADER_PATTERN, threshold=0.6):
            return True
        if self.ocr(box=self.box_of_screen(*BTN_ROW_FRAC, name='calamity_settle_row'),
                    match=LEAVE_PATTERN, threshold=0.7):
            self.log_info('[灾厄] 组队结算弹窗：无「行动抉择」标题，按「撤离/继续挑战」成对判定')
            return True
        return False
