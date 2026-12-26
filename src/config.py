import os

import numpy as np
from ok import ConfigOption

version = "v1.0.0"
# 不需要修改version, Github Action打包会自动修改

key_config_option = ConfigOption(
    "Game Hotkey Config",
    {  # 全局配置示例
        "Interact Key": "f",
        "Combat Key": "e",
        "Ultimate Key": "q",
        "Geniemon Key": "z",
        "Dodge Key": "lshift",
        "HelixLeap Key": "4",
    },
    description="In Game Hotkey for Skills",
    config_type={"Interact Key": {"type": "drop_down", "options": ["f", "e"]}},
)

sensitivity_config_option = ConfigOption(
    "Game Sensitivity Config",
    {  # 全局配置示例
        "Game Sensitivity Switch": False,
        "X-axis sensitivity": 1.0,
        "Y-axis sensitivity": 1.0,
        "Aim X-axis sensitivity": 1.0,
        "Aim Y-axis sensitivity": 1.0,
    },
    description="Game Sensitivity Description",
)

afk_config_option = ConfigOption(
    "挂机设置",
    {  # 全局配置示例
        "提示音": True,
        "提示音次数": 2,
        "弹出通知": True,
        "防止鼠标干扰": True,
        "鼠标抖动": True,
        "鼠标抖动锁定在窗口范围": True,
    },
    description="挂机相关设置",
    config_description={
        "提示音": "在需要时发出声音提醒",
        "提示音次数": "单次提示响几次",
        "弹出通知": "是否弹出windows通知",
        "防止鼠标干扰": "启动任务时和特定场景下会将鼠标移动到安全位置",
        "鼠标抖动": "建议启用",
        "鼠标抖动锁定在窗口范围": "建议启用, 鼠标抖动时如果不在窗口范围则设置到窗口范围内",
    },
)

monthly_card_config_option = ConfigOption(
    "Monthly Card Config",
    {"Check Monthly Card": False, "Monthly Card Time": 5},
    description="Turn on to avoid interruption by monthly card when executing tasks",
    config_description={
        "Check Monthly Card": "Check for monthly card to avoid interruption of tasks",
        "Monthly Card Time": "Your computer's local time when the monthly card will popup, hour in (1-24)",
    },
)


def make_bottom_right_black(frame):  # 可选. 某些游戏截图时遮挡UID使用
    """
    Changes a portion of the frame's pixels at the bottom middle to black.

    Args:
        frame: The input frame (NumPy array) from OpenCV.

    Returns:
        The modified frame with the bottom-right corner blackened.  Returns the original frame
        if there's an error (e.g., invalid frame).
    """
    try:
        height, width = frame.shape[:2]  # Get height and width

        # Calculate the size of the black rectangle
        black_width = int(0.13 * width)
        black_height = int(0.025 * height)

        # Calculate the starting coordinates of the rectangle
        start_x = width // 2 - black_width // 2
        end_x = start_x + black_width
        start_y = height - black_height

        # Create a black rectangle (NumPy array of zeros)
        black_rect = np.zeros(
            (black_height, black_width, frame.shape[2]), dtype=frame.dtype
        )  # Ensure same dtype

        # Replace the bottom-middle portion of the frame with the black rectangle
        frame[start_y:height, start_x:end_x] = black_rect

        return frame
    except Exception as e:
        print(f"Error processing frame: {e}")
        return frame


