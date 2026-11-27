"""多数据库方言与跨库类型映射专项测试。"""

import unittest

from src.db.dialects import (
    DB_TYPE_MYSQL,
    DB_TYPE_POSTGRESQL,
    DB_TYPE_SQLSERVER,
    get_dialect,
    list_supported_types,
    normalize_db_type,
)
from src.db.generator import DDLGenerator
from src.db.metadata import (
    ColumnMetadata,
    IndexMetadata,
    TableMetadata,
    ViewMetadata,
)
from src.db.type_mapping import (
    build_column_mappings,
    get_type_suggestions,
    is_type_compatible,
    map_column_type,
)


class TestDialects(unittest.TestCase):
    """方言注册层测试"""

    def test_supported_types(self):
        types = list_supported_types()
        keys = [k for k, _ in types]
        self.assertIn(DB_TYPE_SQLSERVER, keys)
        self.assertIn(DB_TYPE_MYSQL, keys)
        self.assertIn(DB_TYPE_POSTGRESQL, keys)

    def test_normalize_db_type_aliases(self):
        self.assertEqual(normalize_db_type("mssql"), DB_TYPE_SQLSERVER)
        self.assertEqual(normalize_db_type("pg"), DB_TYPE_POSTGRESQL)
        self.assertEqual(normalize_db_type("postgres"), DB_TYPE_POSTGRESQL)
        self.assertEqual(normalize_db_type("mariadb"), DB_TYPE_MYSQL)
        # 未知类型回落到 SQL Server，保证老数据兼容
        self.assertEqual(normalize_db_type(None), DB_TYPE_SQLSERVER)
        self.assertEqual(normalize_db_type("oracle"), DB_TYPE_SQLSERVER)

    def test_quote_styles(self):
        self.assertEqual(get_dialect(DB_TYPE_SQLSERVER).quote("t"), "[t]")
        self.assertEqual(get_dialect(DB_TYPE_MYSQL).quote("t"), "`t`")
        self.assertEqual(get_dialect(DB_TYPE_POSTGRESQL).quote("t"), '"t"')

    def test_default_ports(self):
        self.assertEqual(get_dialect(DB_TYPE_SQLSERVER).default_port, 1433)
        self.assertEqual(get_dialect(DB_TYPE_MYSQL).default_port, 3306)
        self.assertEqual(get_dialect(DB_TYPE_POSTGRESQL).default_port, 5432)

    def test_list_databases_sql_not_empty(self):
        for key in (DB_TYPE_SQLSERVER, DB_TYPE_MYSQL, DB_TYPE_POSTGRESQL):
            dialect = get_dialect(key)
            self.assertTrue(dialect.list_databases_sql().strip())
            self.assertTrue(dialect.version_sql().strip())

    def test_system_databases_correct(self):
        self.assertIn("master", get_dialect(DB_TYPE_SQLSERVER).system_databases)
        self.assertIn("information_schema", get_dialect(DB_TYPE_MYSQL).system_databases)
        self.assertIn("template0", get_dialect(DB_TYPE_POSTGRESQL).system_databases)

    def test_maintenance_database(self):
        self.assertEqual(get_dialect(DB_TYPE_SQLSERVER).maintenance_database, "master")
        self.assertIsNone(get_dialect(DB_TYPE_MYSQL).maintenance_database)
        self.assertEqual(get_dialect(DB_TYPE_POSTGRESQL).maintenance_database, "postgres")


