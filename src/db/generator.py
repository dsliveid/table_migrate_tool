from typing import List, Dict, Any, Optional, Sequence

from .dialects import (
    DB_TYPE_MYSQL,
    DB_TYPE_POSTGRESQL,
    DB_TYPE_SQLSERVER,
    BaseDialect,
    get_dialect,
    normalize_db_type,
)
from .metadata import TableMetadata, ColumnMetadata, IndexMetadata, ViewMetadata



def _target_dialect(table: TableMetadata, target_db_type: Optional[str]) -> BaseDialect:
    """解析目标方言：优先显式传入的目标类型，否则沿用表自身来源类型。"""
    db_type = target_db_type or getattr(table, "db_type", None)
    return get_dialect(normalize_db_type(db_type))


def _target_schema(
    table: TableMetadata,
    dialect: BaseDialect,
    target_schema: Optional[str] = None,
) -> Optional[str]:
    """解析目标端 schema。

    - 显式传入 target_schema 时优先使用（用户在界面上选定的模式）
    - SQL Server：沿用源 schema（默认 dbo）
    - MySQL：schema 即 database，连接时已指定目标库，不再带前缀
    - PostgreSQL：源端 dbo 这类 SQL Server 专有 schema 映射为 public
    """
    schema = (target_schema or "").strip() or (table.schema or None)
    if dialect.key == DB_TYPE_MYSQL:
        return None
    if dialect.key == DB_TYPE_POSTGRESQL:
        if not schema or schema.lower() in ("dbo", "public"):
            return "public"
        return schema
    return schema or "dbo"


def _qualified_name(
    table: TableMetadata,
    dialect: BaseDialect,
    target_schema: Optional[str] = None,
) -> str:
    """按目标方言生成带引号的表全名。"""
    return dialect.quote_full(_target_schema(table, dialect, target_schema), table.name)


def _column_type(col: ColumnMetadata, dialect: BaseDialect, target_db_type: str) -> str:
    """取得列在目标库上的类型字符串。

    优先使用 override_type（表结构对照结果），否则按目标方言做类型映射。
    """
    if getattr(col, "override_type", None):
        return col.override_type

    same_db = normalize_db_type(getattr(col, "source_db_type", None)) == normalize_db_type(target_db_type)
    if same_db:
        return col.get_source_sql_type()

    from .type_mapping import map_column_type
    return map_column_type(
        col.data_type,
        getattr(col, "source_db_type", None) or "sqlserver",
        target_db_type,
        max_length=col.max_length,
        precision=col.precision,
        scale=col.scale,
    )


