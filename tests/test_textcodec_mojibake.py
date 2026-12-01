"""迁移链路的编码纠偏（乱码）回归用例。

背景：id=80 的迁移方案在 sync_permission_dic / sync_operation_dic 两张字典表上
出现中文变成 ``¾­Æ¤×µ¶¯ÂöÇòÄÒÀ©ÕÅ³ÉÐÎÊõ`` / ``Ò»°ã´¦·½Ò©Æ·È¨`` 的乱码。
根因是 GBK 字节被按 latin-1/CP1252 解码后原样写入了目标库。

这里锁定三层防线的行为：
  1) src/db/textcodec 的编解码工具；
  2) DatabaseConnection.query 出口的清洗（覆盖表名/列名/别名）；
  3) 迁移 _copy_table_data 写入前的单元格闸门。

注意：乱码样例一律由「中文 → GBK 字节 → 按 latin-1 误解码」派生，
不在源码里手写高位字符字面量（否则复制粘贴极易混入不可见字符）。
"""

import datetime
from decimal import Decimal

import pytest

from src.db.textcodec import (
    decode_text_bytes,
    fix_mojibake,
    has_mojibake,
    normalize_cell,
    sanitize_row,
    smart_decode_bytes,
)


def make_mojibake(text: str) -> str:
    """构造「GBK 字节被按 latin-1 解码」的乱码串。"""
    return text.encode("gbk").decode("latin-1")


# 真实样例：GBK「经皮椎动脉球囊扩张成形术」被 latin-1 解码后的形态
BROKEN_PERMISSION = make_mojibake("经皮椎动脉球囊扩张成形术")
# 真实样例：GBK「一般处方药品权」被 latin-1 解码后的形态
BROKEN_OPERATION = make_mojibake("一般处方药品权")

FIXED_PERMISSION = "经皮椎动脉球囊扩张成形术"
FIXED_OPERATION = "一般处方药品权"


class TestFixMojibake:
    def test_recovers_gbk_mojibake(self):
        assert fix_mojibake(BROKEN_PERMISSION) == FIXED_PERMISSION

    def test_recovers_operation_mojibake(self):
        assert fix_mojibake(BROKEN_OPERATION) == FIXED_OPERATION

    def test_recovers_utf8_mojibake(self):
        broken = "中文".encode("utf-8").decode("latin-1")
        assert fix_mojibake(broken) == "中文"

    def test_idempotent_on_correct_chinese(self):
        for text in ("一般处方药品权", "中文正常", "混合 text 中文 123"):
            assert fix_mojibake(text) == text

    def test_ascii_and_empty_untouched(self):
        assert fix_mojibake("abc123") == "abc123"
        assert fix_mojibake("") == ""
        assert fix_mojibake(None) is None

    def test_non_str_passthrough(self):
        for val in (1, 1.5, Decimal("10.25"), datetime.date(2024, 1, 1), b"\x00\x01"):
            assert fix_mojibake(val) is val

    def test_latin1_accent_not_broken(self):
        # 合法西欧文本无可还原中文，必须原样保留（防误伤）
        for text in ("Café Müller", "Résumé", "München 2024", "¥ 100"):
            assert fix_mojibake(text) == text

    def test_has_mojibake_helper(self):
        assert has_mojibake(BROKEN_OPERATION) is True
        assert has_mojibake(FIXED_OPERATION) is False


class TestSmartDecodeBytes:
    def test_utf8_bytes(self):
        assert smart_decode_bytes(FIXED_OPERATION.encode("utf-8")) == FIXED_OPERATION

    def test_gbk_bytes(self):
        assert smart_decode_bytes(FIXED_PERMISSION.encode("gbk")) == FIXED_PERMISSION

    def test_latin1_bytes_kept(self):
        assert smart_decode_bytes(b"Caf\xe9") == "Café"

    def test_truncated_gbk_tail_tolerated(self):
        """历史脏数据常见「按字节截断」导致尾部残字节，不应整列变乱码。"""
        raw = FIXED_OPERATION.encode("gbk")[:-1]
        assert smart_decode_bytes(raw).startswith("一般处方药品")

    def test_text_column_bytes_decoded_binary_kept(self):
        assert decode_text_bytes("处方".encode("gbk")) == "处方"
        # 纯二进制（含控制字节）不应被当成文本
        assert decode_text_bytes(bytes([0x00, 0x01, 0x02, 0x03])) is None


