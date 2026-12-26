# -*- coding: utf-8 -*-
"""自动护送刷图：地图识别 → 回放高成功率录制 → 结算校验 → 循环。

单轮流程（与用户 2026-12-19 定案的流程一致）：
    1. 停在护送委托详情页（「开始挑战」可见）→ 共享流程点「开始挑战」进图
       （父类 handle_mission_interface 自动处理 编辑预设/倍率书(委托手册)/密函 弹窗）
    2. 进图（in_team）后**立即把游戏切到前台**，再做地图识别——
       识别依据 = 护送距离条带（HUD 黄色菱形正下方的「NNN米」数字，56x24 特征，
       移植自护送录制器 v3）：出生点画面各图几乎一样（实测 225图↔282图 0.989），
       起始画面模板区分不了地图，只有米数能区分
    3. 识别到 225/261/282 → 回放 mod/escort_routes/<地图名>.json
       （护送录制器录制的事件级数据：鼠标位移/左右键/键盘，前台真实输入通道）
    4. 识别到「147米」或未知图 → 立即放弃本局重开（不计入完成数）
       （147米图没有录制路线，条带连续几帧匹配不上即秒判 147米/未知，
        不等识别超时；放弃复用共享链路 exit_mission：Esc→放弃挑战→确定，
        放弃后必进失败结算页，复用共享 settle_after_giveup 在自动退出前
        点「再次进行」（= 重新开始）重开，流程不断链）
    5. 回放完成后等结算画面（OCR「委托完成」/「再次进行」/「退出委托」）：
       动作做完后「结算判定秒」（默认 5）内没出结算动画 = 本局失败
       → 走放弃重开脚本（exit_mission + settle_after_giveup，不计完成）；
       出现 → 点「再次进行」直接重开下一局，计一次完成
       （不点「退出委托」——它会把游戏送回共享流程识别不了的委托列表页，
        脚本干等十几秒看起来像卡死；「再次进行」= 自动重开关卡语义）
    6. 「刷几次」= 0 无限循环；N 次后优雅停止

新增/更换路线：把护送录制器导出的 <地图名>.json 放进 mod/escort_routes/ 即可，
文件内的 dist_strip 自动成为该图的识别模板。
"""
import base64
import ctypes
import json
import os
import re
import time

import cv2
import numpy as np
from qfluentwidgets import FluentIcon

from ok import Logger, TaskDisabledException
from ok.task.exceptions import WaitFailedException

from src.tasks.DNAOneTimeTask import DNAOneTimeTask
from src.tasks.CommissionsTask import CommissionsTask, Mission
from src.dna_ui.Defs import COORD

logger = Logger.get_logger(__name__)

# 距离条带特征尺寸（与护送录制器 v3 一致）
STRIP_FEAT_W = 56
STRIP_FEAT_H = 24
# 条带匹配：同图实测 ~0.95+，异图最高 0.819（225↔282），阈值+领先双保险
STRIP_MATCH_THRESHOLD = 0.88
STRIP_MATCH_MARGIN = 0.04
# 条带合理性（make_strip_feature 同款）：像「NNN米」文字才参与匹配
STRIP_W_MIN, STRIP_W_MAX = 18, 60
STRIP_H_MIN, STRIP_H_MAX = 6, 20
STRIP_PIXEL_MIN, STRIP_PIXEL_MAX = 60, 400

# mouse_event 常量
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002

BTN_FLAGS = {
    ('left', True): MOUSEEVENTF_LEFTDOWN, ('left', False): MOUSEEVENTF_LEFTUP,
    ('right', True): MOUSEEVENTF_RIGHTDOWN, ('right', False): MOUSEEVENTF_RIGHTUP,
    ('middle', True): MOUSEEVENTF_MIDDLEDOWN, ('middle', False): MOUSEEVENTF_MIDDLEUP,
}


