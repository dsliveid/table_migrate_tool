"""跨数据库字段类型映射层。

提供 SQL Server / MySQL / PostgreSQL 之间的字段类型自动对照能力，
并给出各目标数据库可选类型清单，供【表结构对照】对话框手动调整使用。
"""

from __future__ import annotations

import re
from typing import Dict, List, Optional, Tuple, Callable

from .dialects import (
    DB_TYPE_SQLSERVER,
    DB_TYPE_MYSQL,
    DB_TYPE_POSTGRESQL,
    normalize_db_type,
)

_MAX_LEN = 8000  # 超过该长度的变长字符类型视为 MAX / TEXT 大对象


class ColumnTypeSpec:
    """字段类型描述载体，便于携带长度/精度/小数位参与映射。"""

    __slots__ = ("raw_type", "base_type", "length", "precision", "scale", "is_max")

    def __init__(
        self,
        raw_type: str,
        length: int = 0,
        precision: int = 0,
        scale: int = 0,
        is_max: bool = False,
    ):
        self.raw_type = (raw_type or "").strip()
        self.base_type = self._normalize_base(self.raw_type)
        self.length = length or 0
        self.precision = precision or 0
        self.scale = scale or 0
        self.is_max = is_max

    @staticmethod
    def _normalize_base(raw: str) -> str:
        """从 'varchar(50)' / 'decimal(10,2)' 中提取规范化的基础类型名。"""
        if not raw:
            return ""
        text = raw.strip().lower()
        # 去掉长度/精度括号部分
        text = re.sub(r"\(.*?\)", "", text)
        # 归一化常见同义词
        text = re.sub(r"\s+", " ", text).strip()
        aliases = {
            "int4": "integer",
            "int2": "smallint",
            "int8": "bigint",
            "int": "integer",
            "float4": "real",
            "float8": "double precision",
            "double": "double precision",
            "bool": "boolean",
            "numeric": "decimal",
            "datetime2": "datetime2",
            "timestamp without time zone": "timestamp",
            "timestamp with time zone": "timestamptz",
            "character varying": "varchar",
            "character": "char",
            "nvarchar2": "nvarchar",
            "varchar2": "varchar",
            "mediumint": "integer",
            "integer": "integer",
        }
        return aliases.get(text, text)

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return (
            f"ColumnTypeSpec({self.raw_type!r}, base={self.base_type!r}, "
            f"len={self.length}, p={self.precision}, s={self.scale}, max={self.is_max})"
        )


def parse_type_spec(
    raw_type: str,
    max_length: int = 0,
    precision: int = 0,
    scale: int = 0,
    source_db_type: str = DB_TYPE_SQLSERVER,
) -> ColumnTypeSpec:
    """将源端类型解析为 ColumnTypeSpec。

    SQL Server 的 max_length 为字节数（nvarchar 需除以 2），此处统一折算为字符长度。
    """
    db = normalize_db_type(source_db_type)
    raw = (raw_type or "").strip()
    is_max = False
    length = max_length or 0

    # 源端已带括号的，优先从原文解析长度/精度
    m = re.search(r"\((\d+)(?:\s*,\s*(\d+))?\)", raw)
    if m:
        if m.group(2) is not None:
            precision = int(m.group(1))
            scale = int(m.group(2))
            length = 0
        else:
            length = int(m.group(1))
    if re.search(r"\(\s*max\s*\)", raw, re.IGNORECASE):
        is_max = True

    base = ColumnTypeSpec._normalize_base(raw)

    if db == DB_TYPE_SQLSERVER:
        if length == -1:
            is_max = True
            length = 0
        # nchar/nvarchar 的 max_length 是字节数
        if base in ("nvarchar", "nchar", "ntext") and length > 0:
            length = length // 2
        if base in ("text", "ntext", "image", "xml"):
            is_max = True
        if base in ("decimal", "numeric"):
            length = 0
    elif db == DB_TYPE_MYSQL:
        # MySQL 的 character_maximum_length 已是字符数
        if base in ("text", "mediumtext", "longtext", "tinytext", "blob", "mediumblob", "longblob", "json"):
            is_max = True
            length = 0
    elif db == DB_TYPE_POSTGRESQL:
        if base in ("text", "bytea", "json", "jsonb", "xml"):
            is_max = True
            length = 0

    return ColumnTypeSpec(raw, length, precision, scale, is_max)


