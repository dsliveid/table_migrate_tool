"""数据源展示辅助函数。

统一收敛「数据源下拉列表文案」与「数据库类型展示文案」的拼装逻辑，
避免迁移向导（main_window）与导出界面（export_widget）各写一份。
"""

from typing import Any, Dict, Optional

from ...db.dialects import get_dialect, normalize_db_type

#: 未知/缺失类型时的兜底展示
UNKNOWN_TYPE_LABEL = "未知类型"


def datasource_type_label(ds: Optional[Dict[str, Any]]) -> str:
    """返回数据源的数据库类型展示名，如 ``SQL Server`` / ``MySQL`` / ``PostgreSQL``。

    ``ds`` 为 ``None``（未选择数据源）时返回空串；字典存在但缺失 ``db_type`` 时返回未知类型。
    """
    if ds is None:
        return ""
    raw_type = ds.get("db_type")
    if not raw_type:
        return UNKNOWN_TYPE_LABEL
    try:
        return get_dialect(normalize_db_type(raw_type)).display_name
    except Exception:  # 方言注册表异常时不影响界面展示
        return UNKNOWN_TYPE_LABEL


def format_datasource_item(ds: Optional[Dict[str, Any]]) -> str:
    """拼装数据源下拉项文案：``名称 [类型] (主机:端口)``。"""
    if not ds:
        return ""
    name = ds.get("name") or "未命名数据源"
    type_label = datasource_type_label(ds)
    host = ds.get("host") or "-"
    port = ds.get("port")
    endpoint = f"{host}:{port}" if port else str(host)
    return f"{name} [{type_label}] ({endpoint})"


__all__ = [
    "UNKNOWN_TYPE_LABEL",
    "datasource_type_label",
    "format_datasource_item",
]