class AutoEscortFarm(DNAOneTimeTask, CommissionsTask):

    ROUTE_DIR = os.path.normpath(os.path.join(
        os.path.dirname(__file__), '..', '..', 'mod', 'escort_routes'))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.icon = FluentIcon.FLAG
        self.name = "自动护送刷图"
        self.description = ("游戏必须前台，游戏设置—>控制里边设为默认，刚需遁逃，"
                            "0破春决戟+金5迅捷+紫5迅捷蓄势+穿针引线，"
                            "总之你的攻速必须为1.67，蓄力速度为1.5")
        self.group_name = "全自动"
        self.group_icon = FluentIcon.CAFE

        self.setup_commission_config()
        self.setup_mission_start_config()
        self.setup_combat_detection_config()
        # 按键宏式配置与本任务无关（移动全靠录制回放），从本任务隐藏
        for key in ("轮次", "随机游走", "挂机模式", "开局向前走"):
            self.default_config.pop(key, None)
            self.config_description.pop(key, None)
            self.config_type.pop(key, None)

        self.default_config['刷几次'] = 0
        self.config_description['刷几次'] = '刷多少次护送后停止（147米重开和异常重试不计入）；0 = 无限循环'
        self.default_config['地图识别等待秒'] = 10.0
        self.config_description['地图识别等待秒'] = ('进图后等护送距离条带出现的最长时间（兜底用）；'
                                                  '147米/未知图走连续不匹配快速判定，不等这个超时')
        self.default_config['识别匹配阈值'] = 0.88
        self.config_description['识别匹配阈值'] = ('距离条带与已知地图模板的最低匹配度；'
                                                '低于它=147米或未知图 → 放弃重开')
        self.default_config['结算判定秒'] = 5.0
        self.config_description['结算判定秒'] = ('回放动作做完后等结算动画出现的最长时间（用户定案 5 秒）；'
                                              '超时判定本局失败 → 自动放弃重开（不计完成）')
        self.default_config['回放压缩空隙秒'] = 0.0
        self.config_description['回放压缩空隙秒'] = ('回放录制路线时，超过此秒数的停顿被压缩到该值'
                                                  '（0=不压缩，完全按录制时序）')

        # 云游戏实拍帧糊、模板分低，识别弹窗会有假阴性，给足重试轮次
        self.action_timeout = 20

        # 运行态
        self.completed = 0            # 已完成的护送次数
        self._routes = None           # 地图名 -> (data, strip灰度模板) 懒加载缓存
        self._last_hint = 0
        self._last_progress = time.time()  # 实质进展打点（04:07 焦点丢失教训）
        self._stall_pulls = 0         # 看门狗连续拉前台失败计数（12-20 五小时卡死教训）

    # ------------------------------------------------------------------
    # 主循环
    # ------------------------------------------------------------------
    def run(self):
        DNAOneTimeTask.run(self)
        self.move_mouse_to_safe_position(save_current_pos=False)
        self.set_check_monthly_card()
        # 光标锁定（用户 15:32 定案）：回放是真实相对鼠标位移驱动镜头，
        # 焦点丢失/Esc 菜单打开的瞬间会把物理光标推出窗口（15:26 截图实证
        # 光标停在标题栏）。ClipCursor 系统级锁死在游戏画面内，镜头不受影响
        self.start_cursor_clip()
        try:
            return self.do_run()
        except TaskDisabledException:
            raise
        except Exception as e:
            logger.error("AutoEscortFarm error", e)
            raise
        finally:
            self.stop_cursor_clip()   # 任何退出路径都必须释放，否则用户鼠标被困

    def do_run(self):
        self.init_all()
        while True:
            # 游戏窗口尺寸守卫（16:13 实证：任务激活游戏时窗口被切成无边框
            # 全屏 1920x1080，甚至 1920x1020 非 16:9——后者会让识别直接失效）。
            # 尺寸不对就恢复 1600x900（同「自动调整游戏窗口大小」机制），10s 节流
            if self.hwnd and getattr(self.hwnd, 'window_width', 0) > 0 and \
                    (self.hwnd.window_width, self.hwnd.window_height) != (1600, 900):
                _now = time.time()
                if _now - getattr(self, '_last_size_fix', 0) > 10:
                    self._last_size_fix = _now
                    self.log_info_notify(f'游戏窗口尺寸异常'
                                         f'（{self.hwnd.window_width}x{self.hwnd.window_height}）'
                                         f'→ 恢复 1600x900')
                    try:
                        self.hwnd.try_resize_to([(1600, 900)])
                    except Exception as e:
                        self.log_warning(f'恢复窗口尺寸失败：{e}')
            # 停滞看门狗（同 AutoExpulsion 00:25/护送 04:07 实测：真实输入通道
            # 要求游戏前台，焦点被抢后点击/按键全部落空——04:07 连点「放弃挑战」
            # 24 次 15 秒无效。60 秒无实质进展 = 自动拉回前台自愈。
            # 12-20 五小时卡死升级：拉完必须验证，失败要响铃——旧版盲拉 265 次
            # 全部无效（RDP 断开锁屏），无声死循环到用户手动发现）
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
            if self.in_team():
                self._escort_round()
            else:
                try:
                    _status = self.handle_mission_interface(stop_func=self.stop_func)
                except TaskDisabledException:
                    raise
                except WaitFailedException as e:
                    self.log_warning(f'共享界面处理等待超时（忽略并重试）：{e}')
                    self.sleep(1)
                    continue
                if _status == Mission.START:
                    # 已点「开始挑战」。不能盲等进图——中间的 编辑预设/倍率书/密函
                    # 弹窗要靠共享流程逐个处理；进图后下一轮循环自然走 _escort_round
                    self._last_progress = time.time()
                    self.sleep(0.3)
                    continue
                now = time.time()
                if now - self._last_hint > 20:
                    self.log_info('等待护送委托详情页：请把游戏停在护送委托的'
                                  '「开始挑战」界面（VI Lv.80 那页），脚本会自动接管')
                    self._last_hint = now
            self.sleep(0.1)

    def init_all(self):
        """新开局复位运行态（每轮开始时调用一次即可）。"""
        self._mission_started = False

    # ------------------------------------------------------------------
    # 单轮护送
    # ------------------------------------------------------------------
    def _escort_round(self):
        """进图后的整轮：切前台 → 识别地图 → 回放 → 结算校验。"""
        # 用户定案关键步骤：立即切前台，再识别
        self.try_bring_to_front()
        self.sleep(0.3)
        self.info_set('当前状态', '识别地图')

        map_name = self._identify_map_by_strip()
        self._last_progress = time.time()   # 识别出结果（含超时/147米）= 进展
        if map_name is None:
            # 147米 / 未知图 / 条带一直没出现 → 立即放弃重开
            self.log_info_notify('识别为 147米/未知图 → 放弃本局重开')
            self._restart_round(reason='147米或未知图')
            return
        data = self._routes.get(map_name, (None, None))[0]
        if data is None:
            self.log_info_notify(f'{map_name} 没有录制路线 → 放弃本局重开')
            self._restart_round(reason=f'{map_name}无路线')
            return

        self.info_set('当前地图', map_name)
        self.info_set('当前状态', '回放录制路线')
        ok = self._replay_escort_route(map_name, data)
        self._last_progress = time.time()   # 回放结束（无论成败）= 进展
        if not ok:
            # 回放提前结束（in_team 翻 False）：可能是护送完成进了结算（正常），
            # 也可能是被打断/踢出（异常）。同样按结算判定秒兜底，认不到就重开，
            # 不再交还主循环干等（旧版没有超时兜底，会卡在未知界面不动）
            self.log_warning('回放提前结束——检查是否已进入结算画面...')
            self.info_set('当前状态', '检查结算画面')
            if not self._wait_for_settlement():
                self.log_info_notify('回放中断且未见结算画面 → 判定本局失败，放弃重开')
                self._restart_round(reason='回放中断未结算')
                return
            settle = True
        else:
            # 结算校验（用户 18:35 定案）：动作做完后结算判定秒（默认 5）内
            # 没出结算动画 = 本局失败 → 走放弃重开脚本
            self.info_set('当前状态', '等待结算画面')
            settle = self._wait_for_settlement()
        if settle:
            self._last_progress = time.time()
            self.completed += 1
            self.info_set('已完成次数', self.completed)
            self.log_info(f'结算画面已出现（第 {self.completed} 次完成）→ 点「再次进行」直接开下一轮')
            self._click_settle_again()
        else:
            self.log_info_notify('结算判定超时 = 本局失败 → 放弃重开')
            self._restart_round(reason='未进入结算画面')

    def _restart_round(self, reason):
        """放弃当前局重开（异常/147米重开，不计完成数）。

        复用共享放弃链路（exit_mission，与「自动重开关卡」触发器同款：
        Esc → 放弃挑战 → 确定），不用 give_up_mission——它放弃后阻塞等
        任务详情页最长 60 秒，而护送放弃后到的是失败结算页（再接再厉，
        ~18 秒自动退出），干等必然断链。
        放弃成功后复用共享 settle_after_giveup 在结算页存活窗口内点
        「再次进行」（用户口径的「重新开始」）重开本关。
        """
        self.info_set('当前状态', '放弃重开(%s)' % reason)
        # 放弃链全是 PostMessage 点击：失焦必被游戏忽略（15:47 实证连点
        # 「放弃挑战」20 次全落空）——先进场确保前台再走链
        self.try_bring_to_front()
        self._stall_pulls = 0
        gave_up = False
        try:
            gave_up = self.exit_mission(timeout=15)
        except TaskDisabledException:
            raise
        except Exception as e:
            self.log_warning(f'放弃本局流程异常（{e}）')
        self._last_progress = time.time()   # 放弃流程走完（成败都算进展）
        if not gave_up:
            # 没能打开 ESC 菜单 = 可能已不在局内（被打回详情页等），交还主循环自愈
            self.sleep(1)
            return
        # 失败结算页 ~18 秒自动退出，窗口内必须点「再次进行」重开，否则流程中断
        self.settle_after_giveup(timeout=25)
        self._last_progress = time.time()

    # ------------------------------------------------------------------
    # 地图识别：护送距离条带（黄色菱形 + NNN米）
    # ------------------------------------------------------------------
    def _load_routes(self):
        if self._routes is not None:
            return self._routes
        self._routes = {}
        if not os.path.isdir(self.ROUTE_DIR):
            self.log_warning(f'路线目录不存在：{self.ROUTE_DIR}')
            return self._routes
        for fn in sorted(os.listdir(self.ROUTE_DIR)):
            if not fn.endswith('.json'):
                continue
            path = os.path.join(self.ROUTE_DIR, fn)
            try:
                data = json.load(open(path, encoding='utf-8'))
            except Exception as e:
                self.log_warning(f'路线文件读取失败 {path}：{e}')
                continue
            name = data.get('map_name') or os.path.splitext(fn)[0]
            strip = None
            if data.get('dist_strip'):
                strip = self._decode_strip(data['dist_strip'])
            if strip is None:
                self.log_warning(f'{name} 缺少 dist_strip 识别模板，该图将无法被识别')
            events = data.get('events') or []
            if not events:
                self.log_warning(f'{name} 没有事件数据，跳过')
                continue
            self._routes[name] = (data, strip)
            self.log_info(f'已加载护送路线：{name}（{len(events)} 事件，'
                          f'{events[-1]["t"] / 1000:.1f} 秒）')
        return self._routes

    @staticmethod
    def _decode_strip(b64):
        try:
            buf = np.frombuffer(base64.b64decode(b64), np.uint8)
            img = cv2.imdecode(buf, cv2.IMREAD_GRAYSCALE)
            return None if img is None else img
        except Exception:
            return None

    @staticmethod
    def _find_distance_marker(img_bgr):
        """在帧里找黄色菱形护送标记，返回 (dbot, dcx) 或 None（移植自护送录制器 v3）。

        所有像素尺寸按 ch/900 缩放：录制器在 900p 基准下标定，其他分辨率等比换算。
        """
        ch, cw = img_bgr.shape[:2]
        k = ch / 900.0
        hsv = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2HSV)
        x1, y1 = int(cw * 0.15), int(ch * 0.12)
        x2, y2 = int(cw * 0.60), int(ch * 0.55)
        roi = hsv[y1:y2, x1:x2]
        mask = cv2.inRange(roi, (18, 120, 120), (35, 255, 255))
        mask = cv2.dilate(mask, np.ones((3, 3), np.uint8))
        n, _lab, stats, _cent = cv2.connectedComponentsWithStats(mask)
        cands = []
        for i in range(1, n):
            x, y, w, h, area = stats[i]
            if area < 80 * k * k or w < 10 * k or w > 44 * k or h < 10 * k or h > 44 * k:
                continue
            if h > w * 2 or w > h * 2:
                continue
            if area / (w * h) < 0.15:          # 菱形是空心描边，填充率低
                continue
            cands.append((area, x + x1, y + y1, w, h))
        for area, gx, gy, gw, gh in sorted(cands, key=lambda c: -c[0]):
            dbot = gy + gh
            dcx = gx + gw // 2
            ty1, ty2 = int(dbot + 4 * k), int(dbot + 30 * k)
            tx1, tx2 = int(dcx - 50 * k), int(dcx + 50 * k)
            if ty2 >= ch or tx1 < 0 or tx2 >= cw:
                continue
            # 下方要有白色（低饱和度）数字行，金色文字饱和度高会被排除
            band_h = hsv[ty1:ty2, tx1:tx2]
            white = ((band_h[:, :, 1] < 90) & (band_h[:, :, 2] > 140)).sum()
            if int(white) < 25 * k * k:
                continue
            return (int(dbot), int(dcx))
        return None

    @classmethod
    def _make_strip_feature(cls, gray, dbot, dcx):
        """菱形正下方距离数字条带 → 二值化 → bbox 归一化 56x24 灰度图。"""
        ch, cw = gray.shape[:2]
        k = ch / 900.0
        ty1, ty2 = int(dbot + 4 * k), int(dbot + 30 * k)
        tx1, tx2 = int(dcx - 50 * k), int(dcx + 50 * k)
        if ty2 >= ch or tx1 < 0 or tx2 >= cw:
            return None
        band = gray[ty1:ty2, tx1:tx2]
        bw = (band > 110).astype(np.uint8) * 255
        ys, xs = np.where(bw > 0)
        if len(ys) == 0:
            return None
        x1, x2, y1, y2 = xs.min(), xs.max(), ys.min(), ys.max()
        w, h = int(x2 - x1 + 1), int(y2 - y1 + 1)
        if not (STRIP_W_MIN * k <= w <= STRIP_W_MAX * k
                and STRIP_H_MIN * k <= h <= STRIP_H_MAX * k
                and STRIP_PIXEL_MIN * k * k <= bw.sum() / 255 <= STRIP_PIXEL_MAX * k * k):
            return None                       # 不像 'NNN米' 文字，放弃
        sub = bw[max(0, y1 - 1):y2 + 2, max(0, x1 - 1):x2 + 2]
        return cv2.resize(sub, (STRIP_FEAT_W, STRIP_FEAT_H),
                          interpolation=cv2.INTER_AREA)

    @staticmethod
    def _strip_match(feat_a, feat_b):
        """两条带的归一化相关系数（中央模板全图匹配，同尺寸 56x24）。"""
        a = cv2.GaussianBlur(np.float32(feat_a), (3, 3), 0)
        b = cv2.GaussianBlur(np.float32(feat_b), (3, 3), 0)
        try:
            return float(cv2.matchTemplate(b, a, cv2.TM_CCOEFF_NORMED)[0][0])
        except Exception:
            return -1.0

    def _identify_map_by_strip(self):
        """轮询识别当前地图（护送距离条带）。

        返回地图名；识别不出（147米/未知图/条带未出现超时）返回 None。
        每帧连续探测不 sleeping——条带在进图后 1~2 秒就会出现，越早识别
        越早开跑，回放与护送目标的时间轴偏差越小。
        147米/未知图快速判定：条带有效但连续 3 帧匹配不上任何已知模板
        （~0.3 秒）即判定返回，不等识别超时（旧版要干等满「地图识别等待秒」，
        147米图每次都白等十几秒才响应）。
        """
        routes = self._load_routes()
        templates = {name: strip for name, (_d, strip) in routes.items() if strip is not None}
        if not templates:
            self.log_warning('没有任何带识别模板的路线（mod/escort_routes/ 缺 dist_strip）')
            return None
        deadline = time.time() + float(self.config.get('地图识别等待秒', 10))
        threshold = float(self.config.get('识别匹配阈值', STRIP_MATCH_THRESHOLD))
        started = time.time()
        logged_scores = False
        mismatch_streak = 0          # 条带有效但连续不匹配的帧数
        while time.time() < deadline:
            if not self.in_team():
                return None   # 识别期间脱队（被打回详情页等），交还主循环
            self.next_frame()
            frame = self.frame
            if frame is None:
                self.sleep(0.1)
                continue
            marker = self._find_distance_marker(frame)
            if marker is None:
                self.sleep(0.1)
                continue
            dbot, dcx = marker
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            feat = self._make_strip_feature(gray, dbot, dcx)
            if feat is None:
                self.sleep(0.1)
                continue
            scores = {name: self._strip_match(feat, tmpl) for name, tmpl in templates.items()}
            ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
            best, best_score = ranked[0]
            second = ranked[1][1] if len(ranked) > 1 else -1.0
            if best_score >= threshold and best_score - second >= STRIP_MATCH_MARGIN:
                self.log_info(f'地图识别：{best}（匹配度 {best_score:.2f}，'
                              f'领先第二名 {best_score - second:.2f}）')
                return best
            # 条带在但匹配不上 → 连续 3 帧（≥1 秒进图后）即秒判 147米/未知图
            mismatch_streak += 1
            if mismatch_streak >= 3 and time.time() - started >= 1.0:
                self.log_info(f'条带连续 {mismatch_streak} 帧不匹配'
                              f'（最高 {best} {best_score:.2f} < 阈值 {threshold}）'
                              f'→ 快速判定 147米/未知图')
                return None
            if not logged_scores and time.time() - started > 3:
                # 进图 3 秒后还没认出来，把得分打出来便于排查（147米图会一直低于阈值）
                logged_scores = True
                self.log_info(f'条带得分未达阈值（阈值 {threshold}）：{scores} '
                              f'——若持续如此，判定为 147米/未知图重开')
            self.sleep(0.1)
        self.log_warning('地图识别超时（条带未出现或始终不匹配）→ 按 147米/未知图处理')
        return None

    # ------------------------------------------------------------------
    # 录制路线回放（护送录制器事件数据：move/btn/key/wheel，前台真实输入）
    # ------------------------------------------------------------------
    def _replay_escort_route(self, map_name, data):
        """按录制时序回放。返回 True=完整放完；False=中途脱队。"""
        events = data.get('events') or []
        if not events:
            return False
        hwnd_w = self.hwnd
        hwnd = hwnd_w.hwnd if hwnd_w else 0
        if not hwnd:
            self.log_warning('游戏窗口未连接，无法回放')
            return False
        # 真实输入必须前台：再切一次（识别期间窗口可能被抢焦点）
        self._bring_game_to_front(hwnd)
        time.sleep(0.4)
        gap_max = float(self.config.get('回放压缩空隙秒', 0.0))
        self.log_info(f'[护送回放] 回放 {map_name} 录制路线：{len(events)} 个事件，'
                      f'录制时长 {events[-1]["t"] / 1000:.1f} 秒'
                      f'（{data.get("recorded_at", "?")} 录制，前台真实输入通道）')
        u = ctypes.windll.user32
        t0 = time.time()
        sent = 0
        evac_checked = 0.0    # 上次绿标检测时刻（0.5s 节流，控制帧抓取开销）
        evac_hit = False
        fg_checked = 0.0      # 12-22 焦点守卫节流（00:30-00:36/11:22 实证：回放
                              # 途中用户切窗 → 真实输入全落到别的窗口 → 角色站
                              # 原地/NPC 到不了撤离点 → 连环「结算判定超时」失败）
        for ev in events:
            t = ev.get('t', 0) / 1000.0
            wait = t - (time.time() - t0)
            if wait > 0:
                if gap_max > 0 and wait > gap_max:
                    wait = gap_max
                end = time.time() + wait
                while time.time() < end:
                    if time.time() - fg_checked >= 2.0:
                        fg_checked = time.time()
                        if not self.hwnd.is_foreground():
                            self.log_warning('回放途中游戏失去焦点 → 自动拉回前台'
                                             '（真实鼠标/键盘输入需要游戏在前台）')
                            self._bring_game_to_front(hwnd)
                    self.sleep(0.02)
            if not self.in_team():
                return False           # 中途脱队（结算/被踢/异常），立即停手
            # 视觉保底（用户 18:45/18:49 定案）：左上任务提示区出现「撤离点」
            # （同自动调停 _escape_ready 判据）→ 打断回放按 Z
            # （录制里的 Z 偶发丢键没生效，提示出现后由看门狗兜底）
            now = time.time()
            if now - evac_checked >= 0.5:
                evac_checked = now
                if self._find_evacuate_marker():
                    self.log_info_notify('左上提示区出现「撤离点」→ 打断回放，按 Z 支援结算')
                    evac_hit = True
                    break
            ty = ev.get('type')
            if ty == 'move':
                u.mouse_event(MOUSEEVENTF_MOVE, int(ev.get('dx', 0)),
                              int(ev.get('dy', 0)), 0, 0)
            elif ty == 'btn':
                flag = BTN_FLAGS.get((ev.get('btn', 'left'), bool(ev.get('down'))))
                if flag is not None:
                    u.mouse_event(flag, 0, 0, 0, 0)
            elif ty == 'key':
                vk = int(ev.get('vk', 0))
                if vk:
                    scan = int(ev.get('scan', 0)) or u.MapVirtualKeyW(vk, 0)
                    flags = (KEYEVENTF_EXTENDEDKEY if ev.get('ext') else 0) | \
                            (KEYEVENTF_KEYUP if not ev.get('down') else 0)
                    u.keybd_event(vk, scan, flags, 0)
            elif ty == 'wheel':
                u.mouse_event(MOUSEEVENTF_WHEEL, 0, 0, int(ev.get('delta', 0)), 0)
            if sent % 200 == 199:
                self.sleep(0.001)   # 定期让出：让框架的暂停/停止信号有机会介入
            sent += 1
        if not evac_hit and self._find_evacuate_marker():
            # 回放放完了提示还在（路线里的 Z 丢键）→ 同样补按 Z
            self.log_info_notify('回放结束左上提示区仍有「撤离点」→ 补按 Z 支援结算')
            evac_hit = True
        if evac_hit:
            self._press_support_z()
        self.log_info('[护送回放] 回放完成')
        return True

    def _find_evacuate_marker(self):
        """左上任务提示区「撤离点」判定（复用自动调停 _escape_ready 同款判据）。

        用户 18:49 指定：参考自动调停，看左半边任务提示，不看右侧世界标记。
        两段式控制回放开销：
        1) 快筛 ~5ms：调停窄条 MEDIATE_ESC_AREA (0,262)-(430,340) @1600x900 内
           HSV 绿色菱形（护送截图标定 36,301 16x14，即「护送目标前往撤离点」
           行首绿标；小地图 40,139 在窄条外）；
        2) 确认：绿标在时才 OCR 窄条「撤离点」threshold 0.5（与调停一致）。
        """
        self.next_frame()
        frame = self.frame
        if frame is None:
            return False
        ch, cw = frame.shape[:2]
        k = ch / 900.0
        bx1, by1 = 0, int(ch * 262 / 900)
        bx2, by2 = int(cw * 430 / 1600), int(ch * 340 / 900)
        roi = cv2.cvtColor(frame[by1:by2, bx1:bx2], cv2.COLOR_BGR2HSV)
        mask = cv2.inRange(roi, (45, 140, 140), (85, 255, 255))
        n, _lab, stats, _cent = cv2.connectedComponentsWithStats(mask)
        green_hit = False
        for i in range(1, n):
            x, y, w, h, area = stats[i]
            if (area >= 40 * k * k and 6 * k <= w <= 40 * k and 6 * k <= h <= 40 * k
                    and h <= w * 2.5 and w <= h * 2.5):
                green_hit = True
                break
        if not green_hit:
            return False
        try:
            ocr = self.ocr(box=self.screen_box('MEDIATE_ESC_AREA'),
                           match=re.compile('撤离点'), threshold=0.5)
        except Exception:
            return False
        return bool(ocr)

    def _press_support_z(self):
        """绿标出现后的保底 Z（支援）：连按直到脱队/结算或超时。

        Z 是真实前台输入（与回放同一 keybd_event 通道）；成功后护送完成
        进结算（in_team 翻 False），交给结算校验流程。
        """
        u = ctypes.windll.user32
        scan = u.MapVirtualKeyW(0x5A, 0)
        hwnd = self.hwnd.hwnd if self.hwnd else 0
        deadline = time.time() + 15
        pressed = 0
        while time.time() < deadline:
            if not self.in_team():
                if pressed:
                    self.log_info(f'[撤离保底] 已按 Z {pressed} 次，任务结束（脱队/结算）')
                return
            # 12-22 焦点守卫：Z 是真实前台按键，游戏失焦时按了也是空按
            # （00:30/00:31 实证：撤离点出现了、Z 也按了，但没脱队 → 失败）
            if not self.hwnd.is_foreground():
                self.log_warning('[撤离保底] 游戏不在前台 → 先拉回前台再按 Z')
                self._bring_game_to_front(hwnd)
                self.sleep(0.3)
            u.keybd_event(0x5A, scan, 0, 0)
            u.keybd_event(0x5A, scan, KEYEVENTF_KEYUP, 0)
            pressed += 1
            self.log_info(f'[撤离保底] 第 {pressed} 次按 Z')
            end = time.time() + 0.8
            while time.time() < end and self.in_team():
                self.sleep(0.05)
        self.log_warning(f'[撤离保底] 15 秒内按了 {pressed} 次 Z 仍在局内，交给结算判定/重开兜底')

    @staticmethod
    def _bring_game_to_front(hwnd):
        """把游戏窗口带到前台并给焦点（真实输入回放需要）。"""
        u = ctypes.windll.user32
        u.ShowWindow(hwnd, 9)  # SW_RESTORE
        fg = u.GetForegroundWindow()
        fg_thread = u.GetWindowThreadProcessId(fg, None)
        my_thread = ctypes.windll.kernel32.GetCurrentThreadId()
        u.AttachThreadInput(my_thread, fg_thread, True)
        u.SetFocus(hwnd)
        u.SetForegroundWindow(hwnd)
        u.AttachThreadInput(my_thread, fg_thread, False)

    # ------------------------------------------------------------------
    # 结算校验
    # ------------------------------------------------------------------
    def _wait_for_settlement(self, timeout=None):
        """等结算画面：模板/OCR 任一信号命中即返回，出现即点「再次进行」。

        信号（按开销从小到大）：
        1. 「再次进行」金圈模板 find_result_again_btn（~毫秒级，视觉兜底主力）；
        2. 按钮条 OCR「再次进行/退出委托/秒后自动退出」threshold 0.5；
        3. 标题区 OCR「委托完成」threshold 0.5。
        返回 True=确认进入结算；False=等待时间内都没出现（异常）。
        旧版每轮 2 次 OCR + sleep(0.3) 且阈值 0.6/0.7 偏严，实测检出要 7 秒；
        新版去掉 sleep（OCR 延迟本身就是节奏）、降阈值、加模板兜底。
        """
        if timeout is None:
            timeout = float(self.config.get('结算判定秒', 5))
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.find_result_again_btn():
                return True
            self.next_frame()
            zone = self.screen_box('RESULT_BTN_STRIP')
            hit = self.ocr(box=zone, match=re.compile('再次进行|退出委托|秒后自动退出'),
                           threshold=0.5)
            if hit:
                return True
            title = self.ocr(box=self.screen_box('ESCORT_SETTLE_TITLE'),
                             match=re.compile('委托完成'), threshold=0.5)
            if title:
                return True
        return False

    def _click_settle_again(self):
        """结算页点「再次进行」直接重开下一局（自动重开关卡语义，复用共享判据）。

        旧版点「退出委托」回详情页——实测会把游戏送回共享流程识别不了的
        委托列表页，脚本干等十几秒（18:17 实证），看起来像卡死/退出。
        「再次进行」直接进下一局，落点只有三种：in_team 进图（下一轮识别）、
        倍率书/密函弹窗（主循环 handle_mission_interface 处理）、详情页（兜底）。

        12-20 13:31 实测：游戏失焦时忽略 PostMessage 鼠标消息（回放键盘消息
        却还能进），连点「再次进行」50 次全落空，只能干等 70 秒自动退出。
        三级自愈：点前确保真前台 → 连点无效再拉前台 → 仍无效真实鼠标兜底。
        """
        self.try_bring_to_front()   # 点前先确保前台（失焦=后台鼠标消息必被忽略）
        self._stall_pulls = 0
        clicks = [0]                # 本轮结算页已点击次数

        def _click_again():
            zone = self.screen_box('RESULT_BTN_STRIP')
            hit = self.ocr(box=zone, match=re.compile('再次进行'), threshold=0.5)
            if hit:
                b = hit[0] if isinstance(hit, list) else hit
                self.click_box(b, after_sleep=0.2)
                clicks[0] += 1
                # 连点 8 次（~4 秒）没生效：游戏多半又被切到后台，再拉一次前台
                if clicks[0] % 8 == 0:
                    if self.try_bring_to_front():
                        self.log_info('结算页连点无效 → 已重新拉回前台再试')
                    else:
                        self.soundBeep()
                        self.log_info_notify('结算页点击无效且拉前台失败——'
                                             '请检查是否锁屏/RDP 断开')
                # 连点 16 次（~8 秒）仍无效：真实鼠标点击兜底（=手动点一下，
                # 必然生效且顺带激活游戏窗口）
                if clicks[0] % 16 == 0:
                    self.log_info_notify('后台点击持续无效 → 真实鼠标点击兜底'
                                         '（会把游戏拉到前台，属预期行为）')
                    self.real_click(*COORD.RESULT_AGAIN)
                return
            if self.ocr(box=zone, match=re.compile('退出委托'), threshold=0.5):
                # 结算页还在但「再次进行」OCR 没认全 → 固定坐标兜底
                self.click_ui_coord(COORD.RESULT_AGAIN, name='settle_again',
                                    after_sleep=0.2, use_safe_move=True)
                clicks[0] += 1
            # 两按钮都不在 = 点击已生效、结算页已消失，等进图/弹窗即可

        self.wait_until(
            condition=lambda: self.in_team() or self.find_manual_select_btn()
                              or self.find_letter_interface()
                              or self.find_result_again_btn(),
            post_action=_click_again,
            time_out=15,
            raise_if_not_found=False,
        )
        self.sleep(0.2)

    def handle_mission_start(self):
        self.sleep(1)
        self.log_info('护送任务开始')

    def stop_func(self):
        pass
