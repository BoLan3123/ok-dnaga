import time

from qfluentwidgets import FluentIcon

from ok import Logger, TriggerTask
from src.tasks.BaseDNATask import BaseDNATask

logger = Logger.get_logger(__name__)

KEY_OPTIONS = ['不使用', 'Q', 'W', 'E', 'R', 'F', 'Space', '1', '2', '3', '4', 'Shift', 'Tab']
SLOTS = 4  # 技能槽数量，与界面配置项一一对应


class KeyMacroTask(TriggerTask, BaseDNATask):

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = "关卡按键宏"
        self.description = ("进入关卡后自动按键：每个技能槽选键位，设释放频率（每几秒按一次）与次数"
                            "（0=进入关卡后一直循环按；N=只按 N 次）。如只需按一次 Q：技能1 选 Q、按几次填 1")
        self.icon = FluentIcon.PLAY
        self.trigger_interval = 0.5

        default = {}
        desc = {}
        for i in range(1, SLOTS + 1):
            default[f'技能{i}'] = 'Q' if i == 1 else '不使用'
            default[f'技能{i}_释放频率'] = 5.0
            default[f'技能{i}_按几次'] = 0
            desc[f'技能{i}_释放频率'] = '每几秒按一次'
            desc[f'技能{i}_按几次'] = '0=一直循环按；N=进入关卡后只按 N 次'
        # 进关延迟：刚进关时角色还在加载/落地，立即发键游戏可能不响应
        self.default_config['进关延迟秒'] = 1.5
        self.config_description['进关延迟秒'] = '进入关卡后先等几秒再开始按键（角色落地需要时间）'
        self.default_config.update(default)
        self.config_description.update(desc)
        for i in range(1, SLOTS + 1):
            self.config_type[f'技能{i}'] = {
                'type': 'drop_down',
                'options': KEY_OPTIONS,
            }

        # 每槽运行态：已按次数 / 下次按键时间
        self._pressed = [0] * SLOTS
        self._next_time = [0.0] * SLOTS
        self._was_in_team = False
        self._out_count = 0  # 连续判定「不在局内」的次数（防抖：波动不重置计数）

    def _slots(self):
        """读取当前槽配置：[(key 或 None, interval, count)]。
        interval=0 表示进关卡立即按（连按则按轮询节奏连发），不做下限强制。"""
        slots = []
        for i in range(1, SLOTS + 1):
            key = str(self.config.get(f'技能{i}', '不使用')).strip().lower()
            interval = float(self.config.get(f'技能{i}_释放频率', 5.0))
            count = int(self.config.get(f'技能{i}_按几次', 0))
            slots.append((None if key == '不使用' else key, max(0.0, interval), count))
        return slots

    def run(self):
        in_team = self.scene.in_team(self.in_team_and_world)
        if not in_team:
            # 防抖：局内判定偶发波动（特效/画面变化导致分数短暂低于阈值）不应清零计数，
            # 连续 6 次（约 3 秒）确认不在局内才重置
            self._out_count += 1
            if self._out_count >= 6 and self._was_in_team:
                self._pressed = [0] * SLOTS
                self._next_time = [0.0] * SLOTS
                self._was_in_team = False
                self.log_info('已退出关卡，按键宏停止并重置')
            return
        self._out_count = 0
        if not self._was_in_team:
            self._was_in_team = True
            self._pressed = [0] * SLOTS
            # 进关延迟：等角色落地、控制权生效后再开始按键
            delay = max(0.0, float(self.config.get('进关延迟秒', 1.5)))
            self._next_time = [time.time() + delay] * SLOTS
            self.log_info(f'已进入关卡，按键宏将于 {delay} 秒后开始按键')

        now = time.time()
        slots = self._slots()
        for i, (key, interval, count) in enumerate(slots):
            if key is None:
                continue
            if count > 0 and self._pressed[i] >= count:
                continue  # 该槽已按满设定次数
            if now >= self._next_time[i]:
                self.send_key(key)
                self._pressed[i] += 1
                if interval > 0:
                    self._next_time[i] = now + interval
                # interval == 0：不推进下次时间 → 按轮询节奏立即连发
                left = '无限' if count == 0 else f'剩 {count - self._pressed[i]} 次'
                freq = '立即' if interval == 0 else f'每 {interval} 秒'
                self.log_info(f'按键宏: {key}（{freq}，{left}）')
