"""步骤指示器（可点击导航）门控测试。

覆盖三块核心行为：
1. 指示器控件已由 QLabel 改造为可点击的 QPushButton，并按「已到达步骤」控制可用性；
2. _on_step_nav_clicked 门禁：未解锁步骤点击无效、执行期间锁定、回到步骤 1 直接生效；
3. 前置校验链 _goto_step2/_goto_step3/_goto_step4 通过 bool 返回值表达成败，供导航复用。
迁移页与导出页同构校验。
"""

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PySide6.QtWidgets import QApplication, QPushButton

from src.core.config import AppConfig
from src.core.storage import AppStorage
from src.gui.main_window import MainWindow
from src.gui.export_widget import ExportWidget


app = QApplication.instance()
if app is None:
    app = QApplication([])


class TestMigrationStepNavigation(unittest.TestCase):
    """迁移向导（5 步）的点击导航门控。"""

    def setUp(self):
        AppConfig.initialize()
        self.storage = AppStorage()
        self.win = MainWindow()

    def tearDown(self):
        self.win.close()
        self.win.deleteLater()

    def test_step_buttons_are_clickable_widgets(self):
        """指示器应为可点击按钮，且数量与向导步骤一致。"""
        self.assertEqual(len(self.win.step_buttons), 5)
        for btn in self.win.step_buttons:
            self.assertIsInstance(btn, QPushButton)
            self.assertTrue(btn.isFlat(), "导航按钮应无边框（flat）")

    def test_only_reached_steps_are_enabled(self):
        """初始仅步骤 1 可用，后续未到达步骤全部禁用。"""
        self.assertEqual(self.win._max_reached_step, 0)
        self.assertTrue(self.win.step_buttons[0].isEnabled())
        for idx in range(1, 5):
            self.assertFalse(
                self.win.step_buttons[idx].isEnabled(),
                f"第 {idx + 1} 步尚未到达，必须禁用点击",
            )

    def test_click_locked_step_is_ignored(self):
        """点击尚未解锁的步骤应被门控拦截，仍停留在当前页。"""
        self.win._on_step_nav_clicked(3)
        self.assertEqual(self.win.stacked_widget.currentIndex(), 0)
        self.assertEqual(self.win._current_step_idx, 0)

    def test_click_back_to_step1_from_reached_step(self):
        """已走过的步骤可点击回退，回到步骤 1 无需任何校验。"""
        self.win._max_reached_step = 2
        self.win._set_current_step(2)
        self.win._on_step_nav_clicked(0)
        self.assertEqual(self.win.stacked_widget.currentIndex(), 0)

    def test_execution_lock_blocks_navigation(self):
        """迁移执行期间导航整体锁定，任何点击都不生效。"""
        self.win._max_reached_step = 3
        self.win._set_current_step(3)
        self.win._step_nav_locked = True
        self.win._update_step_indicator(3)

        for btn in self.win.step_buttons:
            self.assertFalse(btn.isEnabled(), "执行中所有导航按钮都应禁用")

        self.win._on_step_nav_clicked(0)
        self.assertEqual(self.win.stacked_widget.currentIndex(), 3)

    @patch("src.gui.main_window.QMessageBox.warning")
    def test_goto_step2_returns_false_without_datasource(self, mock_warn):
        """缺少数据源时 _goto_step2 返回 False，导航链应中止。"""
        self.assertFalse(self.win._goto_step2())
        self.assertTrue(mock_warn.called)
        self.assertEqual(self.win.stacked_widget.currentIndex(), 0)

    @patch("src.gui.main_window.QMessageBox.warning")
    def test_goto_step3_returns_false_without_selection(self, mock_warn):
        """未勾选任何对象时 _goto_step3 返回 False。"""
        self.assertFalse(self.win._goto_step3())
        self.assertTrue(mock_warn.called)

    @patch("src.gui.main_window.QMessageBox.warning")
    def test_nav_chain_aborts_when_validation_fails(self, mock_warn):
        """前置校验失败时，点击导航停留在原页且不解锁后续步骤。"""
        self.win._max_reached_step = 2
        self.win._on_step_nav_clicked(2)
        self.assertEqual(self.win.stacked_widget.currentIndex(), 0)
        self.assertTrue(mock_warn.called)

    def test_click_monitor_step_after_task_started(self):
        """任务启动过后，步骤5 解锁并可直接点击回看日志（无需复跑校验）。"""
        self.win._max_reached_step = 4
        self.win._set_current_step(3)
        self.win._on_step_nav_clicked(4)
        self.assertEqual(self.win.stacked_widget.currentIndex(), 4)


class TestExportStepNavigation(unittest.TestCase):
    """导出向导（4 步）的点击导航门控。"""

    def setUp(self):
        AppConfig.initialize()
        self.widget = ExportWidget(storage=AppStorage())

    def tearDown(self):
        self.widget.close()
        self.widget.deleteLater()

    def test_export_step_buttons_are_clickable_widgets(self):
        self.assertEqual(len(self.widget.step_buttons), 4)
        for btn in self.widget.step_buttons:
            self.assertIsInstance(btn, QPushButton)

    def test_export_only_reached_steps_enabled(self):
        self.assertTrue(self.widget.step_buttons[0].isEnabled())
        for idx in range(1, 4):
            self.assertFalse(self.widget.step_buttons[idx].isEnabled())

    def test_export_click_locked_step_ignored(self):
        self.widget._on_step_nav_clicked(2)
        self.assertEqual(self.widget.stacked_widget.currentIndex(), 0)

    def test_export_click_back_to_step1(self):
        self.widget._max_reached_step = 2
        self.widget._set_current_step(2)
        self.widget._on_step_nav_clicked(0)
        self.assertEqual(self.widget.stacked_widget.currentIndex(), 0)

    def test_export_execution_lock_blocks_navigation(self):
        self.widget._max_reached_step = 2
        self.widget._set_current_step(3)
        self.widget._step_nav_locked = True
        self.widget._update_step_indicator(3)

        for btn in self.widget.step_buttons:
            self.assertFalse(btn.isEnabled())

        self.widget._on_step_nav_clicked(0)
        self.assertEqual(self.widget.stacked_widget.currentIndex(), 3)

    @patch("src.gui.export_widget.QMessageBox.warning")
    def test_export_goto_step2_returns_false_without_datasource(self, mock_warn):
        self.assertFalse(self.widget._goto_step2())
        self.assertTrue(mock_warn.called)


if __name__ == "__main__":
    unittest.main()
