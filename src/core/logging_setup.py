"""应用日志初始化。

开发/测试阶段「错误弹窗满天飞」的根因之一是：错误只以模态弹窗形式呈现，既没有落
盘记录，也无法在无人值守场景下被收集。本模块统一把日志同时输出到控制台与
``<数据目录>/logs/app.log``，配合 ``src/gui/notify.py`` 的静默模式，做到
「弹窗可关、日志不丢」。
"""

from __future__ import annotations

import logging
import sys
from logging.handlers import RotatingFileHandler
from typing import Optional

from .config import AppConfig

_LOG_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
_configured = False


def _make_utf8_stream(stream):
    """让控制台日志以 UTF-8 输出，规避 Windows 默认 GBK 编码导致的中文乱码。

    实现要点：
    1. 优先用 ``reconfigure`` 就地改写原流编码。这样不产生新对象，既不会在 GC 时
       误关底层缓冲区，也不会干扰其他直接使用 ``sys.stdout/stderr`` 的代码；
    2. ``errors="replace"`` 保证即便编码异常也只会显示替代字符，绝不会抛
       UnicodeEncodeError 把日志本身打断；
    3. 任何失败都安静退回原流，日志系统绝不能因为编码问题而让应用启动失败。
    """
    if stream is None:
        return sys.stderr
    try:
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8", errors="replace")
            return stream
    except Exception:  # pragma: no cover - 极端环境下不影响应用启动
        pass

    # 兜底：老式流没有 reconfigure 时，基于其缓冲区重建一个 UTF-8 包装
    buffer = getattr(stream, "buffer", None)
    if buffer is None:
        return stream
    try:
        import io

        return io.TextIOWrapper(
            buffer, encoding="utf-8", errors="replace", line_buffering=True
        )
    except Exception:  # pragma: no cover
        return stream


def setup_logging(verbose: bool = False, level: Optional[int] = None) -> logging.Logger:
    """初始化全局日志（幂等，可重复调用）。

    Args:
        verbose: 为 True 时使用 DEBUG 级别（开发调试）。
        level: 显式指定级别，优先级高于 verbose。

    Returns:
        根日志器。
    """
    global _configured
    root = logging.getLogger()
    if _configured:
        return root

    resolved = level if level is not None else (logging.DEBUG if verbose else logging.INFO)
    root.setLevel(resolved)
    formatter = logging.Formatter(_LOG_FORMAT)

    # 1) 控制台输出：开发调试时直接可见，避免依赖模态弹窗
    #    Windows 控制台默认编码为 GBK(cp936)，直接写中文会变成乱码（如 ▒▒ʼɨ▒▒）。
    #    这里优先复用原有缓冲区、把流按 UTF-8 重建；失败则退回可容错的控制台流。
    console = logging.StreamHandler(_make_utf8_stream(sys.stderr))
    console.setFormatter(formatter)
    root.addHandler(console)

    # 2) 文件输出：落盘到便携数据目录，便于事后排查（日志目录不可写时安静降级）
    try:
        log_path = AppConfig.get_logs_dir() / "app.log"
        file_handler = RotatingFileHandler(
            str(log_path), maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8"
        )
        file_handler.setFormatter(formatter)
        root.addHandler(file_handler)
    except Exception:  # pragma: no cover - 磁盘/权限异常时不影响应用启动
        root.warning("初始化文件日志失败，仅使用控制台日志", exc_info=True)

    # 3) 抑制第三方库的噪音日志
    logging.getLogger("PySide6").setLevel(logging.WARNING)

    _configured = True
    root.debug("日志系统初始化完成，级别=%s", logging.getLevelName(resolved))
    return root


__all__ = ["setup_logging"]
