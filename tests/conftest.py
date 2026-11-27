"""测试全局配置：隔离真实持久化目录，避免任何用例读到生产数据源。

背景：项目便携模式下数据存放在 <项目根>/data/app.db。该库中通常存有真实的
生产数据源（如内网 SQL Server / MySQL 地址）。若测试构建 MainWindow、
ExportWidget 等 GUI 组件时不加隔离，就会读到这些真实数据源并在后台发起
真实网络连接，导致测试从毫秒级暴涨到分钟级甚至挂死。

本文件通过把 AppConfig 的基础目录重定向到临时目录，让所有 AppStorage 实例
天然运行在沙箱中，从根上消除该类问题，无需逐个用例打补丁。

此外还提供**全局弹窗兜底**（见 ``silence_dialogs`` fixture）：
即便有调用点绕过 ``Notifier`` 直接使用 ``QMessageBox``，在无头环境下也不会
阻塞挂死——所有静态方法统一替换为不弹框的替身。
"""

import atexit
import shutil
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

from PySide6.QtWidgets import QMessageBox

from src.core.config import AppConfig
from src.gui.notify import Notifier


@pytest.fixture(scope="session", autouse=True)
def silence_dialogs():
    """会话级全局兜底：任何 QMessageBox 弹窗一律不阻塞。

    每个用例内的局部 patch 仍然生效（局部 patch 会覆盖此处的替身）。
    """
    def _no_block(*args, **kwargs):
        # 兼容 question/warning 的「带按钮」调用，统一返回 No（安全拒绝）
        return QMessageBox.No

    with patch.object(QMessageBox, "warning", side_effect=_no_block), \
            patch.object(QMessageBox, "critical", side_effect=_no_block), \
            patch.object(QMessageBox, "information", side_effect=_no_block), \
            patch.object(QMessageBox, "question", side_effect=_no_block), \
            patch.object(QMessageBox, "about", side_effect=_no_block):
        Notifier.set_silent(True)
        try:
            yield
        finally:
            Notifier.reset()


@pytest.fixture(scope="session", autouse=True)
def isolated_data_dir():
    """在整个测试会话期间，把 AppConfig 的根目录指向临时目录。"""
    tmp_root = Path(tempfile.mkdtemp(prefix="tmt_test_data_"))
    original_get_base_dir = AppConfig.get_base_dir

    # get_base_dir 在 AppConfig 上是 staticmethod，替换时需保持静态方法语义
    AppConfig.get_base_dir = staticmethod(lambda: tmp_root)

    def _cleanup():
        AppConfig.get_base_dir = original_get_base_dir
        shutil.rmtree(tmp_root, ignore_errors=True)

    atexit.register(_cleanup)
    try:
        yield tmp_root
    finally:
        # 会话结束恢复原实现并清理临时目录
        try:
            AppConfig.get_base_dir = original_get_base_dir
        except Exception:
            pass
        shutil.rmtree(tmp_root, ignore_errors=True)
        try:
            atexit.unregister(_cleanup)
        except Exception:
            pass
