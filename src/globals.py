from PySide6.QtCore import QObject, Signal
from pynput import mouse, keyboard
import concurrent.futures
import os
import json
from qfluentwidgets import DoubleSpinBox
from PySide6.QtWidgets import QApplication
from ok import Logger, og
from threading import Event

logger = Logger.get_logger(__name__)

# --- 猴子补丁 ---
# 修改 DoubleSpinBox，使其默认拥有一个更大的最大值
_original_init = DoubleSpinBox.__init__


def _new_init(self, *args, **kwargs):
    _original_init(self, *args, **kwargs)
    self.setMaximum(99999.0)


DoubleSpinBox.__init__ = _new_init


# --- 猴子补丁 ---


class Globals(QObject):
    clicked = Signal(int, int, object, bool)
    pressed = Signal(object)

    def __init__(self, exit_event):
        super().__init__()
        self.pynput_mouse = None
        self.pynput_keyboard = None
        self._thread_pool_executor_max_workers = 0
        self.thread_pool_executor = None
        self.thread_pool_exit_event = Event()
        self.shared_frame = None
        self.exit_event = exit_event
        exit_event.bind_stop(self)
        self.init_pynput()
        self.init_game_keepalive()

    def stop(self):
        logger.info("pynput stop")
        self.reset_pynput()
        self.shutdown_thread_pool_executor()

    def init_game_keepalive(self):
        """真后台保活线程：游戏被最小化时自动还原并移到屏幕外。

        最小化窗口无法被任何截图方式抓取（尺寸塌缩且停止渲染），表现为「助手掉了」；
        移到屏幕外的窗口对用户完全不可见，但 PrintWindow 截图与 PostMessage 按键照常工作，
        实现游戏后台挂机、前台做别的事。热键 Ctrl+Alt+G 可把游戏窗口拉回屏幕。
        """
        import threading

        OFFSCREEN_X, OFFSCREEN_Y = -2000, -2000

        def restore_offscreen():
            import win32gui
            import win32con
            hwnd = win32gui.FindWindow('UnrealWindow', None)
            if not hwnd:
                return
            # 先尝试不抢焦点的还原；SW_SHOWNOACTIVATE 对部分最小化窗口无效，需 SW_RESTORE 兜底
            win32gui.ShowWindow(hwnd, 8)  # SW_SHOWNOACTIVATE
            if win32gui.IsIconic(hwnd):
                win32gui.ShowWindow(hwnd, 9)  # SW_RESTORE 强还原（可能短暂改变焦点）
            l, t, r, b = win32gui.GetWindowRect(hwnd)
            win32gui.SetWindowPos(hwnd, win32con.HWND_BOTTOM, OFFSCREEN_X, OFFSCREEN_Y,
                                  r - l, b - t,
                                  win32con.SWP_NOACTIVATE)
            logger.info(f'keepalive: minimized window restored off-screen ({OFFSCREEN_X},{OFFSCREEN_Y})')

        def keepalive_loop():
            try:
                import win32gui
            except ImportError:
                logger.error('keepalive: win32gui unavailable')
                return
            logger.info('game keepalive start (check every 5s)')
            while not self.exit_event.is_set():
                try:
                    hwnd = win32gui.FindWindow('UnrealWindow', None)
                    if hwnd and win32gui.IsIconic(hwnd):
                        restore_offscreen()
                except Exception as e:
                    logger.error(f'keepalive error: {e}')
                self.exit_event.wait(5.0)
            logger.info('game keepalive stop')

        threading.Thread(target=keepalive_loop, daemon=True, name='game-keepalive').start()

    def init_pynput(self):
        logger.info("pynput start")
        if self.pynput_mouse is None:
            self.pynput_mouse = mouse.Listener(on_click=self.on_click)
            self.pynput_mouse.start()
        if self.pynput_keyboard is None:
            self.pynput_keyboard = keyboard.Listener(on_press=self.on_press)
            self.pynput_keyboard.start()

    def reset_pynput(self):
        if self.pynput_mouse:
            self.pynput_mouse.stop()
            self.pynput_mouse = None
        if self.pynput_keyboard:
            self.pynput_keyboard.stop()
            self.pynput_keyboard = None

    def on_click(self, x, y, button, pressed):
        self.clicked.emit(x, y, button, pressed)

    def on_press(self, key):
        self.pressed.emit(key)
        # 全局热键 Ctrl+Alt+G：把屏幕外的游戏窗口拉回屏幕中央
        try:
            import win32api
            import win32gui
            import win32con
            ctrl = win32api.GetAsyncKeyState(0x11) & 0x8000
            alt = win32api.GetAsyncKeyState(0x12) & 0x8000
            g = win32api.GetAsyncKeyState(0x47) & 0x8000
            if ctrl and alt and g:
                hwnd = win32gui.FindWindow('UnrealWindow', None)
                if hwnd:
                    l, t, r, b = win32gui.GetWindowRect(hwnd)
                    screen_w = win32api.GetSystemMetrics(0)
                    screen_h = win32api.GetSystemMetrics(1)
                    # 判断窗口是否在屏幕外（完全或大部分不可见）
                    if l < -100 or t < -100 or l >= screen_w or t >= screen_h:
                        win32gui.SetWindowPos(hwnd, win32con.HWND_TOPMOST, 160, 60, r - l, b - t,
                                              win32con.SWP_NOACTIVATE)
                        win32gui.SetWindowPos(hwnd, win32con.HWND_NOTOPMOST, 160, 60, r - l, b - t,
                                              win32con.SWP_NOACTIVATE)
                        logger.info('hotkey: game window brought back on screen (Ctrl+Alt+G)')
        except Exception as e:
            logger.debug(f'hotkey check error: {e}')

    def on_show_main_window(self, main_window):
        # 主窗口显示后延迟弹出快速上手教程（框架自动回调）
        logger.info('on_show_main_window called, schedule tutorial')
        try:
            from PySide6.QtCore import QTimer
            QTimer.singleShot(600, lambda: self._show_tutorial(main_window))
        except Exception as e:
            logger.error(f"show tutorial failed: {e}")

    def _tutorial_seen_path(self):
        base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        return os.path.join(base, 'configs', 'tutorial_seen.json')

    def _show_tutorial(self, main_window):
        try:
            seen_path = self._tutorial_seen_path()
            skip = False
            if os.path.isfile(seen_path):
                try:
                    with open(seen_path, 'r', encoding='utf-8-sig') as f:
                        skip = bool(json.load(f).get('skip', False))
                except Exception:
                    pass
            if skip:
                logger.info('tutorial skipped by user preference')
                return
            logger.info('tutorial dialog showing')

            from PySide6.QtWidgets import QDialog, QVBoxLayout, QLabel, QCheckBox, QPushButton, QHBoxLayout
            from PySide6.QtGui import QFont
            from PySide6.QtCore import Qt

            dlg = QDialog(main_window)
            dlg.setWindowTitle('快速上手教程')
            dlg.setModal(True)
            dlg.resize(580, 500)
            lay = QVBoxLayout(dlg)
            lay.setContentsMargins(30, 24, 30, 18)
            lay.setSpacing(10)

            title = QLabel('二重螺旋助手 · 怎么用')
            tf = QFont()
            tf.setPointSize(14)
            tf.setBold(True)
            title.setFont(tf)
            lay.addWidget(title)

            html = (
                '<div style="font-size:14px; line-height:1.55;">'
                '<p><b>第 1 步：</b>先打开游戏《二重螺旋》，窗口<b>不要最小化</b>（切到别的窗口没关系，游戏会后台运行）。</p>'
                '<p><b>第 2 步：</b>在下面的开关列表里，把想用的功能拨到 <b>Enabled</b>，拨回 Disabled 就是关闭。<br>'
                '&nbsp;&nbsp;&nbsp;&nbsp;例如 <b>Auto Pick（自动拾取）</b>：拨到 Enabled 后，角色身边的掉落物会被自动拾取。</p>'
                '<p><b>第 3 步：</b>带「开始」按钮的功能（如自动钓鱼）：点 <b>Start</b> 启动，点 <b>Stop</b> 停止。</p>'
                '<p><b>第 4 步：</b>不用了就点右上角 × 关闭本程序。</p>'
                '<p style="color:#e67e22;">注意：使用前请先关闭原版 ok-dna；自动玩游戏有封号风险，请自行评估。</p>'
                '</div>'
            )
            body = QLabel(html)
            body.setWordWrap(True)
            body.setTextInteractionFlags(Qt.TextBrowserInteraction)
            lay.addWidget(body)

            lay.addStretch(1)

            row = QHBoxLayout()
            self._tutorial_skip_checkbox = QCheckBox('下次启动不再自动弹出')
            row.addWidget(self._tutorial_skip_checkbox)
            row.addStretch(1)
            btn = QPushButton('开始使用')
            btn.setMinimumWidth(110)
            btn.setMinimumHeight(32)
            btn.clicked.connect(dlg.accept)
            row.addWidget(btn)
            lay.addLayout(row)

            dlg.exec()

            if self._tutorial_skip_checkbox.isChecked():
                try:
                    os.makedirs(os.path.dirname(seen_path), exist_ok=True)
                    with open(seen_path, 'w', encoding='utf-8') as f:
                        json.dump({'skip': True}, f)
                except Exception as e:
                    logger.error(f'save tutorial preference failed: {e}')
        except Exception as e:
            logger.error(f'tutorial dialog error: {e}')

    def get_thread_pool_executor(self, max_workers=6):
        """
        获取全局执行器。
        如果请求的 max_workers 大于当前值，将安全地重建线程池。
        """
        if self.thread_pool_executor is not None and max_workers > self._thread_pool_executor_max_workers:
            logger.info(
                f"thread pool max_workers not enough, reset max_workers {self._thread_pool_executor_max_workers} -> {max_workers}")
            self.shutdown_thread_pool_executor()

        if self.thread_pool_executor is None:
            logger.info(f"create thread pool executor, max_workers: {max_workers}")
            self.thread_pool_exit_event.clear() 
            self.thread_pool_executor = concurrent.futures.ThreadPoolExecutor(max_workers=max_workers)
            self._thread_pool_executor_max_workers = max_workers

        return self.thread_pool_executor

    def shutdown_thread_pool_executor(self):
        if self.thread_pool_executor is not None:
            logger.info("Shutting down thread pool executor...")
            self.thread_pool_exit_event.set()
            self.thread_pool_executor.shutdown(wait=False, cancel_futures=True)
            self.thread_pool_executor = None
            self._thread_pool_executor_max_workers = 0

    def submit_periodic_task(self, delay, task, *args, **kwargs):
        """
        提交一个循环任务到线程池。
        如果要停止循环，任务函数应返回 False。
        
        :param task: 要执行的函数
        :param delay: 每次执行后的间隔时间（秒）
        :param args: 位置参数
        :param kwargs: 关键字参数
        """
        executor = self.get_thread_pool_executor()

        def loop_wrapper():
            logger.debug(f"Periodic task {task.__name__} started.")
            
            while not self.thread_pool_exit_event.is_set():
                should_stop = False
                try:
                    if task(*args, **kwargs) is False:
                        should_stop = True
                except Exception as e:
                    logger.error(f"Error in periodic task {task.__name__}: {e}")

                if should_stop:
                    logger.debug(f"Periodic task {task.__name__} decided to stop.")
                    break
        
                if self.thread_pool_exit_event.wait(timeout=delay):
                    logger.debug(f"Periodic task {task.__name__} received stop signal.")
                    break
            
            logger.debug(f"Periodic task {task.__name__} stopped.")

        executor.submit(loop_wrapper)

if __name__ == "__main__":
    glbs = Globals(exit_event=None)
