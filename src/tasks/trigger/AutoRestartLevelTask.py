import re
import time

from ok import Logger, TriggerTask
from src.tasks.BaseDNATask import BaseDNATask

logger = Logger.get_logger(__name__)


class AutoRestartLevelTask(TriggerTask, BaseDNATask):
    """自动重开关卡：结算页自动点「再次进行」；关卡内卡死超时自动
    Esc → 放弃挑战 → 确定 重开；支持配置面板按钮手动立即重开。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = "自动重开关卡"
        self.description = ("结算页自动点「再次进行」；关卡内卡死超时自动放弃重开；"
                            "点下方「立即重开」按钮随时手动重开当前关卡")
        self.trigger_interval = 0.5
        self.default_config = {
            '超时秒': 600.0,
            '立即重开': '',
        }
        self.config_description = {
            '超时秒': '在关卡内（HUD 可见）持续超过该秒数视为卡死，自动放弃并重开；'
                      '0=不启用超时重开。想立即重开请点「立即重开」按钮',
        }
        self.config_type = {
            '立即重开': {
                'type': 'button',
                'buttons': [{'text': '立即重开 (Esc→放弃→确定→再次进行)',
                             'callback': self._request_manual_restart}],
            },
        }
        self._in_level_since = 0.0  # HUD 连续可见起始时间；0 = 不在局内
        self._last_result_click = 0.0
        self._manual_restart = False
        # 「确认选择」弹窗大范围搜索区（弹窗位置不固定：居中/偏右下都出现过）
        self._confirm_select_area = (300, 200, 1400, 750)

    def _request_manual_restart(self):
        """配置面板按钮回调（Qt 主线程）：只置标志，实际流程在任务线程执行。"""
        self._manual_restart = True
        self.log_info('[自动重开] 已请求手动重开，稍候执行 Esc → 放弃挑战 → 确定')

    # ---------- 界面判据（OCR 为主，弹窗位置不固定也能定位） ----------
    def _find_esc_menu(self):
        """局内 ESC 菜单：「放弃挑战」+「继续游戏」双文案同时命中（防单点幻读）。"""
        area = self.screen_box('ESC_MENU_AREA')
        giveup = self.ocr(box=area, match=re.compile("放弃挑战"), threshold=0.8)
        if not giveup:
            return None
        if not self.ocr(box=area, match=re.compile("继续游戏"), threshold=0.8):
            return None
        return giveup[0] if isinstance(giveup, list) else giveup

    def _find_confirm_ok(self):
        return self.ocr(box=self.screen_box('GIVEUP_CONFIRM_AREA'),
                        match=re.compile("确定"), threshold=0.8)

    def _find_confirm_select(self):
        """「确认选择」弹窗（放弃后回到配置页弹出）：标题+按钮双证据，
        返回「开始挑战」按钮框。弹窗位置不固定，用大范围 OCR 动态定位。"""
        area = self.screen_box('CONFIRM_SELECT_AREA')
        hit = self.ocr(box=area, match=re.compile("开始挑战"), threshold=0.8)
        if not hit:
            return None
        if not self.ocr(box=area, match=re.compile("确认选择"), threshold=0.8):
            return None
        return hit[0] if isinstance(hit, list) else hit

    def _find_result_again(self):
        """结算页「再次进行」：金圈模板优先，OCR 兜底（防 UI 改版）。"""
        if self.find_one('result_again_btn', threshold=0.65):
            return True, self.screen_box('RESULT_AGAIN_AREA')
        hit = self.ocr(box=self.screen_box('RESULT_AGAIN_AREA'),
                       match=re.compile("再次进行"), threshold=0.8)
        if hit:
            return True, hit[0] if isinstance(hit, list) else hit
        return False, None

    @staticmethod
    def _center(box):
        return box.x + box.width // 2, box.y + box.height // 2

    # ---------- 主循环 ----------
    def run(self):
        now = time.time()

        # 0) 手动重开（按钮触发）：任何界面立即执行放弃流程
        if self._manual_restart:
            self._manual_restart = False
            self.log_info('[自动重开] 手动触发：Esc → 放弃挑战 → 确定')
            self._do_giveup_and_restart()
            return

        # 0.5) 「确认选择」弹窗（放弃后回到配置页弹出）→ 点「开始挑战」
        btn = self._find_confirm_select()
        if btn:
            self._in_level_since = 0.0
            if now - self._last_result_click >= 3:
                self._last_result_click = now
                self.click_box(btn, after_sleep=0.5)
                self.log_info('[自动重开] 「确认选择」弹窗点「开始挑战」')
            return

        # 1) 结算页 → 自动点「再次进行」（最高优先级：打完/失败都直接重开）
        found, target = self._find_result_again()
        if found:
            self._in_level_since = 0.0
            if now - self._last_result_click >= 3:
                self._last_result_click = now
                if not isinstance(target, bool) and target is not None:
                    self.click_box(target, after_sleep=0.5)
                    self.log_info('[自动重开] 结算页点「再次进行」，重开关卡')
                else:
                    x, y = self._center(self.screen_box('RESULT_AGAIN_AREA'))
                    self.click(x=x, y=y, after_sleep=0.5)
                    self.log_info('[自动重开] 结算页（模板命中）点「再次进行」，重开关卡')
            return

        # 2) 局内卡死超时 → Esc → 放弃挑战 → 确定
        in_level = self.in_team()
        timeout_sec = float(self.config.get('超时秒', 600.0))
        if not in_level:
            self._in_level_since = 0.0
            return
        if self._in_level_since == 0.0:
            self._in_level_since = now
            return
        if timeout_sec <= 0 or now - self._in_level_since < timeout_sec:
            return

        self.log_info(f'[自动重开] 在关卡内已持续 {timeout_sec:.0f} 秒，判定卡死，'
                      f'开始重开：Esc → 放弃挑战 → 确定')
        self._do_giveup_and_restart()

    def _do_giveup_and_restart(self, time_out=30):
        """Esc → 点放弃挑战（点到菜单关）→ 点确定（点到弹窗关）。结算页交给下一轮。"""
        deadline = time.time() + time_out

        # 打开 ESC 菜单
        menu_open = False
        while time.time() < deadline:
            giveup = self._find_esc_menu()
            if giveup:
                menu_open = True
                break
            self.send_key("esc")
            self.next_frame()
            self.sleep(0.8)
        if not menu_open:
            self.log_error('[自动重开] 未能打开 ESC 菜单（当前界面可能没有放弃挑战入口），下轮重试')
            self._in_level_since = 0.0
            return

        # 点「放弃挑战」直到菜单关闭
        while time.time() < deadline:
            giveup = self._find_esc_menu()
            if not giveup:
                break
            self.click_box(giveup, after_sleep=0.5)
            self.next_frame()
            self.sleep(0.5)
        self.sleep(0.8)

        # 二次确认弹窗 → 点「确定」直到弹窗消失
        while time.time() < deadline:
            ok = self._find_confirm_ok()
            if not ok:
                break
            self.click_box(ok[0] if isinstance(ok, list) else ok, after_sleep=0.5)
            self.next_frame()
            self.sleep(0.5)

        self._in_level_since = 0.0
        self.log_info('[自动重开] 已放弃当前挑战，等待结算页出现后自动点「再次进行」')
