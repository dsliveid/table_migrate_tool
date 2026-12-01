import sys
import re
from typing import Dict, Any, List, Optional, Tuple

from .dialects import (
    DB_TYPE_MYSQL,
    DB_TYPE_POSTGRESQL,
    BaseDialect,
    get_dialect,
    get_dialect_by_config,
    normalize_db_type,
)
from .textcodec import sanitize_row


def parse_db_exception(exc: Exception) -> Tuple[Optional[int], str]:
    """从数据库连接异常对象中递归提取错误码和完整文本描述"""
    code = None
    text_parts = []

    def _extract(obj):
        nonlocal code
        if isinstance(obj, (tuple, list)):
            for item in obj:
                _extract(item)
        elif isinstance(obj, int):
            if code is None and obj > 0:
                code = obj
        elif isinstance(obj, bytes):
            for enc in ("utf-8", "gbk", "latin1"):
                try:
                    text_parts.append(obj.decode(enc))
                    break
                except Exception:
                    continue
        elif isinstance(obj, str):
            text_parts.append(obj)
        elif hasattr(obj, "args") and obj.args:
            _extract(obj.args)
        else:
            text_parts.append(str(obj))

    _extract(exc)
    full_text = " ".join(text_parts)

    # 兼容 SQL Server / MySQL / PostgreSQL 常见错误码
    match_code = re.search(
        r'\b(18456|4060|20009|20002|10061|10060|10054|28000|08001|1045|1044|1049|2003|2005|28P01|3D000|57P03)\b',
        full_text,
    )
    if match_code:
        found = match_code.group(1)
        if code is None or code in (20018, 20002, 20009):
            if found in ("18456", "4060"):
                code = int(found) if found.isdigit() else found
            elif code is None:
                code = int(found) if found.isdigit() else found

    return code, full_text


def _is_pg_database_missing(code, lower_text: str) -> bool:
    """判断 PostgreSQL 错误文本是否确为「指定数据库不存在」。

    注意：不能用裸的 ``"does not exist" in text`` 判断——PG 的
    ``role "xxx" does not exist``（账号不存在）、``function ... does not exist``
    等同样包含该短语，泛匹配会把它们误报成「数据库不存在」。
    """
    if code is not None and str(code).lower() == "3d000":
        return True
    return bool(re.search(r'database\s+["\']?[^"\'\s]+["\']?\s+does not exist', lower_text))


def is_database_missing_error(exc: Exception) -> bool:
    """判断连接异常是否属于「目标数据库不存在」类错误（此类错误可尝试自动建库）。"""
    code, full_text = parse_db_exception(exc)
    lower_text = full_text.lower()
    code_s = str(code).lower() if code is not None else ""
    if code_s in ("3d000", "1049", "4060"):
        return True
    if "unknown database" in lower_text or "cannot open database" in lower_text:
        return True
    if _is_pg_database_missing(code, lower_text):
        return True
    return False


def is_database_already_exists_error(exc: Exception) -> bool:
    """判断建库异常是否属于「数据库已存在」（并发/竞态下无需再次创建）。"""
    code, full_text = parse_db_exception(exc)
    lower_text = full_text.lower()
    code_s = str(code).lower() if code is not None else ""
    if code_s in ("42p04", "1007", "1801"):
        return True
    if "already exists" in lower_text and "database" in lower_text:
        return True
    # MySQL 1007 的文案是 "Can't create database 'x'; database exists"（非 already exists）
    return "database exists" in lower_text


def format_connection_error(
    exc: Exception,
    ds_config: Optional[Dict[str, Any]] = None,
    database: Optional[str] = None
) -> str:
    """格式化数据库连接异常为清晰明确的中文提示（统一提示为：链接失败或者密码错误）"""
    ds_config = ds_config or {}
    db_type = normalize_db_type(ds_config.get("db_type"))
    dialect = get_dialect(db_type)
    host = ds_config.get("host", "127.0.0.1")
    port = ds_config.get("port", dialect.default_port)
    user = ds_config.get("username", "")
    # 未显式指定库时，兜底展示该方言驱动实际连接的默认库，避免出现「默认库」这类无意义占位
    target_db = database or ds_config.get("database") or getattr(dialect, "default_database", "") or "（未指定）"
    auth_type = ds_config.get("auth_type", "sql")

    code, full_text = parse_db_exception(exc)
    lower_text = full_text.lower()

    if db_type == DB_TYPE_MYSQL:
        return _format_mysql_error(exc, host, port, user, target_db, code, lower_text)
    if db_type == DB_TYPE_POSTGRESQL:
        return _format_pg_error(exc, host, port, user, target_db, code, lower_text)
    return _format_sqlserver_error(
        exc, host, port, user, target_db, code, full_text, lower_text, auth_type
    )


