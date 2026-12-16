# -*- coding: utf-8 -*-
"""自动扼守（旧地图）：路线录制回放版扼守，支持多地图识别。

与「自动扼守（新地图）」功能完全一致（进图→到防御点→按键宏挂机→行动抉择→
循环），唯一区别是**移动逻辑**：不做 OCR 视觉走位，改为回放用户用
route_recorder.py 录制的固定路线。

单轮流程：
    1. 停在「扼守/无尽」详情页 → 共享流程点「开始任务」进图（父类主循环）
    2. 确认进入地图（in_team）后小地图模板匹配识别地图（扼守平地/狗洞/高台）
    3. 识别成功 → 回放该地图的录制路线 mod/hold_routes/<地图名>.json（阻塞）
    4. 回放完成后逐帧只做「保护探险家」到达检测——**绝不盲走**
       （路线已把角色带到防御点，多走一步都可能出位）
    5. 到达 → protect 阶段：贴近（默认关）+ 技能槽挂机 → 行动抉择 →
       继续挑战 → **同一局原地继续挂机（不重新识别、不重走路线）** → 循环
    6. 兜底：识别不出（没见过的新图）或该图没录路线 → 本轮直接退回
       父类 OCR 视觉走位导航（与「自动扼守（新地图）」相同），照常跑不空转
    7. 每轮超时看门狗沿用父类「每轮超时秒」：文本一直不切，超时放弃本局
       重开，不会卡死

新增地图三步（用户发截图+录路线后）：
    a. 截图左上角小地图多边形裁 130x130 → mod/hold_routes/minimap_xxx.png
    b. MAP_TEMPLATE_FILES 加 文件名→地图名 映射
    c. route_recorder.py MAPS 加地图名，用户录制 <地图名>.json
"""
import os
import time

import cv2
from qfluentwidgets import FluentIcon

from src.tasks.AutoEndlessHold import AutoEndlessHold
from src.tasks.AutoEndlessExploration import AutoEndlessExploration as _Exp

MAP_MATCH_THRESHOLD = 0.55   # 最高分最低门槛（战斗中波次图标会遮挡小地图，同图得分可能从 0.96 掉到 0.58）
MAP_MATCH_MARGIN = 0.05      # 相对领先判定：最高分须领先第二名至少该值；
                             # 同图遮挡场景领先明显（实测 0.579 vs 0.477），未见图三分数挤在一起不会命中
MAP_DETECT_WAIT = 8          # 识别最长等待秒数（进图加载/黑屏缓冲）


