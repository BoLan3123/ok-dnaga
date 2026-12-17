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
DECODE_IFACE_WAIT_SECONDS = 10  # 超时保险：走完路线后解密界面（快速破解图标）必须出现的最长时间，超时放弃重开

# 「操作装置」标记导航参数（2026-12-08 实测截图校准：高台 42 米 / 平地 19 米均可见标记）

# 「F 操作」交互提示为固定 HUD（23:11 用户截图实测：屏幕右侧中部，1600x900 下
# 框约 (967,443)-(1263,475)，放宽边界兜分辨率误差）
PROMPT_REGION = (900, 400, 1320, 520)  # (x0, y0, x1, y1)，提示框中心落在此区域内才算真提示

# 「F 操作」提示模板快检（12:33 用户实测 OCR 检测延迟太高：提示出现时角色已走出去）。
# 界面固定 HUD 元素业界常规解法：模板匹配（1-50ms）替代 OCR（10-200ms+），限定小 ROI。
# 离线验证（mod/explore/prompt_f.png，取自用户 1600x900 原图）：正样本 0.96-1.00
# （跨两日两张截图位置一致），负样本 ≤0.20，阈值 0.65 余量巨大
PROMPT_TEMPLATE_FILE = os.path.join(os.path.dirname(__file__), '..', '..', 'mod', 'explore', 'prompt_f.png')
PROMPT_TMPL_THRESHOLD = 0.65

# 导航调试帧录制（2026-12-09 用户定案：停止盲改，先看脚本"眼睛"里的事实）：
# 导航期间把当前帧存盘 + 模板快检得分写入 scores.csv，跑一局后离线逐帧复盘
# （高台标记 OCR 到底读没读、实时帧上模板分多少）。任务启动时清空旧帧。
DEBUG_FRAME_DIR = os.path.normpath(os.path.join(
    os.path.dirname(__file__), '..', '..', 'logs', 'explore_debug'))
DEBUG_FRAME_INTERVAL = 0.5  # 节流：最快 0.5 秒存一张
DEBUG_FRAME_MAX = 600       # 总量上限，超出不再存（防磁盘膨胀）

# 左上任务追踪文本疑似区（13:15 高台实证：静态任务文本「操作装置」被误当世界标记，
# 位置 (356,320) 12 秒不动判卡住失败）。实测真世界标记：高台 (571,527) / 平地 (747,393)
# 均在此区外；区域内候选降级为备选，仅当区外无候选时才使用
QUEST_TEXT_REGION = (200, 120, 520, 450)  # (x0, y0, x1, y1) @1600x900

# 走过头修复（2026-12-08 19:54 用户实测：标记掉到人物脚下/身后，导航只会前走，原地卡死）

# 巧手快速解密（2026-12-08 实测：F 交互进入解密界面后右下角出现「快速破解 F」齿轮图标）
QUICK_DECODE_TIMEOUT = 15   # 等图标出现/消失的最长时间（秒）
QUICK_DECODE_THRESHOLD = 0.6  # 「快速破解」OCR 置信度阈值（离线实测 1.00）
ELEVATOR_INTERACT_TRIES = 4   # 电梯图固定走完后，F 交互+小步前进的最大尝试轮数

# 小地图识别（2026-12-08 方案：用户指定）——圆内灰度模板匹配
# 模板由用户实测截图构建（mod/explore/），交叉验证：自匹配 0.62-0.65，
# 交叉图 0.30-0.33，无关场景（实时帧验证）0.35-0.37 → 阈值 0.5
MAP_MATCH_THRESHOLD = 0.5
MAP_DETECT_WAIT = 8         # 小地图识别最长等待秒数
JUMP_INTERVAL = 1.0         # 平地图移动时跳跃间隔秒
MAP_TEMPLATE_FILES = {
    # 2026-12-16 用户定案：删除高台图（出错最多容错最低），只打平地。
    # 平地暗=同一张图的黑夜光照变体，仍属平地；电梯/高台/未知图一律放弃重开
    '探险平地': os.path.join(os.path.dirname(__file__), '..', '..', 'mod', 'explore', 'minimap_pingdi.png'),
    '探险平地暗': os.path.join(os.path.dirname(__file__), '..', '..', 'mod', 'explore', 'minimap_pingdi_dark.png'),
}
# 视为「平地」的识别结果集合（其余识别结果 → 放弃重开直到刷出平地）
FLAT_MAPS = {'探险平地', '探险平地暗'}

