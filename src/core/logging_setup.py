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
    console = logging.StreamHandler(sys.stderr)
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
