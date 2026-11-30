"""日志编码与扫描可见性回归测试。

覆盖：
1. Windows GBK 控制台下，日志流应被改写为 UTF-8，中文不再乱码；
2. 编码异常时日志不得抛 UnicodeEncodeError 打断主流程；
3. SCAN_DIAG[4/4] 必须反映「表格真实可见行数」，隐藏行要能被识别出来
   （否则表格被搜索框过滤时，日志会误导性地说「注入成功」）。
"""

import io
import logging
import unittest

from PySide6.QtWidgets import QApplication

_APP = QApplication.instance() or QApplication([])

from src.core.logging_setup import _make_utf8_stream, setup_logging


class TestConsoleEncoding(unittest.TestCase):
    def test_stream_reconfigured_to_utf8(self):
        """模拟 Windows GBK 流：经处理后应改写为 UTF-8。"""
        raw = io.TextIOWrapper(io.BytesIO(), encoding="gbk", errors="replace")
        self.assertEqual(raw.encoding.lower(), "gbk")

        stream = _make_utf8_stream(raw)

        self.assertEqual(stream.encoding.lower(), "utf-8")
        # errors 必须是容错模式，避免编码失败把日志打断
        self.assertEqual(stream.errors, "replace")

    def test_chinese_not_garbled_after_fix(self):
        """修复后中文必须原样落地，不能变成替换字符。"""
        buffer = io.BytesIO()
        raw = io.TextIOWrapper(buffer, encoding="gbk", errors="replace")

        stream = _make_utf8_stream(raw)
        stream.write("扫描结果 28 个对象\n")
        stream.flush()

        text = buffer.getvalue().decode("utf-8")
        self.assertIn("扫描结果 28 个对象", text)
        self.assertNotIn("\ufffd", text)

    def test_no_crash_when_stream_lacks_reconfigure_and_buffer(self):
        """既无 reconfigure 也无 buffer 的裸流必须安静退回，不抛异常。"""

        class Dummy:
            pass

        dummy = Dummy()
        self.assertIs(_make_utf8_stream(dummy), dummy)

    def test_none_stream_falls_back_to_stderr(self):
        import sys

        self.assertIs(_make_utf8_stream(None), sys.stderr)

    def test_setup_logging_idempotent_and_writes_chinese(self):
        """setup_logging 幂等，且中文日志可正常格式化输出。"""
        logger = setup_logging(level=logging.INFO)
        self.assertIs(logger, logging.getLogger())
        setup_logging(level=logging.INFO)  # 二次调用不得重复挂载 handler

        records = []

        class _Capture(logging.Handler):
            def emit(self, record):
                records.append(record.getMessage())

        cap = _Capture()
        logging.getLogger().addHandler(cap)
        try:
            logging.getLogger("enc.verify").info("数据源=%s 模式=%s", "45", "dbo")
        finally:
            logging.getLogger().removeHandler(cap)

        self.assertIn("数据源=45 模式=dbo", records)


class TestScanDiagVisibleRows(unittest.TestCase):
    """SCAN_DIAG[4/4] 必须反映真实可见行数。"""

    def test_hidden_rows_reported_in_diag(self):
        from src.gui import main_window as mw_module
        from src.gui.main_window import MainWindow

        class FakeConn:
            def __init__(self, ds_config, database=None):
                self.db_type = "sqlserver"
                self.database = database

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def get_databases(self):
                return ["dbA"]

            def get_schemas(self):
                return ["dbo"]

            def query(self, *a, **kw):
                return []

        class FakeExtractor:
            def __init__(self, conn):
                self.conn = conn
                self.db_type = "sqlserver"

            def list_objects(self, schema=None):
                return [
                    {"schema": "dbo", "name": f"t{i}", "type": "TABLE", "row_count": i}
                    for i in range(5)
                ]

        datasources = [
            {"id": 1, "name": "S1", "db_type": "sqlserver", "host": "h", "port": 1433},
        ]

        with __import__("unittest").mock.patch.object(
            mw_module, "DatabaseConnection", FakeConn
        ), __import__("unittest").mock.patch.object(
            mw_module, "DatabaseMetadataExtractor", FakeExtractor
        ):
            win = MainWindow()
            win.storage.get_datasources = lambda: list(datasources)
            win._refresh_datasources()
            win.combo_src_db.setCurrentText("dbA")

            # 先模拟用户残留的搜索词，导致加载后只显示部分行
            win.object_selector.edit_search.setText("t1")

            with self.assertLogs("src.gui.main_window", level="INFO") as captured:
                win._on_rescan_step2_objects()

        joined = "\n".join(captured.output)
        self.assertIn("SCAN_DIAG[4/4]", joined)
        self.assertIn("可见行数", joined)
        self.assertIn("搜索过滤词='t1'", joined)
        # 重建表格会把隐藏状态重置为全部可见，此时必须提示「过滤词未生效」，
        # 否则容易让人误以为搜索过滤正常而实际看到了全量结果。
        self.assertIn("搜索框残留旧过滤词", joined)
        self.assertIn("扫描结果=5", joined)
        self.assertIn("可见行数=5", joined)


if __name__ == "__main__":
    unittest.main()
