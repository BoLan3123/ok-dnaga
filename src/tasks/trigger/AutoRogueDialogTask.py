import re
import time

from ok import TriggerTask, Logger
from src.tasks.BaseDNATask import BaseDNATask
from src.scene.DNAScene import DNAScene

logger = Logger.get_logger(__name__)

# 底部提示条里的字样：「Space（长按）跳过」「Space 继续」「跳过」
SKIP_HINT = re.compile(r"跳过|space", re.IGNORECASE)
# 旁白判据：至少 2 行、合计 20 个汉字（实测对话 6 行 / 75~90 字）
NARRATIVE_MIN_LINES = 2
NARRATIVE_MIN_CHARS = 20
CJK = re.compile(r"[\u4e00-\u9fa5]")


class AutoRogueDialogTask(BaseDNATask, TriggerTask):

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # 名称沿用类名 AutoRogueDialogTask（configs 配置文件按类名存储，不改类名避免配置丢失）
        self.name = "自动跳过对话"
        self.description = "自动跳过肉鸽对话，局内剧情对话自动长按跳过"
        self.scene: DNAScene | None = None
        self.template_shape = None
        # 一轮最多 2 次 OCR；触发间隔 0.3 秒，加快新对话出现后的反应
        self.trigger_interval = 0.3
        self._last_log_time = 0

    def run(self):
        # 剧情对话界面会隐藏 HUD（lv_text 消失，in_team 为 False），
        # 因此跳过判定放在最前、不依赖局内判定
        if self.frame is None:
            return
        if self.template_shape != self.frame.shape[:2]:
            self.init_box()
        if self.in_dialog():
            self._skip_current()
            return
        if self.scene.in_team(self.in_team_and_world):
            return
        rogue_dialogs = self.find_feature("rogue_dialog", box=self.rogue_dialog_box)
        rogue_gift = self.find_feature("rogue_gift", box=self.rogue_dialog_box)
        if len(rogue_dialogs) == 1 and len(rogue_gift) == 0:
            self.click_box(rogue_dialogs)

    def _skip_current(self, max_chained=20):
        """长按跳过；松手后立即复查，连续对话直接接上，不等下一轮触发。

        有些对话长按一次松手后下一屏还是对话，原实现要等 0.5 秒触发间隔
        + 一轮 OCR 才接上，体感"反应慢"；这里松手马上复查。
        """
        for _ in range(max_chained):  # 上限防呆：超长对话链单轮最多连跳 20 次
            self._log_skip()
            self.send_key("space", down_time=3.5)
            if not self.in_dialog():
                return

    def in_dialog(self) -> bool:
        """主判据用右侧旁白（提示条会淡出，旁白常驻），兜底再看底部提示条。"""
        lines = self.ocr(box=self.screen_box('DIALOG_NARRATIVE'))
        chars = sum(len(CJK.findall(line.name or '')) for line in lines)
        if len(lines) >= NARRATIVE_MIN_LINES and chars >= NARRATIVE_MIN_CHARS:
            self.log_debug(f'[跳过对话] 旁白 {len(lines)} 行 / {chars} 字')
            return True
        return bool(self.ocr(box=self.screen_box('DIALOG_SKIP_TEXT'), match=SKIP_HINT))

    def _log_skip(self):
        now = time.time()
        if now - self._last_log_time > 5:
            self._last_log_time = now
            self.log_info("[跳过对话] 识别到剧情对话，长按 Space 3.5 秒")

    def init_box(self):
        self.rogue_dialog_box = self.screen_box('ROGUE_DIALOG')
        self.template_shape = self.frame.shape[:2]