# ------------------------------------------------------------------
# 类型映射规则表
# spec 为函数 (spec, target_db) -> 目标类型字符串
# ------------------------------------------------------------------

def _plain(name: str) -> Callable[[ColumnTypeSpec, str], str]:
    return lambda spec, _db: name


def _with_len(name: str, default: int = 255) -> Callable[[ColumnTypeSpec, str], str]:
    return lambda spec, _db: f"{name}({spec.length or default})"


def _with_len_or_large(name: str, large: str, threshold: int = _MAX_LEN,
                       default: int = 255) -> Callable[[ColumnTypeSpec, str], str]:
    def _fn(spec: ColumnTypeSpec, _db: str) -> str:
        if spec.is_max or (spec.length and spec.length > threshold):
            return large
        return f"{name}({spec.length or default})"
    return _fn


def _decimal(name: str = "DECIMAL", default_p: int = 18, default_s: int = 2,
             cap_p: int = 38) -> Callable[[ColumnTypeSpec, str], str]:
    def _fn(spec: ColumnTypeSpec, _db: str) -> str:
        p = spec.precision or default_p
        s = spec.scale or 0
        if p > cap_p:
            p = cap_p
        return f"{name}({p},{s})"
    return _fn


# SQL Server -> X
_MAP_FROM_SQLSERVER: Dict[str, Dict[str, Callable[[ColumnTypeSpec, str], str]]] = {
    # ------------------ 到 MySQL ------------------
    DB_TYPE_MYSQL: {
        "bit": _plain("TINYINT(1)"),
        "tinyint": _plain("TINYINT"),
        "smallint": _plain("SMALLINT"),
        "integer": _plain("INT"),
        "bigint": _plain("BIGINT"),
        "decimal": _decimal("DECIMAL"),
        "money": _plain("DECIMAL(19,4)"),
        "smallmoney": _plain("DECIMAL(10,4)"),
        "float": _plain("DOUBLE"),
        "real": _plain("FLOAT"),
        "date": _plain("DATE"),
        "datetime": _plain("DATETIME"),
        "datetime2": lambda s, _d: f"DATETIME({min(s.scale or 6, 6)})",
        "smalldatetime": _plain("DATETIME"),
        "datetimeoffset": lambda s, _d: f"DATETIME({min(s.scale or 6, 6)})",
        "time": lambda s, _d: f"TIME({min(s.scale or 6, 6)})",
        "char": _with_len("CHAR", 1),
        "nchar": _with_len("CHAR", 1),
        "varchar": _with_len_or_large("VARCHAR", "LONGTEXT"),
        "nvarchar": _with_len_or_large("VARCHAR", "LONGTEXT"),
        "text": _plain("LONGTEXT"),
        "ntext": _plain("LONGTEXT"),
        "binary": _with_len("BINARY", 1),
        "varbinary": _with_len_or_large("VARBINARY", "LONGBLOB"),
        "image": _plain("LONGBLOB"),
        "uniqueidentifier": _plain("CHAR(36)"),
        "xml": _plain("LONGTEXT"),
        "sql_variant": _plain("LONGTEXT"),
        "geography": _plain("LONGBLOB"),
        "geometry": _plain("LONGBLOB"),
        "hierarchyid": _plain("LONGTEXT"),
        "rowversion": _plain("BIGINT"),
        "timestamp": _plain("BIGINT"),
    },
    # ------------------ 到 PostgreSQL ------------------
    DB_TYPE_POSTGRESQL: {
        "bit": _plain("BOOLEAN"),
        "tinyint": _plain("SMALLINT"),
        "smallint": _plain("SMALLINT"),
        "integer": _plain("INTEGER"),
        "bigint": _plain("BIGINT"),
        "decimal": _decimal("NUMERIC"),
        "money": _plain("NUMERIC(19,4)"),
        "smallmoney": _plain("NUMERIC(10,4)"),
        "float": _plain("DOUBLE PRECISION"),
        "real": _plain("REAL"),
        "date": _plain("DATE"),
        "datetime": _plain("TIMESTAMP"),
        "datetime2": _plain("TIMESTAMP"),
        "smalldatetime": _plain("TIMESTAMP"),
        "datetimeoffset": _plain("TIMESTAMPTZ"),
        "time": _plain("TIME"),
        "char": _with_len("CHAR", 1),
        "nchar": _with_len("CHAR", 1),
        "varchar": _with_len_or_large("VARCHAR", "TEXT"),
        "nvarchar": _with_len_or_large("VARCHAR", "TEXT"),
        "text": _plain("TEXT"),
        "ntext": _plain("TEXT"),
        "binary": _plain("BYTEA"),
        "varbinary": _plain("BYTEA"),
        "image": _plain("BYTEA"),
        "uniqueidentifier": _plain("UUID"),
        "xml": _plain("XML"),
        "sql_variant": _plain("TEXT"),
        "geography": _plain("TEXT"),
        "geometry": _plain("TEXT"),
        "hierarchyid": _plain("TEXT"),
        "rowversion": _plain("BIGINT"),
        "timestamp": _plain("BIGINT"),
    },
}

