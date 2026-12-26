# -*- coding: utf-8 -*-
"""自动调停（OCR 动态导航+视觉瞄准射击版，2026-12-14 用户定案全流程）。

完整流程（用户 16:44 五张截图定案）：
    详情页点「开始挑战」进关
    -> OCR 扫描世界标记「操作装置」+ 距离米数 → 平移对准 + W 脉冲前进
       （右侧出现「F 暴露引信」提示才算到位——注意调停提示文字与探险的
       「F 操作」不同，到位判据覆写为 OCR「引信」）
    -> F 交互 → 解谜轮盘界面 → 「快速破解 F」图标出现按 F 解密（复用探险）
    -> 打柱子阶段（20-12-14 用户定案：弃视觉瞄准方案）：
       解锁完成后延迟 1 秒按 Q 释放技能（Q 有 2-3 秒前摇，等待 2 秒）
       → 按住 W 前进 2 秒 → 等左上「可前往撤离点」绿标出现
    -> 绿标出现按 Z 传送撤离
    -> 委托完成结算 → 点「再次进行」→ 选择倍率书 → 循环（复用共享流程）

继承 AutoEndlessExploration：主循环/结算/防崩全套复用，覆写局内三阶段。
"""
import ctypes
import re
import time

from src.tasks.AutoEndlessExploration import (
    AutoEndlessExploration, NavigationError,
)

# 调停自有交互/解密设施（2026-12-25：探险删除 F 检测后自包含，不再跨任务依赖）
QUICK_DECODE_THRESHOLD = 0.6   # 「快速破解」OCR 置信度阈值（离线实测 1.00）
QUICK_DECODE_TIMEOUT = 15      # 等图标出现/消失的最长时间（秒）
# 「F 操作」交互提示固定 HUD 区 & 任务追踪文本静态区（世界标记过滤）
PROMPT_REGION = (900, 400, 1320, 520)  # (x0, y0, x1, y1) @1600x900
QUEST_TEXT_REGION = (200, 120, 520, 450)


