"""目标库「检查/创建」流程测试。

背景（回归用例）：PostgreSQL 迁移数据时，即使数据迁移成功，日志里也会冒出一条
``[WARN] 检查/创建目标数据库时提示: 链接失败或者密码错误：指定的数据库 [postgres] 不存在。``

根因：旧实现在建立目标库连接**之前**，无条件先连维护库 ``postgres`` 去列举数据库
判断目标库是否存在。只要该实例上没有 ``postgres`` 库（云托管 PG、被 DROP 或安全策略
禁止连系统库），这一步就会抛异常并被 ``except`` 兜成 WARN —— 而真正的目标库其实存在、
迁移照常成功，属于纯粹的噪音告警。

修复后的契约：
1. 目标库已存在 → 直连探测成功即可返回，**完全不触碰维护库**，不产生任何 WARN；
2. 目标库确实缺失 → 才切到维护库建库，建库成功打 INFO；
3. 维护库不可用 → 按 ``maintenance_database + maintenance_fallbacks`` 逐个回退；
4. 全部失败 → 安静降级为 DEBUG，交由后续正式连接抛出真实错误，绝不打 WARN 噪音。
"""

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.db.connection import (
    format_connection_error,
    is_database_already_exists_error,
    is_database_missing_error,
)
from src.db.dialects import DB_TYPE_MYSQL, DB_TYPE_POSTGRESQL, DB_TYPE_SQLSERVER, get_dialect
from src.db.migrator import MigrationEngine, MigrationProgressSignal, MigrationTaskConfig


class _FakeDatabaseNotFound(Exception):
    """模拟 PG 报 3D000 的驱动异常（psycopg2 的 args 结构简单复刻）。"""

    def __init__(self, db_name):
        super().__init__(
            'connection to server at "127.0.0.1", port 5432 failed: '
            f'FATAL:  database "{db_name}" does not exist'
        )


class _FakeDatabaseExists(Exception):
    def __init__(self, db_name):
        super().__init__(f'database "{db_name}" already exists')


class _FakeNetworkError(Exception):
    def __init__(self):
        super().__init__("could not connect to server: Connection refused (10061)")


class _FakeConn:
    """替身连接：按 database 参数决定连上还是抛错，并记录执行的 SQL。"""

    #: database 名 -> 连接时应抛出的异常（None 表示连接成功）
    behavior = {}
    #: 建库时应抛出的异常（None 表示建库成功）
    create_error = None
    instances = []

    def __init__(self, ds_config, database=None):
        self.ds_config = ds_config
        self.database = database
        self._conn = SimpleNamespace(autocommit=False)
        self.executed = []
        _FakeConn.instances.append(self)

    def connect(self):
        exc = _FakeConn.behavior.get(self.database)
        if exc is not None:
            raise exc
        return self._conn

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False

    def execute(self, sql, params=None):
        self.executed.append(sql)
        if _FakeConn.create_error is not None:
            raise _FakeConn.create_error
        return 0

    def close(self):
        pass


class _EngineFixture(unittest.TestCase):
    db_type = DB_TYPE_POSTGRESQL

    def setUp(self):
        _FakeConn.instances = []
        _FakeConn.behavior = {}
        _FakeConn.create_error = None
        self.logs = []
        signals = MigrationProgressSignal()
        signals.log_callback = lambda level, msg: self.logs.append((level, msg))
        config = MigrationTaskConfig(
            source_ds={"db_type": self.db_type, "name": "src"},
            target_ds={"db_type": self.db_type, "name": "tgt"},
            source_db="biz_db",
            target_db="biz_db",
            strategy="diff",
            objects=[],
        )
        self.engine = MigrationEngine(config, signals)
        self.patch = patch("src.db.migrator.DatabaseConnection", _FakeConn)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()

    # ---------------- 断言辅助 ----------------
    def warn_logs(self):
        return [msg for level, msg in self.logs if level.upper() == "WARN"]

    def info_logs(self):
        return [msg for level, msg in self.logs if level.upper() == "INFO"]

    def databases_probed(self):
        return [c.database for c in _FakeConn.instances]