# MySQL -> X
_MAP_FROM_MYSQL: Dict[str, Dict[str, Callable[[ColumnTypeSpec, str], str]]] = {
    # ------------------ 到 SQL Server ------------------
    DB_TYPE_SQLSERVER: {
        "bit": lambda s, _d: "BIT" if (s.length or 1) <= 1 else f"BINARY({(s.length + 7) // 8})",
        "tinyint": lambda s, _d: "BIT" if s.length == 1 else "TINYINT",
        "smallint": _plain("SMALLINT"),
        "integer": _plain("INT"),
        "bigint": _plain("BIGINT"),
        "decimal": _decimal("DECIMAL", 18, 2, 38),
        "float": _plain("REAL"),
        "double precision": _plain("FLOAT"),
        "date": _plain("DATE"),
        "datetime": _plain("DATETIME2"),
        "timestamp": _plain("DATETIME2"),
        "time": _plain("TIME"),
        "year": _plain("SMALLINT"),
        "char": _with_len("NCHAR", 1),
        "varchar": _with_len_or_large("NVARCHAR", "NVARCHAR(MAX)"),
        "tinytext": _plain("NVARCHAR(255)"),
        "text": _plain("NVARCHAR(MAX)"),
        "mediumtext": _plain("NVARCHAR(MAX)"),
        "longtext": _plain("NVARCHAR(MAX)"),
        "binary": _with_len("BINARY", 1),
        "varbinary": _with_len_or_large("VARBINARY", "VARBINARY(MAX)"),
        "tinyblob": _plain("VARBINARY(255)"),
        "blob": _plain("VARBINARY(MAX)"),
        "mediumblob": _plain("VARBINARY(MAX)"),
        "longblob": _plain("VARBINARY(MAX)"),
        "json": _plain("NVARCHAR(MAX)"),
        "enum": _plain("NVARCHAR(255)"),
        "set": _plain("NVARCHAR(255)"),
        "geometry": _plain("VARBINARY(MAX)"),
    },
    # ------------------ 到 PostgreSQL ------------------
    DB_TYPE_POSTGRESQL: {
        "bit": _plain("BOOLEAN"),
        "tinyint": lambda s, _d: "BOOLEAN" if s.length == 1 else "SMALLINT",
        "smallint": _plain("SMALLINT"),
        "integer": _plain("INTEGER"),
        "bigint": _plain("BIGINT"),
        "decimal": _decimal("NUMERIC"),
        "float": _plain("REAL"),
        "double precision": _plain("DOUBLE PRECISION"),
        "date": _plain("DATE"),
        "datetime": _plain("TIMESTAMP"),
        "timestamp": _plain("TIMESTAMPTZ"),
        "time": _plain("TIME"),
        "year": _plain("SMALLINT"),
        "char": _with_len("CHAR", 1),
        "varchar": _with_len_or_large("VARCHAR", "TEXT"),
        "tinytext": _plain("TEXT"),
        "text": _plain("TEXT"),
        "mediumtext": _plain("TEXT"),
        "longtext": _plain("TEXT"),
        "binary": _plain("BYTEA"),
        "varbinary": _plain("BYTEA"),
        "tinyblob": _plain("BYTEA"),
        "blob": _plain("BYTEA"),
        "mediumblob": _plain("BYTEA"),
        "longblob": _plain("BYTEA"),
        "json": _plain("JSONB"),
        "enum": _plain("TEXT"),
        "set": _plain("TEXT"),
        "geometry": _plain("BYTEA"),
    },
}