class TestTypeMapping(unittest.TestCase):
    """跨库字段类型映射测试"""

    def test_sqlserver_to_mysql(self):
        # nvarchar(100) 的 max_length 为字节数 200 -> 字符 100
        self.assertEqual(
            map_column_type("nvarchar", DB_TYPE_SQLSERVER, DB_TYPE_MYSQL, max_length=200),
            "VARCHAR(100)",
        )
        self.assertEqual(
            map_column_type("int", DB_TYPE_SQLSERVER, DB_TYPE_MYSQL),
            "INT",
        )
        self.assertEqual(
            map_column_type("nvarchar", DB_TYPE_SQLSERVER, DB_TYPE_MYSQL, max_length=-1),
            "LONGTEXT",
        )
        self.assertEqual(
            map_column_type("uniqueidentifier", DB_TYPE_SQLSERVER, DB_TYPE_MYSQL),
            "CHAR(36)",
        )

    def test_sqlserver_to_postgresql(self):
        self.assertEqual(
            map_column_type("int", DB_TYPE_SQLSERVER, DB_TYPE_POSTGRESQL),
            "INTEGER",
        )
        self.assertEqual(
            map_column_type("bit", DB_TYPE_SQLSERVER, DB_TYPE_POSTGRESQL),
            "BOOLEAN",
        )
        self.assertEqual(
            map_column_type("datetime2", DB_TYPE_SQLSERVER, DB_TYPE_POSTGRESQL),
            "TIMESTAMP",
        )
        self.assertEqual(
            map_column_type("uniqueidentifier", DB_TYPE_SQLSERVER, DB_TYPE_POSTGRESQL),
            "UUID",
        )

    def test_mysql_to_sqlserver(self):
        self.assertEqual(
            map_column_type("longtext", DB_TYPE_MYSQL, DB_TYPE_SQLSERVER),
            "NVARCHAR(MAX)",
        )
        self.assertEqual(
            map_column_type("datetime", DB_TYPE_MYSQL, DB_TYPE_SQLSERVER),
            "DATETIME2",
        )
        self.assertEqual(
            map_column_type("json", DB_TYPE_MYSQL, DB_TYPE_SQLSERVER),
            "NVARCHAR(MAX)",
        )

    def test_postgresql_to_sqlserver(self):
        self.assertEqual(
            map_column_type("boolean", DB_TYPE_POSTGRESQL, DB_TYPE_SQLSERVER),
            "BIT",
        )
        self.assertEqual(
            map_column_type("uuid", DB_TYPE_POSTGRESQL, DB_TYPE_SQLSERVER),
            "UNIQUEIDENTIFIER",
        )
        self.assertEqual(
            map_column_type("jsonb", DB_TYPE_POSTGRESQL, DB_TYPE_SQLSERVER),
            "NVARCHAR(MAX)",
        )

    def test_decimal_precision(self):
        result = map_column_type(
            "decimal", DB_TYPE_SQLSERVER, DB_TYPE_MYSQL,
            precision=18, scale=4,
        )
        self.assertEqual(result, "DECIMAL(18,4)")

    def test_same_db_keeps_type(self):
        self.assertEqual(
            map_column_type("nvarchar", DB_TYPE_SQLSERVER, DB_TYPE_SQLSERVER, max_length=100),
            "NVARCHAR(50)",
        )

    def test_unknown_type_fallback(self):
        # 未知类型不抛异常，回落到字符型
        result = map_column_type("weirdtype", DB_TYPE_SQLSERVER, DB_TYPE_MYSQL)
        self.assertIn("VARCHAR", result)

    def test_type_suggestions_available(self):
        for key in (DB_TYPE_SQLSERVER, DB_TYPE_MYSQL, DB_TYPE_POSTGRESQL):
            suggestions = get_type_suggestions(key)
            self.assertTrue(suggestions, f"{key} 候选类型不应为空")

    def test_is_type_compatible(self):
        # 数字 -> 数字 兼容
        self.assertTrue(is_type_compatible("INT", "BIGINT", DB_TYPE_SQLSERVER))
        # 字符 -> 字符 兼容
        self.assertTrue(is_type_compatible("NVARCHAR(50)", "VARCHAR(100)", DB_TYPE_MYSQL))
        # 数字 -> 字符 不兼容
        self.assertFalse(is_type_compatible("INT", "VARCHAR(50)", DB_TYPE_MYSQL))
        # 时间 -> 数字 不兼容
        self.assertFalse(is_type_compatible("DATETIME", "INT", DB_TYPE_SQLSERVER))

    def test_build_column_mappings_with_overrides(self):
        columns = [
            ColumnMetadata("id", "int", 4, 10, 0, False, source_db_type=DB_TYPE_SQLSERVER),
            ColumnMetadata("name", "nvarchar", 100, 0, 0, True, source_db_type=DB_TYPE_SQLSERVER),
        ]
        mappings = build_column_mappings(
            columns, DB_TYPE_SQLSERVER, DB_TYPE_MYSQL,
            overrides={"name": "TEXT"},
        )
        mapping_map = {m.column_name: m for m in mappings}
        self.assertEqual(mapping_map["id"].target_type, "INT")
        self.assertFalse(mapping_map["id"].is_manual)
        # 手动覆盖生效
        self.assertEqual(mapping_map["name"].target_type, "TEXT")
        self.assertTrue(mapping_map["name"].is_manual)
        # 自动对照结果保留可查
        self.assertEqual(mapping_map["name"].auto_target_type, "VARCHAR(50)")