class NavigationError(Exception):
    """局内导航失败（小地图识别失败 / 操作装置标记丢失 / 卡住 / 超时）"""
    pass

class AutoEndlessExploration(DNAOneTimeTask, CommissionsTask, BaseCombatTask):
    """自动无尽探险（巧手版·小地图识别+标记导航）：
    详情页点「选择密函」-> 轮盘直接点「确认选择」-> 进关
    -> 小地图（左上角圆盘）模板匹配识别图型（2026-12-16 用户定案：只打平地，
       平地暗=平地黑夜变体；高台/电梯/未知图/识别失败一律放弃重开直到刷出平地）
    -> 平地图移动：只走「路线回放」——回放录制器录制的平地走法
    -> 屏幕右侧出现「F 操作」齿轮提示才算接近（距离剩几米不算）-> F 交互 -> 检测右下角「快速破解 F」图标出现才按 F（巧手）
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
        self.description = ("全自动(巧手版)；小地图识别只打平地（非平地/识别失败自动放弃重开直到刷出平地），"
                            "F交互+巧手解锁，原地放技能挂机，打满「每局轮次」点撤离，再次进行循环；可挂后台；"
                            "「每局轮次」=每局打多少轮后撤离重开，「刷几局」=刷多少局后停止，0=无限")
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
        self.config_description['技能延迟秒'] = '解锁机关后先等几秒再开始放技能'
        self.default_config['电梯前进秒'] = 3.0
        self.config_description['电梯前进秒'] = '电梯图进关后按住 W 直走的秒数，走完直接按 F 交互（不走 OCR 导航）'
        self.default_config['复位角色'] = False
        self.config_description['复位角色'] = '导航前先在设置里复位角色到出生点（一般无需开启）'
        self.default_config['回放压缩空隙秒'] = 0.0
        self.config_description['回放压缩空隙秒'] = '回放录制路线时，超过此秒数的停顿被压缩到该值（0=不压缩，完全按录制时序）'
        self.default_config['回放输入方式'] = '后台消息'
        self.config_description['回放输入方式'] = ('后台消息=PostMessage 可挂后台，仅单键可靠（推荐，'
                                                   '录制时请只用单键，勿用 Shift 等组合键）；'
                                                   '真实按键(前台)=组合键保真但需游戏前台独占')
        self.config_type['回放输入方式'] = {'type': 'drop_down',
                                            'options': ['自动(组合键图切前台)', '真实按键(前台)', '后台消息']}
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
        self._result_counted = False  # 当前结算页是否已处理
        self._result_done_at = 0.0    # 处理时刻（5 秒后页面仍在则重试）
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
        self._prompt_template = None    # 「F 操作」提示模板缓存（灰度图）
        self._last_jump_at = 0.0        # 上次跳跃时刻（走位脉冲内控制节奏）
        self._debug_dir = DEBUG_FRAME_DIR
        self._dbg_last_save = 0.0       # 帧录制节流
        self._dbg_idx = 0               # 已存帧数
        self._prompt_score = 0.0        # 最近一次提示模板匹配得分（调试观测）
        self._dbg_score_log_at = 0.0    # 模板分日志节流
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
        self._debug_clear()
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
                if not self._moved_this_level:
                    self._moved_this_level = True
                    self._level_start_time = time.time()
                    self._reset_slot_state()
                    self._run_movement_phase()
                else:
                    self._handle_combat_phase()
            else:
                handled = False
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
                # 共享流程完全不跑，每 1.5 秒盲按 Space 确认轮盘）
                if time.time() < self._roulette_guard_until:
                    if time.time() - self._last_guard_space >= 0.8:
                        self.send_key('space')
                        self._last_guard_space = time.time()
                        self.log_info('轮盘保护窗：盲按 Space 尝试确认选择')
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

    # ------------------------------------------------------------------
    # 导航调试帧录制（2026-12-09）：存帧 + 模板分，供离线复盘与实时监控
    # ------------------------------------------------------------------
    def _debug_clear(self):
        """任务启动时清空上一局的调试帧。"""
        try:
            d = self._debug_dir
            if os.path.isdir(d):
                for f in os.listdir(d):
                    if f.endswith('.jpg'):
                        os.remove(os.path.join(d, f))
            self._dbg_idx = 0
        except Exception:
            pass  # 调试设施绝不影响主流程

    def _debug_save_frame(self, tag):
        """把脚本当前看到的帧存盘（节流 0.5 秒/张，上限 DEBUG_FRAME_MAX）。"""
        try:
            if self._dbg_idx >= DEBUG_FRAME_MAX:
                return
            now = time.time()
            if now - self._dbg_last_save < DEBUG_FRAME_INTERVAL:
                return
            frame = self.frame
            if frame is None:
                return
            self._dbg_last_save = now
            self._dbg_idx += 1
            os.makedirs(self._debug_dir, exist_ok=True)
            path = os.path.join(
                self._debug_dir,
                f'{self._dbg_idx:03d}_{time.strftime("%H%M%S")}_{tag}.jpg')
            cv2.imwrite(path, frame)
            with open(os.path.join(self._debug_dir, 'scores.csv'), 'a',
                      encoding='utf-8') as f:
                f.write(f'{time.strftime("%H:%M:%S")},{self._dbg_idx},'
                        f'{tag},{self._prompt_score:.3f}\n')
        except Exception:
            pass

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
        zone = self.screen_box('WAVE_SETTLE_AREA')
        leave = self.ocr(box=zone, match=re.compile('撤离'), threshold=0.6)
        if not leave:
            return False
        cont = self.ocr(box=zone, match=re.compile('继续挑战'), threshold=0.6)
        if not cont:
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
            box = leave[0] if isinstance(leave, list) else leave
            self.log_info(f'已刷满 {limit} 轮，轮次结算 -> 点「撤离」，随后再次进行开下一局')
            self.click_box(box, after_sleep=0.5)
            self._wave_done_at = time.time()  # 2 秒防抖：撤离后结算屏残留防重复计数/重复点击
            self._cycle_ending = True
            self._skip_count_next = True
            return True
        box = cont[0] if isinstance(cont, list) else cont
        self.log_info('轮次结算 -> 点「继续挑战」进下一轮（原地接战，不再走位）')
        self.click_box(box, after_sleep=0.5)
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
        # 窄条 OCR（面积比宽区小 60%，单拍更快）；再次进行 miss 时用官方热键 R 兜底
        zone = self.screen_box('RESULT_BTN_STRIP')
        if self._result_counted:
            # 已处理过：5 秒后页面仍在（点击/R 未生效）则重置允许重试
            if time.time() - self._result_done_at > 5:
                self._result_counted = False
            else:
                return True
        hit = self.ocr(box=zone, match=re.compile("再次进行"), threshold=0.6)
        if hit:
            self._result_counted = True
            self._result_done_at = time.time()
            self._count_result()
            box = hit[0] if isinstance(hit, list) else hit
            self.log_info('结算 -> 点「再次进行」重开本关')
            self.click_box(box, after_sleep=0.3)
            self.init_all()  # 「再次进行」直接进关，重置走位状态
            self._expect_roulette()  # 13:15 实证：再次进行后也弹密函轮盘
            self._end_cycle_if_flagged()
            self._count_level_end('结算 -> 再次进行')
            return True
        # OCR 未命中按钮：确认是结算页（有「退出委托」）且确认弹窗不在 → 立即按 R
        if self.ocr(box=zone, match=re.compile("退出委托"), threshold=0.6) and \
                not self.ocr(box=self.screen_box('GIVEUP_CONFIRM_AREA'),
                             match=re.compile("确定"), threshold=0.6):
            self._result_counted = True
            self._result_done_at = time.time()
            self._count_result()
            self.log_info('结算页检测到「退出委托」，按 R 热键重开')
            self.send_key('r')
            self.init_all()
            self._expect_roulette()  # R 重开同样弹密函轮盘
            self._end_cycle_if_flagged()
            self._count_level_end('结算 -> R 热键')
            return True
        return False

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
        # 共享 choose_letter 抢方向盘，wait_until 超时 20 秒崩任务）。期间每
        # ~1.5 秒盲按 Space 兜底确认（轮盘按钮官方热键就是 Space 确认选择）
        if now < self._roulette_guard_until:
            if now - self._last_guard_space >= 0.8:
                self.send_key('space')
                self._last_guard_space = now
                self.log_info('轮盘保护窗：盲按 Space 尝试确认选择')
            return True
        return False

    # ------------------------------------------------------------------
    # 局内移动（2026-12-10 用户定案）：只用「路线回放」。
    # 识别地图 → 回放录制器（route_recorder.py）录制的分图走法；
    # 电梯图 / 无录制路线的图 → 固定 W 直走 + F 交互兜底。
    # 旧 OCR 标记导航（智能导航）已整体移除。
    # ------------------------------------------------------------------
    def _run_movement_phase(self):
        delay = max(0.0, float(self.config.get('进关延迟秒', 2.0)))
        if delay > 0:
            self.log_info(f'已进入关卡，{delay} 秒后开始识别地图')
            self.sleep(delay)
        try:
            current_map = self._identify_map()
        except NavigationError as e:
            # 2026-12-16 用户定案：识别失败=大概率是高台/电梯等非平地图
            # （只剩平地模板，识别不出就是没刷出平地），放弃重开直到刷出平地
            self._on_move_failure(f'地图识别失败（{e}），放弃重开直到刷出平地')
            return
        if current_map not in FLAT_MAPS:
            # 电梯/高台等非平地图：放弃本局重开，直到进图是平地为止
            self._on_move_failure(f'进图是「{current_map}」（非平地），放弃重开直到刷出平地')
            return
        if self._play_recorded_route(current_map):
            # 回放结束 = 已走到操控装置：按键识别（F 交互）→ 巧手解密
            try:
                self._walk_and_interact()
            except NavigationError as e:
                self._on_move_failure(f'路线回放后交互失败：{e}')
                return
        else:
            # 平地但路线文件缺失：固定直走 + F 交互兜底
            self.log_info(f'{current_map} 无录制路线，改用固定走法兜底')
            try:
                self._fixed_walk_and_interact()
            except NavigationError as e:
                self._on_move_failure(f'固定走法交互失败：{e}')
                return
        # 走位解锁阶段正常结束（21:42 复查发现的缺陷：首局路径此前无人设置
        # _skills_ready_time，init_all 归零 0.0 → 解锁后技能立即开火，
        # 「技能延迟秒」配置在第一轮失效）。此处武装延迟；
        # 继续挑战路径由 _start_next_wave_in_place 单独设置。若中途退出局内
        # （in_team False），开火条件不满足，此处设置无副作用
        delay = max(0.0, float(self.config.get('技能延迟秒', 1.0)))
        self._skills_ready_time = time.time() + delay

    # ------------------------------------------------------------------
    # 路线回放（route_recorder.py 录制的分图走法，按时序回放按键事件）
    # ------------------------------------------------------------------
    ROUTE_DIR = os.path.normpath(os.path.join(
        os.path.dirname(__file__), '..', '..', 'mod', 'endless_routes'))
    _VK = {'w': 0x57, 'a': 0x41, 's': 0x53, 'd': 0x44, 'space': 0x20, 'shift': 0x10,
           'q': 0x51, 'e': 0x45, 'f': 0x46, 'r': 0x52, 'z': 0x5A, 'ctrl': 0x11,
           'enter': 0x0D, 'tab': 0x09, 'up': 0x26, 'down': 0x28,
           'left': 0x25, 'right': 0x27}

    @staticmethod
    def _post_key(hwnd, vk, down):
        scan = ctypes.windll.user32.MapVirtualKeyW(vk, 0)
        lp = 1 | ((scan & 0xFF) << 16) | ((0 if down else 3) << 30)
        msg = 0x0100 if down else 0x0101
        ctypes.windll.user32.PostMessageW(hwnd, msg, vk, lp)

    def _play_recorded_route(self, map_name):
        """回放录制路线。返回 True=已回放；False=无录制文件（改走固定直走+F 交互兜底）。

        默认用「真实按键(前台)」通道（keybd_event，更新全局键盘状态，
        组合键 Shift+W 等修饰键场景保真）；「后台消息」通道仅单键可靠。
        回放期间游戏窗口会被自动带到前台。
        """
        path = os.path.join(self.ROUTE_DIR, f'{map_name}.json')
        if not os.path.exists(path):
            return False
        try:
            data = json.load(open(path, encoding='utf-8'))
        except Exception as e:
            self.log_warning(f'[路线回放] 路线文件读取失败：{e}')
            return False
        events = data.get('events') or []
        if not events:
            return False
        hwnd_w = self.hwnd
        hwnd = hwnd_w.hwnd if hwnd_w else 0
        if not hwnd:
            self.log_warning('[路线回放] 游戏窗口未连接，跳过回放')
            return False
        gap_max = float(self.config.get('回放压缩空隙秒', 0.0))
        method = str(self.config.get('回放输入方式', '自动(组合键图切前台)'))
        if method.startswith('自动'):
            # 组合键(shift/ctrl 等)必须真实按键前台才能被游戏看到修饰键状态；
            # 纯单键路线走后台消息，可挂后台
            has_mod = any(any(m in str(e.get('key', '')).lower()
                              for m in ('shift', 'ctrl', 'alt')) for e in events)
            real_input = has_mod
            self.log_info(f'[路线回放] 输入通道自动判定: '
                          f'{"真实按键前台（路线含组合键）" if real_input else "后台消息（纯单键，可挂后台）"}')
        else:
            real_input = method.startswith('真实')
        if real_input:
            self._bring_game_to_front(hwnd)
            time.sleep(0.6)
        self.log_info(f'[路线回放] 回放 {map_name} 录制路线：{len(events)} 个事件，'
                      f'录制时长 {events[-1]["t"] / 1000:.1f} 秒'
                      f'（{data.get("created", "?")} 录制，输入通道='
                      f'{"真实按键前台" if real_input else "后台消息"}）')
        u = ctypes.windll.user32
        t0 = time.time()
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
                if real_input:
                    u.keybd_event(vk, scan, 0 if down else 2, 0)
                else:
                    self._post_key(hwnd, vk, down)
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

    def _fixed_walk_and_interact(self):
        """电梯图/未知图兜底：固定 W 直走「电梯前进秒」后直接交互，不走 OCR 导航。"""
        secs = max(0.0, float(self.config.get('电梯前进秒', 3.0)))
        self.log_info(f'固定按住 W 直走 {secs} 秒后直接交互（不用 OCR 导航）')
        if secs > 0:
            # 脉冲走（期间逐帧快检提示）：提示提前出现就提前停，不傻走满
            self._walk_burst(secs)
        self._walk_and_interact()

    def _walk_and_interact(self):
        """回放/固定走位到机关后的交互收尾：按 F 交互 → 等右下角「快速破解」
        解密界面出现 → 按 F 巧手解锁。

        超时保险（12-11 用户定案）：走完路线后 DECODE_IFACE_WAIT_SECONDS 秒内
        必须出现解密界面（快速破解图标），否则判本局失败抛 NavigationError
        放弃重开。例外：窗口内「操作装置」标记消失 = 交互直接完成（无需解密），
        仍算成功（这是明确的成功信号，不能当失败误杀）。解密界面出现后的
        完成等待沿用 _quick_decode 自己的超时，不受 10 秒窗口限制。
        """
        interact_key = self.get_interact_key()
        zone = self.screen_box('QUICK_DECODE_AREA')
        pattern = re.compile('快速破解')
        iface_deadline = time.time() + DECODE_IFACE_WAIT_SECONDS
        for attempt in range(1, ELEVATOR_INTERACT_TRIES + 1):
            if not self.in_team():
                return  # 已不在局内，交还主循环处理
            if attempt > 1:
                # 窗口内还没触发：可能还差几步，小步前进再按 F
                self.log_info(f'第 {attempt} 轮交互：小步前进 0.5 秒后再按 F')
                self.send_key('w', down_time=0.5, after_sleep=0.3)
            self.log_info(f'第 {attempt} 轮：按 F 交互')
            self.send_key(interact_key, down_time=0.1, after_sleep=0.8)
            # 每轮**短轮询** 2.5 秒解密界面图标，不是吃满 10 秒总窗——21:45 高台
            # 实证：首轮轮询把总窗耗光直接 break，"小步前进再按 F"的重试永远
            # 轮不到（日志只有一条「第 1 轮：按 F 交互」就超时放弃）
            attempt_deadline = min(time.time() + 2.5, iface_deadline)
            iface_seen = False
            while time.time() < attempt_deadline:
                self.next_frame()
                if self.ocr(box=zone, match=pattern, threshold=QUICK_DECODE_THRESHOLD):
                    iface_seen = True
                    self.log_info('解密界面已出现（快速破解图标）')
                    if self._quick_decode(interact_key):
                        self._move_failures = 0
                        return True  # 快速解密完成，解锁收尾
                    break  # 图标闪现即消失（交互可能直接完成）：复核标记
            # 复核「操作装置」标记：消失 = 交互直接完成（无需解密）的候选成功信号。
            # 12-15 11:12 实锤（46 改调停同款教训）：单帧扫描失败（标记被解密屏/
            # 弹窗短暂遮挡）会被误判「解锁完成」直接放行 → 10 秒超时保险被整个
            # 绕过 → 脱队卡死误点放弃任务。改为二次确认：1.5 秒后复扫，复扫前先
            # 复查解密界面（解码屏开着时标记必然被盖住），复扫仍消失才算成功；
            # 标记复现则继续交互。
            self.next_frame()
            scan = self._scan_device()
            if scan is None:
                self.sleep(1.5)
                if not self.in_team():
                    return  # 期间脱队（解密/结算界面），交还主循环处理
                self.next_frame()
                if self.ocr(box=zone, match=pattern, threshold=QUICK_DECODE_THRESHOLD):
                    self.log_info('解密界面已出现（标记复核时发现）')
                    if self._quick_decode(interact_key):
                        self._move_failures = 0
                        return True
                    continue  # 解密复核落空：走小步前进重试轮
                if self._scan_device() is None:
                    self._move_failures = 0
                    self.log_info('操作装置标记连续两次扫描均消失，视为解锁完成')
                    return True
                self.log_info('操作装置标记复现：此前为单帧遮挡，继续交互')
            if iface_seen:
                continue  # 图标闪现但标记还在：小步前进再按 F
            if time.time() >= iface_deadline:
                break  # 10 秒总窗耗尽仍未出现：超时保险触发
        raise NavigationError(
            f'走完路线后 {DECODE_IFACE_WAIT_SECONDS:.0f} 秒内未出现解密界面（超时保险放弃本局）')

    def _optional_reset(self):
        """复位角色（默认关）：失败不阻断。"""
        if not self.config.get('复位角色', False):
            return
        try:
            self.reset_and_transport()
        except TaskDisabledException:
            raise  # 停止信号必须放行，禁止吞掉
        except Exception as e:
            self.log_info(f'复位角色未成功（不影响继续导航）：{e}')

    def _load_map_templates(self):
        """懒加载小地图灰度模板；文件缺失则跳过对应地图。"""
        if self._map_templates is not None:
            return self._map_templates
        self._map_templates = {}
        for name, path in MAP_TEMPLATE_FILES.items():
            try:
                tmpl = cv2.imread(path, 0)
                if tmpl is None:
                    self.log_warning(f'小地图模板缺失：{path}')
                    continue
                self._map_templates[name] = tmpl
            except Exception as e:
                self.log_warning(f'小地图模板加载失败 {path}：{e}')
        return self._map_templates

    def _identify_map(self):
        """小地图模板匹配识别当前地图（用户方案：截左上角小地图做特征判断）。

        模板为圆内灰度图（170x170），在 MINIMAP_SEARCH_AREA 内滑动匹配；
        匹配失败重试到超时，抛 NavigationError（放弃本局重开）。
        """
        templates = self._load_map_templates()
        if not templates:
            raise NavigationError('无可用小地图模板（mod/explore/ 下模板缺失）')
        deadline = time.time() + MAP_DETECT_WAIT
        last_scores = {}
        while time.time() < deadline:
            if not self.in_team():
                raise NavigationError('识别地图时已不在局内')
            self.next_frame()
            zone = self.screen_box('MINIMAP_SEARCH_AREA')
            frame = self.frame
            crop = frame[zone.y:zone.y + zone.height, zone.x:zone.x + zone.width]
            gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
            scores = {}
            for name, tmpl in templates.items():
                res = cv2.matchTemplate(gray, tmpl, cv2.TM_CCOEFF_NORMED)
                scores[name] = round(float(res.max()), 3)
            last_scores = scores
            best = max(scores, key=scores.get)
            if scores[best] >= MAP_MATCH_THRESHOLD:
                return best
            self.sleep(1)
        raise NavigationError(f'小地图识别失败（{MAP_DETECT_WAIT} 秒未达阈值 '
                              f'{MAP_MATCH_THRESHOLD}，最后得分 {last_scores}）')

    def _load_prompt_template(self):
        """懒加载「F 操作」提示灰度模板；缺失返回 None（退回纯 OCR 判定）。"""
        if self._prompt_template is None:
            try:
                self._prompt_template = cv2.imread(PROMPT_TEMPLATE_FILE, 0)
                if self._prompt_template is None:
                    self.log_warning(f'交互提示模板缺失：{PROMPT_TEMPLATE_FILE}')
            except Exception as e:
                self.log_warning(f'交互提示模板加载失败：{e}')
        return self._prompt_template

    def _prompt_visible_fast(self):
        """「F 操作」提示模板快检：限定 HUD 小 ROI，单次 1-50ms 级（OCR 10-200ms+）。

        12:33 用户实测根因：OCR 检测延迟高，走路期间只在扫描瞬间判定，
        提示出现时角色已走出去。现走路期间逐帧快检，提示一出现立即停步。
        离线验证：正样本 0.96-1.00（跨两日截图），负样本 ≤0.20，阈值 0.65。
        """
        tmpl = self._load_prompt_template()
        if tmpl is None:
            return False
        self.next_frame()
        zone = self.screen_box('PROMPT_HUD_AREA')
        frame = self.frame
        crop = frame[zone.y:zone.y + zone.height, zone.x:zone.x + zone.width]
        gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
        res = cv2.matchTemplate(gray, tmpl, cv2.TM_CCOEFF_NORMED)
        self._prompt_score = float(res.max())  # 记录得分：实时帧观测（离线 0.96+ 但实时帧疑似失配）
        return self._prompt_score >= PROMPT_TMPL_THRESHOLD

    def _walk_burst(self, duration, jump=False):
        """按住 W 前进最多 duration 秒，期间每帧快检「F 操作」提示。

        核心纪律（12:33 用户实测教训）：按住 W 期间绝不跑 OCR（单拍 10-200ms+，
        期间角色照跑 ~0.8-2 米/百毫秒），只做小区域模板快检；提示一出现
        立即松开 W 返回 True。jump=True 时按 JUMP_INTERVAL 节奏穿插空格。
        """
        self.send_key_down('w')
        try:
            end = time.time() + duration
            while time.time() < end:
                now = time.time()
                if jump and now - self._last_jump_at >= JUMP_INTERVAL:
                    self.send_key('space', down_time=0.1)
                    self._last_jump_at = now
                if self._prompt_visible_fast():
                    return True
            return self._prompt_visible_fast()
        finally:
            self.send_key_up('w')

    def _scan_device(self):
        """一次 OCR 同时找「操作装置」标记、距离数字与「F 操作」交互提示。

        返回 (标记中心x或None, 标记中心y或None, 距离米数或None, 交互提示可见bool)；
        标记与提示都不存在返回 None。坐标为当前帧像素空间。
        y 用于身后判定：世界标记掉到屏幕下部 = 机关在人物身后/脚下（走过头）。
        """
        zone = self.screen_box('DEVICE_NAV_AREA')
        results = self.ocr(box=zone, threshold=0.5)
        if not results:
            return None
        device_candidates = []
        prompt_boxes = []
        for b in results:
            name = b.name or ''
            if '装置' in name:
                # 世界标记「操作装置」（离线实测远距离会误读为「果作装置」，以「装置」为判据）
                device_candidates.append(b)
            elif '操作' in name:
                # 真提示（23:12 定案）：只认固定 HUD 区域内的「操作」——
                # 世界标记也可能被 OCR 拆框出「操作」字样，位置过滤在收集时就做，
                # 杜绝标记附近的拆框残留触发假提示
                bx, by = b.center()
                if (PROMPT_REGION[0] <= bx <= PROMPT_REGION[2]
                        and PROMPT_REGION[1] <= by <= PROMPT_REGION[3]):
                    prompt_boxes.append(b)
        # 优先取任务追踪文本区之外的候选（13:15 高台实证：静态任务文本
        # 「操作装置」在 (356,320) 被误当世界标记，原地追 12 秒判卡住失败）
        device_box = None
        for b in device_candidates:
            bx, by = b.center()
            if not (QUEST_TEXT_REGION[0] <= bx <= QUEST_TEXT_REGION[2]
                    and QUEST_TEXT_REGION[1] <= by <= QUEST_TEXT_REGION[3]):
                device_box = b
                break
        if device_box is None:
            if prompt_boxes:
                return (None, None, None, True)
            return None
        cx, cy = device_box.center()
        prompt = bool(prompt_boxes)
        cx, cy = device_box.center()
        dist = None
        best_dy = None
        for b in results:
            m = re.search(r'(\d+)\s*米', b.name or '')
            if not m:
                continue
            dy = abs(b.center()[1] - device_box.center()[1])
            if best_dy is None or dy < best_dy:
                best_dy = dy
                dist = int(m.group(1))
        return (cx, cy, dist, prompt)

    def _quick_decode(self, interact_key):
        """巧手快速解密：等右下角「快速破解 F」图标出现才按 F（2026-12-08 用户方案）。

        旧逻辑交互后立即盲按第二次 F，实测落空（解密界面切换有延迟）。
        现改为轮询 QUICK_DECODE_AREA：检测到「快速破解」文字 → 按 F →
        等图标消失（解密完成）。图标始终未出现返回 False（交互可能直接
        完成，由调用方复核）；图标按后不消失视为解密异常抛 NavigationError。
        """
        deadline = time.time() + QUICK_DECODE_TIMEOUT
        pressed = False
        zone = self.screen_box('QUICK_DECODE_AREA')
        pattern = re.compile('快速破解')
        while time.time() < deadline:
            self.next_frame()
            hit = self.ocr(box=zone, match=pattern, threshold=QUICK_DECODE_THRESHOLD)
            if hit:
                if not pressed:
                    self.log_info('检测到「快速破解」图标，按 F 快速解密')
                    self.send_key(interact_key, down_time=0.1, after_sleep=1.0)
                    pressed = True
                self.sleep(0.6)  # 按下后等解密动画，轮询图标消失
                continue
            if pressed:
                self.log_info('快速破解图标已消失，解密完成')
                return True
            self.sleep(0.5)  # 图标未出现：解密界面可能还在切换，继续等
        if pressed:
            raise NavigationError('按 F 后「快速破解」图标未消失，解密可能未完成')
        return False  # 超时未见图标（可能无需解密/交互直接完成）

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
