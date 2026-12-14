from qfluentwidgets import FluentIcon

from ok import Logger
from src.tasks.BaseDNATask import BaseDNATask

logger = Logger.get_logger(__name__)

LETTER_HANDLE_AUTO_SELECT_FIRST = "自动选择第一个密函"
LETTER_HANDLE_START_DIRECTLY = "直接开始"
LETTER_HANDLE_WAIT_USER = "等待用户选择"

LETTER_HANDLE_MODES = [
    LETTER_HANDLE_AUTO_SELECT_FIRST,
    LETTER_HANDLE_START_DIRECTLY,
    LETTER_HANDLE_WAIT_USER,
]

LETTER_REWARD_DEFAULT = "默认选择"
LETTER_REWARD_COUNT_ZERO = "持有数为0"
LETTER_REWARD_COUNT_MIN = "持有数最少"
LETTER_REWARD_COUNT_MAX = "持有数最多"
LETTER_REWARD_WAIT_USER = "等待用户选择"

LETTER_REWARD_PREFERENCES = [
    LETTER_REWARD_DEFAULT,
    LETTER_REWARD_COUNT_ZERO,
    LETTER_REWARD_COUNT_MIN,
    LETTER_REWARD_COUNT_MAX,
    LETTER_REWARD_WAIT_USER,
]

default_config = {
    "委托手册": "不使用",
    "委托手册指定轮次": "",
}

config_description = {
    "委托手册指定轮次": "范例: 3,5,8",
}

config_type = {
    "委托手册": {
        "type": "drop_down",
        "options": ["不使用", "100%", "200%", "800%", "2000%"],
    },
}

class CommissionConfig(BaseDNATask):

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.icon = FluentIcon.SETTING
        self.name = "全局任务设定"
        self.description = "不需要按开始"
        self.group_name = "任务设定"
        self.group_icon = FluentIcon.SETTING

        self.default_config.update(default_config)
        self.config_description.update(config_description)
        self.config_type.update(config_type)