class TestEnsureTargetDatabasePostgres(_EngineFixture):
    """PG 场景：目标库已存在时不得触碰 postgres 维护库（核心回归点）。"""

    def test_existing_target_db_never_touches_maintenance_db(self):
        # 目标库 biz_db 可直连成功；postgres 维护库故意不可用
        _FakeConn.behavior = {None: None, "biz_db": None, "postgres": _FakeDatabaseNotFound("postgres")}

        self.engine._ensure_target_database_exists()

        self.assertEqual(self.databases_probed(), ["biz_db"], "已存在目标库时应只直连目标库")
        self.assertFalse(any("postgres" in (db or "") for db in self.databases_probed()))
        self.assertEqual(self.warn_logs(), [], "目标库已存在时不应产生任何 WARN 噪音")
        self.assertEqual(_FakeConn.instances[0].executed, [], "不应执行任何建库 SQL")

    def test_missing_target_db_creates_via_maintenance(self):
        _FakeConn.behavior = {"biz_db": _FakeDatabaseNotFound("biz_db"), "postgres": None}

        self.engine._ensure_target_database_exists()

        self.assertEqual(self.databases_probed(), ["biz_db", "postgres"])
        create_sqls = _FakeConn.instances[-1].executed
        self.assertEqual(len(create_sqls), 1)
        self.assertIn('CREATE DATABASE "biz_db"', create_sqls[0])
        self.assertTrue(any("创建成功" in m for m in self.info_logs()))

    def test_maintenance_db_missing_falls_back_to_template1(self):
        # postgres 库不可用（云托管常见），应回退到 template1 建库
        _FakeConn.behavior = {
            "biz_db": _FakeDatabaseNotFound("biz_db"),
            "postgres": _FakeDatabaseNotFound("postgres"),
            "template1": None,
        }

        self.engine._ensure_target_database_exists()

        self.assertIn("template1", self.databases_probed())
        self.assertIn('CREATE DATABASE "biz_db"', _FakeConn.instances[-1].executed[0])
        self.assertEqual(self.warn_logs(), [], "维护库回退过程不应产生 WARN")

    def test_all_maintenance_unavailable_degrades_silently(self):
        _FakeConn.behavior = {
            "biz_db": _FakeDatabaseNotFound("biz_db"),
            "postgres": _FakeDatabaseNotFound("postgres"),
            "template1": _FakeNetworkError(),
        }

        self.engine._ensure_target_database_exists()  # 不应抛异常

        self.assertEqual(self.warn_logs(), [], "建库失败应安静降级为 DEBUG，不得刷 WARN")
        self.assertTrue(any(level.upper() == "DEBUG" for level, _ in self.logs))

    def test_create_race_already_exists_is_not_warn(self):
        # 并发场景：建库瞬间被别的会话抢先创建
        _FakeConn.behavior = {"biz_db": _FakeDatabaseNotFound("biz_db"), "postgres": None}
        _FakeConn.create_error = _FakeDatabaseExists("biz_db")

        self.engine._ensure_target_database_exists()

        self.assertEqual(self.warn_logs(), [])

    def test_non_missing_error_defers_to_real_connection(self):
        # 网络/密码类错误：不在建库环节处理，交给正式连接抛清晰错误
        _FakeConn.behavior = {"biz_db": _FakeNetworkError()}

        self.engine._ensure_target_database_exists()

        self.assertEqual(self.databases_probed(), ["biz_db"], "不应因网络错误去尝试维护库")
        self.assertEqual(self.warn_logs(), [])

    def test_empty_target_db_is_noop(self):
        self.engine.config.target_db = ""
        self.engine._ensure_target_database_exists()
        self.assertEqual(_FakeConn.instances, [])


class TestEnsureTargetDatabaseOtherDialects(_EngineFixture):
    """MySQL 无维护库、SQL Server 走 master 的行为保持兼容。"""

    db_type = DB_TYPE_MYSQL

    def test_mysql_missing_db_creates_without_maintenance_db(self):
        _FakeConn.behavior = {"biz_db": _FakeDatabaseNotFound("biz_db"), None: None}

        self.engine._ensure_target_database_exists()

        self.assertEqual(self.databases_probed(), ["biz_db", None])
        self.assertIn("CREATE DATABASE IF NOT EXISTS", _FakeConn.instances[-1].executed[0])
        self.assertEqual(self.warn_logs(), [])


class TestErrorClassificationHints(unittest.TestCase):
    """错误分类：避免把「角色不存在」等误判成「数据库不存在」。"""

    def test_pg_database_missing_detected(self):
        self.assertTrue(is_database_missing_error(_FakeDatabaseNotFound("biz_db")))
        self.assertTrue(is_database_missing_error(Exception('(3D000) database "x" does not exist')))

    def test_pg_role_missing_not_treated_as_database_missing(self):
        err = Exception('FATAL:  role "app_user" does not exist')
        self.assertFalse(is_database_missing_error(err))
        msg = format_connection_error(err, {"db_type": DB_TYPE_POSTGRESQL, "username": "app_user"}, "biz_db")
        self.assertNotIn("指定的数据库", msg)

    def test_mysql_and_sqlserver_missing_detected(self):
        self.assertTrue(is_database_missing_error(Exception("(1049, \"Unknown database 'biz_db'\")")))
        self.assertTrue(is_database_missing_error(Exception(((4060, b"Cannot open database 'x'"),))))
        self.assertFalse(is_database_missing_error(Exception(((18456, b"Login failed for user 'sa'"),))))

    def test_already_exists_detected(self):
        self.assertTrue(is_database_already_exists_error(_FakeDatabaseExists("biz_db")))
        self.assertTrue(is_database_already_exists_error(Exception("(1007, \"Can't create database 'x'; database exists\")")))
        self.assertFalse(is_database_already_exists_error(Exception("permission denied to create database")))

    def test_pg_maintenance_fallback_declared(self):
        self.assertEqual(get_dialect(DB_TYPE_POSTGRESQL).maintenance_fallbacks, ("template1",))
        self.assertEqual(get_dialect(DB_TYPE_SQLSERVER).maintenance_database, "master")
        self.assertIsNone(get_dialect(DB_TYPE_MYSQL).maintenance_database)


if __name__ == "__main__":
    unittest.main()