config = {
    "custom_tasks": False,  # 自定义脚本/模板功能已移除（个人精简版）
    "debug": False,  # Optional, default: False
    "use_gui": True,  # 目前只支持True
    "config_folder": "configs",  # 最好不要修改
    "global_configs": [
        key_config_option,
        sensitivity_config_option,
        afk_config_option,
        monthly_card_config_option,
    ],
    "screenshot_processor": make_bottom_right_black,  # 在截图的时候对frame进行修改, 可选
    "gui_icon": "icons/icon.png",  # 窗口图标, 最好不需要修改文件名
    "wait_until_before_delay": 0,
    "wait_until_check_delay": 0,
    "wait_until_settle_time": 0,  # 调用 wait_until时候, 在第一次满足条件的时候, 会等待再次检测, 以避免某些滑动动画没到预定位置就在动画路径中被检测到
    "ocr": {  # 可选, 使用的OCR库
        "lib": "onnxocr",
        "params": {
            "use_openvino": True,
        },
    },
    "windows": {  # required  when supporting windows game
        "exe": ["EM-Win64-Shipping.exe"],
        "hwnd_class": "UnrealWindow",  # 增加重名检查准确度
        "interaction": "PostMessage",  # 支持大多数PC游戏后台点击
        "capture_method": [
            "BitBlt_RenderFull",
        ],  # 唯一保留：WGC 在游戏窗口被遮挡/移出屏幕/最小化时会停止更新帧（脚本拿冻结帧失明），
        # 导致跳过对话、拾取等识别功能失效；BitBlt_RenderFull(PrintWindow) 后台持续出帧，是挂机唯一可靠方案
        "check_hdr": False,  # 当用户开启AutoHDR时候提示用户, 但不禁止使用
        "force_no_hdr": False,  # True=当用户开启AutoHDR时候禁止使用
    },
    "browser": {
        "url": "https://dna.yingxiong.com/cloudgame/",
        "resolution": (1600, 900),
        "nick": "云游戏(需要Win11并安装Edge)",
    },
    "start_timeout": 120,  # default 60
    "window_size": {  # ok-script窗口大小
        "width": 1200,
        "height": 800,
        "min_width": 600,
        "min_height": 450,
    },
    "supported_resolution": {
        "ratio": "16:9",  # 支持的游戏分辨率
        "min_size": (1600, 900),  # 支持的最低游戏分辨率
        "resize_to": [
            (1600, 900),
            (1920, 1080),
            (2560, 1440),
        ],  # 可选, 如果非16:9自动缩放为 resize_to（用户 16:11 定案：优先 1600x900）
    },
    "about": """
        <p style="color:#e6a23c;">
        <strong>Make OKDNA Great Again!</strong><br>
        <strong>DNAGA</strong> 是一款《二重螺旋》挂机助手个人精简版，保留全自动无尽扼守、自动驱离、自动无尽探险、自动调停、自动护送刷图、自动戏剧、自动迷津七个委托任务，
        以及自动拾取、自动跳过对话、关卡按键宏、自动重开关卡、灾厄自动下一关五个实时触发功能。
        </p>

        <p style="color:red;">
        <strong>本软件是免费开源的（AGPL-3.0）。如果你被收费，请立即退款。</strong><br>
        <strong>This software is free and open-source (AGPL-3.0). If you were charged for it, please request a refund immediately.</strong>
        </p>

        <p style="color:red;">
            <strong>本软件仅供个人使用，用于学习 Python 编程、计算机视觉、UI 自动化等。</strong> 请勿将其用于任何营利性或商业用途。<br>
            <strong>This software is for personal use only, intended for learning Python programming, computer vision, UI automation, and similar purposes.</strong> Do not use it for any commercial or profit-seeking activities.
        </p>

        <p style="color:red;">
            <strong>使用本软件可能会导致账号被封。</strong> 请在了解风险后再使用。<br>
            <strong>Using this software may result in account bans.</strong> Please proceed only if you fully understand the risks.
        </p>

        <p style="color:gray;">
        基于 BnanZ0 的 <a href="https://github.com/BnanZ0/ok-duet-night-abyss">ok-duet-night-abyss</a>（二重螺旋助手）修改，遵循 AGPL-3.0 开源。<br>
        Based on <a href="https://github.com/BnanZ0/ok-duet-night-abyss">ok-duet-night-abyss</a> by BnanZ0, licensed under AGPL-3.0.
        </p>
    """,
    "screenshots_folder": "screenshots",  # 截图存放目录, 每次重新启动会清空目录
    "gui_title": "DNAGA 助手",  # Optional
    "template_matching": {
        "coco_feature_json": os.path.join(
            "assets", "coco_annotations.json"
        ),  # coco格式标记, 需要png图片, 在debug模式运行后, 会对进行切图仅保留被标记部分以减少图片大小
        "default_horizontal_variance": 0.004,  # 默认x偏移, 查找不传box的时候, 会根据coco坐标, match偏移box内的
        "default_vertical_variance": 0.004,  # 默认y偏移
        "default_threshold": 0.8,  # 默认threshold
    },
    "template_tab": {
        # 默认是否生成标签枚举
        "generate_label_enum": True,
        # 默认标签枚举的相对路径
        "label_enum_relative_path": "src/Labels",
    },
    "version": version,  # 版本
    "my_app": [
        "src.globals",
        "Globals",
    ],  # 全局单例对象, 可以存放加载的模型, 使用og.my_app调用
    "onetime_tasks": [  # tasks to execute
        ["src.tasks.config.CommissionConfig", "CommissionConfig"],
        ["src.tasks.AutoEndlessHold", "AutoEndlessHold"],
        ["src.tasks.AutoHoldLegacy", "AutoHoldLegacy"],
        ["src.tasks.AutoExpulsion", "AutoExpulsion"],
        ["src.tasks.AutoEscortFarm", "AutoEscortFarm"],
        ["src.tasks.AutoEndlessExploration", "AutoEndlessExploration"],
        ["src.tasks.AutoMediation", "AutoMediation"],
        ["src.tasks.AutoDrama", "AutoDrama"],
        ["src.tasks.AutoAbyssRogue", "AutoAbyssRogue"],
    ],
    "trigger_tasks": [
        ["src.tasks.trigger.AutoPickTask", "AutoPickTask"],
        ["src.tasks.trigger.AutoRogueDialogTask", "AutoRogueDialogTask"],
        ["src.tasks.trigger.KeyMacroTask", "KeyMacroTask"],
        ["src.tasks.trigger.AutoRestartLevelTask", "AutoRestartLevelTask"],
        ["src.tasks.trigger.AutoCalamityNextTask", "AutoCalamityNextTask"],
    ],
    "scene": ["src.scene.DNAScene", "DNAScene"],
}