class DDLGenerator:
    """多数据库 DDL 生成与结构差异对比生成器"""

    # ==========================================================
    # 建表语句
    # ==========================================================
    @staticmethod
    def generate_create_table(
        table: TableMetadata,
        target_db_type: Optional[str] = None,
        target_schema: Optional[str] = None,
    ) -> List[str]:
        """生成创建表的完整 SQL 语句列表（表结构、主键、索引、注释）

        :param target_schema: 目标模式名；None 时沿用源表模式（历史行为）
        """
        dialect = _target_dialect(table, target_db_type)
        tgt_db = dialect.key
        statements: List[str] = []

        # MySQL 需要先建库（schema 即库），PostgreSQL 需要先建 schema
        resolved_schema = _target_schema(table, dialect, target_schema)
        if dialect.needs_schema_create and resolved_schema:
            statements.append(
                f'CREATE SCHEMA IF NOT EXISTS {dialect.quote(resolved_schema)};'
            )
        full_name = dialect.quote_full(resolved_schema, table.name)

        col_defs: List[str] = []
        for col in table.columns:
            sql_type = _column_type(col, dialect, tgt_db)
            parts = [dialect.quote(col.name), sql_type]

            if col.is_identity:
                parts.extend(DDLGenerator._identity_clause(col, tgt_db))

            if not col.is_nullable:
                parts.append("NOT NULL")
            elif tgt_db != DB_TYPE_MYSQL:
                # MySQL 列默认即允许 NULL，显式声明更清晰但对 TEXT/BLOB 有限制，这里保守省略
                parts.append("NULL")

            if col.default_definition:
                parts.append(f"DEFAULT {DDLGenerator._adapt_default(col.default_definition, tgt_db)}")

            # MySQL 列注释内联
            if col.description and tgt_db == DB_TYPE_MYSQL:
                escaped = col.description.replace("\\", "\\\\").replace("'", "''")
                parts.append(f"COMMENT '{escaped}'")

            col_defs.append("    " + " ".join(parts))

        # 主键定义
        if table.primary_key and table.primary_key.columns:
            pk_cols = [
                f"{dialect.quote(c[0])} {'DESC' if c[1] else 'ASC'}"
                for c in table.primary_key.columns
            ]
            if tgt_db == DB_TYPE_SQLSERVER:
                # SQL Server 保留 CLUSTERED / NONCLUSTERED 语义
                pk_type = table.primary_key.type_desc or "CLUSTERED"
                pk_str = (
                    f"    CONSTRAINT {dialect.quote(table.primary_key.name)} "
                    f"PRIMARY KEY {pk_type} ({', '.join(pk_cols)})"
                )
            elif tgt_db == DB_TYPE_POSTGRESQL:
                # PostgreSQL 主键约束名跨表共享，需加表名前缀防冲突
                pk_name = DDLGenerator._pg_constraint_name(table.primary_key.name, table.name)
                pk_str = (
                    f"    CONSTRAINT {dialect.quote(pk_name)} "
                    f"PRIMARY KEY ({', '.join(pk_cols)})"
                )
            else:
                pk_str = (
                    f"    CONSTRAINT {dialect.quote(table.primary_key.name)} "
                    f"PRIMARY KEY ({', '.join(pk_cols)})"
                )
            col_defs.append(pk_str)

        body = ",\n".join(col_defs)
        table_options = ""
        if tgt_db == DB_TYPE_MYSQL:
            table_options = " ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci"
            if table.description:
                escaped = table.description.replace("\\", "\\\\").replace("'", "''")
                table_options += f" COMMENT='{escaped}'"

        create_sql = (
            f"CREATE TABLE {full_name} (\n{body}\n){table_options};"
        )
        statements.append(create_sql)

        # 辅助索引生成（排除主键）
        for idx in table.indexes:
            if idx.is_primary_key or not idx.columns:
                continue
            stmt = DDLGenerator._build_index_sql(
                idx, table, dialect, target_schema=resolved_schema
            )
            if stmt:
                statements.append(stmt)

        # 表/列注释（MySQL 内联、SQL Server 扩展属性、PG COMMENT ON）
        if tgt_db != DB_TYPE_MYSQL:
            if table.description:
                stmt = dialect.comment_on_table_sql(target_schema, table.name, table.description)
                if stmt:
                    statements.append(stmt)
            if tgt_db in (DB_TYPE_POSTGRESQL, DB_TYPE_SQLSERVER):
                for col in table.columns:
                    if col.description:
                        stmt = dialect.comment_on_column_sql(
                            target_schema, table.name, col.name, col.description
                        )
                        if stmt:
                            statements.append(stmt)

        return statements

    @staticmethod
    def _sqlserver_column_comments(table: TableMetadata, schema: Optional[str] = None) -> List[str]:
        """兼容旧接口：委托给 SQL Server 方言生成列注释。"""
        from .dialects import SqlServerDialect
        dialect = SqlServerDialect()
        schema_name = schema or table.schema or "dbo"
        result = []
        for col in table.columns:
            if col.description:
                stmt = dialect.comment_on_column_sql(schema_name, table.name, col.name, col.description)
                if stmt:
                    result.append(stmt)
        return result

    @staticmethod
    def _identity_clause(col: ColumnMetadata, tgt_db: str) -> List[str]:
        """生成自增列子句"""
        if tgt_db == DB_TYPE_SQLSERVER:
            return [f"IDENTITY({col.identity_seed},{col.identity_increment})"]
        if tgt_db == DB_TYPE_MYSQL:
            return ["AUTO_INCREMENT"]
        if tgt_db == DB_TYPE_POSTGRESQL:
            base = (col.override_type or "").upper()
            # PostgreSQL 使用 GENERATED ... AS IDENTITY（现代写法）
            return ["GENERATED BY DEFAULT AS IDENTITY"]
        return []

    @staticmethod
    def _adapt_default(default_expr: str, tgt_db: str) -> str:
        """粗略适配默认值表达式中的库特有函数"""
        expr = (default_expr or "").strip()
        low = expr.lower()
        # 去掉 SQL Server 常见的外层括号
        while low.startswith("((") and low.endswith("))"):
            expr = expr[1:-1]
            low = expr.lower()
        if low in ("getdate()", "(getdate())"):
            return {"sqlserver": "GETDATE()", "mysql": "CURRENT_TIMESTAMP",
                    "postgresql": "CURRENT_TIMESTAMP"}[tgt_db]
        if low in ("newid()", "(newid())"):
            if tgt_db == DB_TYPE_MYSQL:
                return "(UUID())"
            if tgt_db == DB_TYPE_POSTGRESQL:
                return "gen_random_uuid()"
            return "NEWID()"
        if low in ("getutcdate()", "(getutcdate())"):
            return "CURRENT_TIMESTAMP"
        if tgt_db == DB_TYPE_POSTGRESQL:
            # PostgreSQL 不接受双引号包裹字符串/标识符混用，去掉 MySQL 风格反引号
            expr = expr.replace("`", '"')
        return expr

    @staticmethod
    def _pg_constraint_name(name: str, table_name: str) -> str:
        """PostgreSQL 中约束名在 schema 内唯一，加表名前缀降低冲突概率。"""
        if not name:
            return f"{table_name}_pkey"
        if name.lower().startswith(table_name.lower()):
            return name
        return f"{table_name}_{name}"

    @staticmethod
    def _build_index_sql(
        idx: IndexMetadata,
        table: TableMetadata,
        dialect: BaseDialect,
        target_schema: Optional[str] = None,
    ) -> Optional[str]:
        """按目标方言构建索引语句"""
        if not idx.columns:
            return None
        tgt_db = dialect.key
        full_name = _qualified_name(table, dialect, target_schema)

        # PostgreSQL 主键索引由约束自动派生，普通索引需要独立语句
        if tgt_db == DB_TYPE_POSTGRESQL:
            key_cols = [
                f"{dialect.quote(c[0])} {'DESC' if c[1] else 'ASC'}" for c in idx.columns
            ]
            unique_str = "UNIQUE " if idx.is_unique else ""
            idx_name = DDLGenerator._pg_constraint_name(idx.name, table.name)
            return (
                f"CREATE {unique_str}INDEX {dialect.quote(idx_name)} "
                f"ON {full_name} ({', '.join(key_cols)});"
            )

        key_cols = [f"{dialect.quote(c[0])} {'DESC' if c[1] else 'ASC'}" for c in idx.columns]
        unique_str = "UNIQUE " if idx.is_unique else ""

        if tgt_db == DB_TYPE_MYSQL:
            return (
                f"CREATE {unique_str}INDEX {dialect.quote(idx.name)} "
                f"ON {full_name} ({', '.join(key_cols)});"
            )

        # SQL Server 支持 CLUSTERED / NONCLUSTERED 与 INCLUDE
        type_str = idx.type_desc or "NONCLUSTERED"
        idx_sql = (
            f"CREATE {unique_str}{type_str} INDEX {dialect.quote(idx.name)} "
            f"ON {full_name} ({', '.join(key_cols)})"
        )
        if idx.included_columns:
            inc_cols = [dialect.quote(c) for c in idx.included_columns]
            idx_sql += f" INCLUDE ({', '.join(inc_cols)})"
        return idx_sql + ";"

    # ==========================================================
    # 删表语句
    # ==========================================================
    @staticmethod
    def generate_drop_table(
        schema_name: str,
        table_name: str,
        referencing_fks: Optional[List[Dict[str, Any]]] = None,
        target_db_type: Optional[str] = None,
    ) -> List[str]:
        """生成安全删除表的 SQL 语句（先解依赖外键，再 DROP TABLE）"""
        dialect = get_dialect(normalize_db_type(target_db_type))
        tgt_db = dialect.key
        statements: List[str] = []

        # 按目标方言规范化 schema：MySQL 不带库前缀，PG 把 dbo 归一到 public
        drop_schema = schema_name or None
        if tgt_db == DB_TYPE_MYSQL:
            drop_schema = None
        elif tgt_db == DB_TYPE_POSTGRESQL:
            drop_schema = "public" if (not drop_schema or drop_schema.lower() == "dbo") else drop_schema
        elif tgt_db == DB_TYPE_SQLSERVER:
            drop_schema = drop_schema or "dbo"

        if referencing_fks:
            for fk in referencing_fks:
                parent_full = dialect.quote_full(
                    fk.get("parent_schema"), fk.get("parent_table")
                )
                if tgt_db == DB_TYPE_SQLSERVER:
                    statements.append(
                        f"ALTER TABLE {parent_full} DROP CONSTRAINT {dialect.quote(fk['fk_name'])};"
                    )
                elif tgt_db == DB_TYPE_MYSQL:
                    statements.append(
                        f"ALTER TABLE {parent_full} DROP FOREIGN KEY {dialect.quote(fk['fk_name'])};"
                    )
                else:
                    statements.append(
                        f"ALTER TABLE {parent_full} DROP CONSTRAINT {dialect.quote(fk['fk_name'])};"
                    )

        statements.append(dialect.drop_table_sql(drop_schema, table_name))
        return statements

    # ==========================================================
    # 差异更新语句
    # ==========================================================
    @staticmethod
    def generate_diff_statements(
        source_table: TableMetadata,
        target_table: TableMetadata,
        target_db_type: Optional[str] = None,
        target_schema: Optional[str] = None,
    ) -> List[str]:
        """
        比对源表与目标表的结构差异，生成智能增量更新语句 (ALTER TABLE)
        返回执行语句列表。如果发现无法平滑升级（如主键不匹配），返回空列表或在调用方触发兜底。
        """
        dialect = _target_dialect(target_table, target_db_type)
        tgt_db = dialect.key
        statements: List[str] = []
        target_cols_map = {c.name.lower(): c for c in target_table.columns}
        resolved_schema = _target_schema(target_table, dialect, target_schema)
        target_full = dialect.quote_full(resolved_schema, target_table.name)

        # 1. 检测源表有而目标表没有的字段 -> ADD COLUMN
        for col in source_table.columns:
            if col.name.lower() not in target_cols_map:
                sql_type = _column_type(col, dialect, tgt_db)
                parts = [f"ALTER TABLE {target_full} ADD {dialect.quote(col.name)} {sql_type}"]

                if tgt_db == DB_TYPE_MYSQL:
                    if not col.is_nullable:
                        parts.append("NOT NULL")
                    else:
                        parts.append("NULL")
                    if col.default_definition:
                        parts.append(
                            f"DEFAULT {DDLGenerator._adapt_default(col.default_definition, tgt_db)}"
                        )
                    if col.description:
                        escaped = col.description.replace("\\", "\\\\").replace("'", "''")
                        parts.append(f"COMMENT '{escaped}'")
                else:
                    if not col.is_nullable:
                        if col.default_definition:
                            parts.append(
                                f"NOT NULL DEFAULT {DDLGenerator._adapt_default(col.default_definition, tgt_db)}"
                            )
                        else:
                            # 兼容处理：若无默认值，添加时先置为 NULL 避免报错
                            parts.append("NULL")
                    else:
                        parts.append("NULL")
                        if col.default_definition:
                            parts.append(
                                f"DEFAULT {DDLGenerator._adapt_default(col.default_definition, tgt_db)}"
                            )

                statements.append(" ".join(parts) + ";")

                # 添加列注释（非 MySQL 内联场景）
                if col.description and tgt_db in (DB_TYPE_SQLSERVER, DB_TYPE_POSTGRESQL):
                    stmt = dialect.comment_on_column_sql(
                        resolved_schema, target_table.name, col.name, col.description
                    )
                    if stmt:
                        statements.append(stmt)
            else:
                # 2. 字段已存在，检测是否类型/长度/可空性发生变更 -> ALTER COLUMN
                t_col = target_cols_map[col.name.lower()]
                s_type = _column_type(col, dialect, tgt_db)
                t_type = _column_type(t_col, dialect, tgt_db)

                type_changed = s_type.lower() != t_type.lower()
                null_changed = col.is_nullable != t_col.is_nullable

                if type_changed or null_changed:
                    statements.append(
                        DDLGenerator._build_alter_column(
                            dialect, target_table, col, s_type, type_changed,
                            target_schema=resolved_schema,
                        )
                    )

        # 3. 检测新索引
        target_idx_names = {idx.name.lower() for idx in target_table.indexes}
        for idx in source_table.indexes:
            if idx.is_primary_key or not idx.columns:
                continue
            if idx.name.lower() not in target_idx_names:
                stmt = DDLGenerator._build_index_sql(
                    idx, target_table, dialect, target_schema=resolved_schema
                )
                if stmt:
                    statements.append(stmt)

        return statements

    @staticmethod
    def _build_alter_column(
        dialect: BaseDialect,
        target_table: TableMetadata,
        col: ColumnMetadata,
        sql_type: str,
        type_changed: bool,
        target_schema: Optional[str] = None,
    ) -> str:
        """构建修改列定义的语句（三库语法差异较大）"""
        tgt_db = dialect.key
        full = _qualified_name(target_table, dialect, target_schema)
        q_name = dialect.quote(col.name)
        null_str = "NULL" if col.is_nullable else "NOT NULL"

        if tgt_db == DB_TYPE_MYSQL:
            parts = [f"ALTER TABLE {full} MODIFY COLUMN {q_name} {sql_type}", null_str]
            if col.default_definition:
                parts.append(
                    f"DEFAULT {DDLGenerator._adapt_default(col.default_definition, tgt_db)}"
                )
            if col.description:
                escaped = col.description.replace("\\", "\\\\").replace("'", "''")
                parts.append(f"COMMENT '{escaped}'")
            return " ".join(parts) + ";"

        if tgt_db == DB_TYPE_POSTGRESQL:
            parts = [
                f"ALTER TABLE {full} ALTER COLUMN {q_name} TYPE {sql_type}",
                "USING " + q_name + "::" + sql_type,
            ]
            stmt = " ".join(parts) + ";"
            null_stmt = (
                f"ALTER TABLE {full} ALTER COLUMN {q_name} "
                f"{'DROP' if col.is_nullable else 'SET'} NOT NULL;"
            )
            return stmt + "\n" + null_stmt

        # SQL Server
        return f"ALTER TABLE {full} ALTER COLUMN {q_name} {sql_type} {null_str};"

    @staticmethod
    def is_pk_changed(source_table: TableMetadata, target_table: TableMetadata) -> bool:
        """检查主键是否发生变更（包括主键列顺序、主键列增删等）"""
        s_pk = source_table.primary_key
        t_pk = target_table.primary_key

        if (s_pk is None) != (t_pk is None):
            return True
        if s_pk is None and t_pk is None:
            return False

        # 对比主键列
        s_cols = [(c[0].lower(), c[1]) for c in s_pk.columns]
        t_cols = [(c[0].lower(), c[1]) for c in t_pk.columns]
        return s_cols != t_cols

    @staticmethod
    def _split_sql_batches(sql: str) -> List[str]:
        """将可能包含 GO 批处理分隔符的脚本切分为独立的 SQL 语句"""
        if not sql or not sql.strip():
            return []
        import re
        batches = [b.strip() for b in re.split(r'^\s*GO\s*$', sql.strip(), flags=re.MULTILINE | re.IGNORECASE) if b.strip()]
        return batches if batches else [sql.strip()]

    # ==========================================================
    # 视图语句
    # ==========================================================
    @staticmethod
    def generate_create_view(
        view: ViewMetadata,
        target_db_type: Optional[str] = None,
        target_schema: Optional[str] = None,
    ) -> List[str]:
        """
        生成创建/更新视图的 SQL 脚本
        SQL Server 建议使用先 DROP 后 CREATE；MySQL/PG 支持 CREATE OR REPLACE

        :param target_schema: 目标模式名；None 时沿用视图自身模式（历史行为）
        """
        dialect = _target_dialect(view, target_db_type)
        tgt_db = dialect.key
        statements: List[str] = []
        view_schema = (target_schema or "").strip() or (view.schema or None)
        if tgt_db == DB_TYPE_MYSQL:
            view_schema = None
        elif tgt_db == DB_TYPE_POSTGRESQL and (not view_schema or view_schema.lower() == "dbo"):
            view_schema = "public"
        full = dialect.quote_full(view_schema, view.name)

        if tgt_db == DB_TYPE_SQLSERVER:
            statements.append(
                f"IF OBJECT_ID('{full}', 'V') IS NOT NULL DROP VIEW {full};"
            )
            statements.extend(DDLGenerator._split_sql_batches(view.definition))
            if view.description:
                desc_val = view.description.replace("'", "''")
                statements.append(
                    "EXEC sys.sp_addextendedproperty \n"
                    "    @name = N'MS_Description', \n"
                    f"    @value = N'{desc_val}', \n"
                    "    @level0type = N'SCHEMA', @level0name = N'" + (view_schema or "dbo") + "', \n"
                    "    @level1type = N'VIEW', @level1name = N'" + view.name + "';"
                )
        else:
            # MySQL / PostgreSQL 均支持 CREATE OR REPLACE VIEW，需强制改写以保证幂等
            definition = (view.definition or "").strip()
            definition = DDLGenerator._ensure_create_or_replace(definition, full)
            statements.extend(DDLGenerator._split_sql_batches(definition))
            if view.description:
                stmt = dialect.comment_on_table_sql(view_schema, view.name, view.description)
                if stmt:
                    statements.append(stmt)
        return statements

    @staticmethod
    def _ensure_create_or_replace(definition: str, full_name: str) -> str:
        """将已存在的 CREATE VIEW 定义改写为 CREATE OR REPLACE VIEW，并统一为目标的限定名。"""
        import re

        if not definition:
            return f"CREATE OR REPLACE VIEW {full_name} AS\nSELECT 1"

        upper = definition.upper()
        # 已是 CREATE OR REPLACE：仅把视图名替换为目标限定名
        if re.match(r"^\s*CREATE\s+OR\s+REPLACE", upper):
            rewritten, count = re.subn(
                r"^\s*CREATE\s+OR\s+REPLACE\s+VIEW\s+(\S+)",
                f"CREATE OR REPLACE VIEW {full_name}",
                definition,
                count=1,
                flags=re.IGNORECASE,
            )
            return rewritten if count else definition
        # 纯 SELECT 体，补全头部
        if not re.match(r"^\s*CREATE", upper):
            return f"CREATE OR REPLACE VIEW {full_name} AS\n{definition}"
        # CREATE [ALGORITHM..] VIEW xxx AS ... -> CREATE OR REPLACE VIEW <目标全名> AS ...
        rewritten, count = re.subn(
            r"^\s*CREATE\s+(?:ALGORITHM\s*=\s*\w+\s+)?(?:DEFINER\s*=\s*\S+\s+)?"
            r"(?:SQL\s+SECURITY\s+\w+\s+)?VIEW\s+\S+",
            f"CREATE OR REPLACE VIEW {full_name}",
            definition,
            count=1,
            flags=re.IGNORECASE,
        )
        return rewritten if count else definition

    @staticmethod
    def generate_create_view_from_sql(
        schema: str,
        name: str,
        custom_sql: str,
        description: Optional[str] = None,
        target_db_type: Optional[str] = None,
    ) -> List[str]:
        """
        基于自定义调整后的 SQL 语句生成创建/更新视图的脚本
        """
        dialect = get_dialect(normalize_db_type(target_db_type))
        tgt_db = dialect.key
        full = dialect.quote_full(schema, name)
        statements: List[str] = []

        if tgt_db == DB_TYPE_SQLSERVER:
            statements.append(
                f"IF OBJECT_ID('{full}', 'V') IS NOT NULL DROP VIEW {full};"
            )
            statements.extend(DDLGenerator._split_sql_batches(custom_sql))
            if description:
                desc_val = description.replace("'", "''")
                statements.append(
                    "EXEC sys.sp_addextendedproperty \n"
                    "    @name = N'MS_Description', \n"
                    f"    @value = N'{desc_val}', \n"
                    "    @level0type = N'SCHEMA', @level0name = N'" + schema + "', \n"
                    "    @level1type = N'VIEW', @level1name = N'" + name + "';"
                )
        else:
            statements.extend(DDLGenerator._split_sql_batches(custom_sql))
            if description:
                stmt = dialect.comment_on_table_sql(schema, name, description)
                if stmt:
                    statements.append(stmt)
        return statements
