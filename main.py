import logging
import sys
import os
from pathlib import Path

# 确保将项目根目录加入模块搜索路径
project_root = Path(__file__).resolve().parent
if str(project_root) not in sys.path:
    sys.path.insert(0, str(project_root))

from PySide6.QtWidgets import QApplication
from PySide6.QtCore import Qt
from src.core.config import AppConfig
from src.core.logging_setup import setup_logging
from src.gui.main_window import MainWindow
from src.gui.notify import Notifier
from src.gui.theme import get_app_icon

logger = logging.getLogger(__name__)


def main():
    # 0. 解析命令行开关：--silent 用于开发调试/无人值守场景，抑制所有模态弹窗
    silent = "--silent" in sys.argv
    verbose = "--verbose" in sys.argv
    # 剔除自定义开关，避免被 QApplication 当作未知 Qt 参数处理
    sys.argv = [a for a in sys.argv if a not in ("--silent", "--verbose")]

    # 0.1 在 Windows 平台注册专属 AppUserModelID，确保任务栏正确展示自定义应用图标而非 Python 默认图标
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("TableMigrateTool.App.1.0")
        except Exception:
            pass

        # 0.2 把当前控制台代码页切到 UTF-8(65001)，否则终端会按 GBK 解释
        #     UTF-8 日志字节，中文仍然显示为乱码（如 ▒▒ʼɨ▒▒）。
        try:
            import ctypes
            ctypes.windll.kernel32.SetConsoleOutputCP(65001)
            ctypes.windll.kernel32.SetConsoleCP(65001)
        except Exception:
            pass

    # 1. 初始化便携数据目录结构
    AppConfig.initialize()

    # 1.1 初始化日志与提示层：--silent 或 TMT_SILENT_UI=1 时不再弹出任何错误框
    setup_logging(verbose=verbose)
    if silent:
        Notifier.set_silent(True)

    # 1.2 打印代码版本戳：用于确认「当前跑的到底是不是最新代码」。
    # 排查「改了没生效」时，这一行是最先要核对的事实依据。
    _gui_file = Path(__file__).resolve().parent / "src" / "gui" / "main_window.py"
    try:
        _gui_mtime = _gui_file.stat().st_mtime
        _gui_mtime_str = __import__("datetime").datetime.fromtimestamp(
            _gui_mtime
        ).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        _gui_mtime_str = "未知"
    logger.info(
        "应用启动（静默提示模式：%s）｜ 诊断埋点=SCAN_DIAG-v2 ｜ "
        "main_window.py 修改时间=%s ｜ 入口=%s",
        "开启" if Notifier.is_silent() else "关闭",
        _gui_mtime_str,
        Path(__file__).resolve(),
    )

    # 2. 启用高 DPI 缩放支持
    if hasattr(Qt, 'AA_EnableHighDpiScaling'):
        QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
    if hasattr(Qt, 'AA_UseHighDpiPixmaps'):
        QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)

    app = QApplication(sys.argv)
    app.setApplicationName("TableMigrateTool")
    app.setApplicationDisplayName("SQL Server 数据库工具箱 (迁移与导出)")

    # 全局设置应用程序图标（所有子弹窗和窗口自动继承）
    icon = get_app_icon()
    if not icon.isNull():
        app.setWindowIcon(icon)

    # 3. 实例化主窗口并显示
    window = MainWindow()
    if not icon.isNull():
        window.setWindowIcon(icon)
    window.show()

    sys.exit(app.exec())


if __name__ == "__main__":
    main()
