"""集中提示层 Notifier 的静默/非阻塞/去重行为测试。

覆盖 GUI 错误弹窗治理的核心契约：
1. 静默模式下绝不调用 QMessageBox（开发测试期不再弹开发测试报错框）；
2. 静默模式下 question 返回安全默认值 No（不会误触发高危操作确认）；
3. 非阻塞模式只走状态栏 sink，不弹模态框；
4. 静默模式下若 QMessageBox 已被用例 mock，则尊重 mock 约定调用；
5. 去重窗口可抑制重复提示；
6. 环境变量 TMT_SILENT_UI 的开关语义。
"""

import os
import unittest
from unittest.mock import MagicMock, patch

from PySide6.QtWidgets import QMessageBox

from src.gui.notify import Notifier


class TestNotifierSilent(unittest.TestCase):
    """静默模式行为。"""

    def setUp(self):
        Notifier.reset()
        Notifier.set_silent(True)

    def tearDown(self):
        Notifier.reset()

    def test_silent_mode_never_calls_message_box(self):
        """静默模式下 warning/critical/information 完全不触碰 QMessageBox。"""
        calls = []
        # 用普通函数（非 mock）替身，确保能真实反映「是否发生了弹窗调用」
        with patch.object(QMessageBox, "warning", new=lambda *a, **k: calls.append("warning")), \
                patch.object(QMessageBox, "critical", new=lambda *a, **k: calls.append("critical")), \
                patch.object(QMessageBox, "information", new=lambda *a, **k: calls.append("information")):
            Notifier.warning(None, "连接失败", "数据库驱动不存在")
            Notifier.critical(None, "扫描失败", "无法连接目标库")
            Notifier.information(None, "提示", "已完成")

        self.assertEqual(calls, [])

    def test_silent_question_returns_safe_default_no(self):
        """静默模式下确认框默认返回 No，避免误执行高危操作。"""
        calls = []
        with patch.object(QMessageBox, "question",
                          new=lambda *a, **k: calls.append("question")):
            ans = Notifier.question(None, "删除确认", "确定要删除数据源吗？")
        self.assertEqual(ans, QMessageBox.No)
        self.assertEqual(calls, [])

    def test_silent_question_respects_explicit_default(self):
        """显式给出 default_button 时静默返回该值。"""
        with patch.object(QMessageBox, "question", new=lambda *a, **k: None):
            ans = Notifier.question(
                None, "确认", "继续？",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes,
            )
        self.assertEqual(ans, QMessageBox.Yes)

    def test_silent_mode_still_calls_existing_mock(self):
        """静默模式下若 QMessageBox 已被 mock，则按其约定调用（兼容既有用例）。"""
        with patch("src.gui.main_window.QMessageBox.warning") as m_warn:
            Notifier.warning(None, "提示", "请至少勾选一个对象")
        self.assertTrue(m_warn.called)

    def test_is_silent_respects_explicit_switch(self):
        """set_silent(False) 可强制恢复弹窗行为。"""
        Notifier.set_silent(False)
        self.assertFalse(Notifier.is_silent())


class TestNotifierNonBlocking(unittest.TestCase):
    """非阻塞模式（后台自动流程）行为。"""

    def setUp(self):
        Notifier.reset()
        # 显式关闭静默，才能验证「非阻塞 → 走状态栏」这一分支
        Notifier.set_silent(False)

    def tearDown(self):
        Notifier.reset()

    def test_non_blocking_does_not_show_dialog_and_hits_sink(self):
        """非阻塞模式不弹窗，而是把提示送到状态栏 sink。"""
        messages = []
        Notifier.set_status_sink(messages.append)
        with patch.object(QMessageBox, "warning") as m_warn:
            Notifier.warning(
                None, "连接提示", "无法获取来源端数据库列表：\n驱动未安装",
                non_blocking=True,
            )
        m_warn.assert_not_called()
        self.assertEqual(len(messages), 1)
        self.assertIn("连接提示", messages[0])
        # 状态栏为单行展示，仅承载首行摘要（完整文案仍完整落入日志）
        self.assertIn("无法获取来源端数据库列表", messages[0])
        self.assertNotIn("\n", messages[0])

    def test_non_blocking_tolerates_broken_sink(self):
        """状态栏回调自身异常不得影响主流程。"""
        def _boom(_msg):
            raise RuntimeError("状态栏不可用")

        Notifier.set_status_sink(_boom)
        # 不应抛出异常
        Notifier.warning(None, "连接提示", "错误", non_blocking=True)


class TestNotifierDedupe(unittest.TestCase):
    """重复提示抑制。"""

    def setUp(self):
        Notifier.reset()
        Notifier.set_silent(False)

    def tearDown(self):
        Notifier.reset()

    def test_dedupe_suppresses_repeated_prompt(self):
        """开启 dedupe 时，相同标题+文案在时间窗内只弹一次。"""
        with patch.object(QMessageBox, "critical") as m_crit:
            Notifier.critical(None, "连接失败", "服务器不可达", dedupe=True)
            Notifier.critical(None, "连接失败", "服务器不可达", dedupe=True)
        self.assertEqual(m_crit.call_count, 1)

    def test_no_dedupe_by_default(self):
        """默认不去重，保证每次显式操作都有反馈。"""
        with patch.object(QMessageBox, "critical") as m_crit:
            Notifier.critical(None, "连接失败", "服务器不可达")
            Notifier.critical(None, "连接失败", "服务器不可达")
        self.assertEqual(m_crit.call_count, 2)


class TestNotifierEnvSwitch(unittest.TestCase):
    """环境变量开关语义。"""

    def setUp(self):
        Notifier.reset()

    def tearDown(self):
        Notifier.reset()

    def test_env_flag_enables_silent(self):
        with patch.dict(os.environ, {"TMT_SILENT_UI": "1"}):
            self.assertTrue(Notifier.is_silent())

    def test_env_flag_disables_silent(self):
        with patch.dict(os.environ, {"TMT_SILENT_UI": "0"}):
            self.assertFalse(Notifier.is_silent())

    def test_explicit_switch_wins_over_env(self):
        with patch.dict(os.environ, {"TMT_SILENT_UI": "1"}):
            Notifier.set_silent(False)
            self.assertFalse(Notifier.is_silent())


if __name__ == "__main__":
    unittest.main()