def _format_mysql_error(exc, host, port, user, target_db, code, lower_text) -> str:
    """MySQL / MariaDB 连接异常中文提示"""
    if "1045" in str(code) or "access denied for user" in lower_text:
        user_hint = f"账号 [{user}] " if user else ""
        return (
            f"链接失败或者密码错误：{user_hint}登录身份验证未通过。\n"
            f"• 密码或账号核对：请检查登录密码及用户名是否正确（注意区分大小写）；\n"
            f"• 权限核对：请确认该账号允许从当前客户端主机连接（如 'user'@'%' 或 'user'@'localhost'）；\n"
            f"• 缓存刷新：必要时可执行 FLUSH PRIVILEGES 使授权变更立即生效。"
        )
    if "1049" in str(code) or "unknown database" in lower_text:
        return (
            f"链接失败或者密码错误：指定的数据库 [{target_db}] 不存在。\n"
            f"• 请检查数据库名称是否拼写正确；\n"
            f"• 如为新建目标库，请确认当前账号具备 CREATE DATABASE 权限。"
        )
    if "1044" in str(code) or "access denied for database" in lower_text:
        return (
            f"链接失败或者密码错误：当前账号无访问数据库 [{target_db}] 的权限。\n"
            f"• 请在 MySQL 中为该账号授予目标库的访问权限。"
        )
    if "2003" in str(code) or "can't connect to mysql server" in lower_text:
        return (
            f"链接失败或者密码错误：无法连接到目标服务器 [{host}:{port}]。\n"
            f"• 服务运行状态：请检查目标机器上的 MySQL 服务是否已启动；\n"
            f"• 网络与地址核对：请检查服务器 IP/主机名与端口是否正确；\n"
            f"• 防火墙规则：请确认目标服务器防火墙已放行 {port} 端口。"
        )
    if "timed out" in lower_text or "timeout" in lower_text:
        return (
            f"链接失败或者密码错误：连接目标服务器 [{host}:{port}] 超时。\n"
            f"• 网络与地址核对：请检查服务器 IP 地址是否正确、能否正常 ping 通；\n"
            f"• 防火墙规则：请确认 {port} 端口入站放行。"
        )
    detail = "\n".join(line.strip() for line in str(exc).splitlines() if line.strip())
    return f"链接失败或者密码错误：{detail or str(exc)}"


def _format_pg_error(exc, host, port, user, target_db, code, lower_text) -> str:
    """PostgreSQL 连接异常中文提示"""
    if "28p01" in lower_text or ("password authentication failed" in lower_text):
        user_hint = f"账号 [{user}] " if user else ""
        return (
            f"链接失败或者密码错误：{user_hint}密码验证失败。\n"
            f"• 密码或账号核对：请检查登录用户名与密码是否正确；\n"
            f"• 认证配置：请核对服务端 pg_hba.conf 中对应主机的认证方式是否为 md5/scram-sha-256。"
        )
    if _is_pg_database_missing(code, lower_text):
        return (
            f"链接失败或者密码错误：指定的数据库 [{target_db}] 不存在。\n"
            f"• 请检查数据库名称是否拼写正确；\n"
            f"• 默认数据库可在「数据源配置 → 默认数据库」中填写正确的库名后重试；\n"
            f"• 如为新建目标库，请确认当前账号具备 CREATEDB 权限。"
        )
    if "57p03" in lower_text or "starting up" in lower_text or "shutting down" in lower_text:
        return (
            f"链接失败或者密码错误：目标服务器 [{host}:{port}] 当前不可接受连接（服务正在启动或关闭）。\n"
            f"• 请稍后重试，或检查 PostgreSQL 服务运行状态。"
        )
    if "could not connect to server" in lower_text or "connection refused" in lower_text:
        return (
            f"链接失败或者密码错误：无法连接到目标服务器 [{host}:{port}]（连接被拒绝）。\n"
            f"• 服务运行状态：请检查 PostgreSQL 服务是否已启动；\n"
            f"• 监听配置：请确认 postgresql.conf 中 listen_addresses 已允许外部访问；\n"
            f"• 防火墙规则：请确认 {port} 端口入站放行。"
        )
    if "timed out" in lower_text or "timeout" in lower_text:
        return (
            f"链接失败或者密码错误：连接目标服务器 [{host}:{port}] 超时。\n"
            f"• 网络与地址核对：请检查服务器 IP 地址是否正确、能否正常 ping 通；\n"
            f"• 防火墙规则：请确认 {port} 端口入站放行。"
        )
    detail = "\n".join(line.strip() for line in str(exc).splitlines() if line.strip())
    return f"链接失败或者密码错误：{detail or str(exc)}"


