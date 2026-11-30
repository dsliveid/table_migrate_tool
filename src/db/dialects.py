"""数据库方言注册层。

为 SQL Server / MySQL / PostgreSQL 三种数据库提供统一的元信息与语法适配，
屏蔽驱动差异、标识符引用差异、系统库差异与自带类型体系差异。
"""

from __future__ import annotations

import re
from typing import Dict, Any, List, Optional, Tuple


# 支持的数据库类型常量
DB_TYPE_SQLSERVER = "sqlserver"
DB_TYPE_MYSQL = "mysql"
DB_TYPE_POSTGRESQL = "postgresql"

SUPPORTED_DB_TYPES = (DB_TYPE_SQLSERVER, DB_TYPE_MYSQL, DB_TYPE_POSTGRESQL)


class BaseDialect:
    """数据库方言基类，定义统一的能力契约。"""

    #: 方言内部标识
    key: str = ""
    #: 界面展示名称
    display_name: str = ""
    #: 默认端口
    default_port: int = 0
    #: 默认登录账号
    default_user: str = ""
    #: 默认数据库（用于连通性测试兜底）
    default_database: str = ""
    #: 支持的认证方式 [("sql", "账号密码认证"), ("windows", "Windows 身份认证")]
    auth_modes: Tuple[Tuple[str, str], ...] = (("sql", "账号密码认证"),)
    #: 系统库列表（不出现在业务库下拉中）
    system_databases: Tuple[str, ...] = ()
    #: 维护库（创建目标数据库时需要先连的库），None 表示无需切换
    maintenance_database: Optional[str] = None
    #: 维护库不可用时的回退候选（如 PostgreSQL 的 postgres 库被删除或禁用，可退到 template1）
    maintenance_fallbacks: Tuple[str, ...] = ()
    #: 是否需要先创建 schema 再创建表（PostgreSQL 需要）
    needs_schema_create: bool = False
    #: 参数占位符风格
    param_style: str = "format"  # 'format' -> %s ; 'pyformat' -> %(name)s

    # ---------------- 基础能力 ----------------
    def quote(self, identifier: str) -> str:
        """引用单个标识符"""
        raise NotImplementedError

    def quote_full(self, schema: Optional[str], name: str) -> str:
        """引用 schema.table 形式的对象全名"""
        if schema:
            return f"{self.quote(schema)}.{self.quote(name)}"
        return self.quote(name)

    def make_placeholder(self, index: int) -> str:
        """返回第 index 个占位符（0 基）"""
        return "%s"

    def list_databases_sql(self) -> str:
        """列出业务数据库的 SQL"""
        raise NotImplementedError

    def version_sql(self) -> str:
        """查询版本号的 SQL"""
        raise NotImplementedError

    def create_database_sql(self, db_name: str) -> str:
        """创建数据库的 SQL"""
        raise NotImplementedError

    def drop_table_sql(self, schema: Optional[str], table_name: str) -> str:
        """删除表的 SQL"""
        raise NotImplementedError

    def table_exists_sql(self) -> str:
        """判断表是否存在的 SQL（带 2 个 %s 参数：schema, table）"""
        raise NotImplementedError

    def truncate_table_sql(self, full_name: str) -> str:
        """清空表的 SQL"""
        return f"TRUNCATE TABLE {full_name};"

    def comment_on_table_sql(self, schema: Optional[str], table: str, desc: str) -> Optional[str]:
        """生成表注释语句，返回 None 表示该方言在 CREATE 语句中内联注释"""
        return None

    def comment_on_column_sql(self, schema: Optional[str], table: str, column: str, desc: str) -> Optional[str]:
        """生成列注释语句"""
        return None

    def supports_identity_insert(self) -> bool:
        return False

    def identity_insert_on_sql(self, full_name: str, columns: List[str]) -> Optional[str]:
        return None

    def identity_insert_off_sql(self, full_name: str, columns: List[str]) -> Optional[str]:
        return None

    #: 是否支持多模式（schema）选择；MySQL 中 schema 即 database，无需单独选择
    supports_schema: bool = True

    def default_schema(self) -> str:
        """默认 schema 名称"""
        return ""

    def normalize_schema(self, schema: Optional[str]) -> Optional[str]:
        """规范化 schema，None/空表示不显式指定"""
        return schema or None

    def list_schemas_sql(self) -> Optional[str]:
        """列出当前数据库中可供选择的模式名；返回 None 表示该数据库不支持模式选择。"""
        return None


