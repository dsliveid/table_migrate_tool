"""「重新扫描源库」链路回归测试。

覆盖本次修复的三类缺陷：
1. 切换数据源后，数据库下拉仍残留上一个数据源的库名 —— 会导致重新扫描用
   新数据源连接旧库名而失败，界面继续展示上一个库的旧表（用户感知为「扫了
   但没变化」）；
2. 扫描失败时未清空旧对象清单 —— 界面残留旧表，掩盖真实错误；
3. 导出页刷新数据源时把用户选中项强制重置为第一项；
4. 导出页「重新扫描源库」丢失用户取消勾选的状态。

所有用例均 mock 数据库层，不发起真实连接。
"""

import unittest
from unittest.mock import patch

from PySide6.QtWidgets import QApplication

_APP = QApplication.instance() or QApplication([])

from src.gui import export_widget as ew_module
from src.gui import main_window as mw_module
from src.gui.export_widget import ExportWidget
from src.gui.main_window import MainWindow


DATASOURCES = [
    {"id": 1, "name": "SRV_OLD", "db_type": "sqlserver", "host": "old", "port": 1433},
    {"id": 2, "name": "SRV_NEW", "db_type": "sqlserver", "host": "new", "port": 1433},
]

DBS_BY_HOST = {"old": ["old_db1", "old_db2"], "new": ["new_db1", "new_db2"]}

OBJECTS_BY_KEY = {
    ("old", "old_db1"): [
        {"schema": "dbo", "name": "OldTable1", "type": "TABLE", "row_count": 1},
    ],
    ("old", "new_db1"): [
        {"schema": "dbo", "name": "OldServerNewDbTable", "type": "TABLE", "row_count": 4},
    ],
    ("new", "new_db1"): [
        {"schema": "dbo", "name": "NewTable1", "type": "TABLE", "row_count": 2},
        {"schema": "dbo", "name": "NewTable2", "type": "TABLE", "row_count": 3},
    ],
}


class FakeConn:
    """按 host 返回不同库列表的假连接。"""

    def __init__(self, ds_config, database=None):
        self.host = (ds_config or {}).get("host")
        self.database = database

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def get_databases(self):
        return list(DBS_BY_HOST.get(self.host, []))

    def get_schemas(self):
        return ["dbo"]

    def query(self, *a, **kw):
        return []


class FakeExtractor:
    """按 (host, database) 返回不同对象清单的假抽取器。"""

    def __init__(self, conn):
        self.conn = conn

    def list_objects(self, schema=None):
        key = (self.conn.host, self.conn.database)
        if key not in OBJECTS_BY_KEY:
            # 模拟「库不存在」的真实报错路径
            raise RuntimeError(f"指定的数据库 [{self.conn.database}] 不存在")
        return [dict(o) for o in OBJECTS_BY_KEY[key]]


def _table_names(selector):
    """取选择器表格中当前展示的对象全名列表。"""
    table = selector.table
    names = []
    for r in range(table.rowCount()):
        item = table.item(r, 1)
        names.append(item.text() if item else "")
    return names