class TestCrossDbDDL(unittest.TestCase):
    """跨库建表 DDL 生成测试"""

    def _build_table(self) -> TableMetadata:
        columns = [
            ColumnMetadata(
                "id", "int", 4, 10, 0, False,
                is_identity=True, source_db_type=DB_TYPE_SQLSERVER,
            ),
            ColumnMetadata(
                "name", "nvarchar", 100, 0, 0, True,
                source_db_type=DB_TYPE_SQLSERVER, description="名称",
            ),
            ColumnMetadata(
                "created", "datetime2", 8, 0, 7, True,
                source_db_type=DB_TYPE_SQLSERVER, default_definition="(getdate())",
            ),
        ]
        pk = IndexMetadata("PK_Demo", True, True, "CLUSTERED", [("id", False)])
        return TableMetadata(
            schema="dbo", name="Demo", columns=columns,
            primary_key=pk, description="演示表", db_type=DB_TYPE_SQLSERVER,
        )

    def test_sqlserver_ddl_keeps_original_semantics(self):
        table = self._build_table()
        stmts = DDLGenerator.generate_create_table(table, target_db_type=DB_TYPE_SQLSERVER)
        joined = "\n".join(stmts)
        self.assertIn("[dbo].[Demo]", joined)
        self.assertIn("IDENTITY(1,1)", joined)
        self.assertIn("PRIMARY KEY CLUSTERED", joined)
        self.assertIn("NVARCHAR(50)", joined)
        self.assertIn("sp_addextendedproperty", joined)

    def test_mysql_ddl(self):
        table = self._build_table()
        stmts = DDLGenerator.generate_create_table(table, target_db_type=DB_TYPE_MYSQL)
        joined = "\n".join(stmts)
        self.assertIn("`Demo`", joined)
        # MySQL 不应带 SQL Server 的 dbo schema 前缀
        self.assertNotIn("`dbo`", joined)
        self.assertIn("AUTO_INCREMENT", joined)
        self.assertIn("ENGINE=InnoDB", joined)
        self.assertIn("utf8mb4", joined)
        self.assertIn("VARCHAR(50)", joined)
        self.assertIn("COMMENT '名称'", joined)
        self.assertIn("COMMENT='演示表'", joined)

    def test_postgresql_ddl(self):
        table = self._build_table()
        stmts = DDLGenerator.generate_create_table(table, target_db_type=DB_TYPE_POSTGRESQL)
        joined = "\n".join(stmts)
        # dbo 应映射为 public
        self.assertIn('"public"."Demo"', joined)
        self.assertIn("CREATE SCHEMA IF NOT EXISTS", joined)
        self.assertIn("GENERATED BY DEFAULT AS IDENTITY", joined)
        self.assertIn("INTEGER", joined)
        self.assertIn("COMMENT ON TABLE", joined)
        self.assertIn("COMMENT ON COLUMN", joined)

    def test_cross_db_type_override_applied(self):
        """表结构对照的手动类型应优先生效"""
        table = self._build_table()
        table.columns[1].override_type = "LONGTEXT"
        stmts = DDLGenerator.generate_create_table(table, target_db_type=DB_TYPE_MYSQL)
        self.assertIn("LONGTEXT", "\n".join(stmts))

    def test_drop_table_per_dialect(self):
        for key, expect in (
            (DB_TYPE_SQLSERVER, "DROP TABLE [dbo].[Demo]"),
            (DB_TYPE_MYSQL, "DROP TABLE IF EXISTS `Demo`"),
            (DB_TYPE_POSTGRESQL, 'DROP TABLE IF EXISTS "public"."Demo"'),
        ):
            stmts = DDLGenerator.generate_drop_table("dbo", "Demo", target_db_type=key)
            self.assertIn(expect, stmts[-1])

    def test_diff_statements_cross_db(self):
        """跨库差异语句应按目标方言生成 ALTER"""
        source = self._build_table()
        # 目标 MySQL 表缺少 name 列
        target = TableMetadata(
            schema="dbo", name="Demo",
            columns=[source.columns[0], source.columns[2]],
            db_type=DB_TYPE_MYSQL,
        )
        stmts = DDLGenerator.generate_diff_statements(
            source, target, target_db_type=DB_TYPE_MYSQL
        )
        joined = "\n".join(stmts)
        self.assertIn("ALTER TABLE", joined)
        self.assertIn("ADD", joined)
        self.assertIn("VARCHAR(50)", joined)

    def test_view_generation_per_dialect(self):
        view = ViewMetadata(
            schema="dbo", name="v_demo",
            definition="CREATE VIEW v_demo AS SELECT 1 AS a;",
            db_type=DB_TYPE_SQLSERVER,
        )
        # SQL Server 先 DROP 后 CREATE
        ss = "\n".join(DDLGenerator.generate_create_view(view, target_db_type=DB_TYPE_SQLSERVER))
        self.assertIn("DROP VIEW", ss)
        # MySQL/PG 使用 CREATE OR REPLACE
        my = "\n".join(DDLGenerator.generate_create_view(view, target_db_type=DB_TYPE_MYSQL))
        self.assertIn("CREATE OR REPLACE VIEW", my)
        pg = "\n".join(DDLGenerator.generate_create_view(view, target_db_type=DB_TYPE_POSTGRESQL))
        self.assertIn('"public"."v_demo"', pg)