class AutoHoldLegacy(AutoEndlessHold):

    ROUTE_DIR = os.path.normpath(os.path.join(
        os.path.dirname(__file__), '..', '..', 'mod', 'hold_routes'))
    # 复用探险已验证的路线回放全套（键码表/后台消息/前台真实按键/回放主函数）。
    # 必须挂在类属性上 self 才调得到（AutoEndlessHold 不继承探险类）；
    # 两个静态方法需显式包回 staticmethod，否则会退化成实例方法多传 self
    _VK = _Exp._VK
    _post_key = staticmethod(_Exp._post_key)
    _bring_game_to_front = staticmethod(_Exp._bring_game_to_front)
    _play_recorded_route = _Exp._play_recorded_route
    # 小地图模板：文件名 → 地图名（路线文件同名 <地图名>.json）
    MAP_TEMPLATE_FILES = {
        os.path.join(ROUTE_DIR, 'minimap_pingdi.png'): '扼守平地',
        os.path.join(ROUTE_DIR, 'minimap_goudong.png'): '狗洞',
        os.path.join(ROUTE_DIR, 'minimap_gaotai.png'): '高台',
    }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.icon = FluentIcon.FLAG
        self.name = "自动扼守（旧地图）"
        self.description = ("全自动；进图后小地图识别地图（扼守平地/狗洞/高台），回放路线录制器"
                            "录制的固定走法（不走 OCR 视觉移动），到达「保护探险家」后按键宏放技能循环；"
                            "识别不出的新图或没录路线的图自动退回 OCR 视觉走位")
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
        self._map_templates = None    # 小地图模板懒加载缓存
        self._ocr_fallback = False    # True=本轮未识别/无路线，退回父类 OCR 视觉走位

    # ------------------------------------------------------------------
    # 移动逻辑替换：地图识别 + 路线回放代替 OCR 走位
    # ------------------------------------------------------------------
    def init_all(self):
        """新局复位（首次进图/每轮超时放弃重开/失败结算重开）：
        重新识别地图并回放路线。

        轮次过渡（继续挑战→委托手册→回到同一局）走父类 _reset_approach，
        **不复位** _route_played/_ocr_fallback——同图同点位，与「自动扼守
        （新地图）」一致：原地继续按键宏挂机，绝不重新识别、绝不重走路线
        （12-16 15:35 实证：轮次过渡后重放路线导致角色乱走）。
        """
        super().init_all()
        self._route_played = False
        self._ocr_fallback = False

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

    def _load_map_templates(self):
        """懒加载小地图灰度模板；文件缺失则跳过对应地图。"""
        if self._map_templates is not None:
            return self._map_templates
        self._map_templates = {}
        for path, name in self.MAP_TEMPLATE_FILES.items():
            tmpl = cv2.imread(path, 0)
            if tmpl is None:
                self.log_warning(f'小地图模板缺失：{path}（{name} 将无法识别）')
                continue
            self._map_templates[name] = tmpl
        return self._map_templates

    def _identify_map(self):
        """小地图模板匹配识别当前地图；失败返回 None（不抛异常，交给看门狗）。

        模板为小地图多边形本体 130x130 灰度图，在左上角 500x500 内滑动匹配
        （模板裁自含标题栏的窗口截图，运行帧无标题栏的 ~28px 垂直偏移由
        滑动匹配天然吸收）。三图离线交叉验证：自配 1.0，互配最高 0.54。
        """
        templates = self._load_map_templates()
        if not templates:
            self.log_warning('无可用小地图模板（mod/hold_routes/ 下模板缺失）')
            return None
        deadline = time.time() + MAP_DETECT_WAIT
        last_scores = {}
        while time.time() < deadline:
            if not self.in_team():
                return None   # 识别期间脱队（进图失败回详情页等），交还主循环
            self.next_frame()
            frame = self.frame
            if frame is None:
                self.sleep(1)
                continue
            zone = self.screen_box('MINIMAP_SEARCH_AREA')
            crop = frame[zone.y:zone.y + zone.height, zone.x:zone.x + zone.width]
            gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
            scores = {}
            for name, tmpl in templates.items():
                res = cv2.matchTemplate(gray, tmpl, cv2.TM_CCOEFF_NORMED)
                scores[name] = round(float(res.max()), 3)
            last_scores = scores
            ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
            best, best_score = ranked[0]
            second = ranked[1][1] if len(ranked) > 1 else 0.0
            if best_score >= MAP_MATCH_THRESHOLD and best_score - second >= MAP_MATCH_MARGIN:
                self.log_info(f'地图识别：{best}（匹配度 {best_score:.2f}，'
                              f'领先第二名 {best_score - second:.2f}）')
                return best
            self.sleep(1)
        self.log_warning(f'小地图识别失败（{MAP_DETECT_WAIT} 秒未达标：最高分需 ≥{MAP_MATCH_THRESHOLD} '
                         f'且领先第二名 ≥{MAP_MATCH_MARGIN}，最后得分 {last_scores}）')
        return None

    def _handle_hold_phase(self):
        """局内阶段机（旧地图版）：识别地图→回放路线→父类逻辑+移动抑制。

        识别不出地图（新图/未见过的图）或该图没有录制路线时，本轮退回
        父类 OCR 视觉走位导航到防御点（和「自动扼守（新地图）」一样），
        不空转不卡死。
        """
        if self._ocr_fallback:
            # 退回模式：父类全套 OCR 走位导航 + 到达检测原样生效
            super()._handle_hold_phase()
            return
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
        # 本轮首次：识别地图 → 回放对应路线（阻塞，回放期间不识别）
        if not self.in_team():
            # 还没真正进图（详情页/加载中）：什么都不做，避免提前误判成
            # 「识别失败→OCR兜底」（12-16 17:00 实证：任务启动瞬间就会
            # 被调用一次，此时 in_team=False）
            return
        self._route_played = True
        self._phase = 'move'
        map_name = self._identify_map()
        if map_name is None:
            # 识别不出（没见过的新图）：退回父类 OCR 视觉走位，本轮照常跑
            self._ocr_fallback = True
            self.log_info('本轮改用 OCR 视觉走位导航（与自动扼守·新地图相同）')
            super()._handle_hold_phase()
            return
        if not self._play_recorded_route(map_name):
            # 认出图但没录路线：同样退回 OCR 走位，不空转
            self._ocr_fallback = True
            self.log_info(
                f'未找到路线文件 mod/hold_routes/{map_name}.json，'
                f'本轮改用 OCR 视觉走位导航（想要固定走法请用路线录制器录制 {map_name}）')
            super()._handle_hold_phase()
