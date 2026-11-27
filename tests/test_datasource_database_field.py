"""数据源配置「默认数据库」字段与连接错误提示的单元测试。

覆盖点：
1. format_connection_error 在未显式指定库时，用方言默认库（如 PG 的 postgres）兜底展示，
   不再输出无意义的「默认库」占位，并引导用户去数据源配置填写；
2. DataSourceDialog 提供「默认数据库」输入框，按方言联动默认值；
3. AppStorage 持久化 database 字段，旧配置（无该列/为空）读取时安全降级为空串。
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PySide6.QtWidgets import QApplication

from src.core.storage import AppStorage
from src.db.connection import format_connection_error
from src.gui.datasource_dialog import DataSourceDialog


_app = QApplication.instance() or QApplication([])


class TestConnectionErrorHint(unittest.TestCase):
    """连接失败提示中的数据库名展示"""

    def test_pg_missing_db_uses_dialect_default(self):
        exc = Exception('FATAL:  database "nope" does not exist')
        msg = format_connection_error(
            exc,
            {"db_type": "postgresql", "host": "10.0.0.3", "port": 5432, "username": "postgres"},
        )
        self.assertIn("不存在", msg)
        # 未显式指定库时，应展示驱动实际连接的默认库
        self.assertIn("[postgres]", msg)
        self.assertNotIn("[默认库]", msg)
        # 引导用户去数据源配置填写库名
        self.assertIn("默认数据库", msg)

    def test_pg_specified_db_shown(self):
        exc = Exception('FATAL:  database "mydb" does not exist')
        msg = format_connection_error(
            exc,
            {"db_type": "postgresql", "host": "10.0.0.3", "username": "postgres", "database": "mydb"},
        )
        self.assertIn("[mydb]", msg)

    def test_mysql_without_database_hint(self):
        exc = Exception("(1049, \"Unknown database 'x'\")")
        msg = format_connection_error(
            exc,
            {"db_type": "mysql", "host": "10.0.0.2", "port": 3306, "username": "root"},
        )
        self.assertNotIn("[默认库]", msg)
        self.assertIn("（未指定）", msg)


class TestDatasourceDialogDatabaseField(unittest.TestCase):
    """数据源配置界面的默认数据库输入框"""

    def setUp(self):
        self.dialog = DataSourceDialog()

    def tearDown(self):
        self.dialog.close()
        self.dialog.deleteLater()

    def test_switch_db_type_applies_default_database(self):
        # PostgreSQL 默认库 postgres
        idx = self.dialog.combo_db_type.findData("postgresql")
        self.dialog.combo_db_type.setCurrentIndex(idx)
        self.assertEqual(self.dialog.edit_database.text(), "postgres")
        self.assertIn("postgres", self.dialog.edit_database.placeholderText())

        # 切到 MySQL 留空（MySQL 无需指定默认库）
        idx = self.dialog.combo_db_type.findData("mysql")
        self.dialog.combo_db_type.setCurrentIndex(idx)
        self.assertEqual(self.dialog.edit_database.text(), "")

    def test_collect_form_data_contains_database(self):
        idx = self.dialog.combo_db_type.findData("postgresql")
        self.dialog.combo_db_type.setCurrentIndex(idx)
        self.dialog.edit_name.setText("PG-测试")
        self.dialog.edit_host.setText("10.0.0.3")
        self.dialog.edit_database.setText(" mydb ")

        data = self.dialog._collect_form_data()
        self.assertIsNotNone(data)
        self.assertEqual(data["database"], "mydb")


class TestStorageDatabaseColumn(unittest.TestCase):
    """SQLite 持久化层的 database 字段读写与旧配置兼容"""

    def test_save_and_reload_database(self):
        storage = AppStorage()
        ds_id = storage.save_datasource({
            "name": "PG-默认库用例",
            "db_type": "postgresql",
            "host": "10.0.0.3",
            "port": 5432,
            "auth_type": "sql",
            "username": "postgres",
            "password": "pwd",
            "database": " mydb ",
            "extra_params": {"login_timeout": 10, "timeout": 60},
        })
        loaded = storage.get_datasource(ds_id)
        self.assertEqual(loaded["database"], "mydb")

        # 更新为空表示不指定默认库
        storage.save_datasource({
            "id": ds_id,
            "name": "PG-默认库用例",
            "db_type": "postgresql",
            "host": "10.0.0.3",
            "port": 5432,
            "auth_type": "sql",
            "username": "postgres",
            "password": "pwd",
            "database": "",
            "extra_params": {"login_timeout": 10, "timeout": 60},
        })
        self.assertEqual(storage.get_datasource(ds_id)["database"], "")

        storage.delete_datasource(ds_id)

    def test_legacy_row_without_database_is_none(self):
        """老库升级后新增列，存量行读取应为 None（界面按空串处理）。"""
        storage = AppStorage()
        ds_id = storage.save_datasource({
            "name": "旧配置兼容用例",
            "db_type": "sqlserver",
            "host": "10.0.0.1",
            "port": 1433,
            "auth_type": "sql",
            "username": "sa",
            "password": "pwd",
            "extra_params": {},
        })
        loaded = storage.get_datasource(ds_id)
        self.assertIn("database", loaded)
        self.assertFalse(loaded["database"])
        storage.delete_datasource(ds_id)


if __name__ == "__main__":
    unittest.main()