class TestStorageDbTypeMigration(unittest.TestCase):
    """数据源 db_type 列与老数据回填测试"""

    def test_old_datasource_defaults_to_sqlserver(self):
        import gc
        import os
        import sqlite3
        import tempfile

        from src.core.storage import AppStorage

        tmpdir = tempfile.mkdtemp()
        db_path = os.path.join(tmpdir, "old_app.db")
        try:
            # 构造旧版本表结构（无 db_type 列）
            conn = sqlite3.connect(db_path)
            conn.execute("""
                CREATE TABLE datasources (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT UNIQUE NOT NULL,
                    host TEXT NOT NULL,
                    port INTEGER DEFAULT 1433,
                    auth_type TEXT DEFAULT 'sql',
                    username TEXT,
                    password TEXT,
                    extra_params TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
            """)
            conn.execute(
                "INSERT INTO datasources (name, host, port, created_at, updated_at) "
                "VALUES ('legacy', '10.0.0.1', 1433, '2024-01-01', '2024-01-01')"
            )
            conn.commit()
            conn.close()

            # 打开后应自动补列并回填 sqlserver
            storage = AppStorage(db_path)
            rows = storage.get_datasources()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["db_type"], DB_TYPE_SQLSERVER)
            del storage
        finally:
            gc.collect()
            # Windows 下 SQLite 句柄释放滞后，清理失败不应影响测试结论
            try:
                import shutil
                shutil.rmtree(tmpdir, ignore_errors=True)
            except Exception:
                pass

    def test_save_and_reload_db_type(self):
        import gc
        import os
        import tempfile

        from src.core.storage import AppStorage

        tmpdir = tempfile.mkdtemp()
        db_path = os.path.join(tmpdir, "app.db")
        try:
            storage = AppStorage(db_path)
            ds_id = storage.save_datasource({
                "name": "MySQL测试库",
                "db_type": DB_TYPE_MYSQL,
                "host": "127.0.0.1",
                "port": 3306,
                "username": "root",
                "password": "pwd",
            })
            fetched = storage.get_datasource(ds_id)
            self.assertEqual(fetched["db_type"], DB_TYPE_MYSQL)
            self.assertEqual(fetched["port"], 3306)

            # 更新类型
            fetched["db_type"] = DB_TYPE_POSTGRESQL
            fetched["port"] = 5432
            storage.save_datasource(fetched)
            again = storage.get_datasource(ds_id)
            self.assertEqual(again["db_type"], DB_TYPE_POSTGRESQL)
            self.assertEqual(again["port"], 5432)
            del storage
        finally:
            gc.collect()
            try:
                import shutil
                shutil.rmtree(tmpdir, ignore_errors=True)
            except Exception:
                pass


if __name__ == "__main__":
    unittest.main()
