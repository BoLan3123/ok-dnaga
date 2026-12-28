# -*- coding: utf-8 -*-
"""自动调停（路线回放全流程版，2026-12-27 用户定案）。

完整流程：
    详情页点「开始挑战」进关
    -> 按录制时序回放「调停」路线（mod/endless_routes/调停.json，
       含走位 + F 交互 + 解密 + 按 Q 打柱子全部键盘动作）
    -> 回放完成后站桩不动
    -> 每拍 OCR 查左上「可前往撤离点」（_escape_ready）
    -> 出现按 Z 传送撤离
    -> 整局保底超时（「单局超时秒」，进关起算）→ 超时放弃重开
    -> 委托完成结算 → 点「再次进行」→ 循环（复用共享流程）

继承 AutoEndlessExploration：主循环/结算/防崩全套复用，覆写局内两阶段。
"""
import re
import time

from src.tasks.AutoEndlessExploration import (
    AutoEndlessExploration, NavigationError,
)


class AutoMediation(AutoEndlessExploration):
    """自动调停：单张固定地图，路线回放全流程 -> 站桩等绿标 -> Z 撤离循环。"""

    # 主循环空闲提示覆写（调停详情页是「开始挑战」，不是「选择密函」）
    WAIT_HINT = ("等待任务界面中：请把游戏停在调停任务详情页，"
                 "脚本会自动点「开始挑战」进关；"
                 "游戏窗口请保持 16:9 比例（如 1600x900）且不要最小化")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = "自动调停"
        self.description = ("推荐使用黎色主控，刚需巧手和遁逃，队友携带高练度远程武器，可以帮忙快速打掉烟花")
        # 清掉探险继承但调停用不到的面板配置（2026-12-27 用户定案）：
        # - 探险路线回放专属 4 键
        # - 「每局轮次」：轮次抉择屏是探险/扼守机制，调停单图一柱子触发不了
        # - 「技能延迟秒/技能1..4/释放频率/按几次」：探险按键宏不会运行
        # - 走位/交互/按 Q 全部录进路线后，原 Q 技能流三配置（按Q延迟秒/
        #   Q前摇等待秒/前进时长秒）随之删除
        dead_keys = ['电梯前进秒', '回放压缩空隙秒', '回放输入方式', '复位角色',
                     '每局轮次', '技能延迟秒',
                     '按Q延迟秒', 'Q前摇等待秒', '前进时长秒']
        for i in range(1, 5):  # SLOTS = 4（探险技能槽数量）
            dead_keys += [f'技能{i}', f'技能{i}.释放频率', f'技能{i}.按几次']
        for k in dead_keys:
            self.default_config.pop(k, None)
            self.config_description.pop(k, None)
            self.config_type.pop(k, None)
        self.default_config['单局超时秒'] = 300.0
        self.config_description['单局超时秒'] = ('进关后超过此秒数仍未撤离，判卡死放弃本局重开'
                                                '（整局保底：含路线回放+打柱子+站桩等待）')
        # 探险的「超时时间」(120s) 对调停太短：打柱子全程可能超 2 分钟
        self.default_config.pop('超时时间', None)

        # 站桩撤离运行态
        self._last_z_at = 0.0         # 上次按 Z 传送时刻（防重复）
        self._replay_done = False     # 本局回放是否已跑（战斗阶段自愈判据）
        self._out_since = 0.0         # 最近一次离队时刻（0=在队内，换关检测）

    def init_all(self):
        """新局入口：复位站桩撤离状态（探险 init_all 之上追加）。"""
        super().init_all()
        self._last_z_at = 0.0
        self._replay_done = False
        self._out_since = 0.0

    # ------------------------------------------------------------------
    # 局内信号覆写：in_team 模板在特效下会误判 False（扼守 12-14 00:02 同款坑）
    # ------------------------------------------------------------------
    def in_team(self):
        """模板判定 False 时用局内特征 OCR 兜底。

        16:58 实测：导航开始 6 秒 in_team() 翻 False，主循环掉进共享流程，
        find_esc_menu 把调停画面误判成 ESC 菜单点了「放弃任务」。
        局内信号二选一：
        - 右下技能栏「伤害/增益/支援」（导航/解密阶段恒在，19:32 实证
          **打柱子瞄准状态下技能栏隐藏**，光靠它会再次被误点放弃任务）
        - 顶部「大烟花」血条（打柱子阶段恒在，详情页/结算页均无）
        注意不能用左上任务文本（调停详情页文本与局内几乎一样）。
        """
        if super().in_team():
            return self._team_watch(True)
        if self._skill_bar_visible():
            return self._team_watch(True)
        return self._team_watch(False)

    def _team_watch(self, now_in):
        """离队→重新入队转换检测 = 新一关统一入口（18:13 实证修复）。

        共享界面流程代点「再次进行→开始挑战」时不调 init_all，
        _moved_this_level/_replay_done/_level_start_time 全部残留上一局
        → 新关直进战斗阶段跳过回放（站桩），看门狗还拿着上一局的计时器
        → 秒判超时放弃。挂在 in_team 上的转换检测不依赖任何点击路径，
        无论结算被哪条链抢走都能复位。离队需持续 8 秒以上才算真换关，
        防局内特效瞬间误判 in_team=False 造成中途重放。
        """
        now = time.time()
        if now_in:
            if self._out_since and now - self._out_since >= 8.0:
                self.log_info('新一关开始（离队超 8 秒后重新入队），复位本局状态')
                self._moved_this_level = False
                self._replay_done = False
                self._level_start_time = now
                self._last_z_at = 0.0
            self._out_since = 0.0
        elif not self._out_since:
            self._out_since = now
        return now_in

    def _skill_bar_visible(self):
        if self.frame is None:
            return False
        self.next_frame()
        try:
            hit = self.ocr(box=self.screen_box('MED_SKILL_AREA'),
                           match=re.compile('支援|增益|伤害'), threshold=0.6)
        except Exception:
            return False
        return bool(hit)

    # ------------------------------------------------------------------
    # 战斗阶段覆写：回放已含全部动作，站桩等绿标 → Z 传送撤离
    # ------------------------------------------------------------------
    def _handle_combat_phase(self):
        # 17:55 实证自愈兜底：共享界面流程代点「再次进行→开始挑战」链时不调
        # init_all，_moved_this_level 残留 True → 下一关直进战斗阶段跳过回放
        # （角色站桩不动，直到看门狗超时放弃）。回放没跑过就当场补跑一整遍
        if not self._replay_done:
            self._level_start_time = time.time()  # 看门狗从补跑时点起算
            self._run_movement_phase()
            return
        # 局内总看门狗（探险 120s 对调停打柱子流程太短，放宽）
        if time.time() - self._level_start_time >= float(
                self.config.get('单局超时秒', 300.0)):
            self.log_info('本局超时，放弃重开')
            self._skip_count_next = True  # 超时放弃属失败，不计数
            self._give_up_and_restart()
            return
        # 站桩等绿标：「可前往撤离点」出现 → 按 Z 快速撤离（4 秒防重复）
        if self._escape_ready():
            if time.time() - self._last_z_at > 4.0:
                self.log_info('「可前往撤离点」出现，按 Z 传送撤离')
                self.send_key('z', down_time=0.15, after_sleep=1.0)
                self._last_z_at = time.time()

    def _pillar_hp_visible(self):
        """顶部「大烟花」血条可见 = 打柱子目标在场。"""
        try:
            hit = self.ocr(box=self.screen_box('PILLAR_HP_AREA'),
                           match=re.compile('大烟花'), threshold=0.5)
        except Exception:
            return False
        return bool(hit)

    def _escape_ready(self):
        """左上任务文本区出现「可前往撤离点」= 柱子已打爆。

        20:41 实锤两个坑：探险的 QUEST_TEXT_REGION 是模块级变量没注册进
        SCREEN_BOX，screen_box() 取不到抛 AttributeError 被 except 吞掉，
        永远返回 False → Z 一次都不按；且其坐标 (200,120,520,450) 也盖不住
        绿字（实际在 (41,295)-(194,319) @1600）。改调停专用窄条
        MEDIATE_ESC_AREA。
        """
        try:
            hit = self.ocr(box=self.screen_box('MEDIATE_ESC_AREA'),
                           match=re.compile('撤离点'), threshold=0.5)
        except Exception:
            return False
        return bool(hit)

    # ------------------------------------------------------------------
    # 走位阶段（覆写探险：直接回放用户录制的「调停」全流程路线）
    # ------------------------------------------------------------------
    def _run_movement_phase(self):
        # 2026-12-27 用户定案：删除 _ensure_game_front 前台拉取。根因考证：
        # 窗口对象的 visible 属性实为 is_foreground()（hwnd_window.py:283），
        # 旧判断「游戏非前台→拉前台」把切窗口干别的事全误判成最小化，反复
        # 抢焦点扰民。按键通道本就是 PostMessage 后台消息，非最小化即生效；
        # 真最小化由框架 keepalive 5 秒还原+挪屏幕外兜底（globals.py）
        delay = max(0.0, float(self.config.get('进关延迟秒', 2.0)))
        if delay > 0:
            self.log_info(f'已进入关卡，{delay} 秒后开始走位')
            self.sleep(delay)
        try:
            # 17:09 用户定案：走到交互装置的移动逻辑用路线录制器录制的
            # 「调停」路线回放（mod/endless_routes/调停.json）。
            # 2026-12-27 用户定案：OCR 动态导航整体删除（已有录制路线，
            # 导航兜底无用武之地）；回放缺失/被拒=本局失败放弃重开
            if self._play_recorded_route('调停'):
                self._replay_done = True
                self.log_info('路线回放完成（含 F 交互/解密/按 Q），站桩等待撤离绿标')
            else:
                raise NavigationError(
                    '无「调停」录制路线（mod/endless_routes/调停.json）'
                    '或回放被拒，请用路线录制器录制全流程路线')
        except NavigationError as e:
            self._on_move_failure(f'走位阶段失败：{e}')
            return
