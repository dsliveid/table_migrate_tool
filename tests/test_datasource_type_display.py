"""数据源下拉列表中数据库类型展示的单元测试。

覆盖点：
1. datasource_type_label / format_datasource_item 纯函数在三库与缺失类型下的输出；
2. MainWindow 数据源下拉项文案包含类型，且切换数据源后类型徽标同步刷新；
3. ExportWidget 数据源下拉项文案与徽标同步。
"""

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PySide6.QtWidgets import QApplication

from src.gui.widgets.datasource_utils import (
    UNKNOWN_TYPE_LABEL,
    datasource_type_label,
    format_datasource_item,
)
from src.gui.main_window import MainWindow
from src.gui.export_widget import ExportWidget


_app = QApplication.instance() or QApplication([])


FAKE_DATASOURCES = [
    {"id": 1, "name": "内网SQLServer", "host": "10.0.0.1", "port": 1433, "db_type": "sqlserver"},
    {"id": 2, "name": "测试MySQL", "host": "10.0.0.2", "port": 3306, "db_type": "mysql"},
    {"id": 3, "name": "生产PG", "host": "10.0.0.3", "port": 5432, "db_type": "postgresql"},
]


class TestDatasourceTypeLabel(unittest.TestCase):
    """纯函数层：类型展示与下拉文案拼装"""

    def test_type_label_for_supported_types(self):
        self.assertEqual(datasource_type_label(FAKE_DATASOURCES[0]), "SQL Server")
        self.assertEqual(datasource_type_label(FAKE_DATASOURCES[1]), "MySQL")
        self.assertEqual(datasource_type_label(FAKE_DATASOURCES[2]), "PostgreSQL")

    def test_type_label_alias_and_missing(self):
        # 别名需归一化
        self.assertEqual(datasource_type_label({"db_type": "mssql"}), "SQL Server")
        self.assertEqual(datasource_type_label({"db_type": "postgres"}), "PostgreSQL")
        # 缺失/空值/None
        self.assertEqual(datasource_type_label({"db_type": None}), UNKNOWN_TYPE_LABEL)
        self.assertEqual(datasource_type_label({}), UNKNOWN_TYPE_LABEL)
        self.assertEqual(datasource_type_label(None), "")

    def test_format_datasource_item_contains_type(self):
        text = format_datasource_item(FAKE_DATASOURCES[1])
        self.assertIn("测试MySQL", text)
        self.assertIn("[MySQL]", text)
        self.assertIn("10.0.0.2:3306", text)

    def test_format_datasource_item_without_port(self):
        ds = {"id": 9, "name": "无端口", "host": "db.local", "port": None, "db_type": "mysql"}
        text = format_datasource_item(ds)
        self.assertIn("[MySQL]", text)
        self.assertIn("db.local", text)
        self.assertNotIn("None", text)
        self.assertEqual(format_datasource_item(None), "")


class _DatasourceComboMixin:
    """复用：屏蔽真实网络连接，仅校验界面文案与徽标。

    注意：必须在整个用例生命周期内保持 patch 生效（而非仅构造窗口时），
    否则后续 setCurrentIndex 触发 _on_*_ds_changed → _load_*_databases 会发起真实网络连接挂死。
    """

    @staticmethod
    def _noop(*args, **kwargs):
        return None

    def setUp(self):
        fake = list(FAKE_DATASOURCES)
        self._patches = [
            patch.object(MainWindow, "_load_src_databases", self._noop),
            patch.object(MainWindow, "_load_tgt_databases", self._noop),
            patch.object(ExportWidget, "_load_src_databases", self._noop),
            patch("src.core.storage.AppStorage.get_datasources", side_effect=lambda: list(fake)),
        ]
        for p in self._patches:
            p.start()
            self.addCleanup(p.stop)

    def _set_no_datasources(self):
        """模拟无任何数据源的场景。"""
        for p in self._patches:
            if p.attribute == "get_datasources":
                p.stop()
                self.addCleanup(p.start)
        new_patch = patch("src.core.storage.AppStorage.get_datasources", return_value=[])
        new_patch.start()
        self.addCleanup(new_patch.stop)


class TestMainWindowDatasourceCombo(_DatasourceComboMixin, unittest.TestCase):
    """迁移向导第 1 步：数据源下拉 + 类型徽标"""

    def _build_window(self):
        win = MainWindow()
        win._refresh_datasources()
        return win

    def test_combo_items_include_db_type(self):
        win = self._build_window()
        src_texts = [win.combo_src_ds.itemText(i) for i in range(win.combo_src_ds.count())]
        tgt_texts = [win.combo_tgt_ds.itemText(i) for i in range(win.combo_tgt_ds.count())]
        self.assertEqual(len(src_texts), 3)
        self.assertEqual(src_texts, tgt_texts)
        self.assertIn("[SQL Server]", src_texts[0])
        self.assertIn("[MySQL]", src_texts[1])
        self.assertIn("[PostgreSQL]", src_texts[2])

    def test_type_badge_follows_selection(self):
        win = self._build_window()
        win.combo_src_ds.setCurrentIndex(0)
        self.assertEqual(win.lbl_src_db_type.text(), "SQL Server")
        win.combo_src_ds.setCurrentIndex(1)
        self.assertEqual(win.lbl_src_db_type.text(), "MySQL")
        win.combo_tgt_ds.setCurrentIndex(2)
        self.assertEqual(win.lbl_tgt_db_type.text(), "PostgreSQL")

    def test_type_badge_empty_without_datasource(self):
        self._set_no_datasources()
        win = MainWindow()
        win._refresh_datasources()
        self.assertEqual(win.combo_src_ds.count(), 0)
        self.assertEqual(win.lbl_src_db_type.text(), "-")
        self.assertEqual(win.lbl_tgt_db_type.text(), "-")


class TestExportWidgetDatasourceCombo(_DatasourceComboMixin, unittest.TestCase):
    """导出向导第 1 步：数据源下拉 + 类型徽标"""

    def _build_widget(self):
        widget = MainWindow().export_widget
        widget._refresh_datasources()
        return widget

    def test_export_combo_items_include_db_type(self):
        widget = self._build_widget()
        texts = [widget.combo_src_ds.itemText(i) for i in range(widget.combo_src_ds.count())]
        self.assertEqual(len(texts), 3)
        self.assertIn("[SQL Server]", texts[0])
        self.assertIn("[MySQL]", texts[1])

    def test_export_type_badge_follows_selection(self):
        widget = self._build_widget()
        widget.combo_src_ds.setCurrentIndex(0)
        self.assertEqual(widget.lbl_src_db_type.text(), "SQL Server")
        widget.combo_src_ds.setCurrentIndex(2)
        self.assertEqual(widget.lbl_src_db_type.text(), "PostgreSQL")


if __name__ == "__main__":
    unittest.main()
