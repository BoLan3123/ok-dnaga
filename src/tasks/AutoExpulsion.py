import os
import re
import time

import cv2
from qfluentwidgets import FluentIcon

from ok import Logger, TaskDisabledException
from ok.task.exceptions import WaitFailedException
from src.tasks.DNAOneTimeTask import DNAOneTimeTask
from src.tasks.BaseCombatTask import BaseCombatTask
from src.tasks.CommissionsTask import CommissionsTask, Mission

logger = Logger.get_logger(__name__)

KEY_OPTIONS = ['不使用', 'Q', 'W', 'E', 'R', 'F', 'Space', '1', '2', '3', '4', 'Shift', 'Tab']
SLOTS = 4  # 技能槽数量，与关卡按键宏一致


class AutoExpulsion(DNAOneTimeTask, CommissionsTask, BaseCombatTask):

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.icon = FluentIcon.FLAG
        self.name = "自动驱离"
        self.description = ("全自动；进图后按下方技能槽配置自动放技能（按键宏式）；"
                            "「刷几次」设 0 = 无限刷")
        self.group_name = "全自动"
        self.group_icon = FluentIcon.CAFE

        self.setup_commission_config()
        self.setup_mission_start_config()
        keys_to_remove = ["轮次"]
        for key in keys_to_remove:
            self.default_config.pop(key, None)
        # 按键宏版不需要这些旧配置（其他任务还在共用定义，这里只从本任务隐藏）
        for key in ("随机游走", "挂机模式", "开局向前走"):
            self.default_config.pop(key, None)
            self.config_description.pop(key, None)
            self.config_type.pop(key, None)

        # ---- 按键宏式技能槽（进图后自动按键，与关卡按键宏同款配置）----
        self.default_config['刷几次'] = 0
        self.config_description['刷几次'] = '刷多少次驱离后停止；0 = 无限循环刷'
        self.default_config['进关延迟秒'] = 2.0
        self.config_description['进关延迟秒'] = '进入关卡后先等几秒再开始按键（角色落地需要时间）'
        for i in range(1, SLOTS + 1):
            self.default_config[f'技能{i}'] = 'Q' if i == 1 else '不使用'
            self.default_config[f'技能{i}.释放频率'] = 5.0
            self.default_config[f'技能{i}.按几次'] = 0
            self.config_description[f'技能{i}.释放频率'] = '每几秒按一次'
            self.config_description[f'技能{i}.按几次'] = '0=一直循环按；N=进入关卡后只按 N 次'
            self.config_type[f'技能{i}'] = {
                'type': 'drop_down',
                'options': KEY_OPTIONS,
            }

        # 云游戏实拍帧糊、模板分低，识别弹窗会有假阴性，给足重试轮次
        self.action_timeout = 20

        # 运行态
        self.completed = 0          # 已完成的关卡数
        self._result_counted = False  # 当前结算页是否已计数
        self._pressed = [0] * SLOTS
        self._next_time = [0.0] * SLOTS
        self._last_in_team_state = None  # 局内检测打点用（21:38 崩溃修复：do_run 日志直接引用必须先初始化）
        self._stuck_count = 0            # 未知界面连续等待计数（每 ~20 秒 +1）
        self._last_progress = time.time()  # 实质进展打点（00:25 结算点击失效教训）
        self._stall_pulls = 0              # 看门狗连续拉前台失败计数（12-20 五小时卡死教训）

    def run(self):
        DNAOneTimeTask.run(self)
        self.move_mouse_to_safe_position(save_current_pos=False)
        self.set_check_monthly_card()
        try:
            return self.do_run()
        except TaskDisabledException:
            raise  # 停止信号必须放行给框架，吞掉会导致任务脱离管控无法停止
        except Exception as e:
            logger.error("AutoExpulsion error", e)
            raise

    def do_run(self):
        self.init_all()
        self.load_char()
        self.count = 0
        last_hint = 0
        while True:
            # 局内状态变化打点（21:29 实测：第二局 in_team 翻 False 后技能宏停摆 16 秒，
            # 此日志用于下次复盘检测到底何时翻转）
            _in_team_now = self.in_team()
            if _in_team_now:
                self._stuck_count = 0
            _last_state = getattr(self, '_last_in_team_state', None)
            if _in_team_now != _last_state:
                self.log_info(f'局内状态变化: {_last_state} -> {_in_team_now}')
                self._last_in_team_state = _in_team_now
                self._last_progress = time.time()
            if _in_team_now:
                # 进了新关卡：结算页计数复位
                self._result_counted = False
                self.handle_in_mission()
            else:
                self._count_result_if_any()
                # 密函轮盘优先处理（20:32 用户截图：轮盘有两种布局，旧共享
                # choose_letter 处理慢且会卡死——见「确认选择」直接点，见标题
                # 先认领画面，均不放行给共享流程）
                if self.try_confirm_letter_wheel():
                    self._wheel_claim_at = time.time()
                    self.sleep(0.2)
                    continue
                # 轮盘确认后 3 秒内共享流程不得接手（21:07 实测：结算屏残留
                # 会被共享流程再点一次「再次进行」，把刚确认的轮盘搅乱）
                if time.time() - getattr(self, '_wheel_claim_at', 0) < 3:
                    self.sleep(0.2)
                    continue

            # 技能宏开火与 in_team 检测解耦（21:29 实测：第二局 in_team 误判 False
            # 后 handle_in_mission 整个不跑 → 技能宏停摆。武装状态=已进关且本局
            # 未结算，期间按节奏持续开火，结算计数后自动停）
            if self.runtime_state.get("start_time", 0) and not self._result_counted:
                if self._slot_configs():
                    self._fire_skill_slots()

            # 共享流程内部等待超时（如 01:46 密函奖励确认 20s 超时）只跳过
            # 本轮绝不崩任务（与探险二十改同款兜底）
            try:
                _status = self.handle_mission_interface(stop_func=self.stop_func)
            except TaskDisabledException:
                raise
            except WaitFailedException as e:
                self.log_warning(f'共享界面处理等待超时（忽略并重试）：{e}')
                self.sleep(1)
                continue
            # 停滞看门狗（12-20 00:25 实测：第 101 关结算页连点「再次进行」17 次
            # 全部落空——真实输入通道要求游戏前台，焦点被其他窗口抢走后点击无效，
            # 结算只能等 69 秒自动退出 → 游戏流落到委托页/主城 → 死循环 14 分钟
            # 直到用户手动停止。60 秒无实质进展 = 自动拉回前台自愈。
            # 12-20 五小时卡死升级：拉完必须验证，失败要响铃——护送旧版盲拉
            # 265 次全部无效（RDP 断开锁屏），无声死循环到用户手动发现）
            _now = time.time()
            if _now - self._last_progress > 60:
                self._last_progress = _now
                self.log_info_notify('任务 60 秒无实质进展 → 自动把游戏窗口拉回前台再试'
                                     '（防点击/按键因焦点丢失而失效）')
                if self.try_bring_to_front():
                    self._stall_pulls = 0
                else:
                    self._stall_pulls += 1
                    if self.screen_locked():
                        self.log_info_notify('拉前台失败：检测到屏幕已锁定/RDP 已断开。'
                                             '锁屏状态下脚本输入全部无效，请解锁屏幕'
                                             '或保持远程桌面连接')
                    if self._stall_pulls >= 3:
                        self.soundBeep()
                        self.log_info_notify('连续 3 次拉回前台失败（约 3 分钟）：请人工检查。'
                                             '常见原因：RDP 远程断开/锁屏、全屏弹窗遮挡、游戏崩溃')
            if _status == Mission.START:
                self.wait_until(self.in_team, time_out=30)
                self.init_all()
                self._last_progress = time.time()
                self.handle_mission_start()
            elif _status == Mission.STOP:
                pass
            elif _status == Mission.CONTINUE:
                pass
            else:
                # 空转提示：界面不认识时给用户可见反馈，避免「点了没反应」
                now = time.time()
                if now - last_hint > 20:
                    self.log_info("等待任务界面中：请把游戏停在「驱离任务」的开始界面"
                                  "（委托手册里选中驱离任务），脚本会自动接管；"
                                  "游戏窗口请保持 16:9 比例（如 1600x900）且不要最小化")
                    last_hint = now
                    self._stuck_count += 1
                    if self._stuck_count % 3 == 0:
                        # 未知界面连续卡住 ~60 秒：先存证据帧，拉回前台再按 Esc
                        # 脱困（00:25 结算失效同因：焦点被抢时 Esc 同样落空，
                        # 只按 Esc 不拉前台 = 白按）
                        self._dump_unknown_frame()
                        self.try_bring_to_front()
                        self.send_key('esc')
                    if self._stuck_count % 9 == 0:
                        # ~3 分钟仍未脱困：响铃提醒用户，别再无声死循环
                        self.soundBeep()
                        self.log_info_notify('未知界面已卡约 3 分钟：游戏不在「驱离任务」开始界面。'
                                             '证据帧已存 debug_frames/，请查看游戏停在了哪里')

            self.sleep(0.1)

    def _count_result_if_any(self):
        """结算页出现即计一次完成；达到「刷几次」上限则优雅结束任务。"""
        if self._result_counted:
            return
        if self.find_result_again_btn() or self.ocr(
                box=self.screen_box('RESULT_AGAIN_AREA'),
                match=re.compile("再次进行"), threshold=0.8):
            self._result_counted = True
            self.completed += 1
            self._last_progress = time.time()
            # 一局结束：重置超时看门狗（21:07 实测：第 2 局经共享「再次进行」
            # 路径重进关时不走 START 分支，start_time 残留第 1 局时刻，
            # 看门狗把结算+轮盘时间全算进去 → 第 2 局刚开打就误判超时
            # give_up_mission 点放弃挑战）
            self.init_for_next_round()
            limit = int(self.config.get('刷几次', 0))
            if limit > 0:
                self.log_info(f'本关完成：已完成 {self.completed}/{limit} 次')
                if self.completed >= limit:
                    self.soundBeep()
                    self.log_info_notify(f'已刷满 {limit} 次驱离，任务结束')
                    self.disable()  # 必须：否则框架 continue 后会再次调度本任务重跑
                    raise TaskDisabledException
            else:
                self.log_info(f'本关完成：已完成 {self.completed} 次（无限刷模式）')

    def init_all(self):
        self.init_for_next_round()
        self.current_round = 0
        self._mission_started = False
        # 新一轮：按键宏槽位状态复位
        self._pressed = [0] * SLOTS
        self._next_time = [0.0] * SLOTS

    def init_for_next_round(self):
        self.init_runtime_state()
        # 新一局重新应用挂机走位（21:29 实测：驱离进关从来不走 START 分支，
        # _mission_started 残留 True 导致第 2 局起跳过复位/前进走位）
        self._mission_started = False
        # 技能「按几次」配额每局独立（21:51 实测：第二局已进入关卡但一把技能
        # 都不放 —— 结算「再次进行」重进不走 START 分支的 init_all，_pressed
        # 残留第一局已按次数，第二局配额直接判满被跳过。本方法是每局边界
        # （开局 init_all / 结算计数 / 再次进行）的必经点，在这里复位两条
        # 进关路径都覆盖）
        self._pressed = [0] * SLOTS
        self._next_time = [0.0] * SLOTS

    def init_runtime_state(self):
        self.runtime_state = {"start_time": 0}

    def _dump_unknown_frame(self):
        """未知界面卡住时留证据：存整帧到 logs/hold_debug/ + 全屏 OCR 文本入日志。

        （12-14 14:15 实证：放弃本关后游戏停在不认识的界面，主循环干等 51 秒
        直到用户手动停止——与扼守 12-11 18:24 同款问题，先拿事实再修。）"""
        tag = time.strftime('%H%M%S')
        try:
            frame = self.frame
            if frame is not None:
                d = os.path.join('logs', 'hold_debug')
                os.makedirs(d, exist_ok=True)
                cv2.imwrite(os.path.join(d, f'expulsion_unknown_{tag}.png'), frame)
        except Exception as e:
            self.log_warning(f'诊断帧保存失败：{e}')
        try:
            hits = self.ocr()
            texts = ' | '.join((getattr(h, 'name', '') or '') for h in hits[:30])
            self.log_info(f'未知界面OCR: {texts}')
        except Exception as e:
            self.log_warning(f'未知界面OCR失败：{e}')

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

    def handle_in_mission(self):
        if self.runtime_state["start_time"] == 0:
            if not self.move_on_begin():
                return
            self.runtime_state["start_time"] = time.time()
            self.count += 1
            # 进关延迟：等角色落地后再开始按键
            delay = max(0.0, float(self.config.get('进关延迟秒', 2.0)))
            self._next_time = [time.time() + delay] * SLOTS
            slots = self._slot_configs()
            if slots:
                self.log_info(f'已进入关卡，将于 {delay} 秒后开始按键'
                              f'（{len(slots)} 个技能槽）')

        if time.time() - self.runtime_state["start_time"] >= self.config.get("超时时间", 120):
            self.log_info("已经超时，重开任务...")
            # 不用共享 give_up_mission（点完确定阻塞等详情页 60 秒，失败结算页
            # 25 秒自动退出没人点「再次进行」→ 干等到用户手动停，12-14 14:15 实证）。
            # 改用探险同款：exit_mission 只管放弃，自己盯结算窗口点「再次进行」
            try:
                self.exit_mission()
            except TaskDisabledException:
                raise
            except Exception as e:
                self.log_warning(f'放弃动作未完全成功（继续等结算页）：{e}')
            self.settle_after_giveup()
            # 失败局不计数；但必须复位看门狗/技能配额，否则 start_time 残留
            # → 下一关刚进就再次误判超时
            self.init_for_next_round()
            self._result_counted = True
            return
        # 技能开火已移至 do_run 主循环（与 in_team 检测解耦，21:29 实测第二局停摆修复）

    def _fire_skill_slots(self):
        """按键宏式放技能：进关延迟后立即首按，之后按释放频率循环，按几次用完即停。"""
        slots = self._slot_configs()
        if not slots:
            return
        now = time.time()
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

    def handle_mission_start(self):
        self.sleep(2)
        self.log_info("任务开始")

    def stop_func(self):
        pass