def _format_sqlserver_error(exc, host, port, user, target_db, code, full_text, lower_text, auth_type) -> str:
    """SQL Server 连接异常中文提示"""
    # 1. 指定数据库不存在或不可访问 (SQL Server 4060)
    if code == 4060 or "4060" in lower_text or "cannot open database" in lower_text:
        return (
            f"链接失败或者密码错误：指定的数据库 [{target_db}] 不存在或当前账号无访问权限。\n"
            f"• 请检查数据库名称是否拼写正确；\n"
            f"• 请确认当前账号在目标实例上是否已被授予访问该数据库的权限。"
        )

    # 2. 密码错误 / 账号认证失败 (SQL Server 18456, ODBC 28000)
    if (
        code == 18456
        or "18456" in lower_text
        or "login failed for user" in lower_text
        or "28000" in lower_text
        or ("login failed" in lower_text and "cannot open database" not in lower_text)
    ):
        user_hint = f"账号 [{user}] " if user else ""
        return (
            f"链接失败或者密码错误：{user_hint}登录身份验证未通过。\n"
            f"• 密码或账号核对：请检查登录密码及用户名是否输入正确（注意区分英文字母大小写）；\n"
            f"• 认证模式核对：若密码无误，请确认 SQL Server 已开启“SQL Server 和 Windows 身份验证模式”（混合身份验证）；\n"
            f"• 状态与权限：请确认该账号未被禁用/锁定，且具有访问当前数据库的权限。"
        )

    # 3. Windows 认证失败
    if auth_type == "windows" and any(k in lower_text for k in ["sspi", "trusted_connection", "access denied"]):
        return (
            f"链接失败或者密码错误：Windows 身份认证未通过。\n"
            f"• 请检查当前 Windows 系统登录用户是否有权访问目标 SQL Server；\n"
            f"• 或改用“SQL Server 身份验证”并输入对应的账号密码。"
        )

    # 4. 网络/端口拒绝 (10061 Connection Refused)
    if "10061" in lower_text or "connection refused" in lower_text:
        return (
            f"链接失败或者密码错误：无法连接到目标服务器 [{host}:{port}]（连接被拒绝）。\n"
            f"• 服务运行状态：请检查目标机器上的 SQL Server 数据库服务是否已经启动；\n"
            f"• 网络协议配置：请在“SQL Server 配置管理器”中确认 TCP/IP 协议已启用，并确认监听端口为 {port}。"
        )

    # 5. 连接超时 (10060 Timed out)
    if "10060" in lower_text or "timed out" in lower_text or "timeout" in lower_text:
        return (
            f"链接失败或者密码错误：连接目标服务器 [{host}:{port}] 超时。\n"
            f"• 网络与地址核对：请检查服务器 IP 地址或主机名是否正确、能否正常 ping 通；\n"
            f"• 防火墙规则：请检查目标服务器的 Windows 防火墙是否放行了 {port} 端口的入站连接。"
        )

    # 6. 服务器不可达 / 找不到服务器 (20009 / 20002)
    if code in (20009, 20002) or any(k in lower_text for k in ["unavailable or does not exist", "adaptive server connection failed"]):
        return (
            f"链接失败或者密码错误：无法找到或连接到服务器 [{host}:{port}]。\n"
            f"• 请核对服务器 IP 地址与端口是否正确；\n"
            f"• 请确认目标 SQL Server 服务正常运行且网络可达。"
        )

    # 7. 其他异常，去除 DB-Lib / Net-Lib 冗余噪音
    cleaned = re.sub(r"DB-Lib error message \d+, severity \d+:\s*", "", full_text)
    cleaned = re.sub(r"Net-Lib error during [^:\n]+:\s*", "", cleaned)
    cleaned = re.sub(r"Adaptive Server connection failed \([^)]+\)", "", cleaned)
    cleaned = "\n".join(line.strip() for line in cleaned.splitlines() if line.strip())
    detail = cleaned or str(exc)
    return f"链接失败或者密码错误：{detail}"


