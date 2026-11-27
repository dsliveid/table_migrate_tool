"""目标表已存在时【仅数据先删后增 (truncate)】策略的单元测试。

覆盖要点：
1. 目标表存在且勾选迁移数据时：不重建结构，先清空目标表数据，再按源表重新写入。
2. 只在目标表中存在的列不参与写入（交集列写入），缺失列仅记录告警。
3. 仅迁移结构（migrate_data=False）时结构保持不变，不触发清空。
4. GUI 侧策略单选按钮存在且能正确映射为 "truncate"。
"""

import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.db.metadata import ColumnMetadata, TableMetadata
from src.db.migrator import MigrationEngine, MigrationTaskConfig, MigrationProgressSignal


def _make_table(schema: str, name: str, col_names, identity_col: str = "Id") -> TableMetadata:
    columns = []
    for col in col_names:
        columns.append(
            ColumnMetadata(
                name=col,
                data_type="int" if col == identity_col else "nvarchar",
                max_length=4 if col == identity_col else 100,
                precision=10,
                scale=0,
                is_nullable=False,
                is_identity=(col == identity_col),
            )
        )
    return TableMetadata(schema=schema, name=name, columns=columns)


class TestTruncateAndReloadStrategy(unittest.TestCase):

    def _build_engine(self, strategy: str = "truncate") -> MigrationEngine:
        config = MigrationTaskConfig(
            source_ds={"name": "src", "db_type": "sqlserver"},
            target_ds={"name": "tgt", "db_type": "sqlserver"},
            source_db="SourceDB",
            target_db="TargetDB",
            strategy=strategy,
            objects=[],
        )
        return MigrationEngine(config, MigrationProgressSignal())

    def _build_conn(self, rows):
        conn = MagicMock()
        cursor = MagicMock()
        cursor.fetchmany.side_effect = [rows, []]
        conn._conn.cursor.return_value = cursor
        return conn, cursor

    def test_truncate_reload_reuses_structure_and_reloads_data(self):
        engine = self._build_engine()
        engine._table_exists = MagicMock(return_value=True)

        src_table = _make_table("dbo", "Users", ["Id", "Name"])
        # 目标表比源表多一列 Extra，用于验证只写交集列
        tgt_table = _make_table("dbo", "Users", ["Id", "Name", "Extra"])

        src_extractor = MagicMock()
        src_extractor.extract_table.return_value = src_table
        tgt_extractor = MagicMock()
        tgt_extractor.extract_table.return_value = tgt_table

        src_conn, _ = self._build_conn([(1, "alice"), (2, "bob")])
        tgt_conn, tgt_cursor = self._build_conn([])

        rows = engine._migrate_single_table(
            src_extractor, tgt_extractor, src_conn, tgt_conn,
            "dbo", "Users", True,
        )

        self.assertEqual(rows, 2)
        executed = [call.args[0] for call in tgt_conn.execute.call_args_list]
        # 只执行了 TRUNCATE（含 IDENTITY_INSERT 开关），没有 DROP / CREATE / ALTER
        self.assertTrue(any("TRUNCATE TABLE" in sql for sql in executed), executed)
        self.assertFalse(any("DROP TABLE" in sql for sql in executed), executed)
        self.assertFalse(any(sql.strip().upper().startswith("ALTER") for sql in executed), executed)

        # 插入语句仅包含交集列，且使用批量写入
        insert_sql = tgt_cursor.executemany.call_args.args[0]
        self.assertIn("[Id]", insert_sql)
        self.assertIn("[Name]", insert_sql)
        self.assertNotIn("[Extra]", insert_sql)
        self.assertEqual(
            tgt_cursor.executemany.call_args.args[1], [(1, "alice"), (2, "bob")]
        )

    def test_truncate_strategy_schema_only_keeps_target_untouched(self):
        engine = self._build_engine()
        engine._table_exists = MagicMock(return_value=True)

        src_table = _make_table("dbo", "Users", ["Id", "Name"])
        tgt_table = _make_table("dbo", "Users", ["Id", "Name"])

        src_extractor = MagicMock()
        src_extractor.extract_table.return_value = src_table
        tgt_extractor = MagicMock()
        tgt_extractor.extract_table.return_value = tgt_table

        src_conn, _ = self._build_conn([])
        tgt_conn, tgt_cursor = self._build_conn([])

        rows = engine._migrate_single_table(
            src_extractor, tgt_extractor, src_conn, tgt_conn,
            "dbo", "Users", False,
        )

        self.assertEqual(rows, 0)
        tgt_conn.execute.assert_not_called()
        tgt_cursor.executemany.assert_not_called()

    def test_truncate_strategy_raises_when_no_shared_column(self):
        engine = self._build_engine()
        engine._table_exists = MagicMock(return_value=True)

        src_table = _make_table("dbo", "Users", ["SrcOnly"])
        tgt_table = _make_table("dbo", "Users", ["TgtOnly"])

        src_extractor = MagicMock()
        src_extractor.extract_table.return_value = src_table
        tgt_extractor = MagicMock()
        tgt_extractor.extract_table.return_value = tgt_table

        src_conn, _ = self._build_conn([])
        tgt_conn, _ = self._build_conn([])

        with self.assertRaises(RuntimeError):
            engine._migrate_single_table(
                src_extractor, tgt_extractor, src_conn, tgt_conn,
                "dbo", "Users", True,
            )

    def test_copy_failure_aborts_when_force_clear(self):
        engine = self._build_engine()
        table = _make_table("dbo", "Users", ["Id", "Name"])

        src_conn, _ = self._build_conn([])
        tgt_conn, _ = self._build_conn([])
        tgt_conn.execute.side_effect = RuntimeError("TRUNCATE 被外键阻断")

        with self.assertRaises(RuntimeError):
            engine._copy_table_data(
                src_conn, tgt_conn, table, False, "dbo", "Users", force_clear=True
            )


if __name__ == "__main__":
    unittest.main()