class AutoMediation(AutoEndlessExploration):
    """自动调停：单张固定地图，OCR 导航到操作装置 -> 解密 -> 挂机循环。"""

    # 导航参数（类常量，调优改这里）
    CENTER_X_FRAC = 0.5     # 目标对准的屏幕横向位置
    TURN_TAP_S = 0.15       # 单次平移修正时长
    TURN_MAX_S = 0.6        # 平移修正时长上限（连续同向自适应）
    MISS_GRACE_S = 12.0     # 标记持续不在屏上的宽限秒数（期间脉冲前进搜索）
    WALK_BURST_S = 1.2      # 单次前进脉冲时长
    BEHIND_Y_FRAC = 0.82    # 标记中心掉到屏幕下部该比例 = 机关在身后（走过头）

    # 主循环空闲提示覆写（调停详情页是「开始挑战」，不是「选择密函」）
    WAIT_HINT = ("等待任务界面中：请把游戏停在调停任务详情页，"
                 "脚本会自动点「开始挑战」进关；"
                 "游戏窗口请保持 16:9 比例（如 1600x900）且不要最小化")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = "自动调停"
        self.description = ("刚需巧手和遁逃，队友携带高练度远程武器，可以帮忙快速打掉烟花")
        # 清掉探险地图识别/路线回放专属配置（调停单张固定地图用不到）
        for k in ('电梯前进秒', '回放压缩空隙秒', '回放输入方式', '复位角色'):
            self.default_config.pop(k, None)
            self.config_description.pop(k, None)
            self.config_type.pop(k, None)
        self.default_config['导航超时秒'] = 150.0
        self.config_description['导航超时秒'] = ('OCR 导航到操作装置超过此秒数判失败，'
                                                '放弃本局重开')
        self.default_config['转向阈值像素'] = 140
        self.config_description['转向阈值像素'] = ('标记偏离屏幕中心超过此像素才平移修正'
                                                 '（调小更贴线但左右抖动）')
        self.default_config['单局超时秒'] = 300.0
        self.config_description['单局超时秒'] = ('进关后超过此秒数仍未撤离，判卡死放弃本局重开'
                                                '（含导航+解密+打柱子全程）')
        # 探险的「超时时间」(120s) 对调停太短：打柱子全程可能超 2 分钟
        self.default_config.pop('超时时间', None)

        # 打柱子 Q 技能流时序（20-12-14 用户定案，弃视觉瞄准方案）
        self.default_config['按Q延迟秒'] = 1.0
        self.config_description['按Q延迟秒'] = '解锁完成后延迟几秒按 Q 释放技能'
        self.default_config['Q前摇等待秒'] = 2.0
        self.config_description['Q前摇等待秒'] = '按 Q 后等技能前摇的秒数（前摇约 2-3 秒）'
        self.default_config['前进时长秒'] = 2.0
        self.config_description['前进时长秒'] = 'Q 技能释放后按住 W 前进的秒数'

        # 导航运行态
        self._last_turn_key = None    # 上次平移方向（连续同向自适应加长）
        self._turn_streak = 0         # 同方向连续修正次数

        # 打柱子阶段运行态
        self._pillar_started = False  # 本局是否已执行 Q 技能序列（只执行一次）
        self._last_z_at = 0.0         # 上次按 Z 传送时刻（防重复）

    def init_all(self):
        """新局入口：复位导航与打柱子状态（探险 init_all 之上追加）。"""
        super().init_all()
        self._last_turn_key = None
        self._turn_streak = 0
        self._pillar_started = False
        self._last_z_at = 0.0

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
            return True
        if self._skill_bar_visible():
            return True
        return self._pillar_hp_visible()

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
    # 到位判据覆写：调停提示是「F 暴露引信」（探险是「F 操作」模板，文字不同
    # 模板必失配）。改用 PROMPT_HUD_AREA 小区域 OCR——区域小（420x120）单拍
    # 30-100ms，脉冲走 + 停步间隙检测可接受，走过头有 S 后退兜底
    # ------------------------------------------------------------------
    def _prompt_visible_fast(self):
        self.next_frame()
        try:
            hit = self.ocr(box=self.screen_box('PROMPT_HUD_AREA'),
                           match=re.compile('引信'), threshold=0.6)
        except Exception:
            return False
        return bool(hit)

    # ------------------------------------------------------------------
    # 战斗阶段覆写：调停解密后 = 打柱子 → Z 传送撤离（替代探险技能挂机）
    # ------------------------------------------------------------------
    def _handle_combat_phase(self):
        # 局内总看门狗（探险 120s 对调停打柱子流程太短，放宽）
        if time.time() - self._level_start_time >= float(
                self.config.get('单局超时秒', 300.0)):
            self.log_info('本局超时，放弃重开')
            self._skip_count_next = True  # 超时放弃属失败，不计数
            self._give_up_and_restart()
            return
        self._pillar_phase()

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

    def _pillar_phase(self):
        """打柱子（20-12-14 用户定案 Q 技能流，弃视觉瞄准方案）。

        20:14 实测瞄准方案两连败：准星锁天花板红灯笼 + 相机抬上去后搜索
        只会水平转身回不来。用户拍板整个舍弃，改为技能流：
        解锁完成后延迟「按Q延迟秒」按 Q 释放技能（Q 前摇约 2-3 秒，等
        「Q前摇等待秒」）→ 按住 W 前进「前进时长秒」→ 每帧检查左上
        「可前往撤离点」绿标，出现按 Z 传送撤离（4 秒防重复）。
        """
        # 1) Q 技能序列：本局只执行一次
        if not self._pillar_started:
            self._pillar_started = True
            self._ensure_game_front('放 Q 技能前')  # 47 改教训：最小化时按键不生效
            delay = max(0.0, float(self.config.get('按Q延迟秒', 1.0)))
            if delay > 0:
                self.log_info(f'解锁完成，{delay:.0f} 秒后放 Q 技能')
                self.sleep(delay)
            self.log_info('按 Q 释放技能打大烟花')
            self.send_key('q', down_time=0.1)
            # 前摇等待分片轮询（20:40 实锤：固定 after_sleep 阻塞期间绿标出现
            # 没人管，Z 迟到五六秒。绿标 = 柱子已被 Q 打爆，出现立即收尾）
            windup = max(0.0, float(self.config.get('Q前摇等待秒', 2.0)))
            end = time.time() + windup
            while time.time() < end:
                if self._escape_ready():
                    self.log_info('Q 技能已打爆柱子（绿标出现），跳过前摇等待直接撤离')
                    return  # 下一拍主循环走按 Z 分支
                self.sleep(0.4)
            # W 前进同样分片：每 0.5 秒查一次绿标，出现立即中断
            walk = max(0.0, float(self.config.get('前进时长秒', 2.0)))
            end = time.time() + walk
            while time.time() < end:
                if self._escape_ready():
                    self.log_info('绿标出现，中断 W 前进直接撤离')
                    return
                burst = min(0.5, end - time.time())
                if burst > 0:
                    self.send_key('w', down_time=burst)
            return
        # 2) 等绿标：「可前往撤离点」出现 → 按 Z 快速撤离（4 秒防重复）
        if self._escape_ready():
            if time.time() - self._last_z_at > 4.0:
                self.log_info('「可前往撤离点」出现，按 Z 传送撤离')
                self.send_key('z', down_time=0.15, after_sleep=1.0)
                self._last_z_at = time.time()

    # ------------------------------------------------------------------
    # 导航阶段（覆写探险：优先回放用户录制的「调停」路线，无路线退 OCR 导航）
    # ------------------------------------------------------------------
    def _run_movement_phase(self):
        self._ensure_game_front('走位开始前')  # 19:32 实证：最小化时 F 交互不生效
        delay = max(0.0, float(self.config.get('进关延迟秒', 2.0)))
        if delay > 0:
            self.log_info(f'已进入关卡，{delay} 秒后开始走位')
            self.sleep(delay)
        try:
            # 17:09 用户定案：走到交互装置的移动逻辑改用路线录制器自己录
            # （route_recorder 选「调停」录制，存 mod/endless_routes/调停.json）。
            # 有录制路线=按时序回放；没录=退回 OCR 动态导航兜底
            if self._play_recorded_route('调停'):
                self.log_info('路线回放完成，开始 F 交互（暴露引信）')
            else:
                self.log_info('无「调停」录制路线（mod/endless_routes/调停.json），'
                              '本次退回 OCR 动态导航；用路线录制器录一版后自动切换')
                self._ocr_navigate()
        except NavigationError as e:
            self._on_move_failure(f'走位阶段失败：{e}')
            return
        try:
            self._walk_and_interact()
        except NavigationError as e:
            # 交互失败（10 秒解密保险/重试轮全落空）：放弃重开，不崩任务
            self._on_move_failure(f'交互阶段失败：{e}')
            return
        # 与探险一致：解锁后武装技能延迟（首局路径专用，勿删）
        delay = max(0.0, float(self.config.get('技能延迟秒', 1.0)))
        self._skills_ready_time = time.time() + delay

    def _ocr_navigate(self):
        """OCR 动态导航：扫描「操作装置」标记 -> 平移对准 -> 脉冲前进。

        纪律（探险/扼守双任务实证教训）：
        - 按住 W 期间绝不跑 OCR，只用「F 操作」模板快检（_walk_burst 内置）
        - 到位判定只认右侧「F 操作」提示，距离数字不算（用户定案）
        - 标记掉到屏幕下部 = 机关在身后/脚下，后退修正而非继续前进
        - 全程有看门狗，超时抛 NavigationError 走放弃重开（永不自停）
        """
        deadline = time.time() + float(self.config.get('导航超时秒', 150.0))
        turn_px = float(self.config.get('转向阈值像素', 140))
        miss_since = None
        self.log_info('开始 OCR 导航：扫描「操作装置」世界标记')
        while time.time() < deadline:
            if not self.in_team():
                return  # 已不在局内，交还主循环处理
            if self._prompt_visible_fast():
                self.log_info('「F 操作」提示已出现，导航完成')
                return
            scan = self._scan_device()
            if scan is None:
                # 标记不在屏上：前进搜索（社区版经验：出生朝向大致正确，走一小段即见）
                now = time.time()
                if miss_since is None:
                    miss_since = now
                    self.log_info('标记暂不在屏上，脉冲前进搜索…')
                if now - miss_since > self.MISS_GRACE_S:
                    raise NavigationError(
                        f'{self.MISS_GRACE_S:.0f} 秒未看到「操作装置」标记')
                if self._walk_burst(self.WALK_BURST_S):
                    self.log_info('搜索前进中「F 操作」提示出现，导航完成')
                    return
                continue
            miss_since = None
            cx, cy, dist, prompt = scan
            if prompt:
                return  # 提示已在，交 _walk_and_interact
            h, w = self.frame.shape[:2]
            dx = cx - w * self.CENTER_X_FRAC
            # 走过头：标记掉到屏幕下部且距离很近/读不到（机关在身后）
            if cy > h * self.BEHIND_Y_FRAC and (dist is None or dist < 5):
                self.log_info('标记落到屏幕下部（机关在身后/脚下），后退修正')
                self.send_key('s', down_time=0.4, after_sleep=0.2)
                continue
            # 水平对准：偏移超阈值才修正；连续同向说明幅度不够，逐步加长
            if abs(dx) > turn_px:
                key = 'a' if dx < 0 else 'd'
                if key == self._last_turn_key:
                    self._turn_streak += 1
                else:
                    self._turn_streak = 1
                    self._last_turn_key = key
                dur = min(self.TURN_MAX_S,
                          self.TURN_TAP_S * (1 + self._turn_streak // 2))
                self.log_info(f'标记偏{"左" if dx < 0 else "右"} {abs(dx):.0f}px，'
                              f'平移 {key.upper()} {dur:.2f} 秒修正')
                self.send_key(key, down_time=dur, after_sleep=0.15)
                continue
            # 已对准：脉冲前进（内置 F 提示快检，出现即停并返回 True）
            if self._walk_burst(self.WALK_BURST_S):
                self.log_info('前进中「F 操作」提示出现，导航完成')
                return
        raise NavigationError('OCR 导航超时（导航超时秒）')

    def _ensure_game_front(self, why):
        """游戏窗口最小化/不可见时自动切回前台。

        19:32 实证：窗口 19:32:07 起就是最小化状态（visible:False），回放
        WASD 碰巧能进但交互 F 石沉大海（Unreal 最小化时不处理交互键），
        两次 F 全部无效——用户看到窗口弹到前台时 F 提示还在，误以为脚本
        没按 F。按 F 前必须确保游戏可见。
        """
        hwnd_w = self.hwnd
        hwnd = hwnd_w.hwnd if hwnd_w else 0
        if not hwnd:
            return
        if not getattr(hwnd_w, 'visible', True) or ctypes.windll.user32.IsIconic(hwnd):
            self.log_warning(f'游戏窗口最小化/不可见（{why}），已自动切回前台；'
                             '任务运行期间请勿最小化游戏窗口')
            self._bring_game_to_front(hwnd)
            time.sleep(0.6)

    def _walk_and_interact(self):
        """调停版交互收尾：「F 暴露引信」提示出现才按 F（覆写探险版）。

        19:32 实证两个坑：
        - 探险继承的「操作装置标记消失=解锁完成」在调停是**假阳性**——
          路线回放只重放键盘不重放鼠标视角，视角停在出生朝向，位置到了
          但脸不对着装置，F 按了不触发，标记扫不到被误判成功直接跳进
          打柱子阶段
        - 修法：对准（A/D 平移修正，复用 OCR 导航同款逻辑）→ 提示出现
          → 按 F → 等解密界面；提示从未出现且窗口耗尽 → 判失败放弃重开，
          绝不凭「标记消失」放行
        """
        deadline = time.time() + 25.0
        turn_px = float(self.config.get('转向阈值像素', 140))
        interact_key = self.get_interact_key()
        zone = self.screen_box('QUICK_DECODE_AREA')
        pattern = re.compile('快速破解')
        while time.time() < deadline:
            if not self.in_team():
                return  # 已不在局内，交还主循环处理
            self._ensure_game_front('F 交互前检查')  # 最小化时 F 按键不生效
            self.next_frame()
            if not self._prompt_visible_fast():
                scan = self._scan_device()
                if scan is None:
                    # 标记不在屏上（可能贴脸/在身后）：小步前进找提示
                    if self._walk_burst(0.6):
                        continue  # 前进中提示出现，下轮按 F
                    continue
                cx, cy, dist, _prompt = scan
                h, w = self.frame.shape[:2]
                dx = cx - w * self.CENTER_X_FRAC
                if abs(dx) > turn_px:
                    # 视角没对准装置（回放不重放鼠标视角的典型症状）：平移修正
                    key = 'a' if dx < 0 else 'd'
                    dur = min(self.TURN_MAX_S, self.TURN_TAP_S * 2)
                    self.log_info(f'视角未对准装置（偏{"左" if dx < 0 else "右"}'
                                  f' {abs(dx):.0f}px），平移 {key.upper()} {dur:.2f} 秒')
                    self.send_key(key, down_time=dur, after_sleep=0.15)
                    continue
                if cy > h * self.BEHIND_Y_FRAC and (dist is None or dist < 5):
                    self.log_info('装置在身后（标记落屏幕下部），后退修正')
                    self.send_key('s', down_time=0.4, after_sleep=0.2)
                    continue
                # 已对准但提示没出：距离还差，脉冲前进（内置引信提示快检）
                if self._walk_burst(self.WALK_BURST_S):
                    self.log_info('前进中「F 暴露引信」提示出现')
                continue
            # 提示已出现：按 F，等解密界面（快速破解图标）
            self.log_info('「F 暴露引信」提示已出现，按 F 交互')
            self.send_key(interact_key, down_time=0.1, after_sleep=0.8)
            poll_end = time.time() + 2.5
            while time.time() < poll_end:
                self.next_frame()
                if self.ocr(box=zone, match=pattern, threshold=QUICK_DECODE_THRESHOLD):
                    self.log_info('解密界面已出现（快速破解图标）')
                    if self._quick_decode(interact_key):
                        self._move_failures = 0
                        return True  # 快速解密完成
                    break  # 图标闪现即消失：回外循环复核提示
            # 解密界面没出现：提示可能还在（F 没触发）→ 回外循环重按
        raise NavigationError(
            '25 秒内未完成 F 交互（「F 暴露引信」提示/解密界面始终未出现）')

    # ------------------------------------------------------------------
    # 调停自有导航设施（自包含，探险侧已按用户定案删除 F 检测）
    # ------------------------------------------------------------------
    def _walk_burst(self, duration):
        """按住 W 前进最多 duration 秒，期间快检「F 暴露引信」提示；出现即停。

        12-25 用户定案删除跳跃设施：原 jump 参数/分支自引入以来无任何调用方
        启用（4 个调用点全只传时长），send_key('space') 是不可达死代码。
        """
        self.send_key_down('w')
        try:
            end = time.time() + duration
            while time.time() < end:
                if self._prompt_visible_fast():
                    return True
            return self._prompt_visible_fast()
        finally:
            self.send_key_up('w')

    def _scan_device(self):
        """一次 OCR 找「操作装置」标记、距离米数与交互提示。

        返回 (标记中心x或None, 中心y或None, 距离米数或None, 提示可见bool)；
        标记与提示都不存在返回 None。静态任务文本区内的候选降级。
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
                device_candidates.append(b)
            elif '操作' in name:
                bx, by = b.center()
                if (PROMPT_REGION[0] <= bx <= PROMPT_REGION[2]
                        and PROMPT_REGION[1] <= by <= PROMPT_REGION[3]):
                    prompt_boxes.append(b)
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
        """等右下角「快速破解 F」图标出现才按 F，再等图标消失。"""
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
                self.sleep(0.6)
                continue
            if pressed:
                self.log_info('快速破解图标已消失，解密完成')
                return True
            self.sleep(0.5)
        if pressed:
            raise NavigationError('按 F 后「快速破解」图标未消失，解密可能未完成')
        return False