class TestMainWindowRescan(unittest.TestCase):
    """迁移主窗口：载入方案 → 切换数据源/库 → 重新扫描源库。"""

    def _build_window(self):
        with patch.object(mw_module, "DatabaseConnection", FakeConn), \
                patch.object(mw_module, "DatabaseMetadataExtractor", FakeExtractor):
            win = MainWindow()
            win.storage.get_datasources = lambda: [dict(d) for d in DATASOURCES]
            win._refresh_datasources()
        return win

    def test_switch_datasource_clears_stale_database_name(self):
        """切换数据源后必须丢弃上一个数据源的库名。"""
        win = self._build_window()
        win.combo_src_db.setCurrentText("old_db2")
        self.assertEqual(win.combo_src_db.currentText(), "old_db2")

        with patch.object(mw_module, "DatabaseConnection", FakeConn), \
                patch.object(mw_module, "DatabaseMetadataExtractor", FakeExtractor):
            win.combo_src_ds.setCurrentIndex(win.combo_src_ds.findData(2))

        # 新数据源的真实库列表已就绪，且不再残留 old_db2
        self.assertEqual(
            [win.combo_src_db.itemText(i) for i in range(win.combo_src_db.count())],
            DBS_BY_HOST["new"],
        )
        self.assertNotEqual(win.combo_src_db.currentText(), "old_db2")

    def test_rescan_after_switch_shows_new_database_objects(self):
        """切库后重新扫描，必须真正展示目标库的对象而非旧库残留。"""
        win = self._build_window()
        with patch.object(mw_module, "DatabaseConnection", FakeConn), \
                patch.object(mw_module, "DatabaseMetadataExtractor", FakeExtractor):
            # 先在旧库上扫描一次，界面出现 OldTable1
            win.combo_src_db.setCurrentText("old_db1")
            win._on_rescan_step2_objects()
            self.assertEqual(_table_names(win.object_selector), ["[dbo].[OldTable1]"])

            # 切到新数据源并重新扫描
            win.combo_src_ds.setCurrentIndex(win.combo_src_ds.findData(2))
            win.combo_src_db.setCurrentText("new_db1")
            win._on_rescan_step2_objects()

        self.assertEqual(
            _table_names(win.object_selector),
            ["[dbo].[NewTable1]", "[dbo].[NewTable2]"],
        )
        self.assertEqual(win._loaded_ds_key, (2, "new_db1", "dbo"))

    def test_rescan_failure_clears_previous_objects(self):
        """扫描失败必须清空旧清单，不能继续冒充「扫描成功」。"""
        win = self._build_window()
        with patch.object(mw_module, "DatabaseConnection", FakeConn), \
                patch.object(mw_module, "DatabaseMetadataExtractor", FakeExtractor):
            win.combo_src_db.setCurrentText("old_db1")
            win._on_rescan_step2_objects()
            self.assertEqual(_table_names(win.object_selector), ["[dbo].[OldTable1]"])

            # 指向一个不存在的库，触发扫描失败
            win.combo_src_db.setCurrentText("does_not_exist")
            ok = win._load_source_objects(
                win._get_selected_ds(win.combo_src_ds), "does_not_exist"
            )

        self.assertFalse(ok)
        self.assertEqual(_table_names(win.object_selector), [])
        self.assertEqual(win.loaded_objects, [])
        self.assertIsNone(win._loaded_ds_key)

    def test_render_error_is_not_silent(self):
        """表格渲染抛异常时必须返回 False 并落日志（Qt 会吞掉槽函数异常）。

        若不捕获，用户看到的就是「点了重新扫描但界面毫无变化」且无任何线索。
        """
        win = self._build_window()
        with patch.object(mw_module, "DatabaseConnection", FakeConn), \
                patch.object(mw_module, "DatabaseMetadataExtractor", FakeExtractor):
            win.combo_src_db.setCurrentText("old_db1")
            win._on_rescan_step2_objects()
            self.assertEqual(_table_names(win.object_selector), ["[dbo].[OldTable1]"])

            with patch.object(
                win.object_selector, "load_objects",
                side_effect=RuntimeError("模拟渲染崩溃"),
            ):
                with self.assertLogs("src.gui.main_window", level="ERROR") as captured:
                    ok = win._load_source_objects(
                        win._get_selected_ds(win.combo_src_ds), "new_db1"
                    )

        # 必须明确失败，而不是静默返回 True 却什么都没变
        self.assertFalse(ok)
        joined = "\n".join(captured.output)
        self.assertIn("SCAN_DIAG[4/4]", joined)
        self.assertIn("表格渲染失败", joined)
        self.assertIn("模拟渲染崩溃", joined)
        # 回滚到注入前状态，避免数据与表格不一致
        self.assertEqual(len(win.loaded_objects), 1)
        self.assertEqual(win._loaded_ds_key, (1, "old_db1", "dbo"))

    def test_scan_diag_logs_present(self):
        """扫描链路必须留下可定位的 SCAN_DIAG 日志。"""
        win = self._build_window()
        with patch.object(mw_module, "DatabaseConnection", FakeConn), \
                patch.object(mw_module, "DatabaseMetadataExtractor", FakeExtractor):
            with self.assertLogs("src.gui.main_window", level="INFO") as captured:
                win.combo_src_db.setCurrentText("old_db1")
                win._on_rescan_step2_objects()

        joined = "\n".join(captured.output)
        for marker in ("SCAN_DIAG[0/4]", "SCAN_DIAG[1/4]", "SCAN_DIAG[2/4]",
                       "SCAN_DIAG[3/4]", "SCAN_DIAG[4/4]"):
            self.assertIn(marker, joined)
        # 必须能看到「实际连接库」，这是排查连接落错库的关键证据
        self.assertIn("实际连接库", joined)
        self.assertIn("old_db1", joined)