class SqlServerDialect(BaseDialect):
    key = DB_TYPE_SQLSERVER
    display_name = "SQL Server"
    default_port = 1433
    default_user = "sa"
    default_database = "master"
    auth_modes = (("sql", "SQL Server 身份验证"), ("windows", "Windows 身份验证"))
    system_databases = ("master", "tempdb", "model", "msdb")
    maintenance_database = "master"
    needs_schema_create = False
    param_style = "format"

    def quote(self, identifier: str) -> str:
        return f"[{identifier}]"

    def list_databases_sql(self) -> str:
        return (
            "SELECT name FROM sys.databases "
            "WHERE state_desc = 'ONLINE' "
            "AND name NOT IN ('master', 'tempdb', 'model', 'msdb') "
            "ORDER BY name ASC"
        )

    def version_sql(self) -> str:
        return "SELECT @@VERSION AS ver"

    def create_database_sql(self, db_name: str) -> str:
        return f"CREATE DATABASE [{db_name}];"

    def drop_table_sql(self, schema, table_name) -> str:
        full = self.quote_full(schema, table_name)
        return f"IF OBJECT_ID('{full}', 'U') IS NOT NULL DROP TABLE {full};"

    def table_exists_sql(self) -> str:
        return (
            "SELECT 1 AS [exists_flag] FROM sys.tables t "
            "INNER JOIN sys.schemas s ON t.schema_id = s.schema_id "
            "WHERE s.name = %s AND t.name = %s"
        )

    def comment_on_table_sql(self, schema, table, desc: str) -> Optional[str]:
        """SQL Server 通过扩展属性设置表注释"""
        escaped = desc.replace("'", "''")
        schema_name = schema or "dbo"
        return (
            "EXEC sys.sp_addextendedproperty \n"
            "    @name = N'MS_Description', \n"
            f"    @value = N'{escaped}', \n"
            "    @level0type = N'SCHEMA', @level0name = N'" + schema_name + "', \n"
            "    @level1type = N'TABLE', @level1name = N'" + table + "';"
        )

    def comment_on_column_sql(self, schema, table, column, desc: str) -> Optional[str]:
        escaped = desc.replace("'", "''")
        schema_name = schema or "dbo"
        return (
            "EXEC sys.sp_addextendedproperty \n"
            "    @name = N'MS_Description', \n"
            f"    @value = N'{escaped}', \n"
            "    @level0type = N'SCHEMA', @level0name = N'" + schema_name + "', \n"
            "    @level1type = N'TABLE', @level1name = N'" + table + "', \n"
            "    @level2type = N'COLUMN', @level2name = N'" + column + "';"
        )

    def supports_identity_insert(self) -> bool:
        return True

    def identity_insert_on_sql(self, full_name: str, columns: List[str]) -> Optional[str]:
        return f"SET IDENTITY_INSERT {full_name} ON;"

    def identity_insert_off_sql(self, full_name: str, columns: List[str]) -> Optional[str]:
        return f"SET IDENTITY_INSERT {full_name} OFF;"

    def default_schema(self) -> str:
        return "dbo"

    def list_schemas_sql(self) -> Optional[str]:
        return (
            "SELECT name AS schema_name FROM sys.schemas "
            "WHERE name NOT IN ("
            "'sys', 'guest', 'INFORMATION_SCHEMA', "
            "'db_owner', 'db_accessadmin', 'db_securityadmin', 'db_ddladmin', "
            "'db_backupoperator', 'db_datareader', 'db_datawriter', "
            "'db_denydatareader', 'db_denydatawriter'"
            ") AND name NOT LIKE 'db[_]%' "
            "ORDER BY name ASC"
        )


class MySQLDialect(BaseDialect):
    key = DB_TYPE_MYSQL
    display_name = "MySQL"
    default_port = 3306
    default_user = "root"
    default_database = ""
    auth_modes = (("sql", "账号密码认证"),)
    system_databases = ("mysql", "information_schema", "performance_schema", "sys")
    maintenance_database = None
    needs_schema_create = False
    param_style = "format"
    #: MySQL 的 schema 即 database，无需单独选择模式
    supports_schema = False

    def quote(self, identifier: str) -> str:
        return f"`{identifier}`"

    def quote_full(self, schema: Optional[str], name: str) -> str:
        """MySQL 中 schema 即 database"""
        if schema:
            return f"`{schema}`.`{name}`"
        return f"`{name}`"

    def list_databases_sql(self) -> str:
        return (
            "SELECT schema_name AS name FROM information_schema.schemata "
            "WHERE schema_name NOT IN "
            "('mysql', 'information_schema', 'performance_schema', 'sys') "
            "ORDER BY schema_name ASC"
        )

    def version_sql(self) -> str:
        return "SELECT VERSION() AS ver"

    def create_database_sql(self, db_name: str) -> str:
        return (
            f"CREATE DATABASE IF NOT EXISTS `{db_name}` "
            f"DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_general_ci;"
        )

    def drop_table_sql(self, schema, table_name) -> str:
        full = self.quote_full(schema, table_name)
        return f"DROP TABLE IF EXISTS {full};"

    def table_exists_sql(self) -> str:
        return (
            "SELECT 1 AS exists_flag FROM information_schema.tables "
            "WHERE table_schema = %s AND table_name = %s"
        )

    def comment_on_table_sql(self, schema, table, desc: str) -> Optional[str]:
        # MySQL 表注释通过 ALTER TABLE 设置
        escaped = desc.replace("\\", "\\\\").replace("'", "''")
        full = self.quote_full(schema, table)
        return f"ALTER TABLE {full} COMMENT = '{escaped}';"

    def comment_on_column_sql(self, schema, table, column, desc: str) -> Optional[str]:
        # MySQL 列注释需随列定义一起声明，单独修改需 MODIFY COLUMN（依赖类型信息），
        # 因此这里返回 None，由 DDL 生成时内联处理。
        return None

    def default_schema(self) -> str:
        return ""

    def normalize_schema(self, schema: Optional[str]) -> Optional[str]:
        return schema or None