class TestNormalizeCell:
    @pytest.mark.parametrize("value", [b"\x00\x01\x02", 123, Decimal("1.5"), None])
    def test_non_text_untouched(self, value):
        assert normalize_cell(value) == value

    def test_string_fixed(self):
        assert normalize_cell(BROKEN_OPERATION) == FIXED_OPERATION

    def test_bytes_only_decoded_for_text_columns(self):
        raw = "处方".encode("gbk")
        assert normalize_cell(raw) is raw                          # 二进制列：原样
        assert normalize_cell(raw, is_text_column=True) == "处方"  # 文本列：解码

    def test_binary_bytes_not_forced_into_text(self):
        raw = bytes([0x00, 0x01, 0x02, 0x03])
        assert normalize_cell(raw, is_text_column=True) == raw


class TestSanitizeRow:
    def test_dict_row(self):
        cleaned = sanitize_row({"permission": BROKEN_PERMISSION, "id": 1})
        assert cleaned == {"permission": FIXED_PERMISSION, "id": 1}

    def test_tuple_row(self):
        assert sanitize_row((1, BROKEN_OPERATION)) == (1, FIXED_OPERATION)

    def test_dict_keys_untouched(self):
        cleaned = sanitize_row({BROKEN_OPERATION: "值"})
        assert list(cleaned.keys()) == [BROKEN_OPERATION]


class TestDriverQuerySanitized:
    """驱动返回的乱码必须在 DatabaseConnection.query 出口被纠正。"""

    class _FakeCursor:
        description = [("name",), ("id",)]

        def execute(self, *a, **kw):
            pass

        def fetchall(self):
            return [(BROKEN_PERMISSION, 1)]

        def close(self):
            pass

    def _make_conn(self):
        from src.db.connection import DatabaseConnection

        conn = DatabaseConnection({"db_type": "mysql", "host": "127.0.0.1"})
        cursor = self._FakeCursor()
        conn._conn = type("C", (), {"cursor": lambda self: cursor})()
        return conn

    def test_query_result_sanitized(self):
        rows = self._make_conn().query("SELECT name, id FROM t")
        assert rows == [{"name": FIXED_PERMISSION, "id": 1}]


class TestMigrationCopyGate:
    """迁移 _copy_table_data 写入前：文本列乱码必须纠正、二进制列不受影响。"""

    def test_copy_uses_normalize_cell(self):
        from src.db import migrator
        from src.db.metadata import ColumnMetadata, TableMetadata

        pending = [(BROKEN_OPERATION, b"\x00\x01")]
        captured = {}

        class _Cursor:
            description = None

            def __init__(self, is_target):
                self.is_target = is_target

            def execute(self, sql, params=None):
                captured.setdefault("sql", []).append(sql)

            def fetchmany(self, n):
                if self.is_target or not pending:
                    return []
                batch = pending[:]
                pending.clear()
                return batch

            def executemany(self, sql, vals):
                captured["vals"] = list(vals)

            def close(self):
                pass

        class _Conn:
            def __init__(self, is_target):
                self._conn = self
                self.is_target = is_target

            def cursor(self):
                return _Cursor(self.is_target)

            def commit(self):
                pass

            def execute(self, sql, params=None):
                pass

        table = TableMetadata(
            schema="dbo",
            name="sync_operation_dic",
            columns=[
                ColumnMetadata(
                    name="name", data_type="nvarchar", max_length=100,
                    precision=0, scale=0, is_nullable=True,
                ),
                ColumnMetadata(
                    name="payload", data_type="varbinary", max_length=100,
                    precision=0, scale=0, is_nullable=True,
                ),
            ],
        )

        engine = migrator.MigrationEngine.__new__(migrator.MigrationEngine)
        engine.source_dialect = migrator.get_dialect("sqlserver")
        engine.target_dialect = migrator.get_dialect("sqlserver")
        engine.is_cancelled = False
        engine.signals = migrator.MigrationProgressSignal()

        total = engine._copy_table_data(
            _Conn(False), _Conn(True), table,
            table_was_recreated=True,
            schema="dbo", name="sync_operation_dic",
            columns=["name", "payload"],
        )

        assert total == 1
        assert captured["vals"] == [(FIXED_OPERATION, b"\x00\x01")]


class TestIsTextColumn:
    @pytest.mark.parametrize(
        "data_type,expected",
        [
            ("nvarchar", True),
            ("varchar", True),
            ("text", True),
            ("uniqueidentifier", False),
            ("varbinary", False),
            ("image", False),
            ("bit", False),
            ("int", False),
        ],
    )
    def test_text_column_detection(self, data_type, expected):
        from src.db.migrator import _is_text_column
        from src.db.metadata import ColumnMetadata

        col = ColumnMetadata(
            name="c", data_type=data_type, max_length=1,
            precision=0, scale=0, is_nullable=True,
        )
        assert _is_text_column(col) is expected
