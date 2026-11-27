"""集中式 GUI 提示层（Notifier）。

背景与问题
==========
项目内各业务模块此前大量直接调用 ``QMessageBox.warning/critical/information/question``，
其中相当一部分是**后台自动流程**触发的（窗口启动后自动拉取数据库列表、切换数据源、
后台扫描对象清单等）。一旦碰上「数据库驱动未安装」「网络不通」「登录失败」这类
环境问题，就会弹出模态框：

1. 开发调试期反复弹窗，每切换一次数据源弹一次，严重打断操作节奏；
2. pytest 无头环境下 ``QMessageBox.exec()`` 会永久阻塞，直接导致用例挂死；
3. 弹窗文案与行为散落各处，无法统一降噪（去重抑制）或整体关闭。

本模块提供的能力
================
- **统一入口**：``Notifier.warning/critical/information/question``，签名与用法完全
  兼容 QMessageBox 对应静态方法，便于逐点平滑替换（``QMessageBox.Yes/No`` 等枚举
  用法保持不变）。
- **静默模式（silent）**：测试或无人值守场景下全部降级为日志，绝不弹窗。
  触发条件：显式 ``set_silent(True)``、环境变量 ``TMT_SILENT_UI=1``、
  或自动检测到 pytest 运行 / Qt offscreen 平台。
- **非阻塞提示（non_blocking=True）**：后台自动流程专用，只在日志与状态栏输出，
  不打断用户操作。主窗口可通过 ``set_status_sink()`` 注册状态栏回调。
- **去重抑制（dedupe）**：相同标题+文案在时间窗内只真正弹一次，避免连续重试时
  弹窗刷屏。

内部始终经由 ``QMessageBox.<method>`` 落地，因此现有测试中
``patch("src.gui.main_window.QMessageBox.information")`` 一类的补丁依然有效。
"""

from __future__ import annotations

import logging
import os
import sys
import time
from typing import Any, Callable, Dict, Optional, Tuple

from PySide6.QtWidgets import QMessageBox

logger = logging.getLogger(__name__)

#: 环境变量：置为 1/true/yes/on 时全局静默，置为 0/false/no/off 时强制不静默
SILENT_ENV = "TMT_SILENT_UI"

_TRUTHY = {"1", "true", "yes", "on"}
_FALSY = {"0", "false", "no", "off"}

#: None 表示自动判定；True/False 为显式设定（优先级最高）
_forced_silent: Optional[bool] = None
_status_sink: Optional[Callable[[str], None]] = None
_dedupe_window: float = 3.0
_last_shown: Dict[Tuple[str, str], float] = {}


def _env_silent() -> Optional[bool]:
    """读取环境变量中的静默开关，未设置时返回 None。"""
    raw = os.environ.get(SILENT_ENV)
    if raw is None:
        return None
    value = raw.strip().lower()
    if value in _TRUTHY:
        return True
    if value in _FALSY:
        return False
    return None


def _is_test_environment() -> bool:
    """判断当前是否运行在自动化测试/无头环境中。"""
    if "pytest" in sys.modules or "unittest" in sys.modules:
        return True
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return True
    if os.environ.get("QT_QPA_PLATFORM", "").strip().lower() == "offscreen":
        return True
    return False


def _is_mocked(obj: Any) -> bool:
    """判断目标是否已被 unittest.mock 替换（mock 为 Python 表达式，无需导入 mock 包）。"""
    return hasattr(obj, "mock_calls") or hasattr(obj, "assert_called_once_with")


