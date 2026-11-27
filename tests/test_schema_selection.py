"""模式（Schema）选择功能测试。

覆盖点：
1. 各方言的默认模式与模式列表 SQL（SQL Server 历史数据默认 dbo）；
2. DatabaseConnection.get_schemas() 的查询与失败降级；
3. DatabaseMetadataExtractor.list_objects(schema=...) 的模式过滤；
4. DDLGenerator 显式目标模式（建表 / 差异 ALTER / 视图）；
5. MigrationTaskConfig 模式字段与 MigrationEngine._resolve_target_schema 映射；
6. SchemaComboBox 默认模式回填与手动输入新模式；
7. MainWindow / ExportWidget 的模式下拉初始默认值为 dbo。
"""

import unittest
from unittest.mock import MagicMock, patch

# Qt 控件必须在 QApplication 存在后创建，否则进程会直接崩溃
from PySide6.QtWidgets import QApplication

_APP = QApplication.instance() or QApplication([])

from src.db.dialects import (
    DB_TYPE_MYSQL,
    DB_TYPE_POSTGRESQL,
    DB_TYPE_SQLSERVER,
    get_dialect,
)
from src.db.connection import DatabaseConnection
from src.db.generator import DDLGenerator
from src.db.metadata import (
    ColumnMetadata,
    DatabaseMetadataExtractor,
    TableMetadata,
    ViewMetadata,
)
from src.db.migrator import MigrationEngine, MigrationTaskConfig


class TestDialectSchema(unittest.TestCase):
    def test_default_schema_per_dialect(self):
        self.assertEqual(get_dialect(DB_TYPE_SQLSERVER).default_schema(), "dbo")
        self.assertEqual(get_dialect(DB_TYPE_POSTGRESQL).default_schema(), "public")
        self.assertEqual(get_dialect(DB_TYPE_MYSQL).default_schema(), "")

    def test_list_schemas_sql(self):
        self.assertIn("sys.schemas", get_dialect(DB_TYPE_SQLSERVER).list_schemas_sql())
        self.assertIn(
            "information_schema.schemata",
            get_dialect(DB_TYPE_POSTGRESQL).list_schemas_sql(),
        )
        # MySQL 以库充当 schema，不支持单独的模式列表
        self.assertIsNone(get_dialect(DB_TYPE_MYSQL).list_schemas_sql())
        self.assertFalse(get_dialect(DB_TYPE_MYSQL).supports_schema)

    def test_normalize_schema(self):
        pg = get_dialect(DB_TYPE_POSTGRESQL)
        # 空值归一到 public；dbo 的映射由生成器/迁移引擎的 schema 解析负责
        self.assertEqual(pg.normalize_schema(None), "public")
        self.assertEqual(pg.normalize_schema("public"), "public")
        self.assertEqual(pg.normalize_schema("sales"), "sales")


class TestConnectionGetSchemas(unittest.TestCase):
    def _make_conn(self, db_type=DB_TYPE_SQLSERVER):
        conn = DatabaseConnection.__new__(DatabaseConnection)
        conn.db_type = db_type
        conn.dialect = get_dialect(db_type)
        return conn

    def test_get_schemas_sqlserver(self):
        conn = self._make_conn()
        conn.query = MagicMock(return_value=[{"schema_name": "dbo"}, {"schema_name": "sales"}])
        self.assertEqual(conn.get_schemas(), ["dbo", "sales"])

    def test_get_schemas_falls_back_on_error(self):
        conn = self._make_conn()
        conn.query = MagicMock(side_effect=RuntimeError("boom"))
        # 查询失败时安静降级为默认模式
        self.assertEqual(conn.get_schemas(), ["dbo"])

    def test_get_schemas_mysql_without_sql(self):
        conn = self._make_conn(DB_TYPE_MYSQL)
        conn.query = MagicMock(return_value=[])
        self.assertEqual(conn.get_schemas(), [])


class TestListObjectsSchemaFilter(unittest.TestCase):
    def _extractor(self, db_type=DB_TYPE_SQLSERVER, rows=None):
        conn = MagicMock()
        conn.db_type = db_type
        conn.query = MagicMock(return_value=rows or [])
        return DatabaseMetadataExtractor(conn)

    def test_filter_only_selected_schema(self):
        rows = [
            {"schema": "dbo", "name": "Users", "type": "TABLE", "row_count": 3},
            {"schema": "sales", "name": "Orders", "type": "TABLE", "row_count": 5},
            {"schema": "dbo", "name": "v_users", "type": "VIEW", "row_count": 0},
        ]
        ext = self._extractor(rows=rows)
        result = ext.list_objects(schema="dbo")
        self.assertEqual([r["name"] for r in result], ["Users", "v_users"])

        # 大小写不敏感
        self.assertEqual(len(ext.list_objects(schema="SALES")), 1)

    def test_no_schema_returns_all(self):
        rows = [
            {"schema": "dbo", "name": "Users", "type": "TABLE", "row_count": 3},
            {"schema": "sales", "name": "Orders", "type": "TABLE", "row_count": 5},
        ]
        ext = self._extractor(rows=rows)
        self.assertEqual(len(ext.list_objects()), 2)