class PostgresDialect(BaseDialect):
    key = DB_TYPE_POSTGRESQL
    display_name = "PostgreSQL"
    default_port = 5432
    default_user = "postgres"
    default_database = "postgres"
    auth_modes = (("sql", "账号密码认证"),)
    system_databases = ("postgres", "template0", "template1")
    maintenance_database = "postgres"
    maintenance_fallbacks = ("template1",)
    needs_schema_create = True
    param_style = "format"

    def quote(self, identifier: str) -> str:
        return f'"{identifier}"'

    def list_databases_sql(self) -> str:
        return (
            "SELECT datname AS name FROM pg_database "
            "WHERE datistemplate = false AND datname NOT IN ('postgres') "
            "ORDER BY datname ASC"
        )

    def version_sql(self) -> str:
        return "SELECT version() AS ver"

    def create_database_sql(self, db_name: str) -> str:
        return f'CREATE DATABASE "{db_name}";'

    def drop_table_sql(self, schema, table_name) -> str:
        full = self.quote_full(schema, table_name)
        return f"DROP TABLE IF EXISTS {full} CASCADE;"

    def table_exists_sql(self) -> str:
        return (
            "SELECT 1 AS exists_flag FROM information_schema.tables "
            "WHERE table_schema = %s AND table_name = %s"
        )

    def comment_on_table_sql(self, schema, table, desc: str) -> Optional[str]:
        escaped = desc.replace("'", "''")
        full = self.quote_full(schema, table)
        return f"COMMENT ON TABLE {full} IS '{escaped}';"

    def comment_on_column_sql(self, schema, table, column, desc: str) -> Optional[str]:
        escaped = desc.replace("'", "''")
        full = self.quote_full(schema, table)
        return f"COMMENT ON COLUMN {full}.{self.quote(column)} IS '{escaped}';"

    def default_schema(self) -> str:
        return "public"

    def list_schemas_sql(self) -> Optional[str]:
        return (
            "SELECT schema_name FROM information_schema.schemata "
            "WHERE schema_name NOT IN ('pg_catalog', 'information_schema') "
            "AND schema_name NOT LIKE 'pg[_]%' "
            "ORDER BY schema_name ASC"
        )

    def normalize_schema(self, schema: Optional[str]) -> Optional[str]:
        if not schema or schema.lower() in ("public",):
            return "public"
        return schema


_DIALECT_REGISTRY: Dict[str, BaseDialect] = {
    DB_TYPE_SQLSERVER: SqlServerDialect(),
    DB_TYPE_MYSQL: MySQLDialect(),
    DB_TYPE_POSTGRESQL: PostgresDialect(),
}

# 常见别名归一化
_ALIASES = {
    "mssql": DB_TYPE_SQLSERVER,
    "sql_server": DB_TYPE_SQLSERVER,
    "sqlserver": DB_TYPE_SQLSERVER,
    "mysql": DB_TYPE_MYSQL,
    "mariadb": DB_TYPE_MYSQL,
    "pg": DB_TYPE_POSTGRESQL,
    "postgres": DB_TYPE_POSTGRESQL,
    "postgresql": DB_TYPE_POSTGRESQL,
}


def normalize_db_type(db_type: Optional[str]) -> str:
    """将外部传入的数据库类型归一化为标准标识，未知类型回落 sqlserver。"""
    if not db_type:
        return DB_TYPE_SQLSERVER
    key = str(db_type).strip().lower()
    return _ALIASES.get(key, DB_TYPE_SQLSERVER)


def get_dialect(db_type: Optional[str]) -> BaseDialect:
    """按数据库类型获取方言实例。"""
    key = normalize_db_type(db_type)
    return _DIALECT_REGISTRY[key]


def get_dialect_by_config(ds_config: Optional[Dict[str, Any]]) -> BaseDialect:
    """按数据源配置获取方言实例。"""
    cfg = ds_config or {}
    return get_dialect(cfg.get("db_type"))


def list_supported_types() -> List[Tuple[str, str]]:
    """返回 [(key, display_name), ...] 供界面下拉使用。"""
    return [(k, _DIALECT_REGISTRY[k].display_name) for k in SUPPORTED_DB_TYPES]