class Notifier:
    """集中式提示层：所有 QMessageBox 交互的统一收敛点。"""

    SILENT_ENV = SILENT_ENV

    #: 各类型对应的日志级别
    _LEVEL = {
        "warning": logging.WARNING,
        "critical": logging.ERROR,
        "information": logging.INFO,
        "question": logging.INFO,
    }

    # ---------------------------------------------------------------- 配置接口
    @classmethod
    def set_silent(cls, silent: Optional[bool]) -> None:
        """显式开启/关闭静默模式；传 None 恢复按环境自动判定。"""
        global _forced_silent
        _forced_silent = silent

    @classmethod
    def is_silent(cls) -> bool:
        """当前是否处于静默模式（不弹任何框）。"""
        if _forced_silent is not None:
            return _forced_silent
        env = _env_silent()
        if env is not None:
            return env
        return _is_test_environment()

    @classmethod
    def set_status_sink(cls, sink: Optional[Callable[[str], None]]) -> None:
        """注册状态栏输出回调（用于承接非阻塞提示）。"""
        global _status_sink
        _status_sink = sink

    @classmethod
    def set_dedupe_window(cls, seconds: float) -> None:
        """设置相同提示的去重时间窗（秒）；<=0 表示关闭去重。"""
        global _dedupe_window
        _dedupe_window = max(0.0, float(seconds))

    @classmethod
    def reset(cls) -> None:
        """恢复默认状态（供测试隔离使用）。"""
        global _forced_silent, _status_sink, _dedupe_window, _last_shown
        _forced_silent = None
        _status_sink = None
        _dedupe_window = 3.0
        _last_shown = {}

    # ---------------------------------------------------------------- 对外入口
    @classmethod
    def information(
        cls, parent: Any, title: str, text: str,
        buttons: Any = None, default_button: Any = None,
        *, non_blocking: bool = False, dedupe: bool = False,
    ) -> Any:
        """信息提示，用法与 QMessageBox.information 一致。"""
        return cls._dispatch("information", parent, title, text, buttons, default_button, non_blocking, dedupe)

    @classmethod
    def warning(
        cls, parent: Any, title: str, text: str,
        buttons: Any = None, default_button: Any = None,
        *, non_blocking: bool = False, dedupe: bool = False,
    ) -> Any:
        """警告提示。带 buttons 时返回按下的按钮（含 silent 下的安全默认值）。"""
        return cls._dispatch("warning", parent, title, text, buttons, default_button, non_blocking, dedupe)

    @classmethod
    def critical(
        cls, parent: Any, title: str, text: str,
        buttons: Any = None, default_button: Any = None,
        *, non_blocking: bool = False, dedupe: bool = False,
    ) -> Any:
        """错误提示。"""
        return cls._dispatch("critical", parent, title, text, buttons, default_button, non_blocking, dedupe)

    @classmethod
    def question(
        cls, parent: Any, title: str, text: str,
        buttons: Any = None, default_button: Any = None,
        *, non_blocking: bool = False, dedupe: bool = False,
    ) -> Any:
        """询问确认。静默/非阻塞下返回 default_button（缺省 No，保证安全拒绝）。"""
        if buttons is None:
            buttons = QMessageBox.Yes | QMessageBox.No
        if default_button is None:
            default_button = QMessageBox.No
        return cls._dispatch("question", parent, title, text, buttons, default_button, non_blocking, dedupe)

    # ---------------------------------------------------------------- 内部实现
    @classmethod
    def _dispatch(
        cls, kind: str, parent: Any, title: str, text: str,
        buttons: Any, default_button: Any,
        non_blocking: bool, dedupe: bool = False,
    ) -> Any:
        title = "" if title is None else str(title)
        text = "" if text is None else str(text)

        # 无论如何都先落日志，保证开发/测试阶段信息不丢失可追溯
        logger.log(
            cls._LEVEL.get(kind, logging.INFO),
            "[%s] %s | %s", kind, title, text.replace("\n", " "),
        )

        safe_default = default_button if default_button is not None else QMessageBox.No

        if cls.is_silent():
            # 静默模式下若 QMessageBox 对应方法已被测试替换为 mock（不会阻塞UI），
            # 仍按 mock 约定调用，以尊重用例对返回值（如 Yes/No）的预设。
            if not _is_mocked(getattr(QMessageBox, kind, None)):
                logger.debug("静默模式：已抑制【%s】弹窗", title)
                return safe_default
            logger.debug("静默模式：QMessageBox.%s 已被 mock，按其约定调用", kind)

        if non_blocking:
            cls._emit_status(title, text)
            return safe_default

        if dedupe and cls._is_duplicate(title, text):
            logger.debug("重复提示已抑制（%ss 窗口）：【%s】", _dedupe_window, title)
            return safe_default

        return cls._show(kind, parent, title, text, buttons, default_button)

    @classmethod
    def _emit_status(cls, title: str, text: str) -> None:
        """把非阻塞提示送到状态栏（未注册 sink 时仅记日志）。"""
        if _status_sink is None:
            return
        first_line = text.strip().splitlines()[0] if text.strip() else ""
        try:
            _status_sink(f"{title}：{first_line}" if first_line else title)
        except Exception:  # 状态栏回调自身异常绝不能影响主流程
            logger.debug("状态栏提示输出失败", exc_info=True)

    @classmethod
    def _is_duplicate(cls, title: str, text: str) -> bool:
        if _dedupe_window <= 0:
            return False
        key = (title, text)
        now = time.monotonic()
        last = _last_shown.get(key)
        if last is not None and (now - last) < _dedupe_window:
            return True
        _last_shown[key] = now
        return False

    @classmethod
    def _show(
        cls, kind: str, parent: Any, title: str, text: str,
        buttons: Any, default_button: Any,
    ) -> Any:
        """真正调用 QMessageBox（保持静态方法调用形式，兼容既有 mock 补丁）。"""
        method = getattr(QMessageBox, kind, None)
        if method is None:  # 理论上不会发生，兜底避免崩溃
            return default_button if default_button is not None else QMessageBox.No

        try:
            if buttons is None and default_button is None:
                return method(parent, title, text)
            if buttons is None:
                return method(parent, title, text, QMessageBox.Ok, default_button)
            if default_button is None:
                return method(parent, title, text, buttons)
            return method(parent, title, text, buttons, default_button)
        except TypeError:
            # 兼容被 mock 成接受不定参数的场景
            return method(parent, title, text)


__all__ = ["Notifier", "SILENT_ENV"]
