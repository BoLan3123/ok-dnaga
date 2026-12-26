from qfluentwidgets import FluentIcon
import ctypes
import cv2
import json
import numpy as np
import os
import re
import time

from ok import Logger, TaskDisabledException
from ok.task.exceptions import WaitFailedException
from src.tasks.DNAOneTimeTask import DNAOneTimeTask
from src.tasks.BaseCombatTask import BaseCombatTask
from src.tasks.CommissionsTask import CommissionsTask, Mission

logger = Logger.get_logger(__name__)

KEY_OPTIONS = ['不使用', 'Q', 'W', 'E', 'R', 'F', 'Space', '1', '2', '3', '4', 'Shift', 'Tab']
SLOTS = 4  # 技能槽数量，与自动驱离一致
MAX_MOVE_FAILURES = 3       # （已废弃，16:12 用户定案删除 3 次停任务保险）保留常量仅日志参考
LETTER_PHASE_TIMEOUT = 12   # 点「选择密函」后等待轮盘打开的最长时间
SETTLE_WAIT_SECONDS = 14    # 放弃后等待失败结算页出现并处理的最长时间（页面约 10 秒自动退出）
# 2026-12-25 用户定案：删除全部 F 交互提示/「快速破解」检测与旧标记导航设施；
# 走位 + F 交互 + 解谜全过程由录制器完整录入路线，回放即按录制的时序还原动作。

# 小地图识别（2026-12-08 方案：用户指定）——圆内灰度模板匹配
# 模板由用户实测截图构建（mod/explore/），交叉验证：自匹配 0.62-0.65，
# 交叉图 0.30-0.33，无关场景（实时帧验证）0.35-0.37 → 阈值 0.5
MAP_MATCH_THRESHOLD = 0.6
MAP_DETECT_WAIT = 8         # 小地图识别最长等待秒数

# ------------------------------------------------------------------
# 地图档案（2026-12-25 重构）：任务侧与个人录制器共用 mod/endless_routes/map_profiles.json，
# 建立「地图名 -> 小地图模板 -> 专属路线文件」唯一映射，保证平地/高台动作互不混淆；
# 新增地图 = 加一条 profile + 放模板 + 录对应路线，无需再改调度代码。
# enabled=false 的地图不参与识别（当前探险高台待用户提供模板与新录制）。
# ------------------------------------------------------------------
WORKING_ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), '..', '..'))
MAP_PROFILES_FILE = os.path.join(WORKING_ROOT, 'mod', 'endless_routes', 'map_profiles.json')
MAP_TEMPLATE_DIR = os.path.join(WORKING_ROOT, 'mod', 'explore')
DEFAULT_MAP_PROFILES = {
    '探险平地': {'template': 'minimap_pingdi.png', 'route': '探险平地.json', 'enabled': True},
    '探险平地暗': {'template': 'minimap_pingdi_dark.png', 'route': '探险平地暗.json', 'enabled': True},
    '探险高台': {'template': 'minimap_gaotai_explore.png', 'route': '探险高台.json', 'enabled': False},
}


def load_map_profiles():
    """读取地图档案，返回 {地图名: {template, route, enabled, template_path, route_path}}。"""
    def _normalize(data):
        route_dir = os.path.join(WORKING_ROOT, str(data.get('route_dir', 'mod/endless_routes')))
        tpl_dir = os.path.join(WORKING_ROOT, str(data.get('template_dir', 'mod/explore')))
        out = {}
        for name, p in (data.get('profiles') or {}).items():
            if not isinstance(p, dict):
                continue
            item = dict(p)
            item.setdefault('enabled', True)
            item['template_path'] = os.path.join(tpl_dir, str(item.get('template', '')))
            item['route_path'] = os.path.join(route_dir, str(item.get('route', f'{name}.json')))
            out[name] = item
        return out

    try:
        with open(MAP_PROFILES_FILE, encoding='utf-8') as f:
            data = json.load(f)
        profiles = _normalize(data)
        if not profiles:
            raise ValueError('profiles 为空')
        return profiles
    except Exception as e:
        logger.warning(f'[地图档案] 读取失败，使用内置兜底：{e}')
        return _normalize({'profiles': DEFAULT_MAP_PROFILES})


MAP_PROFILES = load_map_profiles()
# 兼容常量：只在模块加载时求值，运行时一律以 MAP_PROFILES 为准
MAP_TEMPLATE_FILES = {n: p['template_path'] for n, p in MAP_PROFILES.items() if p.get('enabled')}
FLAT_MAPS = {n for n, p in MAP_PROFILES.items() if p.get('enabled')}

class NavigationError(Exception):
    """局内导航失败（小地图识别失败 / 操作装置标记丢失 / 卡住 / 超时）"""
    pass

