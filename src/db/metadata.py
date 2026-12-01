from dataclasses import dataclass, field
from typing import List, Dict, Any, Optional, Tuple

import logging

from .connection import DatabaseConnection
from .textcodec import fix_mojibake, smart_decode_bytes
from .dialects import (
    DB_TYPE_MYSQL,
    DB_TYPE_POSTGRESQL,
    BaseDialect,
    get_dialect,
    normalize_db_type,
)

logger = logging.getLogger(__name__)


@dataclass
class ColumnMetadata:
    name: str
    data_type: str
    max_length: int
    precision: int
    scale: int
    is_nullable: bool
    is_identity: bool = False
    identity_seed: int = 1
    identity_increment: int = 1
    default_definition: Optional[str] = None
    description: Optional[str] = None
    #: 跨库类型对照后的目标类型（表结构对照手动/自动调整结果），None 表示沿用源类型
    override_type: Optional[str] = None
    #: 该列所属源端数据库类型，用于判断是否需要跨库类型映射
    source_db_type: Optional[str] = None

    def get_sql_type(self) -> str:
        if self.override_type:
            return self.override_type
        return self.get_source_sql_type()

    def get_source_sql_type(self) -> str:
        """按源端 SQL Server 规则还原类型字符串（同库迁移时使用）"""
        t = self.data_type.lower()
        if t in ("varchar", "char", "varbinary", "binary"):
            if self.max_length == -1:
                return f"{t.upper()}(MAX)"
            return f"{t.upper()}({self.max_length})"
        elif t in ("nvarchar", "nchar"):
            if self.max_length == -1:
                return f"{t.upper()}(MAX)"
            return f"{t.upper()}({self.max_length // 2})"
        elif t in ("decimal", "numeric"):
            return f"{t.upper()}({self.precision},{self.scale})"
        elif t in ("time", "datetime2", "datetimeoffset"):
            return f"{t.upper()}({self.scale})"
        return t.upper()


@dataclass
class IndexMetadata:
    name: str
    is_unique: bool
    is_primary_key: bool
    type_desc: str  # CLUSTERED, NONCLUSTERED
    columns: List[Tuple[str, bool]] = field(default_factory=list)  # (column_name, is_descending)
    included_columns: List[str] = field(default_factory=list)


@dataclass
class ForeignKeyMetadata:
    name: str
    schema: str
    parent_table: str
    referenced_schema: str
    referenced_table: str
    columns: List[Tuple[str, str]] = field(default_factory=list)  # (parent_col, ref_col)
    delete_referential_action_desc: str = "NO_ACTION"
    update_referential_action_desc: str = "NO_ACTION"


@dataclass
class TableMetadata:
    schema: str
    name: str
    columns: List[ColumnMetadata] = field(default_factory=list)
    primary_key: Optional[IndexMetadata] = None
    indexes: List[IndexMetadata] = field(default_factory=list)
    foreign_keys: List[ForeignKeyMetadata] = field(default_factory=list)
    description: Optional[str] = None
    row_count: int = 0
    #: 源端数据库类型，用于标识符引用与类型还原
    db_type: str = "sqlserver"

    @property
    def full_name(self) -> str:
        dialect = get_dialect(self.db_type)
        return dialect.quote_full(self.schema or None, self.name)

    def get_column(self, col_name: str) -> Optional[ColumnMetadata]:
        for col in self.columns:
            if col.name.lower() == col_name.lower():
                return col
        return None


@dataclass
class ViewMetadata:
    schema: str
    name: str
    definition: str
    description: Optional[str] = None
    db_type: str = "sqlserver"

    @property
    def full_name(self) -> str:
        dialect = get_dialect(self.db_type)
        return dialect.quote_full(self.schema or None, self.name)


def _safe_int(val: Any, default: int = 1) -> int:
    """安全解析整型数值，兼容 bytes（FreeTDS/pymssql 对 sql_variant 返回二进制）、int、str 及 None"""
    if val is None:
        return default
    if isinstance(val, int):
        return val
    if isinstance(val, bytes):
        try:
            return int.from_bytes(val, byteorder="little")
        except Exception:
            return default
    try:
        return int(val)
    except (ValueError, TypeError):
        return default