class DatabaseConnection:
    """多数据库统一连接管理器（SQL Server / MySQL / PostgreSQL）"""

    def __init__(self, ds_config: Dict[str, Any], database: Optional[str] = None):
        self.ds_config = ds_config
        self.db_type = normalize_db_type((ds_config or {}).get("db_type"))
        self.dialect: BaseDialect = get_dialect(self.db_type)
        # 允许 database 为 None，自动连接该账号的默认数据库
        if database is not None:
            self.database = database
        else:
            self.database = (ds_config or {}).get("database") or None
        self._conn = None

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

    # ---------------- 连接建立 ----------------
    def connect(self):
        if self.db_type == DB_TYPE_MYSQL:
            return self._connect_mysql()
        if self.db_type == DB_TYPE_POSTGRESQL:
            return self._connect_postgres()
        return self._connect_sqlserver()

    def _connect_mysql(self):
        host = self.ds_config.get("host", "127.0.0.1")
        port = self.ds_config.get("port", self.dialect.default_port)
        username = self.ds_config.get("username", "")
        password = self.ds_config.get("password", "")
        extra = self.ds_config.get("extra_params", {}) or {}
        login_timeout = extra.get("login_timeout", 10)

        try:
            import pymysql
        except ImportError as e:
            raise ConnectionError(
                "缺少 MySQL 驱动：请先安装依赖 PyMySQL（pip install PyMySQL）。"
            ) from e

        try:
            kwargs = {
                "host": host,
                "port": int(port),
                "user": username,
                "password": password,
                "charset": "utf8mb4",
                "connect_timeout": int(login_timeout),
                "autocommit": False,
            }
            if self.database:
                kwargs["database"] = self.database
            self._conn = pymysql.connect(**kwargs)
            return self._conn
        except Exception as e:
            formatted_msg = format_connection_error(e, self.ds_config, self.database)
            raise ConnectionError(formatted_msg) from e

    def _connect_postgres(self):
        host = self.ds_config.get("host", "127.0.0.1")
        port = self.ds_config.get("port", self.dialect.default_port)
        username = self.ds_config.get("username", "")
        password = self.ds_config.get("password", "")
        extra = self.ds_config.get("extra_params", {}) or {}
        login_timeout = extra.get("login_timeout", 10)

        try:
            import psycopg2
        except ImportError as e:
            raise ConnectionError(
                "缺少 PostgreSQL 驱动：请先安装依赖 psycopg2-binary（pip install psycopg2-binary）。"
            ) from e

        try:
            kwargs = {
                "host": host,
                "port": int(port),
                "user": username,
                "password": password,
                "connect_timeout": int(login_timeout),
            }
            # 目标库不存在时，构造阶段不应直接抛错，交由上层创建库后重连
            dbname = self.database or self.dialect.default_database
            if dbname:
                kwargs["dbname"] = dbname
            self._conn = psycopg2.connect(**kwargs)
            self._conn.autocommit = False
            return self._conn
        except Exception as e:
            formatted_msg = format_connection_error(e, self.ds_config, self.database)
            raise ConnectionError(formatted_msg) from e

    def _connect_sqlserver(self):
        host = self.ds_config.get("host", "127.0.0.1")
        port = self.ds_config.get("port", self.dialect.default_port)
        auth_type = self.ds_config.get("auth_type", "sql")
        username = self.ds_config.get("username", "")
        password = self.ds_config.get("password", "")
        extra = self.ds_config.get("extra_params", {})
        login_timeout = extra.get("login_timeout", 10)
        timeout = extra.get("timeout", 60)

        # 尝试使用 pymssql
        try:
            import pymssql
            conn_kwargs = {
                "server": host,
                "port": port,
                "charset": "utf8",
                "login_timeout": login_timeout,
                "timeout": timeout,
                "as_dict": False
            }
            if self.database:
                conn_kwargs["database"] = self.database

            if auth_type == "windows":
                # Windows 身份认证
                self._conn = pymssql.connect(**conn_kwargs)
            else:
                conn_kwargs["user"] = username
                conn_kwargs["password"] = password
                self._conn = pymssql.connect(**conn_kwargs)
            return self._conn
        except ImportError:
            pass
        except Exception as e:
            # 捕获 pymssql 连接异常并向上抛出清晰的中文错误信息
            formatted_msg = format_connection_error(e, self.ds_config, self.database)
            raise ConnectionError(formatted_msg) from e

        # 如果没有 pymssql，尝试 pyodbc 备选
        try:
            import pyodbc
            driver = "{ODBC Driver 17 for SQL Server}"
            target_db = self.database or "master"
            if auth_type == "windows":
                conn_str = f"DRIVER={driver};SERVER={host},{port};DATABASE={target_db};Trusted_Connection=yes;"
            else:
                conn_str = f"DRIVER={driver};SERVER={host},{port};DATABASE={target_db};UID={username};PWD={password};"
            self._conn = pyodbc.connect(conn_str, timeout=login_timeout)
            return self._conn
        except Exception as e:
            formatted_msg = format_connection_error(e, self.ds_config, self.database)
            raise ConnectionError(formatted_msg) from e

    def close(self):
        if self._conn:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None

    # ---------------- 语句执行 ----------------
    def _prepare_params(self, sql: str, params: Optional[Tuple]) -> Tuple[str, Optional[Tuple]]:
        """PostgreSQL 驱动在带参查询时要求转义 % 号；无参时保持原样。"""
        if params and self.db_type == DB_TYPE_POSTGRESQL:
            # 避免 SQL 中字面量 % 被驱动误认为占位符
            sql = re.sub(r"%(?!s)", "%%", sql)
        return sql, params

    def query(self, sql: str, params: Optional[Tuple] = None) -> List[Dict[str, Any]]:
        """执行查询并返回字典列表

        返回值统一做编码纠偏：某些驱动会把 GBK/UTF-8 中文按 latin-1 解出
        ``Ò»°ã´¦·½`` 这类乱码，若原样透传，表名/列名/别名会一路乱到目标库。
        纠偏对正常文本是幂等的（仅当能还原出中文字符才采纳）。
        """
        if not self._conn:
            self.connect()
        cursor = self._conn.cursor()
        try:
            sql, params = self._prepare_params(sql, params)
            if params:
                cursor.execute(sql, params)
            else:
                cursor.execute(sql)

            # 处理查询结果，兼容字典模式与普通元组模式
            if hasattr(cursor, 'description') and cursor.description:
                columns = [col[0] if col[0] else f"col_{i}" for i, col in enumerate(cursor.description)]
                rows = cursor.fetchall()
                if rows and isinstance(rows[0], dict):
                    return [sanitize_row(r) for r in rows]
                else:
                    return [
                        sanitize_row(dict(zip(columns, row))) for row in rows
                    ]
            return []
        finally:
            try:
                cursor.close()
            except Exception:
                pass

    def execute(self, sql: str, params: Optional[Tuple] = None) -> int:
        """执行 DDL 或 DML"""
        if not self._conn:
            self.connect()
        cursor = self._conn.cursor()
        try:
            sql, params = self._prepare_params(sql, params)
            if params:
                cursor.execute(sql, params)
            else:
                cursor.execute(sql)
            self._conn.commit()
            return cursor.rowcount
        except Exception:
            try:
                self._conn.rollback()
            except Exception:
                pass
            raise
        finally:
            try:
                cursor.close()
            except Exception:
                pass

    # ---------------- 元信息便捷方法 ----------------
    def get_databases(self) -> List[str]:
        """获取所有在线非系统数据库列表"""
        rows = self.query(self.dialect.list_databases_sql())
        result = []
        for r in rows:
            val = r.get("name")
            if val:
                result.append(str(val))
        return result

    def get_schemas(self) -> List[str]:
        """获取当前数据库中可供选择的模式（schema）列表。

        - SQL Server / PostgreSQL：查询系统视图；
        - MySQL 等以「库」充当 schema 的数据库：直接回落默认模式（可能为空）；
        查询失败时安静降级为「默认模式」，不阻断主流程。
        """
        default = self.dialect.default_schema()
        try:
            sql = self.dialect.list_schemas_sql()
            if not sql:
                return [default] if default else []
            rows = self.query(sql)
            result: List[str] = []
            for r in rows:
                val = r.get("schema_name") or r.get("name")
                if val:
                    result.append(str(val))
            return result or ([default] if default else [])
        except Exception:
            return [default] if default else []

    def get_version(self) -> str:
        """获取数据库版本信息"""
        rows = self.query(self.dialect.version_sql())
        if rows:
            val = rows[0].get("ver") or ""
            return str(val).split("\n")[0]
        return f"Unknown {self.dialect.display_name}"

    @property
    def quote(self):
        return self.dialect.quote

    def quote_full(self, schema: Optional[str], name: str) -> str:
        return self.dialect.quote_full(schema, name)


# 兼容旧调用点：SQL Server 时代的历史类名
MSSQLConnection = DatabaseConnection


def test_sql_connection(ds_config: Dict[str, Any]) -> Tuple[bool, str]:
    """测试数据库连通性"""
    test_db = ds_config.get("database") or None
    try:
        with DatabaseConnection(ds_config, database=test_db) as conn:
            ver = conn.get_version()
            return True, f"连接成功！\n版本：{ver}"
    except Exception as e:
        err_msg = str(e)
        if not err_msg.startswith("链接失败或者密码错误"):
            err_msg = format_connection_error(e, ds_config, test_db)
        return False, err_msg


test_sql_connection.__test__ = False
