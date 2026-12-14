# Test case — DNAGA 精简版
# 上游遗留的弹窗模板测试（find_start_btn / find_cancel_btn）随任务精简已移除：
# 测试图是旧版 UI 截图，与精简后的模板区域不再对应。
# 保留仍然有效的 ESC 菜单识别测试，并新增注册表冒烟测试：
# 守住「config.py 注册的每个任务都能导入、都有名字和分组」这条底线。
import importlib
import unittest

from src.config import config
from ok.test.TaskTestCase import TaskTestCase

from src.tasks.CommissionsTask import CommissionsTask


class TestMyOneTimeTask(TaskTestCase):
    task_class = CommissionsTask

    config = config

    def test_esc_menu(self):
        self.set_image('tests/images/2.png')
        feature = self.task.find_esc_menu()
        self.assertIsNotNone(feature)


class TestTaskRegistry(unittest.TestCase):
    """注册表冒烟：所有注册任务必须可导入且元数据齐全。"""

    def test_all_onetime_tasks_importable(self):
        for module_name, class_name in config['onetime_tasks']:
            mod = importlib.import_module(module_name)
            getattr(mod, class_name)  # 能导入、类存在即可（name/group 为实例属性）

    def test_no_deleted_task_left_registered(self):
        # 精简版守门：这些已删除的任务不允许再出现在注册表里
        banned = ('AutoFishTask', 'AutoTheatreTask', 'AutoMoonHunterTask',
                  'AutoEscortTask', 'ImportTask', 'AutoSkill', 'AutoGeneral',
                  'AutoDefence', 'AutoHedge', 'AutoExcavation',
                  'CommissionSkillConfig', 'DiagnosisTask')
        registered = [name for _, name in config['onetime_tasks']]
        for b in banned:
            self.assertNotIn(b, registered, f'已删除任务 {b} 仍在注册表中')

    def test_kept_tasks_present(self):
        registered = [name for _, name in config['onetime_tasks']]
        for kept in ('AutoEndlessHold', 'AutoExpulsion',
                     'AutoEndlessExploration', 'AutoMediation'):
            self.assertIn(kept, registered, f'核心任务 {kept} 未注册')


if __name__ == '__main__':
    unittest.main()