def _safe_str(val: Any) -> Optional[str]:
    """安全解析字符串，兼容 bytes 各种编码及 None。

    解码顺序刻意把 latin-1 放到最后：latin-1 永不报错，一旦提前兜底，
    中文（GBK/UTF-8）字节会被解成 ``Ò»°ã...`` 形态的乱码并写进目标库。
    """
    if val is None:
        return None
    if isinstance(val, str):
        return fix_mojibake(val)
    if isinstance(val, bytes):
        return smart_decode_bytes(val)
    return fix_mojibake(str(val))


class DatabaseMetadataExtractor:
    """多数据库元数据批量抽取器（SQL Server / MySQL / PostgreSQL）"""

    def __init__(self, conn: DatabaseConnection):
        self.conn = conn
        self.db_type = normalize_db_type(getattr(conn, "db_type", None))
        self.dialect: BaseDialect = get_dialect(self.db_type)

    def list_objects(self, schema: Optional[str] = None) -> List[Dict[str, Any]]:
        """获取当前数据库中所有用户表和视图的基本信息列表

        :param schema: 指定模式（schema）时仅返回该模式下的对象；
                       None 表示不限制模式（保持历史行为，用于跨模式浏览）。
        """
        if self.db_type == DB_TYPE_MYSQL:
            result = self._list_objects_mysql()
        elif self.db_type == DB_TYPE_POSTGRESQL:
            result = self._list_objects_pg(schema)
        else:
            result = self._list_objects_sqlserver(schema)

        # 诊断埋点：暴露「方言判定」与「模式过滤前后行数」，
        # 便于定位「重扫看不到表」到底发生在查询层还是过滤层。
        logger.info(
            "SCAN_DIAG[meta] list_objects 完成 | 判定方言=%s | 请求模式=%r | "
            "过滤后返回=%d 个 | 连接库=%r",
            self.db_type, schema, len(result), getattr(self.conn, "database", "N/A"),
        )
        return result

    def _list_objects_sqlserver(self, schema: Optional[str] = None) -> List[Dict[str, Any]]:
        sql = """
            -- 获取所有用户表及行数估算
            SELECT 
                s.name AS [schema],
                t.name AS [name],
                'TABLE' AS [type],
                ISNULL(p.rows, 0) AS [row_count]
            FROM sys.tables t
            INNER JOIN sys.schemas s ON t.schema_id = s.schema_id
            LEFT JOIN (
                SELECT object_id, SUM(rows) AS rows
                FROM sys.partitions
                WHERE index_id IN (0, 1)
                GROUP BY object_id
            ) p ON t.object_id = p.object_id
            WHERE t.is_ms_shipped = 0
            
            UNION ALL
            
            -- 获取所有用户视图
            SELECT 
                s.name AS [schema],
                v.name AS [name],
                'VIEW' AS [type],
                0 AS [row_count]
            FROM sys.views v
            INNER JOIN sys.schemas s ON v.schema_id = s.schema_id
            WHERE v.is_ms_shipped = 0
            ORDER BY [type] DESC, [name] ASC
        """
        rows = self.conn.query(sql)
        logger.info(
            "SCAN_DIAG[meta-sqlserver] SQL 原始返回 %d 行 | 出现的 schema=%s | 请求过滤 schema=%r",
            len(rows),
            sorted({str(r.get("schema")) for r in rows}),
            schema,
        )
        return self._filter_by_schema(rows, schema)

    def _list_objects_mysql(self, schema: Optional[str] = None) -> List[Dict[str, Any]]:
        sql = """
            SELECT
                table_schema AS `schema`,
                table_name AS `name`,
                CASE WHEN table_type = 'VIEW' THEN 'VIEW' ELSE 'TABLE' END AS `type`,
                CASE WHEN table_type = 'VIEW' THEN 0 ELSE IFNULL(table_rows, 0) END AS `row_count`
            FROM information_schema.tables
            WHERE table_schema = DATABASE()
            ORDER BY `type` DESC, `name` ASC
        """
        rows = self.conn.query(sql)
        logger.info(
            "SCAN_DIAG[meta-mysql] SQL 原始返回 %d 行 | 连接库=%r",
            len(rows), getattr(self.conn, "database", "N/A"),
        )
        return rows

    def _list_objects_pg(self, schema: Optional[str] = None) -> List[Dict[str, Any]]:
        sql = """
            SELECT
                t.table_schema AS "schema",
                t.table_name AS "name",
                CASE WHEN t.table_type = 'VIEW' THEN 'VIEW' ELSE 'TABLE' END AS "type",
                0 AS "row_count"
            FROM information_schema.tables t
            WHERE t.table_schema NOT IN ('pg_catalog', 'information_schema')
              AND t.table_type IN ('BASE TABLE', 'VIEW')
            ORDER BY "type" DESC, "name" ASC
        """
        rows = self.conn.query(sql)
        logger.info(
            "SCAN_DIAG[meta-pg] SQL 原始返回 %d 行 | 出现的 schema=%s | 请求过滤 schema=%r",
            len(rows),
            sorted({str(r.get("schema")) for r in rows}),
            schema,
        )
        return self._filter_by_schema(rows, schema)

    @staticmethod
    def _filter_by_schema(
        rows: List[Dict[str, Any]], schema: Optional[str]
    ) -> List[Dict[str, Any]]:
        """按模式名过滤对象清单（大小写不敏感）；schema 为空时原样返回。"""
        if not schema:
            return rows
        target = schema.strip().lower()
        if not target:
            return rows
        return [r for r in rows if str(r.get("schema") or "").lower() == target]


    def extract_table(self, schema_name: str, table_name: str) -> TableMetadata:
        """提取指定单表的详细元数据"""
        if self.db_type == DB_TYPE_MYSQL:
            table = self._extract_table_mysql(schema_name, table_name)
        elif self.db_type == DB_TYPE_POSTGRESQL:
            table = self._extract_table_pg(schema_name, table_name)
        else:
            table = self._extract_table_sqlserver(schema_name, table_name)
        # 标记列的来源方言，供跨库类型映射判断
        for col in table.columns:
            col.source_db_type = self.db_type
        return table

    def _extract_table_sqlserver(self, schema_name: str, table_name: str) -> TableMetadata:
        # 1. 查询列信息 (对 sql_variant 类型字段进行显式 CAST，防止驱动返回 raw bytes)
        col_sql = """
            SELECT 
                c.name,
                tp.name AS data_type,
                c.max_length,
                c.precision,
                c.scale,
                c.is_nullable,
                c.is_identity,
                CAST(ISNULL(ic.seed_value, 1) AS BIGINT) AS identity_seed,
                CAST(ISNULL(ic.increment_value, 1) AS BIGINT) AS identity_increment,
                dc.definition AS default_definition,
                CAST(ep.value AS NVARCHAR(MAX)) AS [description]
            FROM sys.columns c
            INNER JOIN sys.tables t ON c.object_id = t.object_id
            INNER JOIN sys.schemas s ON t.schema_id = s.schema_id
            INNER JOIN sys.types tp ON c.user_type_id = tp.user_type_id
            LEFT JOIN sys.identity_columns ic ON c.object_id = ic.object_id AND c.column_id = ic.column_id
            LEFT JOIN sys.default_constraints dc ON c.default_object_id = dc.object_id
            LEFT JOIN sys.extended_properties ep ON ep.major_id = c.object_id AND ep.minor_id = c.column_id AND ep.name = 'MS_Description'
            WHERE s.name = %s AND t.name = %s
            ORDER BY c.column_id ASC
        """
        cols_raw = self.conn.query(col_sql, (schema_name, table_name))
        columns = [
            ColumnMetadata(
                name=r["name"],
                data_type=r["data_type"],
                max_length=r["max_length"],
                precision=r["precision"],
                scale=r["scale"],
                is_nullable=bool(r["is_nullable"]),
                is_identity=bool(r["is_identity"]),
                identity_seed=_safe_int(r["identity_seed"], 1),
                identity_increment=_safe_int(r["identity_increment"], 1),
                default_definition=r["default_definition"],
                description=_safe_str(r["description"])
            )
            for r in cols_raw
        ]

        # 2. 查询索引及主键
        idx_sql = """
            SELECT 
                i.name AS index_name,
                i.is_unique,
                i.is_primary_key,
                i.type_desc,
                c.name AS column_name,
                ic.is_descending_key,
                ic.is_included_column
            FROM sys.indexes i
            INNER JOIN sys.tables t ON i.object_id = t.object_id
            INNER JOIN sys.schemas s ON t.schema_id = s.schema_id
            INNER JOIN sys.index_columns ic ON i.object_id = ic.object_id AND i.index_id = ic.index_id
            INNER JOIN sys.columns c ON ic.object_id = c.object_id AND ic.column_id = c.column_id
            WHERE s.name = %s AND t.name = %s AND i.type > 0 -- 排除堆
            ORDER BY i.index_id, ic.key_ordinal
        """
        indexes_raw = self.conn.query(idx_sql, (schema_name, table_name))
        indexes_dict: Dict[str, IndexMetadata] = {}
        for r in indexes_raw:
            idx_name = r["index_name"]
            if idx_name not in indexes_dict:
                indexes_dict[idx_name] = IndexMetadata(
                    name=idx_name,
                    is_unique=bool(r["is_unique"]),
                    is_primary_key=bool(r["is_primary_key"]),
                    type_desc=r["type_desc"],
                    columns=[],
                    included_columns=[]
                )
            if r["is_included_column"]:
                indexes_dict[idx_name].included_columns.append(r["column_name"])
            else:
                indexes_dict[idx_name].columns.append((r["column_name"], bool(r["is_descending_key"])))

        primary_key = None
        other_indexes = []
        for idx in indexes_dict.values():
            if idx.is_primary_key:
                primary_key = idx
            else:
                other_indexes.append(idx)

        # 3. 表注释
        table_desc_sql = """
            SELECT CAST(ep.value AS NVARCHAR(MAX)) AS [description]
            FROM sys.tables t
            INNER JOIN sys.schemas s ON t.schema_id = s.schema_id
            INNER JOIN sys.extended_properties ep ON ep.major_id = t.object_id AND ep.minor_id = 0 AND ep.name = 'MS_Description'
            WHERE s.name = %s AND t.name = %s
        """
        desc_res = self.conn.query(table_desc_sql, (schema_name, table_name))
        table_desc = _safe_str(desc_res[0]["description"]) if desc_res else None

        # 4. 行数
        count_sql = """
            SELECT SUM(rows) AS rows
            FROM sys.partitions p
            INNER JOIN sys.tables t ON p.object_id = t.object_id
            INNER JOIN sys.schemas s ON t.schema_id = s.schema_id
            WHERE s.name = %s AND t.name = %s AND p.index_id IN (0, 1)
        """
        c_res = self.conn.query(count_sql, (schema_name, table_name))
        row_count = c_res[0]["rows"] if c_res and c_res[0]["rows"] is not None else 0

        return TableMetadata(
            schema=schema_name,
            name=table_name,
            columns=columns,
            primary_key=primary_key,
            indexes=other_indexes,
            description=table_desc,
            row_count=row_count,
            db_type=self.db_type,
        )

    # ---------------- MySQL 元数据抽取 ----------------
    def _extract_table_mysql(self, schema_name: str, table_name: str) -> TableMetadata:
        col_sql = """
            SELECT
                column_name AS name,
                data_type AS data_type,
                character_maximum_length AS max_length,
                numeric_precision AS `precision`,
                numeric_scale AS scale,
                CASE WHEN is_nullable = 'YES' THEN 1 ELSE 0 END AS is_nullable,
                CASE WHEN extra LIKE '%%auto_increment%%' THEN 1 ELSE 0 END AS is_identity,
                column_default AS default_definition,
                column_comment AS description
            FROM information_schema.columns
            WHERE table_schema = %s AND table_name = %s
            ORDER BY ordinal_position ASC
        """
        cols_raw = self.conn.query(col_sql, (schema_name, table_name))
        columns = [
            ColumnMetadata(
                name=r["name"],
                data_type=r["data_type"],
                max_length=_safe_int(r.get("max_length"), 0),
                precision=_safe_int(r.get("precision"), 0),
                scale=_safe_int(r.get("scale"), 0),
                is_nullable=bool(r["is_nullable"]),
                is_identity=bool(r.get("is_identity", 0)),
                default_definition=r.get("default_definition"),
                description=_safe_str(r.get("description")) or None,
            )
            for r in cols_raw
        ]

        # 索引与主键
        idx_sql = """
            SELECT
                index_name,
                CASE WHEN non_unique = 0 THEN 1 ELSE 0 END AS is_unique,
                CASE WHEN index_name = 'PRIMARY' THEN 1 ELSE 0 END AS is_primary_key,
                'NONCLUSTERED' AS type_desc,
                column_name,
                0 AS is_descending_key,
                0 AS is_included_column,
                seq_in_index
            FROM information_schema.statistics
            WHERE table_schema = %s AND table_name = %s
            ORDER BY index_name, seq_in_index
        """
        indexes_raw = self.conn.query(idx_sql, (schema_name, table_name))
        indexes_dict: Dict[str, IndexMetadata] = {}
        for r in indexes_raw:
            idx_name = r["index_name"]
            if idx_name not in indexes_dict:
                indexes_dict[idx_name] = IndexMetadata(
                    name=idx_name,
                    is_unique=bool(r["is_unique"]),
                    is_primary_key=bool(r["is_primary_key"]),
                    type_desc="NONCLUSTERED",
                    columns=[],
                    included_columns=[],
                )
            indexes_dict[idx_name].columns.append((r["column_name"], bool(r.get("is_descending_key"))))

        primary_key = None
        other_indexes = []
        for idx in indexes_dict.values():
            if idx.is_primary_key:
                primary_key = idx
            else:
                other_indexes.append(idx)

        # 表注释
        desc_sql = """
            SELECT table_comment AS description
            FROM information_schema.tables
            WHERE table_schema = %s AND table_name = %s
        """
        desc_res = self.conn.query(desc_sql, (schema_name, table_name))
        table_desc = _safe_str(desc_res[0]["description"]) if desc_res else None
        if table_desc == "":  # MySQL 无注释时返回空串
            table_desc = None

        # 行数
        row_count = 0
        try:
            cnt_sql = f"SELECT COUNT(*) AS rows FROM {self.dialect.quote_full(schema_name, table_name)}"
            c_res = self.conn.query(cnt_sql)
            row_count = _safe_int(c_res[0]["rows"], 0) if c_res else 0
        except Exception:
            row_count = 0

        return TableMetadata(
            schema=schema_name,
            name=table_name,
            columns=columns,
            primary_key=primary_key,
            indexes=other_indexes,
            description=table_desc,
            row_count=row_count,
            db_type=self.db_type,
        )

    # ---------------- PostgreSQL 元数据抽取 ----------------
    def _extract_table_pg(self, schema_name: str, table_name: str) -> TableMetadata:
        col_sql = """
            SELECT
                c.column_name AS name,
                c.data_type AS data_type,
                c.character_maximum_length AS max_length,
                c.numeric_precision AS "precision",
                c.numeric_scale AS scale,
                CASE WHEN c.is_nullable = 'YES' THEN 1 ELSE 0 END AS is_nullable,
                CASE WHEN c.column_default LIKE 'nextval%%' THEN 1 ELSE 0 END AS is_identity,
                c.column_default AS default_definition,
                d.description AS description
            FROM information_schema.columns c
            LEFT JOIN pg_catalog.pg_namespace n ON n.nspname = c.table_schema
            LEFT JOIN pg_catalog.pg_class cl
                   ON cl.relname = c.table_name AND cl.relnamespace = n.oid
            LEFT JOIN pg_catalog.pg_attribute a
                   ON a.attrelid = cl.oid AND a.attname = c.column_name AND a.attnum > 0
            LEFT JOIN pg_catalog.pg_description d
                   ON d.objoid = cl.oid AND d.objsubid = a.attnum
            WHERE c.table_schema = %s AND c.table_name = %s
            ORDER BY c.ordinal_position ASC
        """
        cols_raw = self.conn.query(col_sql, (schema_name, table_name))
        columns = []
        for r in cols_raw:
            data_type = r["data_type"] or ""
            # information_schema 把 UUID/JSONB 等报告为 'USER-DEFINED'，此处用 udt 名兜底
            if data_type.lower() in ("user-defined", "array"):
                data_type = self._pg_udt_name(schema_name, table_name, r["name"]) or data_type
            columns.append(
                ColumnMetadata(
                    name=r["name"],
                    data_type=data_type,
                    max_length=_safe_int(r.get("max_length"), 0),
                    precision=_safe_int(r.get("precision"), 0),
                    scale=_safe_int(r.get("scale"), 0),
                    is_nullable=bool(r["is_nullable"]),
                    is_identity=bool(r.get("is_identity", 0)),
                    default_definition=r.get("default_definition"),
                    description=_safe_str(r.get("description")) or None,
                )
            )

        # 索引与主键
        idx_sql = """
            SELECT
                i.relname AS index_name,
                CASE WHEN ix.indisunique THEN 1 ELSE 0 END AS is_unique,
                CASE WHEN ix.indisprimary THEN 1 ELSE 0 END AS is_primary_key,
                'NONCLUSTERED' AS type_desc,
                a.attname AS column_name,
                0 AS is_descending_key,
                0 AS is_included_column
            FROM pg_catalog.pg_class t
            INNER JOIN pg_catalog.pg_namespace n ON n.oid = t.relnamespace
            INNER JOIN pg_catalog.pg_index ix ON ix.indrelid = t.oid
            INNER JOIN pg_catalog.pg_class i ON i.oid = ix.indexrelid
            INNER JOIN pg_catalog.pg_attribute a
                    ON a.attrelid = t.oid
                   AND a.attnum = ANY(ix.indkey)
            WHERE n.nspname = %s AND t.relname = %s
            ORDER BY i.relname, a.attnum
        """
        indexes_raw = self.conn.query(idx_sql, (schema_name, table_name))
        indexes_dict: Dict[str, IndexMetadata] = {}
        for r in indexes_raw:
            idx_name = r["index_name"]
            if idx_name not in indexes_dict:
                indexes_dict[idx_name] = IndexMetadata(
                    name=idx_name,
                    is_unique=bool(r["is_unique"]),
                    is_primary_key=bool(r["is_primary_key"]),
                    type_desc="NONCLUSTERED",
                    columns=[],
                    included_columns=[],
                )
            indexes_dict[idx_name].columns.append((r["column_name"], bool(r.get("is_descending_key"))))

        primary_key = None
        other_indexes = []
        for idx in indexes_dict.values():
            if idx.is_primary_key:
                primary_key = idx
            else:
                other_indexes.append(idx)

        # 表注释
        desc_sql = """
            SELECT obj_description(c.oid, 'pg_class') AS description
            FROM pg_catalog.pg_class c
            INNER JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = %s AND c.relname = %s
        """
        desc_res = self.conn.query(desc_sql, (schema_name, table_name))
        table_desc = _safe_str(desc_res[0]["description"]) if desc_res else None

        # 行数
        row_count = 0
        try:
            cnt_sql = f"SELECT COUNT(*) AS rows FROM {self.dialect.quote_full(schema_name, table_name)}"
            c_res = self.conn.query(cnt_sql)
            row_count = _safe_int(c_res[0]["rows"], 0) if c_res else 0
        except Exception:
            row_count = 0

        return TableMetadata(
            schema=schema_name,
            name=table_name,
            columns=columns,
            primary_key=primary_key,
            indexes=other_indexes,
            description=table_desc,
            row_count=row_count,
            db_type=self.db_type,
        )

    def _pg_udt_name(self, schema_name: str, table_name: str, column_name: str) -> Optional[str]:
        """查询 PostgreSQL 列的实际 udt 类型名（uuid / jsonb / _text 等）"""
        try:
            sql = """
                SELECT udt_name
                FROM information_schema.columns
                WHERE table_schema = %s AND table_name = %s AND column_name = %s
            """
            rows = self.conn.query(sql, (schema_name, table_name, column_name))
            if rows:
                udt = rows[0].get("udt_name") or None
                return str(udt) if udt else None
        except Exception:
            pass
        return None


    def extract_view(self, schema_name: str, view_name: str) -> ViewMetadata:
        """提取指定视图的 DDL 定义与注释"""
        if self.db_type == DB_TYPE_MYSQL:
            return self._extract_view_mysql(schema_name, view_name)
        if self.db_type == DB_TYPE_POSTGRESQL:
            return self._extract_view_pg(schema_name, view_name)
        sql = """
            SELECT 
                sm.definition,
                CAST(ep.value AS NVARCHAR(MAX)) AS [description]
            FROM sys.views v
            INNER JOIN sys.schemas s ON v.schema_id = s.schema_id
            LEFT JOIN sys.sql_modules sm ON v.object_id = sm.object_id
            LEFT JOIN sys.extended_properties ep ON ep.major_id = v.object_id AND ep.minor_id = 0 AND ep.name = 'MS_Description'
            WHERE s.name = %s AND v.name = %s
        """
        rows = self.conn.query(sql, (schema_name, view_name))
        if not rows:
            raise ValueError(f"未找到视图 [{schema_name}].[{view_name}]")
        r = rows[0]
        definition = r["definition"] or ""
        desc = _safe_str(r["description"])
        return ViewMetadata(
            schema=schema_name,
            name=view_name,
            definition=definition,
            description=desc,
            db_type=self.db_type,
        )

    def _extract_view_mysql(self, schema_name: str, view_name: str) -> ViewMetadata:
        sql = """
            SELECT view_definition, NULL AS description
            FROM information_schema.views
            WHERE table_schema = %s AND table_name = %s
        """
        rows = self.conn.query(sql, (schema_name, view_name))
        if not rows:
            raise ValueError(f"未找到视图 {self.dialect.quote_full(schema_name, view_name)}")
        definition = rows[0]["view_definition"] or ""
        # information_schema 中为裸 SELECT 体，这里补全为 CREATE VIEW 语句
        create_sql = (
            f"CREATE OR REPLACE VIEW {self.dialect.quote_full(schema_name, view_name)} AS\n"
            f"{definition}"
        )
        return ViewMetadata(
            schema=schema_name,
            name=view_name,
            definition=create_sql,
            description=None,
            db_type=self.db_type,
        )

    def _extract_view_pg(self, schema_name: str, view_name: str) -> ViewMetadata:
        sql = """
            SELECT pg_get_viewdef(c.oid, true) AS view_definition,
                   obj_description(c.oid, 'pg_class') AS description
            FROM pg_catalog.pg_class c
            INNER JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = %s AND c.relname = %s AND c.relkind = 'v'
        """
        rows = self.conn.query(sql, (schema_name, view_name))
        if not rows:
            raise ValueError(f"未找到视图 {self.dialect.quote_full(schema_name, view_name)}")
        definition = rows[0]["view_definition"] or ""
        create_sql = (
            f"CREATE OR REPLACE VIEW {self.dialect.quote_full(schema_name, view_name)} AS\n"
            f"{definition}"
        )
        return ViewMetadata(
            schema=schema_name,
            name=view_name,
            definition=create_sql,
            description=_safe_str(rows[0].get("description")),
            db_type=self.db_type,
        )

    def get_table_foreign_keys_referencing(self, schema_name: str, table_name: str) -> List[Dict[str, Any]]:
        """获取所有引用了此表的外键约束（用于先删后建兜底时解除依赖）"""
        if self.db_type == DB_TYPE_MYSQL:
            sql = """
                SELECT
                    kcu.constraint_name AS fk_name,
                    kcu.table_schema AS parent_schema,
                    kcu.table_name AS parent_table
                FROM information_schema.key_column_usage kcu
                INNER JOIN information_schema.referential_constraints rc
                        ON rc.constraint_name = kcu.constraint_name
                       AND rc.constraint_schema = kcu.constraint_schema
                INNER JOIN information_schema.key_column_usage kcu_ref
                        ON kcu_ref.constraint_name = rc.unique_constraint_name
                       AND kcu_ref.constraint_schema = rc.unique_constraint_schema
                WHERE kcu_ref.table_schema = %s AND kcu_ref.table_name = %s
                  AND kcu.table_name <> kcu_ref.table_name
                GROUP BY kcu.constraint_name, kcu.table_schema, kcu.table_name
            """
            try:
                return self.conn.query(sql, (schema_name, table_name))
            except Exception:
                return []

        if self.db_type == DB_TYPE_POSTGRESQL:
            sql = """
                SELECT
                    con.conname AS fk_name,
                    nsp.nspname AS parent_schema,
                    cl.relname AS parent_table
                FROM pg_catalog.pg_constraint con
                INNER JOIN pg_catalog.pg_class ref ON ref.oid = con.confrelid
                INNER JOIN pg_catalog.pg_namespace refnsp ON refnsp.oid = ref.relnamespace
                INNER JOIN pg_catalog.pg_class cl ON cl.oid = con.conrelid
                INNER JOIN pg_catalog.pg_namespace nsp ON nsp.oid = cl.relnamespace
                WHERE con.contype = 'f'
                  AND refnsp.nspname = %s AND ref.relname = %s
            """
            try:
                return self.conn.query(sql, (schema_name, table_name))
            except Exception:
                return []

        sql = """
            SELECT 
                fk.name AS fk_name,
                s_parent.name AS parent_schema,
                t_parent.name AS parent_table
            FROM sys.foreign_keys fk
            INNER JOIN sys.tables t_ref ON fk.referenced_object_id = t_ref.object_id
            INNER JOIN sys.schemas s_ref ON t_ref.schema_id = s_ref.schema_id
            INNER JOIN sys.tables t_parent ON fk.parent_object_id = t_parent.object_id
            INNER JOIN sys.schemas s_parent ON t_parent.schema_id = s_parent.schema_id
            WHERE s_ref.name = %s AND t_ref.name = %s
        """
        return self.conn.query(sql, (schema_name, table_name))