# PostgreSQL -> X
_MAP_FROM_POSTGRESQL: Dict[str, Dict[str, Callable[[ColumnTypeSpec, str], str]]] = {
    # ------------------ 到 SQL Server ------------------
    DB_TYPE_SQLSERVER: {
        "boolean": _plain("BIT"),
        "smallint": _plain("SMALLINT"),
        "integer": _plain("INT"),
        "bigint": _plain("BIGINT"),
        "serial": _plain("INT"),
        "bigserial": _plain("BIGINT"),
        "smallserial": _plain("SMALLINT"),
        "decimal": _decimal("DECIMAL", 18, 2, 38),
        "real": _plain("REAL"),
        "double precision": _plain("FLOAT"),
        "money": _plain("DECIMAL(19,4)"),
        "date": _plain("DATE"),
        "timestamp": _plain("DATETIME2"),
        "timestamptz": _plain("DATETIMEOFFSET"),
        "time": _plain("TIME"),
        "timetz": _plain("TIME"),
        "interval": _plain("NVARCHAR(100)"),
        "char": _with_len("NCHAR", 1),
        "varchar": _with_len_or_large("NVARCHAR", "NVARCHAR(MAX)"),
        "text": _plain("NVARCHAR(MAX)"),
        "bytea": _plain("VARBINARY(MAX)"),
        "uuid": _plain("UNIQUEIDENTIFIER"),
        "json": _plain("NVARCHAR(MAX)"),
        "jsonb": _plain("NVARCHAR(MAX)"),
        "xml": _plain("XML"),
        "inet": _plain("VARCHAR(50)"),
        "cidr": _plain("VARCHAR(50)"),
        "macaddr": _plain("VARCHAR(50)"),
        "bit": lambda s, _d: f"BINARY({max(1, (s.length or 1 + 7) // 8)})",
    },
    # ------------------ 到 MySQL ------------------
    DB_TYPE_MYSQL: {
        "boolean": _plain("TINYINT(1)"),
        "smallint": _plain("SMALLINT"),
        "integer": _plain("INT"),
        "bigint": _plain("BIGINT"),
        "serial": _plain("INT"),
        "bigserial": _plain("BIGINT"),
        "smallserial": _plain("SMALLINT"),
        "decimal": _decimal("DECIMAL"),
        "real": _plain("FLOAT"),
        "double precision": _plain("DOUBLE"),
        "money": _plain("DECIMAL(19,4)"),
        "date": _plain("DATE"),
        "timestamp": lambda s, _d: f"DATETIME({min(s.scale or 6, 6)})",
        "timestamptz": lambda s, _d: f"DATETIME({min(s.scale or 6, 6)})",
        "time": lambda s, _d: f"TIME({min(s.scale or 6, 6)})",
        "timetz": lambda s, _d: f"TIME({min(s.scale or 6, 6)})",
        "interval": _plain("VARCHAR(100)"),
        "char": _with_len("CHAR", 1),
        "varchar": _with_len_or_large("VARCHAR", "LONGTEXT"),
        "text": _plain("LONGTEXT"),
        "bytea": _plain("LONGBLOB"),
        "uuid": _plain("CHAR(36)"),
        "json": _plain("JSON"),
        "jsonb": _plain("JSON"),
        "xml": _plain("LONGTEXT"),
        "inet": _plain("VARCHAR(50)"),
        "cidr": _plain("VARCHAR(50)"),
        "macaddr": _plain("VARCHAR(50)"),
        "bit": lambda s, _d: f"BIT({s.length or 1})",
    },
}

