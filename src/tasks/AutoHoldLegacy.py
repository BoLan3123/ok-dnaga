# -*- coding: utf-8 -*-
"""自动扼守（旧地图）：路线录制回放版扼守。

与「自动扼守（新地图）」功能完全一致（进图→到防御点→按键宏挂机→行动抉择→
循环），唯一区别是**移动逻辑**：不做 OCR 视觉走位，改为回放用户用
route_recorder.py 录制的固定路线（选项：扼守旧地图）。

单轮流程：
    1. 停在「扼守/无尽」详情页 → 共享流程点「开始任务」进图（父类主循环）
    2. 确认进入地图（in_team / 任务文本）后回放「扼守旧地图」路线（阻塞）
    3. 回放完成后逐帧只做「保护探险家」到达检测——**绝不盲走**
       （路线已把角色带到防御点，多走一步都可能出位）
    4. 到达 → protect 阶段：贴近（默认关）+ 技能槽挂机 → 行动抉择 →
       继续挑战 → 再进图 → 每轮重新回放路线 → 循环
    5. 每轮超时看门狗沿用父类「每轮超时秒」：路线没跑通/文本一直不切，
       超时放弃本局重开，不会卡死

多地图扩展预留：路线按地图名存 mod/hold_routes/<地图名>.json；
当前单图用 HOLD_ROUTE_NAME，后续加地图识别后改 _current_map 即可。
"""
import os
import re
import time

from qfluentwidgets import FluentIcon

from src.tasks.AutoEndlessHold import AutoEndlessHold
from src.tasks.AutoEndlessExploration import AutoEndlessExploration as _Exp

# 复用探险已验证的路线回放全套（键码表/后台消息/前台真实按键/自动判定通道），
# 只把路线目录换成扼守旧地图专属目录
_VK = _Exp._VK
_post_key = _Exp._post_key
_bring_game_to_front = _Exp._bring_game_to_front
_play_recorded_route = _Exp._play_recorded_route


class AutoHoldLegacy(AutoEndlessHold):

    ROUTE_DIR = os.path.normpath(os.path.join(
        os.path.dirname(__file__), '..', '..', 'mod', 'hold_routes'))
    HOLD_ROUTE_NAME = '扼守旧地图'   # 当前单图路线名（多地图化后由地图识别决定）

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.icon = FluentIcon.FLAG
        self.name = "自动扼守（旧地图）"
        self.description = ("全自动；进图后回放路线录制器录制的固定走法（不走 OCR 视觉移动），"
                            "到达「保护探险家」后按键宏放技能，打满每局轮次点撤离循环")
        # 路线由用户录制到准确点位：默认关闭到达后的 OCR 贴近移动（0=不贴近），
        # 防止旧地图上盲走 W 出位；需要贴近时可在配置里手动调大
        self.default_config['到达距离米'] = 0.0
        self.config_description['到达距离米'] = ('到达防御点后继续贴近目标的距离(米)；'
                                                '0=不贴近（旧地图路线已录到点位，推荐保持 0）')
        # 路线回放配置（与探险同名同义）
        self.default_config['回放输入方式'] = '自动(组合键图切前台)'
        self.config_description['回放输入方式'] = ('自动=路线含组合键(shift/ctrl)时走真实按键前台，'
                                                  '纯单键走后台消息可挂后台；也可强制指定')
        self.config_type['回放输入方式'] = {'type': 'drop_down',
                                            'options': ['自动(组合键图切前台)', '真实按键(前台)', '后台消息']}
        self.default_config['回放压缩空隙秒'] = 0.0
        self.config_description['回放压缩空隙秒'] = ('回放时超过此秒数的停顿被压缩到该值'
                                                    '（0=不压缩，完全按录制时序）')
        self.default_config.pop('跳跃间隔秒', None)   # 不再盲走，跳跃无意义

        self._no_walk = False         # True=抑制父类盲走（路线已回放、等到达文本）
        self._route_played = False    # 本轮路线是否已回放（每轮重进图后复位）

    # ------------------------------------------------------------------
    # 移动逻辑替换：路线回放代替 OCR 走位
    # ------------------------------------------------------------------
    def _reset_approach(self):
        super()._reset_approach()
        # 每轮（新局/轮次过渡重进图）都要重新回放路线
        self._route_played = False

    def _move_forward(self):
        """旧地图版：路线回放后的等待期绝不盲走。

        父类「未到达」分支每帧调 _move_forward 盲走 W——新地图靠 OCR 判定
        持续前进没问题；旧地图角色已被路线带到防御点，等待「保护探险家」
        文本切换期间任何多余移动都可能出位。protect 阶段的贴近移动
        （_refine_approach，默认关）不受影响。
        """
        if self._no_walk:
            return
        super()._move_forward()

    def _handle_hold_phase(self):
        """局内阶段机（旧地图版）：首轮回放路线，之后父类逻辑+移动抑制。"""
        if self._phase == 'protect':
            super()._handle_hold_phase()   # protect 阶段全套沿用父类
            return
        if self._route_played:
            # 路线已回放：抑制父类盲走分支，逐帧只做到达检测/看门狗
            self._no_walk = True
            try:
                super()._handle_hold_phase()
            finally:
                self._no_walk = False
            return
        # 本轮首次：回放录制路线（阻塞，回放期间不识别）
        self._route_played = True
        self._phase = 'move'
        if not self._play_recorded_route(self.HOLD_ROUTE_NAME):
            self.log_warning(
                f'未找到路线文件 mod/hold_routes/{self.HOLD_ROUTE_NAME}.json ——'
                f'请先用路线录制器（地图选项：{self.HOLD_ROUTE_NAME}）录制；'
                f'本轮将空转至「每轮超时秒」后放弃重开')