class TestExportWidgetRescan(unittest.TestCase):
    """导出界面：刷新数据源与重新扫描的平滑性。"""

    def _build_widget(self):
        with patch.object(ew_module, "DatabaseConnection", FakeConn), \
                patch.object(ew_module, "DatabaseMetadataExtractor", FakeExtractor):
            w = ExportWidget(storage=MainWindow().storage)
            w.storage.get_datasources = lambda: [dict(d) for d in DATASOURCES]
            w._refresh_datasources()
        return w

    def test_refresh_datasources_keeps_current_selection(self):
        """刷新数据源列表不得把用户选中项重置为第一项。"""
        w = self._build_widget()
        w.combo_src_ds.setCurrentIndex(w.combo_src_ds.findData(2))
        self.assertEqual(w.combo_src_ds.currentData(), 2)

        with patch.object(ew_module, "DatabaseConnection", FakeConn), \
                patch.object(ew_module, "DatabaseMetadataExtractor", FakeExtractor):
            w._refresh_datasources()

        self.assertEqual(w.combo_src_ds.currentData(), 2)

    def test_rescan_preserves_unchecked_state(self):
        """重新扫描后必须保留用户「取消勾选」的状态。"""
        w = self._build_widget()
        with patch.object(ew_module, "DatabaseConnection", FakeConn), \
                patch.object(ew_module, "DatabaseMetadataExtractor", FakeExtractor):
            w.combo_src_ds.setCurrentIndex(w.combo_src_ds.findData(2))
            w.combo_src_db.setCurrentText("new_db1")
            w._load_source_objects(preserve_custom_sql=False)

            from PySide6.QtCore import Qt

            # 用户取消勾选第二个对象
            w.object_selector.table.item(1, 0).setCheckState(Qt.Unchecked)
            checked_before = [
                o["name"] for o in w.object_selector.get_selected_objects()
            ]
            self.assertEqual(checked_before, ["NewTable1"])

            # 重新扫描源库
            w._on_rescan_step2_objects()

        checked_after = [o["name"] for o in w.object_selector.get_selected_objects()]
        self.assertEqual(checked_after, ["NewTable1"])

    def test_rescan_failure_clears_previous_objects(self):
        """导出页扫描失败同样必须清空旧清单。"""
        w = self._build_widget()
        with patch.object(ew_module, "DatabaseConnection", FakeConn), \
                patch.object(ew_module, "DatabaseMetadataExtractor", FakeExtractor):
            w.combo_src_ds.setCurrentIndex(w.combo_src_ds.findData(2))
            w.combo_src_db.setCurrentText("new_db1")
            w._load_source_objects(preserve_custom_sql=False)
            self.assertEqual(len(w.loaded_objects), 2)

            w.combo_src_db.setCurrentText("does_not_exist")
            ok = w._load_source_objects(preserve_custom_sql=True)

        self.assertFalse(ok)
        self.assertEqual(w.loaded_objects, [])
        self.assertEqual(_table_names(w.object_selector), [])
        self.assertIsNone(w._loaded_ds_key)


if __name__ == "__main__":
    unittest.main()