class TestGeneratorTargetSchema(unittest.TestCase):
    def _col(self, name="Id", data_type="int", is_nullable=False):
        return ColumnMetadata(
            name=name, data_type=data_type, max_length=4,
            precision=10, scale=0, is_nullable=is_nullable,
        )

    def _table(self, schema="dbo", name="Users"):
        return TableMetadata(
            schema=schema,
            name=name,
            columns=[self._col()],
        )

    def test_create_table_with_explicit_target_schema(self):
        stmts = DDLGenerator.generate_create_table(
            self._table(), target_db_type=DB_TYPE_SQLSERVER, target_schema="sales"
        )
        self.assertIn("CREATE TABLE [sales].[Users]", "\n".join(stmts))

    def test_create_table_defaults_to_dbo(self):
        stmts = DDLGenerator.generate_create_table(self._table(schema=""), target_db_type=DB_TYPE_SQLSERVER)
        self.assertIn("CREATE TABLE [dbo].[Users]", "\n".join(stmts))

    def test_pg_target_schema_and_create_schema(self):
        table = self._table(schema="dbo")
        stmts = DDLGenerator.generate_create_table(
            table, target_db_type=DB_TYPE_POSTGRESQL, target_schema="reporting"
        )
        joined = "\n".join(stmts)
        self.assertIn('CREATE SCHEMA IF NOT EXISTS "reporting"', joined)
        self.assertIn('"reporting"."Users"', joined)

    def test_diff_statements_use_target_schema(self):
        src = self._table()
        src.columns.append(self._col(name="Price", data_type="decimal", is_nullable=True))
        tgt = self._table(schema="sales")
        diffs = DDLGenerator.generate_diff_statements(
            src, tgt, target_db_type=DB_TYPE_SQLSERVER, target_schema="sales"
        )
        self.assertIn("ALTER TABLE [sales].[Users] ADD [Price]", "\n".join(diffs))

    def test_view_with_explicit_target_schema(self):
        view = ViewMetadata(
            schema="dbo", name="v_sales", definition="CREATE VIEW [dbo].[v_sales] AS SELECT 1 AS a"
        )
        stmts = DDLGenerator.generate_create_view(
            view, target_db_type=DB_TYPE_SQLSERVER, target_schema="reporting"
        )
        joined = "\n".join(stmts)
        self.assertIn("[reporting].[v_sales]", joined)


class TestMigrationSchemaResolve(unittest.TestCase):
    def _engine(self, target_db_type=DB_TYPE_SQLSERVER, target_schema=None, source_schema=None):
        config = MigrationTaskConfig(
            source_ds={"db_type": DB_TYPE_SQLSERVER},
            target_ds={"db_type": target_db_type},
            source_db="src",
            target_db="tgt",
            strategy="diff",
            objects=[],
            source_schema=source_schema,
            target_schema=target_schema,
        )
        return MigrationEngine(config)

    def test_engine_reads_schema_from_config(self):
        engine = self._engine(target_schema="reporting", source_schema="dbo")
        self.assertEqual(engine.source_schema, "dbo")
        self.assertEqual(engine.target_schema, "reporting")

    def test_resolve_falls_back_to_source_schema(self):
        engine = self._engine(source_schema="dbo")
        self.assertEqual(engine._resolve_target_schema("dbo"), "dbo")

    def test_resolve_prefers_user_target_schema(self):
        engine = self._engine(target_schema="reporting")
        self.assertEqual(engine._resolve_target_schema("dbo"), "reporting")

    def test_resolve_pg_maps_dbo_to_public(self):
        engine = self._engine(target_db_type=DB_TYPE_POSTGRESQL)
        self.assertEqual(engine._resolve_target_schema("dbo"), "public")

    def test_resolve_mysql_returns_none(self):
        engine = self._engine(target_db_type=DB_TYPE_MYSQL, target_schema="whatever")
        self.assertIsNone(engine._resolve_target_schema("dbo"))


class TestSchemaComboBox(unittest.TestCase):
    def test_default_schema_selected(self):
        from src.gui.widgets.schema_combo import SchemaComboBox

        combo = SchemaComboBox()
        combo.set_schemas(["dbo", "sales"], default_text="dbo")
        self.assertEqual(combo.current_schema(), "dbo")

        # 默认模式不在列表中时，仍作为编辑文本保留
        combo.set_schemas(["dbo2"], default_text="dbo")
        self.assertEqual(combo.current_schema(), "dbo")

    def test_manual_input_kept(self):
        from src.gui.widgets.schema_combo import SchemaComboBox

        combo = SchemaComboBox()
        combo.set_schemas([], default_text="dbo")
        combo.setEditText("custom_schema")
        self.assertEqual(combo.current_schema(), "custom_schema")


class TestGuiDefaultSchema(unittest.TestCase):
    def test_main_window_and_export_widget_default_dbo(self):
        from PySide6.QtWidgets import QApplication

        app = QApplication.instance() or QApplication([])  # noqa: F841
        from src.gui.main_window import MainWindow
        from src.gui.export_widget import ExportWidget

        with patch.object(MainWindow, "_refresh_datasources"), \
                patch.object(ExportWidget, "_refresh_datasources"):
            win = MainWindow()
            self.assertEqual(win._default_schema_for("sqlserver"), "dbo")
            self.assertEqual(win._default_schema_for("postgresql"), "public")
            # 未选数据源/库时也应保留默认模式文本
            win._reset_schema_combo(win.combo_src_schema, "sqlserver")
            self.assertEqual(win.combo_src_schema.current_schema(), "dbo")
            self.assertEqual(win._current_source_schema(), "dbo")
            self.assertEqual(win._current_target_schema(), "dbo")

            export_widget = ExportWidget(storage=win.storage)
            self.assertEqual(export_widget._default_schema_for("sqlserver"), "dbo")
            export_widget.combo_src_schema.set_schemas([], default_text="dbo")
            self.assertEqual(export_widget._current_source_schema(), "dbo")


if __name__ == "__main__":
    unittest.main()