_RULE_TABLE = {
    DB_TYPE_SQLSERVER: _MAP_FROM_SQLSERVER,
    DB_TYPE_MYSQL: _MAP_FROM_MYSQL,
    DB_TYPE_POSTGRESQL: _MAP_FROM_POSTGRESQL,
}

#: 各目标数据库的候选类型清单（供手动调整下拉使用）
TARGET_TYPE_SUGGESTIONS: Dict[str, List[str]] = {
    DB_TYPE_SQLSERVER: [
        "BIT", "TINYINT", "SMALLINT", "INT", "BIGINT",
        "DECIMAL(18,2)", "DECIMAL(38,10)", "MONEY",
        "REAL", "FLOAT",
        "DATE", "TIME", "DATETIME", "DATETIME2", "SMALLDATETIME", "DATETIMEOFFSET",
        "CHAR(10)", "NCHAR(10)",
        "VARCHAR(50)", "VARCHAR(255)", "VARCHAR(1000)", "VARCHAR(MAX)",
        "NVARCHAR(50)", "NVARCHAR(255)", "NVARCHAR(1000)", "NVARCHAR(MAX)",
        "TEXT", "NTEXT",
        "BINARY(16)", "VARBINARY(255)", "VARBINARY(MAX)",
        "UNIQUEIDENTIFIER", "XML",
    ],
    DB_TYPE_MYSQL: [
        "TINYINT(1)", "TINYINT", "SMALLINT", "INT", "BIGINT",
        "DECIMAL(18,2)", "DECIMAL(38,10)",
        "FLOAT", "DOUBLE",
        "DATE", "TIME", "DATETIME", "DATETIME(6)", "TIMESTAMP", "YEAR",
        "CHAR(10)", "VARCHAR(50)", "VARCHAR(255)", "VARCHAR(1000)",
        "TINYTEXT", "TEXT", "MEDIUMTEXT", "LONGTEXT",
        "BINARY(16)", "VARBINARY(255)",
        "BLOB", "LONGBLOB",
        "JSON",
    ],
    DB_TYPE_POSTGRESQL: [
        "BOOLEAN", "SMALLINT", "INTEGER", "BIGINT", "SERIAL", "BIGSERIAL",
        "NUMERIC(18,2)", "NUMERIC(38,10)",
        "REAL", "DOUBLE PRECISION",
        "DATE", "TIME", "TIMESTAMP", "TIMESTAMPTZ",
        "CHAR(10)", "VARCHAR(50)", "VARCHAR(255)", "VARCHAR(1000)", "TEXT",
        "BYTEA", "UUID", "JSON", "JSONB", "XML",
    ],
}


def get_type_suggestions(target_db_type: str) -> List[str]:
    """返回目标数据库的候选类型清单。"""
    return list(TARGET_TYPE_SUGGESTIONS.get(normalize_db_type(target_db_type), []))