class AutoEndlessExploration(DNAOneTimeTask, CommissionsTask, BaseCombatTask):
    """自动无尽探险（巧手版·小地图识别+标记导航）：
    详情页点「选择密函」-> 轮盘直接点「确认选择」-> 进关
    -> 小地图（左上角圆盘）模板匹配识别图型（2026-12-25 重构：按 map_profiles.json
       的 enabled 档案识别；未启用/未知图/识别失败一律放弃重开）
    -> 按识别出的地图键查档案，只回放该地图专属录制路线（回放前校验路线 map 字段，
       杜绝平地/高台动作互串；路线已完整包含走位、F 交互与解谜全过程）
    -> 按键宏技能槽战斗 -> 结算/继续挑战计数 -> 「再次进行」重开。

    与自动扼守同款配置语义：「每局轮次」= 每局打多少轮后撤离重开（每轮=一波次+轮次结算屏，
    刷满点撤离→再次进行→开下一局，0=一直继续挑战不撤离）；「刷几局」= 刷满 N 局自动
    停止任务（结算页点再次进行时计 1 局，失败局也计，0=无限）；技能键/释放延迟/按几次均可配，
    按几次的累计单位是"局"（同一局多轮次共享次数，新局归零，22:00 用户定案）。
    失败/超时走 放弃 -> 失败结算页主动点「再次进行」（或 R 热键）重开。
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.icon = FluentIcon.FLAG
        self.name = "自动无尽探险"
        self.group_name = "全自动"
        self.group_icon = FluentIcon.CAFE

        self.setup_commission_config()
        keys_to_remove = ["轮次"]
        for key in keys_to_remove:
            self.default_config.pop(key, None)

        # 「刷几次」更名「每局轮次」+ 新增「刷几局」（2026-12-17 用户定案：与自动扼守同名同义）。
        # 旧值迁移：__init__ 时框架还没注入 self.config，直接读保存的 JSON 把旧「刷几次」
        # 搬进「每局轮次」默认值；旧键不在 default_config 里，框架 load_config 水合时
        # （verify_config 只认 default_config 的键）会自动丢弃，面板不会残留幽灵选项。
        self.default_config.pop('刷几次', None)
        self.config_description.pop('刷几次', None)
        migrated = None
        try:
            path = os.path.join('configs', f'{type(self).__name__}.json')
            if os.path.isfile(path):
                with open(path, encoding='utf-8') as f:
                    saved = json.load(f)
                v = saved.get('刷几次')
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    migrated = int(v)
        except Exception as e:
            logger.warning(f'旧「刷几次」迁移读取失败（用默认值）：{e}')
        self.default_config['每局轮次'] = migrated if migrated is not None else 15
        self.config_description['每局轮次'] = '每局打多少轮后点撤离重开（每轮=一波次+轮次结算屏）；0 = 一直继续挑战不撤离'
        self.default_config['刷几局'] = 0
        self.config_description['刷几局'] = '刷多少局后停止；0 = 无限循环刷'
        self.default_config['进关延迟秒'] = 2.0
        self.config_description['进关延迟秒'] = '进入关卡后先等几秒再开始走位（角色落地需要时间）'
        self.default_config['技能延迟秒'] = 1.0
        self.config_description['技能延迟秒'] = '路线回放（含 F 交互与解谜）结束后先等几秒再开始放技能'
        # 12-25 用户定案：移除「复位角色」「回放压缩空隙秒」「回放输入方式」面板选项——
        # 回放固定完全按录制时序 + 固定后台消息通道（见 _play_recorded_route）
        for i in range(1, SLOTS + 1):
            self.default_config[f'技能{i}'] = 'Q' if i == 1 else '不使用'
            self.default_config[f'技能{i}.释放频率'] = 5.0
            self.default_config[f'技能{i}.按几次'] = 0
            self.config_description[f'技能{i}.释放频率'] = '每几秒按一次'
            self.config_description[f'技能{i}.按几次'] = '0=一直循环按；N=本局只按 N 次'
            self.config_type[f'技能{i}'] = {
                'type': 'drop_down',
                'options': KEY_OPTIONS,
            }

        self.action_timeout = 20

        # 运行态
        self.completed = 0            # 本局已完成轮数（结算页/继续挑战均计 1）
        self.completed_levels = 0     # 已完成局数（结算页点「再次进行」计 1，同扼守「刷几局」）
        self._result_counted = False  # 当前结算页是否已处理（计数只做一次）
        self._result_done_at = 0.0    # 最近一次点击时刻（≥2.5 秒后页面仍在则重试）
        self._result_retry = 0        # 「再次进行」点击未生效的重试次数（上限 6）
        self._skip_count_next = False  # 下一个结算页是失败结算（放弃重开），不计数
        self._moved_this_level = False  # 本局是否已执行导航+解锁阶段
        self._level_start_time = 0.0    # 本局开始时间（用于超时重开）
        self._skills_ready_time = 0.0   # 解锁后到点的时刻，到点才开始放技能
        self._move_failures = 0         # 连续导航失败次数
        self._letter_phase_until = 0.0  # 已点「选择密函」，等待轮盘出现的截止时刻；0=不在该阶段
        self._roulette_guard_until = 0.0  # 「继续挑战」后轮盘淡入保护窗截止时刻：期间共享流程不得抢方向盘
        self._last_guard_space = 0.0    # 保护窗内上次盲按 Space 的时刻
        self._wave_done_at = 0.0        # 上次点「继续挑战」的时刻（2 秒内跳过轮次结算识别）
        self._continue_next = False     # 本轮来自「继续挑战」：原地接战，不走位不解谜
        self._cycle_ending = False      # 已点撤离收尾本循环：重开成功后把计数归零进入下一循环
        self._map_templates = None      # 小地图识别模板缓存 {地图名: 灰度图}
        self._pressed = [0] * SLOTS
        self._next_time = [0.0] * SLOTS

    # ------------------------------------------------------------------
    # 主循环（骨架与自动驱离一致）
    # ------------------------------------------------------------------
    def run(self):
        DNAOneTimeTask.run(self)
        self.move_mouse_to_safe_position(save_current_pos=False)
        self.set_check_monthly_card()
        try:
            return self.do_run()
        except TaskDisabledException:
            raise  # 用户点了结束：必须放行给框架，吞掉会导致任务脱离框架管控无法停止
        except Exception as e:
            logger.error("AutoEndlessExploration error", e)
            raise

    # 主循环空闲提示（子类可覆写，如自动调停）
    WAIT_HINT = ("等待任务界面中：请把游戏停在探险任务详情页，"
                 "脚本会自动点「选择密函」进关；"
                 "游戏窗口请保持 16:9 比例（如 1600x900）且不要最小化")

    def do_run(self):
        # 12-25：原 self._debug_clear() 已随调试帧设施一并删除
        self.init_all()
        # 技能「按几次」累计单位=局（22:00 用户定案修正）：init_all（新局入口）归零，
        # 任务启动时这里也清一次；_cycle_ending 同理为新任务起点
        self._pressed = [0] * SLOTS
        self._cycle_ending = False
        self.completed_levels = 0  # 「刷几局」按每次启动重新计（防上次停止后残留导致立即误停）
        self.load_char()
        last_hint = 0
        while True:
            if self.in_team():
                self._result_counted = False
                self._result_retry = 0
                if not self._moved_this_level:
                    self._moved_this_level = True
                    self._level_start_time = time.time()
                    self._reset_slot_state()
                    self._run_movement_phase()
                else:
                    self._handle_combat_phase()
            else:
                handled = False
                # 委托已更新弹窗最优先（12-23 17:00 驱离 OCR 全文实证，弹窗
                # 会拦截「再次进行」；12-24 调停卡死另查为点击未生效，见下）
                if self._handle_commission_updated_dialog():
                    self.sleep(0.2)
                    continue
                # 轮盘保护窗期间也必须盯结算页重试（12-24 用户实证：调停 23:25
                # 「再次进行」单击未被响应，保护窗 18 秒吞掉验证窗口，结算页
                # 自动退出倒计时一到游戏自己把关卡退了 → 干等数分钟）
                # 00:15 实证新增：R 热键重开后 _result_counted=True，保护窗内
                # _handle_settlement 对「再次进行」miss 也返回 True，把轮盘确认
                # 整个挡在窗外——轮盘弹出干等 18 秒才被点（用户复报"又卡了
                # 10 秒"）。故窗内先做 OCR 证据轮盘确认（纯识别不盲按，20:42
                # 教训只拦共享流程、不拦轮盘本身），确认不到再走结算重试
                if time.time() < self._roulette_guard_until:
                    if self.try_confirm_letter_wheel():
                        self._letter_phase_until = 0
                        self.sleep(0.1)
                        continue
                    if self._handle_settlement():
                        self.sleep(0.2)
                        continue
                # 顺序：密函轮盘优先（20:01 实测：点完继续挑战后 2 秒防抖期返回 True
                # 把 letter_flow 挡在后面，轮盘弹出了没人点，白卡 2-3 秒——
                # 轮盘识别放最前，且轮盘屏不会误触发 wave/settlement 判据）
                if self._handle_letter_flow():
                    handled = True
                elif self._handle_wave_settlement():
                    handled = True
                elif self._handle_settlement():
                    handled = True
                # 只有我们的处理器都没认领画面时才走共享界面处理
                # （13:04 实测教训：轮盘淡入期 OCR 瞬时 miss 时共享 choose_letter
                #   抢方向盘，wait_until 超时 20 秒后抛 WaitFailedException 崩任务）
                if handled:
                    self.sleep(0.1)
                    continue

            if not self.in_team():
                # 轮盘保护窗硬拦截（13:40 实证：保护窗曾在别处被绕过，共享
                # choose_letter 白等 29 秒——现在在共享调用点直接拦截，期间
                # 共享流程完全不跑）。12-25 20:52 用户反馈：窗内盲按 Space
                # 在轮盘未弹出时落在局内角色身上=原地跳；且后台通道 Space
                # 对轮盘实测无效（20:42 实证），故只保留拦截、不再按键
                if time.time() < self._roulette_guard_until:
                    self.sleep(0.2)
                    continue
                try:
                    _status = self.handle_mission_interface(stop_func=self.stop_func)
                except TaskDisabledException:
                    raise  # 停止信号放行
                except WaitFailedException as e:
                    # 共享流程内部等待超时（如 choose_letter 选格）：跳过本轮，绝不崩任务
                    self.log_info(f'共享界面处理等待超时，跳过本轮：{e}')
                    self.sleep(0.5)
                    continue
                if _status == Mission.START:
                    self.wait_until(self.in_team, time_out=30)
                    if self._continue_next:
                        # 继续挑战后的新轮：手册弹窗确认完原地开怪，不重新走位
                        # （21:16 日志实证：轮次 2 起局内无装置，走位全是无效动作）
                        self._start_next_wave_in_place()
                    else:
                        self.init_all()
                elif _status == Mission.STOP:
                    # stop_func（已完成轮数 ≥ 每局轮次）在行动抉择屏触发：点撤离收尾本局，
                    # 委托完成界面随后点「再次进行」开下一循环，永不自停（21:42 用户定案）
                    self.quit_mission()
                    self._cycle_ending = True
                    self._skip_count_next = True
                elif _status == Mission.CONTINUE:
                    # 共享流程点「继续挑战」= 完成一轮（轮次结算 OCR 漏识别时的兜底计数）
                    self.completed += 1
                    self._log_progress()
                    if self._continue_next:
                        self._start_next_wave_in_place()
                    else:
                        self.init_all()  # 新一轮：重新导航
                else:
                    now = time.time()
                    if now - last_hint > 20:
                        self.log_info(self.WAIT_HINT)
                        last_hint = now

            self.sleep(0.1)

    def stop_func(self):
        """行动抉择弹窗出现时判断：刷满即撤离。"""
        limit = int(self.config.get('每局轮次', 0))
        return limit > 0 and self.completed >= limit

    def init_all(self):
        # 新一局开始（再次进行/选择密函/放弃重开）：技能「按几次」归零——
        # 累计单位是"局"（21:42 用户定案修正：同一局的多个轮次共享次数，
        # 新局重新走流程解密后重新放技能；轮次之间（继续挑战）不归零）
        self._pressed = [0] * SLOTS
        self._moved_this_level = False
        self._continue_next = False
        self._level_start_time = 0.0
        self._skills_ready_time = 0.0
        self._reset_slot_state()

    def _reset_slot_state(self):
        # 只重置释放计时；_pressed 的归零点在 init_all()（累计单位=局：新局归零、
        # 局内轮次「继续挑战」不归零，22:00 用户定案），任务启动时 do_run 开头也清一次
        self._next_time = [0.0] * SLOTS

    def _log_progress(self):
        limit = int(self.config.get('每局轮次', 0))
        if limit > 0:
            self.log_info(f'本局完成：已完成 {self.completed}/{limit} 次')
        else:
            self.log_info(f'本局完成：已完成 {self.completed} 次（无限刷模式）')

    # ------------------------------------------------------------------
    # 无尽模式轮次结算屏（2026-12-08 20:42 用户定案）：
    # 每轮打完出现「当前获得/下一轮次」面板，底部左「撤离」右「继续挑战」，
    # 顶部「自动轮次中 (N/99)」倒计时自动继续。每轮在此计数；
    # 没刷满点「继续挑战」，刷满点「撤离」= 任务完成。
    # ------------------------------------------------------------------
    def _handle_wave_settlement(self):
        # 判据：按钮行同时出现「撤离」+「继续挑战」（双证据防误判其他弹窗）
        # 刚点过「继续挑战」的 2 秒内结算屏可能残留 → 直接跳过，防重复计数/重复点击
        if time.time() - self._wave_done_at < 2:
            return True
        # 12-25 23:58 用户定案结算提速：原「撤离」「继续挑战」各扫一次（2 次
        # OCR ~0.7s）合并为单次正则双证据（~0.35s，检测拍省一半）。子串匹配
        # name（OCR 结果自带识别文本）；条带上边界 602 已避开「选择撤离…」
        # 提示行，「撤离」「继续挑战」只可能来自按钮，双证据判据不变。
        zone = self.screen_box('WAVE_SETTLE_AREA')
        hits = self.ocr(box=zone, match=re.compile('撤离|继续挑战'), threshold=0.6)
        if not hits:
            return False
        if not isinstance(hits, list):
            hits = [hits]
        pairs = list(zip((b.name or '' for b in hits), hits))
        leave_boxes = [b for n, b in pairs if '撤离' in n]
        cont_boxes = [b for n, b in pairs if '继续挑战' in n]
        if not leave_boxes or not cont_boxes:
            return False
        if self._skip_count_next:
            self._skip_count_next = False
            self.log_info('轮次结算：本局曾放弃/失败，不计次数')
        else:
            self.completed += 1
            self._log_progress()
        limit = int(self.config.get('每局轮次', 0))
        if 0 < limit <= self.completed:
            # 用户定案（21:42）：刷满点「撤离」收尾本局，委托完成界面点「再次进行」
            # 自动开下一局
            self.log_info(f'已刷满 {limit} 轮，轮次结算 -> 点「撤离」，随后再次进行开下一局')
            self.click_box(leave_boxes[0], after_sleep=0.3)
            self._wave_done_at = time.time()  # 2 秒防抖：撤离后结算屏残留防重复计数/重复点击
            self._cycle_ending = True
            self._skip_count_next = True
            return True
        self.log_info('轮次结算 -> 点「继续挑战」进下一轮（原地接战，不再走位）')
        self.click_box(cont_boxes[0], after_sleep=0.3)
        self._start_next_wave_in_place()
        return True

    def _expect_roulette(self, seconds=18):
        """标记「即将弹出密函轮盘」保护窗（13:04/13:15/13:40 三度实证）：
        继续挑战/再次进行之后游戏可能弹「选择密函」轮盘，淡入期 OCR 可能瞬时 miss，
        共享 choose_letter 会抢方向盘并 wait_until 超时崩任务/白等 30 秒。
        保护窗内共享流程不得接手（do_run 调用点硬拦截+本函数兜底双保险），
        每 ~1.5 秒盲按 Space 兜底确认（轮盘官方热键）。"""
        self._roulette_guard_until = time.time() + seconds
        self._last_guard_space = 0.0
        self.log_info(f'轮盘保护窗已设置 {seconds} 秒')

    def _start_next_wave_in_place(self):
        """「继续挑战」后的新一轮：角色原地接战（2026-12-08 21:07 用户实测修复）。

        点「继续挑战」后游戏在原地直接开下一轮怪，不走位、不识别地图——
        不能调 init_all()（那会把 _moved_this_level 重置为 False 触发重新走位，
        21:05 日志实证）。        只重置：技能槽计数、技能延迟计时、本局超时计时。
        """
        self._wave_done_at = time.time()  # 2 秒内跳过轮次结算识别，防残留屏重复计数
        self._continue_next = True      # 标记本轮来自继续挑战：手册确认后原地接战不走位
        self._moved_this_level = True   # 跳过地图识别+走位阶段，直接进战斗
        self._level_start_time = time.time()
        self._expect_roulette()  # 继续挑战后弹「选择密函」轮盘，防共享 choose_letter 抢方向盘
        delay = max(0.0, float(self.config.get('技能延迟秒', 1.0)))
        self._skills_ready_time = time.time() + delay
        self._reset_slot_state()

    # ------------------------------------------------------------------
    # 结算页处理（宽区 OCR「再次进行」+ 点击重开）
    # ------------------------------------------------------------------
    def _handle_settlement(self):
        """结算页处理：OCR「再次进行」/「退出委托」+ R 热键兜底，带点击生效验证。

        12-24 用户实证（调停 23:25 第 6 局）：「再次进行」单击可能不被游戏
        响应，画面停在结算页；而轮盘保护窗 18 秒把验证窗口整个吞掉，结算页
        自动退出倒计时一到游戏自己把关卡退了 → 脚本干等数分钟。改为：
        - 页面还在就持续重试（距上次点击 ≥2.5 秒，最多 6 次）
        - 计数/局数/轮盘预期/走位复位只在首次命中执行，重试绝不重复
        - 页面消失（点击生效或游戏超时自行退出）→ 清状态返回 False
        """
        zone = self.screen_box('RESULT_BTN_STRIP')
        now = time.time()
        hit = self.ocr(box=zone, match=re.compile("再次进行"), threshold=0.6)
        if not hit and not self._result_counted:
            # 「再次进行」miss：确认是结算页（有「退出委托」）且确认弹窗不在 → 按 R
            if self.ocr(box=zone, match=re.compile("退出委托"), threshold=0.6) and \
                    not self.ocr(box=self.screen_box('GIVEUP_CONFIRM_AREA'),
                                 match=re.compile("确定"), threshold=0.6):
                self._result_counted = True
                self._result_done_at = now
                self._result_retry = 0
                self._count_result()
                self.log_info('结算页检测到「退出委托」，按 R 热键重开')
                self.send_key('r')
                self.init_all()
                self._expect_roulette()  # R 重开同样弹密函轮盘
                self._end_cycle_if_flagged()
                self._count_level_end('结算 -> R 热键')
                return True
            return False
        if not hit:
            # 已点过但「再次进行」OCR miss：识别抖动，不动作等下拍
            return True
        if self._result_counted:
            if now - self._result_done_at < 2.5:
                return True   # 刚点过：残留期不刷点
            self._result_retry += 1
            if self._result_retry > 6:
                if now - getattr(self, '_result_giveup_logged', 0.0) > 20:
                    self.log_warning('「再次进行」连点 6 次未被响应，暂停重试'
                                     '（等结算页自行变化）')
                    self._result_giveup_logged = now
                return True
            self.log_warning(f'「再次进行」点击未生效（结算页仍在），'
                             f'第 {self._result_retry} 次重试')
            self._result_done_at = now
            box = hit[0] if isinstance(hit, list) else hit
            self.click_box(box, after_sleep=0.3)
            self._expect_roulette()   # 延长轮盘保护窗：重试成功后轮盘仍有人确认
            return True
        # 首次命中：计数 + 重开侧状态流转，只此一次
        self._result_counted = True
        self._result_done_at = now
        self._result_retry = 0
        self._count_result()
        box = hit[0] if isinstance(hit, list) else hit
        self.log_info('结算 -> 点「再次进行」重开本关')
        self.click_box(box, after_sleep=0.3)
        self.init_all()  # 「再次进行」直接进关，重置走位状态
        self._expect_roulette()  # 13:15 实证：再次进行后也弹密函轮盘
        self._end_cycle_if_flagged()
        self._count_level_end('结算 -> 再次进行')
        return True

    def _end_cycle_if_flagged(self):
        """撤离收尾本循环后重开成功：完成计数归零，进入下一循环（21:42 用户定案）。"""
        if self._cycle_ending:
            self._cycle_ending = False
            self.completed = 0
            self.log_info('本循环刷满撤离完毕，计数归零，开始下一循环')

    def _count_result(self):
        """结算计数：撤离收尾的结算页不计数（循环已在轮次结算屏计满）。"""
        if self._skip_count_next:
            self._skip_count_next = False
            self.log_info('撤离收尾结算，不计次数')
        else:
            self.completed += 1
            self._log_progress()

    def _count_level_end(self, note=''):
        """局数计数（同自动扼守「刷几局」）：结算页点「再次进行」= 一局结束。

        失败局同样计数（扼守同款口径）。刷满 N 局提示音 + 通知 + 停止任务；
        0 = 无限。调用点必须在「再次进行」已点击之后（与扼守一致：先重开再判停，
        游戏进下一局但任务已停，画面停在局内无副作用）。
        """
        self.completed_levels += 1
        levels = int(self.config.get('刷几局', 0))
        if 0 < levels <= self.completed_levels:
            self.soundBeep()
            self.log_info_notify(f'已刷满 {levels} 局探险，任务结束')
            self.log_info(f'第 {self.completed_levels} 局结束，达到「刷几局」上限，任务停止')
            self.disable()
            raise TaskDisabledException
        if note:
            self.log_info(f'第 {self.completed_levels} 局结束：{note}')

    # ------------------------------------------------------------------
    # 密函流程（本任务专用，替代共享 choose_letter 的旧选格逻辑）：
    # 详情页点右下角「选择密函」-> 轮盘直接点「确认选择」（用预选密函开打）
    # ------------------------------------------------------------------
    def _handle_letter_flow(self):
        now = time.time()
        area = self.screen_box('CONFIRM_SELECT_AREA')

        # 阶段 A：密函轮盘已打开 → 直接确认（共享助手：窄条单证据+标题兜底，
        # 20:32 实证轮盘有两种布局，窄条必须盖住带「Esc 放弃」布局的右边界 1420）
        if self.try_confirm_letter_wheel():
            self._letter_phase_until = 0
            return True

        # 阶段 B：任务详情页（「匹配挑战」+「选择密函」并存）→ 点右下角「选择密函」
        btn_area = self.screen_box('EXPLORE_DETAIL_BTN_AREA')
        detail = self.ocr(box=btn_area, match=re.compile("匹配挑战"), threshold=0.8)
        if detail:
            btn = self.ocr(box=btn_area, match=re.compile("选择密函"), threshold=0.8)
            if btn:
                box = btn[0] if isinstance(btn, list) else btn
                self.log_info('任务详情页 -> 点右下角「选择密函」')
                self._end_cycle_if_flagged()  # 撤离后走详情页重开的兜底路径：归零计数
                self._skip_count_next = False  # 新一局开始，重置失败结算标记
                self.click_box(box, after_sleep=1)
                self._letter_phase_until = now + LETTER_PHASE_TIMEOUT
                return True

        # 阶段 C：已点过「选择密函」但轮盘还没渲染出来 -> 本轮跳过共享处理，防止
        # 旧 choose_letter 插进来乱点；超时则放行让共享兜底
        if now < self._letter_phase_until:
            return True
        self._letter_phase_until = 0
        # 阶段 C2：「继续挑战」后轮盘淡入保护窗（13:04 实测：OCR 瞬时 miss 时
        # 共享 choose_letter 抢方向盘，wait_until 超时 20 秒崩任务）。12-25 20:52
        # 用户反馈：盲按 Space 在轮盘未弹出时=局内角色原地跳，且后台通道 Space
        # 对轮盘实测无效（20:42 实证）→ 只保留拦截，按键删除
        if now < self._roulette_guard_until:
            return True
        return False

    # ------------------------------------------------------------------
    # 局内移动（2026-12-10 用户定案）：只用「路线回放」。
    # 识别地图 → 回放录制器（route_recorder.py）录制的该地图专属完整动作
    # （走位 + F 交互 + 解谜全过程）；不再做任何 F 提示/快速破解检测。
    # 无可用路线时放弃重开，不盲走。
    # ------------------------------------------------------------------
    def _run_movement_phase(self):
        delay = max(0.0, float(self.config.get('进关延迟秒', 2.0)))
        if delay > 0:
            self.log_info(f'已进入关卡，{delay} 秒后开始识别地图')
            self.sleep(delay)
        try:
            current_map = self._identify_map()
        except NavigationError as e:
            # 未启用地图（如待模板的高台）/电梯/未知图都无匹配模板，放弃重开
            self._on_move_failure(f'地图识别失败（{e}），放弃重开直到刷出已启用地图')
            return
        profile = MAP_PROFILES.get(current_map)
        if not profile or not profile.get('enabled'):
            # 档案里未启用或缺失的地图：绝不调用任何录制动作
            self._on_move_failure(f'进图是「{current_map}」（未启用地图），放弃重开')
            return
        self.log_info(f'[地图调度] 识别={current_map} → 专属动作={profile["route"]}')
        if not self._play_recorded_route(current_map):
            # 路线缺失或 map 归属校验失败：不再做 F 检测/固定走法兜底，直接放弃重开
            self._on_move_failure(f'{current_map} 无可用专属动作路线，放弃重开')
            return
        # 动作回放（含走位+F交互+解谜）结束后武装技能延迟；
        # 继续挑战路径由 _start_next_wave_in_place 单独设置。
        delay = max(0.0, float(self.config.get('技能延迟秒', 1.0)))
        self._skills_ready_time = time.time() + delay

    # ------------------------------------------------------------------
    # 路线回放（route_recorder.py 录制的分图走法，按时序回放按键事件）
    # ------------------------------------------------------------------
    # 兼容常量：实际回放路径以 map_profiles.json 中每条 profile 的 route_path 为准
    ROUTE_DIR = os.path.join(WORKING_ROOT, 'mod', 'endless_routes')
    _VK = {'w': 0x57, 'a': 0x41, 's': 0x53, 'd': 0x44, 'space': 0x20, 'shift': 0x10,
           'q': 0x51, 'e': 0x45, 'f': 0x46, 'r': 0x52, 'z': 0x5A, 'ctrl': 0x11,
           'enter': 0x0D, 'tab': 0x09, 'up': 0x26, 'down': 0x28,
           'left': 0x25, 'right': 0x27,
           '1': 0x31, '2': 0x32, '3': 0x33, '4': 0x34, '5': 0x35, '6': 0x36}

    @staticmethod
    def _post_key(hwnd, vk, down):
        scan = ctypes.windll.user32.MapVirtualKeyW(vk, 0)
        lp = 1 | ((scan & 0xFF) << 16) | ((0 if down else 3) << 30)
        msg = 0x0100 if down else 0x0101
        ctypes.windll.user32.PostMessageW(hwnd, msg, vk, lp)

    def _play_recorded_route(self, map_name):
        """回放该地图专属完整动作路线（走位+F交互+解谜）。返回 True=已回放；False=无可用路线。

        默认用「真实按键(前台)」通道（keybd_event，更新全局键盘状态，
        组合键 Shift+W 等修饰键场景保真）；「后台消息」通道仅单键可靠。
        回放期间游戏窗口会被自动带到前台。
        """
        profile = MAP_PROFILES.get(map_name)
        if profile is not None:
            if not profile.get('enabled'):
                self.log_warning(f'[路线回放] 地图「{map_name}」未在档案中启用，拒绝回放')
                return False
            path = profile['route_path']
        else:
            # 非探险档案地图（调停 / 旧扼守）：沿用各任务 ROUTE_DIR/<地图名>.json
            path = os.path.join(self.ROUTE_DIR, f'{map_name}.json')
        if not os.path.exists(path):
            self.log_warning(f'[路线回放] {map_name} 专属路线不存在：{path}')
            return False
        try:
            with open(path, encoding='utf-8') as f:
                data = json.load(f)
        except Exception as e:
            self.log_warning(f'[路线回放] 路线文件读取失败：{e}')
            return False
        # 防混用铁律：路线归属必须与识别出的地图完全一致，
        # 否则宁可走兜底固定走法，也绝不把别的地图动作放给当前地图
        route_map = data.get('map')
        if route_map != map_name:
            self.log_warning(f'[路线回放] 路线归属不符：识别={map_name}，'
                             f'文件={os.path.basename(path)} 的 map={route_map}，拒绝回放防混用')
            return False
        events = data.get('events') or []
        if not events:
            return False
        hwnd_w = self.hwnd
        hwnd = hwnd_w.hwnd if hwnd_w else 0
        if not hwnd:
            self.log_warning('[路线回放] 游戏窗口未连接，跳过回放')
            return False
        # 12-25 用户定案：回放完全按录制时序（不压缩停顿），输入通道固定后台消息
        # PostMessage（可挂后台；现有三图路线均为纯单键，后台保真）
        gap_max = 0.0
        real_input = False
        self.log_info(f'[路线回放] 回放 {map_name} 录制路线：{len(events)} 个事件，'
                      f'录制时长 {events[-1]["t"] / 1000:.1f} 秒'
                      f'（{data.get("created", "?")} 录制，输入通道=后台消息）')
        u = ctypes.windll.user32
        t0 = time.time()
        held = set()
        try:
            for ev in events:
                t = ev['t'] / 1000.0
                wait = t - (time.time() - t0)
                if wait > 0:
                    if gap_max > 0 and wait > gap_max:
                        wait = gap_max  # 长停顿压缩，防止录制时的意外空走
                    end = time.time() + wait
                    while time.time() < end:
                        self.sleep(0.02)
                vk = self._VK.get(str(ev.get('key', '')).lower())
                if vk:
                    down = ev.get('type') == 'down'
                    scan = u.MapVirtualKeyW(vk, 0)
                    if down:
                        held.add(vk)
                    else:
                        held.discard(vk)
                    if real_input:
                        u.keybd_event(vk, scan, 0 if down else 2, 0)
                    else:
                        self._post_key(hwnd, vk, down)
        finally:
            # 回放保险：无论正常结束还是中途停止，抬起所有仍按下的键，防 W 卡住
            for vk in held:
                scan = u.MapVirtualKeyW(vk, 0)
                if real_input:
                    u.keybd_event(vk, scan, 2, 0)
                else:
                    self._post_key(hwnd, vk, False)
        self.log_info('[路线回放] 回放完成')
        return True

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

    def _load_map_templates(self):
        """按地图档案懒加载已启用地图的小地图灰度模板；模板缺失则跳过该地图。"""
        if self._map_templates is not None:
            return self._map_templates
        self._map_templates = {}
        for name, profile in MAP_PROFILES.items():
            if not profile.get('enabled'):
                self.log_info(f'[地图档案] {name} 未启用，跳过识别模板')
                continue
            path = profile['template_path']
            try:
                tmpl = cv2.imread(path, 0)
                if tmpl is None:
                    self.log_warning(f'[地图档案] {name} 模板缺失：{path}')
                    continue
                self._map_templates[name] = tmpl
            except Exception as e:
                self.log_warning(f'[地图档案] {name} 模板加载失败 {path}：{e}')
        return self._map_templates

    def _identify_map(self):
        """按地图档案做小地图模板匹配，返回规范地图键（供后续查专属路线）。

        只对 enabled 且模板存在的地图打分；最高分达阈值即返回，若次高分接近
        则打 warning 留证，便于排查平地/高台混淆。失败重试到超时抛 NavigationError。
        """
        templates = self._load_map_templates()
        if not templates:
            raise NavigationError('无可用小地图模板（档案 enabled 地图的模板均缺失）')
        deadline = time.time() + MAP_DETECT_WAIT
        last_scores = {}
        while time.time() < deadline:
            if not self.in_team():
                raise NavigationError('识别地图时已不在局内')
            self.next_frame()
            zone = self.screen_box('MINIMAP_SEARCH_AREA')
            frame = self.frame
            crop = frame[zone.y:zone.y + zone.height, zone.x:zone.x + zone.width]
            # 一次性存帧钩子：把任务管线真实看到的画面存盘，供重做识别模板用。
            # 存过一次就不再存（避免每次失败重复写盘）；模板重做完可整体删除本钩子。
            try:
                _dbg = os.path.join('logs', 'map_debug')
                if not os.path.exists(os.path.join(_dbg, 'pipeline_frame.png')):
                    os.makedirs(_dbg, exist_ok=True)
                    cv2.imwrite(os.path.join(_dbg, 'pipeline_frame.png'), frame)
                    cv2.imwrite(os.path.join(_dbg, 'pipeline_crop.png'), crop)
                    self.log_info(f'[地图识别] 已存管线帧样本到 {_dbg}（一次性调试钩子）')
            except Exception:
                pass
            gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
            scores = {}
            for name, tmpl in templates.items():
                if gray.shape[0] < tmpl.shape[0] or gray.shape[1] < tmpl.shape[1]:
                    self.log_warning(f'[地图识别] {name} 模板大于截屏裁区，跳过')
                    continue
                res = cv2.matchTemplate(gray, tmpl, cv2.TM_CCOEFF_NORMED)
                scores[name] = round(float(res.max()), 3)
            last_scores = scores
            if not scores:
                raise NavigationError('所有地图模板尺寸均不匹配当前截屏裁区')
            ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
            best, best_score = ranked[0]
            if best_score >= MAP_MATCH_THRESHOLD:
                if len(ranked) > 1 and best_score - ranked[1][1] < 0.05:
                    self.log_warning(f'[地图识别] 前两名得分接近，防混淆留证：{ranked}')
                self.log_info(f'[地图识别] 命中 {best}（得分 {best_score}，全部 {scores}）')
                return best
            self.sleep(1)
        raise NavigationError(f'小地图识别失败（{MAP_DETECT_WAIT} 秒未达阈值 '
                              f'{MAP_MATCH_THRESHOLD}，最后得分 {last_scores}）')

    def _on_move_failure(self, msg):
        # 16:12 用户定案：删除「连续 3 次失败停任务」保险——导航失败就继续
        # 放弃重开无限刷，永不自停（失败次数仅留作日志统计）
        self._move_failures += 1
        self.log_info(f'{msg}，放弃本局重开（累计失败 {self._move_failures} 次）')
        self._skip_count_next = True  # 失败结算不计数
        self._give_up_and_restart()

    # ------------------------------------------------------------------
    # 放弃重开（17:50 修复：绕开共享 give_up_mission 的 60s 阻塞等待）
    # ------------------------------------------------------------------
    def _give_up_and_restart(self):
        """放弃本局并立即处理失败结算页。

        共享 give_up_mission 点完「确定」后阻塞等「开始任务」界面最长 60 秒，
        而失败结算页只停约 10 秒就自动退出，导致再次进行永远点不到。
        所以只用共享 exit_mission（放弃+确定），随后自己盯结算窗口。
        """
        try:
            self.exit_mission()
        except TaskDisabledException:
            raise  # 停止信号必须放行，禁止吞掉（此处曾是失控根源：吞掉后任务脱离框架管控）
        except Exception as e:
            self.log_warning(f'放弃挑战动作未完全成功（继续等结算页）：{e}')
        self._settle_after_giveup()

    def _settle_after_giveup(self):
        """在失败结算页的存活窗口内主动处理：OCR 点「再次进行」，检测到结算页立即按 R 热键。

        20:10 用户反馈点击太慢——现在用窄条 RESULT_BTN_STRIP（OCR 更快），
        且「退出委托」一出现就按 R（结算页官方热键 R=再次进行），不等 OCR 逐字命中。
        """
        deadline = time.time() + SETTLE_WAIT_SECONDS
        while time.time() < deadline:
            self.next_frame()
            zone = self.screen_box('RESULT_BTN_STRIP')
            hit = self.ocr(box=zone, match=re.compile("再次进行"), threshold=0.6)
            if hit:
                box = hit[0] if isinstance(hit, list) else hit
                self.log_info('失败结算 -> 点「再次进行」重开本关')
                self.click_box(box, after_sleep=0.3)
                self._skip_count_next = False  # 本结算页已由专用流程处理完毕
                self.init_all()  # 直接进关，重置走位状态
                self._expect_roulette()  # 再次进行后也弹密函轮盘
                self._count_level_end('失败结算 -> 再次进行')
                return True
            # 「退出委托」可见 = 结算页已在（官方热键 R = 再次进行），立即按
            if self.ocr(box=zone, match=re.compile("退出委托"), threshold=0.6):
                self.log_info('失败结算 -> 按 R 热键重开')
                self.send_key('r')
                self._skip_count_next = False
                self.init_all()
                self._expect_roulette()  # R 重开同样弹密函轮盘
                self._count_level_end('失败结算 -> R 热键')
                return True
            self.sleep(0.2)
        self.log_info('放弃后未见失败结算页（可能已自动退出），回到主流程继续')
        return False

    # ------------------------------------------------------------------
    # 战斗阶段：按键宏技能槽（解锁机关后按「技能延迟秒」启动）
    # ------------------------------------------------------------------
    def _handle_combat_phase(self):
        if time.time() - self._level_start_time >= self.config.get('超时时间', 120):
            self.log_info('本局超时，放弃重开')
            self._skip_count_next = True  # 超时放弃属失败，不计数
            self._give_up_and_restart()
            return
        self._fire_skill_slots()

    def _slot_configs(self):
        """读取技能槽配置：[(key, interval, count)]，全部未配置返回空。"""
        slots = []
        for i in range(1, SLOTS + 1):
            key = str(self.config.get(f'技能{i}', '不使用')).strip().lower()
            interval = float(self.config.get(f'技能{i}.释放频率', 5.0))
            count = int(self.config.get(f'技能{i}.按几次', 0))
            if key and key != '不使用':
                slots.append((key, max(0.0, interval), count))
        return slots

    def _fire_skill_slots(self):
        """按键宏式放技能：技能延迟到点后立即首按，之后按释放频率循环，按几次用完即停。"""
        slots = self._slot_configs()
        if not slots:
            return
        now = time.time()
        if now < self._skills_ready_time:
            return
        for i, (key, interval, count) in enumerate(slots):
            if count > 0 and self._pressed[i] >= count:
                continue
            if now >= self._next_time[i]:
                self.send_key(key)
                self._pressed[i] += 1
                if interval > 0:
                    self._next_time[i] = now + interval
                left = '无限' if count == 0 else f'剩 {count - self._pressed[i]} 次'
                freq = '立即' if interval == 0 else f'每 {interval} 秒'
                self.log_info(f'按键宏: {key.upper()}（{freq}，{left}）')