def map_column_type(
    source_type: str,
    source_db_type: str,
    target_db_type: str,
    max_length: int = 0,
    precision: int = 0,
    scale: int = 0,
) -> str:
    """将源端字段类型映射为目标数据库类型字符串。

    映射不到时返回目标数据库的兜底类型（字符大对象或 TEXT），不会抛异常。
    """
    src_db = normalize_db_type(source_db_type)
    tgt_db = normalize_db_type(target_db_type)

    spec = parse_type_spec(
        source_type,
        max_length=max_length,
        precision=precision,
        scale=scale,
        source_db_type=src_db,
    )

    # 同类型数据库：保持原样（但规范化 base_type 并补全长度）
    if src_db == tgt_db:
        return _render_original(spec, src_db)

    rules = _RULE_TABLE.get(src_db, {}).get(tgt_db, {})
    fn = rules.get(spec.base_type)
    if fn is not None:
        return fn(spec, tgt_db)

    # 兜底：大数据对象 -> 大文本，其余 -> 中等字符
    if spec.is_max or spec.length > _MAX_LEN:
        return {
            DB_TYPE_SQLSERVER: "NVARCHAR(MAX)",
            DB_TYPE_MYSQL: "LONGTEXT",
            DB_TYPE_POSTGRESQL: "TEXT",
        }[tgt_db]
    return {
        DB_TYPE_SQLSERVER: "NVARCHAR(255)",
        DB_TYPE_MYSQL: "VARCHAR(255)",
        DB_TYPE_POSTGRESQL: "VARCHAR(255)",
    }[tgt_db]


def _render_original(spec: ColumnTypeSpec, db_type: str) -> str:
    """同库迁移时渲染原始类型（保留长度/精度）。"""
    base = spec.base_type.upper()
    if spec.is_max:
        if db_type == DB_TYPE_SQLSERVER:
            if base in ("NVARCHAR", "NCHAR"):
                return f"{base}(MAX)"
            if base in ("VARCHAR", "VARBINARY", "BINARY"):
                return f"{base}(MAX)"
        if db_type in (DB_TYPE_MYSQL, DB_TYPE_POSTGRESQL):
            if base in ("NVARCHAR", "VARCHAR"):
                return "TEXT" if db_type == DB_TYPE_POSTGRESQL else "VARCHAR(255)"
        return base
    if spec.precision:
        return f"{base}({spec.precision},{spec.scale})"
    if spec.length:
        return f"{base}({spec.length})"
    return base


def is_type_compatible(
    source_type: str,
    target_type: str,
    target_db_type: str,
) -> bool:
    """粗略判断源类型与（手动指定的）目标类型是否语义兼容，用于界面告警提示。"""
    tgt_db = normalize_db_type(target_db_type)
    src_spec = parse_type_spec(source_type, source_db_type=target_db_type)
    tgt_spec = parse_type_spec(target_type, source_db_type=tgt_db)

    if not tgt_spec.base_type:
        return True
    # 数字 -> 数字、字符 -> 字符、时间 -> 时间、二进制 -> 二进制 视为兼容
    numeric = {"bit", "tinyint", "smallint", "integer", "bigint", "decimal",
               "float", "real", "double precision", "money", "smallmoney", "boolean",
               "serial", "bigserial", "smallserial"}
    textual = {"char", "varchar", "nvarchar", "nchar", "text", "ntext", "tinytext",
               "mediumtext", "longtext", "json", "jsonb", "xml", "enum", "set",
               "uniqueidentifier", "uuid", "sql_variant", "interval", "inet", "cidr",
               "macaddr", "year", "hierarchyid"}
    temporal = {"date", "time", "datetime", "datetime2", "smalldatetime",
                "datetimeoffset", "timestamp", "timestamptz", "timetz"}
    binary = {"binary", "varbinary", "image", "bytea", "blob", "tinyblob",
              "mediumblob", "longblob", "rowversion"}

    def _group(t: str) -> Optional[str]:
        if t in numeric:
            return "numeric"
        if t in textual:
            return "textual"
        if t in temporal:
            return "temporal"
        if t in binary:
            return "binary"
        return None

    g1 = _group(src_spec.base_type)
    g2 = _group(tgt_spec.base_type)
    if g1 is None or g2 is None:
        return True
    return g1 == g2


class ColumnMapping:
    """单个字段的跨库类型对照结果。"""

    __slots__ = (
        "column_name", "source_type", "auto_target_type",
        "target_type", "is_manual", "is_nullable", "length",
        "precision", "scale", "description",
    )

    def __init__(
        self,
        column_name: str,
        source_type: str,
        auto_target_type: str,
        target_type: Optional[str] = None,
        is_nullable: bool = True,
        length: int = 0,
        precision: int = 0,
        scale: int = 0,
        description: Optional[str] = None,
    ):
        self.column_name = column_name
        self.source_type = source_type
        self.auto_target_type = auto_target_type
        self.target_type = target_type or auto_target_type
        self.is_manual = bool(target_type) and target_type != auto_target_type
        self.is_nullable = is_nullable
        self.length = length
        self.precision = precision
        self.scale = scale
        self.description = description

    def reset_to_auto(self):
        """恢复为自动对照结果。"""
        self.target_type = self.auto_target_type
        self.is_manual = False

    def set_manual(self, new_type: str):
        """设置手动调整后的目标类型。"""
        self.target_type = new_type
        self.is_manual = new_type != self.auto_target_type

    def to_dict(self) -> Dict[str, object]:
        return {
            "column": self.column_name,
            "source_type": self.source_type,
            "target_type": self.target_type,
            "auto_target_type": self.auto_target_type,
            "is_manual": self.is_manual,
        }


def build_column_mappings(
    columns,
    source_db_type: str,
    target_db_type: str,
    overrides: Optional[Dict[str, str]] = None,
) -> List[ColumnMapping]:
    """为一批列自动构建跨库类型对照清单。

    columns: 可迭代的列对象，需具备 name / data_type / max_length / precision /
             scale / is_nullable / description 属性（即 ColumnMetadata）。
    overrides: {列名(小写): 目标类型} 用于应用用户已手动调整的结果。
    """
    overrides = overrides or {}
    result: List[ColumnMapping] = []

    for col in columns:
        name = getattr(col, "name", "")
        data_type = getattr(col, "data_type", "") or ""
        max_length = getattr(col, "max_length", 0) or 0
        precision = getattr(col, "precision", 0) or 0
        scale = getattr(col, "scale", 0) or 0
        is_nullable = bool(getattr(col, "is_nullable", True))
        description = getattr(col, "description", None)

        # 还原源端原始类型字符串（含长度）
        src_spec = parse_type_spec(
            data_type, max_length, precision, scale, source_db_type=source_db_type
        )
        source_type = _render_source_type(src_spec, source_db_type)

        auto_type = map_column_type(
            data_type, source_db_type, target_db_type,
            max_length=max_length, precision=precision, scale=scale,
        )
        manual_type = overrides.get(name.lower())

        result.append(
            ColumnMapping(
                column_name=name,
                source_type=source_type,
                auto_target_type=auto_type,
                target_type=manual_type if manual_type else auto_type,
                is_nullable=is_nullable,
                length=max_length,
                precision=precision,
                scale=scale,
                description=description,
            )
        )
    return result


def _render_source_type(spec: ColumnTypeSpec, source_db_type: str) -> str:
    """渲染源端显示用的类型字符串（如 varchar(50)、nvarchar(max)）。"""
    db = normalize_db_type(source_db_type)
    base = spec.base_type
    upper = base.upper()

    if spec.is_max:
        if db == DB_TYPE_SQLSERVER and base in ("varchar", "nvarchar", "varbinary"):
            return f"{upper}(MAX)"
        return upper
    if spec.precision and base in ("decimal", "numeric"):
        return f"{upper}({spec.precision},{spec.scale})"
    if spec.length and base in (
        "char", "varchar", "nchar", "nvarchar", "binary", "varbinary", "bit", "time",
    ):
        return f"{upper}({spec.length})"
    return upper


def apply_mappings_to_columns(columns, mappings: List[ColumnMapping]):
    """将对照结果回写到列对象上（通过 target_type 属性供 DDL 生成使用）。

    不修改原始 data_type，避免污染源端元数据；DDL 生成侧读取 override_type。
    """
    mapping_map = {m.column_name.lower(): m for m in mappings}
    for col in columns:
        m = mapping_map.get(getattr(col, "name", "").lower())
        if m is not None:
            try:
                col.override_type = m.target_type
            except AttributeError:
                pass
    return columns
