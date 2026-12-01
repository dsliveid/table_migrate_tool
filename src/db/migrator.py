import time
import traceback
from typing import List, Dict, Any, Optional, Callable
from dataclasses import dataclass
from .connection import (
    DatabaseConnection,
    is_database_already_exists_error,
    is_database_missing_error,
)
from .dialects import (
    DB_TYPE_MYSQL,
    DB_TYPE_POSTGRESQL,
    BaseDialect,
    get_dialect,
    normalize_db_type,
)
from .metadata import DatabaseMetadataExtractor, TableMetadata, ViewMetadata
from .textcodec import normalize_cell
from .generator import DDLGenerator


_TEXT_TYPE_HINTS = (
    "char", "text", "clob", "string", "varchar", "nvarchar", "nchar", "ntext",
    "enum", "set", "uuid", "json", "xml", "citext", "name",
)


def _is_text_column(col: Any) -> bool:
    """判断某列是否属于「文本类」列（决定 bytes 是否应尝试解码为字符串）。"""
    data_type = str(getattr(col, "data_type", "") or "").lower()
    if not data_type:
        return False
    # 显式排除二进制类
    if data_type in ("binary", "varbinary", "blob", "bytea", "image", "bit", "boolean"):
        return False
    return any(hint in data_type for hint in _TEXT_TYPE_HINTS)


@dataclass
class MigrationTaskConfig:
    source_ds: Dict[str, Any]
    target_ds: Dict[str, Any]
    source_db: str
    target_db: str
    strategy: str  # 'diff', 'recreate', 'truncate', 'skip'
    objects: List[Dict[str, Any]]  # [{"schema": "dbo", "name": "Users", "type": "TABLE", "migrate_data": True, "column_mappings": {...}}]
    #: 用户在界面上选定的来源模式（None 表示沿用对象自带 schema / 方言默认）
    source_schema: Optional[str] = None
    #: 用户在界面上选定的目标模式（None 表示沿用源对象 schema / 方言默认）
    target_schema: Optional[str] = None


class MigrationProgressSignal:
    """迁移事件与进度回调接口，供 GUI 线程订阅"""
    def __init__(self):
        self.log_callback: Optional[Callable[[str, str], None]] = None  # level, msg
        self.progress_callback: Optional[Callable[[int, int, str], None]] = None  # current, total, text
        self.finished_callback: Optional[Callable[[bool, Dict[str, Any]], None]] = None  # success, summary

    def log(self, level: str, msg: str):
        if self.log_callback:
            self.log_callback(level, msg)
        else:
            print(f"[{level}] {msg}")

    def progress(self, current: int, total: int, text: str):
        if self.progress_callback:
            self.progress_callback(current, total, text)

    def finish(self, success: bool, summary: Dict[str, Any]):
        if self.finished_callback:
            self.finished_callback(success, summary)


class MigrationEngine:
    """核心数据库迁移执行引擎"""

    def __init__(self, config: MigrationTaskConfig, signals: Optional[MigrationProgressSignal] = None):
        self.config = config
        self.signals = signals or MigrationProgressSignal()
        self.is_cancelled = False
        self.source_db_type = normalize_db_type((config.source_ds or {}).get("db_type"))
        self.target_db_type = normalize_db_type((config.target_ds or {}).get("db_type"))
        self.source_dialect = get_dialect(self.source_db_type)
        self.target_dialect = get_dialect(self.target_db_type)
        self.is_cross_db = self.source_db_type != self.target_db_type
        # 界面上选定的模式（None / 空串表示沿用对象自带 schema 与方言默认值）
        source_schema = getattr(config, "source_schema", None)
        target_schema = getattr(config, "target_schema", None)
        self.source_schema = (source_schema or "").strip() or None
        self.target_schema = (target_schema or "").strip() or None

    def cancel(self):
        self.is_cancelled = True
        self.signals.log("WARN", "收到取消信号，正在准备安全停止...")

    def execute(self) -> Dict[str, Any]:
        start_time = time.time()
        summary = {
            "success": True,
            "total_objects": len(self.config.objects),
            "tables_processed": 0,
            "views_processed": 0,
            "success_count": 0,
            "failed_count": 0,
            "skipped_count": 0,
            "total_rows_copied": 0,
            "errors": [],
            "elapsed_seconds": 0
        }

        self.signals.log("INFO", f"=== 迁移任务启动 ===")
        self.signals.log("INFO", f"来源: {self.config.source_ds.get('name')} [{self.config.source_db}] ({self.source_dialect.display_name})")
        self.signals.log("INFO", f"目标: {self.config.target_ds.get('name')} [{self.config.target_db}] ({self.target_dialect.display_name})")
        if self.is_cross_db:
            self.signals.log("INFO", f"检测到跨数据库类型迁移，将自动进行字段类型对照转换。")
        self.signals.log("INFO", f"冲突处理策略: {self.config.strategy}")
        if self.source_schema or self.target_schema:
            self.signals.log(
                "INFO",
                f"模式映射: 来源 [{self.source_schema or '(对象自带)'}] → 目标 [{self.target_schema or '(沿用源模式)'}]"
            )
        self.signals.log("INFO", f"待迁移对象总计: {len(self.config.objects)} 项")

        source_conn = DatabaseConnection(self.config.source_ds, database=self.config.source_db)
        target_conn = DatabaseConnection(self.config.target_ds, database=self.config.target_db)

        try:
            source_conn.connect()
            # 确保目标数据库存在，若不存在则尝试在维护库下创建
            self._ensure_target_database_exists()
            target_conn.connect()
            # 确保目标模式（schema）存在（PostgreSQL / SQL Server 支持多模式）
            self._ensure_target_schema_exists(target_conn)

            src_extractor = DatabaseMetadataExtractor(source_conn)
            tgt_extractor = DatabaseMetadataExtractor(target_conn)
            self._src_extractor = src_extractor

            # 分离表和视图（表优先迁移，视图最后迁移）
            tables = [obj for obj in self.config.objects if obj.get("type", "TABLE") == "TABLE"]
            views = [obj for obj in self.config.objects if obj.get("type") == "VIEW"]

            total_items = len(tables) + len(views)
            current_item = 0

            # 1. 执行表迁移
            for item in tables:
                if self.is_cancelled:
                    self.signals.log("WARN", "迁移任务已由用户取消。")
                    summary["success"] = False
                    break

                current_item += 1
                schema = item.get("schema", "")
                name = item["name"]
                migrate_data = bool(item.get("migrate_data", False))
                self.signals.progress(current_item, total_items, f"正在迁移表 {schema}.{name}...")

                try:
                    rows_copied = self._migrate_single_table(
                        src_extractor, tgt_extractor, source_conn, target_conn,
                        schema, name, migrate_data, object_config=item
                    )
                    summary["tables_processed"] += 1
                    summary["success_count"] += 1
                    summary["total_rows_copied"] += rows_copied
                except Exception as e:
                    summary["tables_processed"] += 1
                    summary["failed_count"] += 1
                    err_msg = f"表 [{schema}].[{name}] 迁移失败: {e}"
                    summary["errors"].append(err_msg)
                    self.signals.log("ERROR", err_msg)
                    self.signals.log("DEBUG", traceback.format_exc())

            # 2. 执行视图迁移（多轮重试机制，解决视图间相互依赖问题）
            if views and not self.is_cancelled:
                self.signals.log("INFO", f"开始迁移视图（共 {len(views)} 个，强制仅结构迁移）...")
                failed_views = list(views)
                max_retries = 3

                for retry in range(max_retries):
                    if not failed_views or self.is_cancelled:
                        break
                    
                    self.signals.log("INFO", f"执行视图迁移轮次 {retry + 1}/{max_retries}，待处理 {len(failed_views)} 个视图...")
                    still_failed = []
                    
                    for v_item in failed_views:
                        if self.is_cancelled:
                            break
                        v_schema = v_item.get("schema", "")
                        v_name = v_item["name"]
                        v_custom_sql = v_item.get("custom_sql")
                        try:
                            self._migrate_single_view(src_extractor, target_conn, v_schema, v_name, v_custom_sql)
                            summary["views_processed"] += 1
                            summary["success_count"] += 1
                        except Exception as e:
                            if retry == max_retries - 1:
                                summary["views_processed"] += 1
                                summary["failed_count"] += 1
                                tag = "(使用自定义SQL) " if (v_custom_sql and v_custom_sql.strip()) else ""
                                err_msg = f"视图 [{v_schema}].[{v_name}] {tag}迁移失败: {e}"
                                summary["errors"].append(err_msg)
                                self.signals.log("ERROR", err_msg)
                            else:
                                still_failed.append(v_item)
                                
                    failed_views = still_failed

        except Exception as e:
            summary["success"] = False
            summary["errors"].append(f"全局执行异常: {str(e)}")
            self.signals.log("ERROR", f"全局执行异常: {str(e)}")
            self.signals.log("DEBUG", traceback.format_exc())
        finally:
            source_conn.close()
            target_conn.close()

        summary["elapsed_seconds"] = round(time.time() - start_time, 2)
        self.signals.log("INFO", f"=== 迁移完成 ===")
        self.signals.log("INFO", f"成功: {summary['success_count']}，失败: {summary['failed_count']}，总行数: {summary['total_rows_copied']}，耗时: {summary['elapsed_seconds']} 秒")
        self.signals.finish(summary["success"], summary)
        return summary

    def _ensure_target_database_exists(self):
        """检查目标库是否存在，不存在则创建（按目标方言切换维护库）。

        设计要点（修复 PG 迁移时误报 WARN 的问题）：
        1. **优先直连目标库探测**：目标库已存在时直接返回，完全不触碰维护库，
           避免「实例上没有 postgres 库 / 该账号无权连系统库」这类环境差异
           产生无意义的警告（旧实现无条件先连维护库，每次迁移都会误报）。
        2. 仅当直连失败且错误确为「数据库不存在」时，才切到维护库建库。
        3. 维护库按 `[maintenance_database] + maintenance_fallbacks` 候选链逐个尝试；
           全部不可用则安静降级为 DEBUG，把最终结果交给后续 target_conn.connect()
           抛出的真实错误（那里会输出清晰的建库指引）。
        """
        target_db = self.config.target_db
        if not target_db:
            return

        # 1. 直连目标库探测：已存在则无需任何建库动作
        try:
            probe = DatabaseConnection(self.config.target_ds, database=target_db)
            with probe:
                self.signals.log("DEBUG", f"目标数据库 [{target_db}] 已存在，跳过建库检查。")
                return
        except Exception as direct_err:
            if not is_database_missing_error(direct_err):
                # 非「库不存在」类错误（网络/密码/权限等）不在此处处理，
                # 交由后续 target_conn.connect() 抛出完整清晰的错误提示
                self.signals.log("DEBUG", f"目标库探测未完成，交由正式连接处理: {direct_err}")
                return
            self.signals.log("INFO", f"目标端不存在数据库 [{target_db}]，尝试自动创建...")

        # 2. 切换到维护库执行建库
        dialect = self.target_dialect
        candidates = []
        if dialect.maintenance_database:
            candidates.append(dialect.maintenance_database)
        for fb in getattr(dialect, "maintenance_fallbacks", ()) or ():
            if fb and fb not in candidates:
                candidates.append(fb)

        create_sql = dialect.create_database_sql(target_db)
        last_err = None
        for db_name in (candidates or [None]):
            try:
                probe_conn = DatabaseConnection(self.config.target_ds, database=db_name)
            except Exception as e:
                last_err = e
                continue
            try:
                with probe_conn:
                    # 部分库（如 MySQL）创建库时不能处于事务中，用 autocommit 方式执行
                    try:
                        probe_conn._conn.autocommit = True
                    except Exception:
                        pass
                    probe_conn.execute(create_sql)
                self.signals.log("INFO", f"目标端数据库 [{target_db}] 创建成功。")
                return
            except Exception as e:
                if is_database_already_exists_error(e):
                    self.signals.log("DEBUG", f"目标端数据库 [{target_db}] 已存在，无需创建。")
                    return
                last_err = e
                self.signals.log("DEBUG", f"经维护库 [{db_name or '(默认)'}] 建库失败: {e}")

        # 3. 建库未成功：安静降级，把结论交给正式连接的错误提示
        self.signals.log(
            "DEBUG",
            f"未能自动创建目标库 [{target_db}]（可能无需创建或权限不足），交由正式连接处理: {last_err}"
        )

    def _resolve_target_schema(self, source_schema: Optional[str] = None) -> Optional[str]:
        """解析某个对象在目标端应落入的模式名。

        - 用户显式选定目标模式时以其为准；
        - 否则沿用对象自身的来源模式（默认 dbo）；
        - MySQL 以库充当模式，返回 None（不带前缀）。
        """
        dialect = self.target_dialect
        if dialect.key == DB_TYPE_MYSQL:
            return None
        if self.target_schema:
            return dialect.normalize_schema(self.target_schema) or self.target_schema
        schema = (source_schema or "").strip() or None
        if dialect.key == DB_TYPE_POSTGRESQL:
            if not schema or schema.lower() in ("dbo", "public"):
                return "public"
            return schema
        return schema or dialect.default_schema() or None

    def _ensure_target_schema_exists(self, target_conn: DatabaseConnection):
        """确保目标端模式存在：不存在时自动创建（PG 支持 CREATE SCHEMA IF NOT EXISTS）。"""
        schema = self._resolve_target_schema(self.source_schema)
        if not schema:
            return
        dialect = self.target_dialect
        if not getattr(dialect, "supports_schema", True):
            return
        try:
            exists = schema in [s for s in target_conn.get_schemas()]
        except Exception:
            exists = True  # 探测失败不阻断，交由后续建表报错暴露
        if exists:
            return
        if dialect.key == DB_TYPE_SQLSERVER:
            # SQL Server 不提供 IF NOT EXISTS 语法糖，按需先查后建
            try:
                target_conn.execute(f"IF NOT EXISTS (SELECT 1 FROM sys.schemas WHERE name = '{schema}') "
                                    f"EXEC('CREATE SCHEMA {dialect.quote(schema)}');")
                self.signals.log("INFO", f"目标端模式 [{schema}] 已自动创建。")
            except Exception as e:
                self.signals.log("WARN", f"自动创建目标模式 [{schema}] 失败，将沿用默认模式: {e}")
        else:
            try:
                target_conn.execute(f"CREATE SCHEMA IF NOT EXISTS {dialect.quote(schema)};")
                self.signals.log("INFO", f"目标端模式 [{schema}] 已自动创建。")
            except Exception as e:
                self.signals.log("WARN", f"自动创建目标模式 [{schema}] 失败: {e}")

    def _table_exists(self, conn: DatabaseConnection, schema: str, name: str) -> bool:
        # 优先使用连接自身的方言；若传入的是替身对象则回落到引擎目标方言
        dialect = getattr(conn, "dialect", None)
        if not isinstance(dialect, BaseDialect):
            dialect = self.target_dialect
        sql = dialect.table_exists_sql()
        schema_for_check = schema
        if self.target_db_type == DB_TYPE_MYSQL:
            # MySQL 中 table_schema 即数据库名
            schema_for_check = self.config.target_db
        elif self.target_db_type == DB_TYPE_POSTGRESQL:
            schema_for_check = schema or "public"
        try:
            rows = conn.query(sql, (schema_for_check, name))
        except Exception:
            return False
        return len(rows) > 0

    def _migrate_single_table(
        self,
        src_extractor: DatabaseMetadataExtractor,
        tgt_extractor: DatabaseMetadataExtractor,
        src_conn: DatabaseConnection,
        tgt_conn: DatabaseConnection,
        schema: str,
        name: str,
        migrate_data: bool,
        object_config: Optional[Dict[str, Any]] = None,
    ) -> int:
        """迁移单表结构与数据，返回迁移的数据行数"""
        src_table = src_extractor.extract_table(schema, name)
        # 应用【表结构对照】结果：把用户确认的目标类型写入列覆盖
        self._apply_column_mappings(src_table, object_config)
        # 目标端实际模式（用户在界面显式选择的目标模式优先）
        tgt_schema = self._resolve_target_schema(schema)
        tgt_lookup_schema = tgt_schema or schema
        if self.target_db_type == DB_TYPE_MYSQL:
            # MySQL 中 schema 即目标数据库名
            tgt_lookup_schema = self.config.target_db
        exists_on_target = self._table_exists(tgt_conn, tgt_schema or schema, name)
        table_recreated = False
        if self.target_schema and (tgt_schema or "").lower() != (schema or "").lower():
            self.signals.log(
                "INFO", f"表 [{schema}].[{name}] 将迁移到目标模式 [{tgt_schema}]。"
            )

        if exists_on_target:
            if self.config.strategy == "skip":
                self.signals.log("INFO", f"表 {src_table.full_name} 在目标库已存在，跳过结构更新。")
            elif self.config.strategy == "recreate":
                self.signals.log("WARN", f"表 {src_table.full_name} 已存在，执行【先删后建兜底】...")
                fks = tgt_extractor.get_table_foreign_keys_referencing(tgt_schema or schema, name)
                drop_stmts = DDLGenerator.generate_drop_table(
                    tgt_schema or schema, name, fks, target_db_type=self.target_db_type
                )
                for sql in drop_stmts:
                    tgt_conn.execute(sql)

                # 全新创建
                create_stmts = DDLGenerator.generate_create_table(
                    src_table, target_db_type=self.target_db_type,
                    target_schema=tgt_schema,
                )
                for sql in create_stmts:
                    tgt_conn.execute(sql)
                table_recreated = True
                self.signals.log("INFO", f"表 {src_table.full_name} 先删后建完成。")
            elif self.config.strategy == "truncate":
                # 【数据先删后增】：保留目标表现有结构，仅清空数据后重新写入源数据
                if not migrate_data:
                    self.signals.log(
                        "INFO",
                        f"表 {src_table.full_name} 在目标库已存在，当前为【仅迁移结构】模式，"
                        f"【数据先删后增】策略下目标表结构保持不变。",
                    )
                    return 0
                self.signals.log(
                    "WARN",
                    f"表 {src_table.full_name} 已存在，执行【数据先删后增】策略："
                    f"保留目标表结构与索引，清空现有数据后重新写入源表数据。",
                )
                tgt_table = tgt_extractor.extract_table(tgt_schema or schema, name)
                shared_columns = self._resolve_shared_columns(src_table, tgt_table)
                if not shared_columns:
                    raise RuntimeError(
                        f"目标表 {src_table.full_name} 与源表没有同名可写入的列，"
                        f"无法执行【数据先删后增】，请改用【智能增量对比更新】或【先删后建】策略。"
                    )
                return self._copy_table_data(
                    src_conn, tgt_conn, src_table, False, tgt_schema or schema, name,
                    columns=shared_columns, force_clear=True,
                )
            elif self.config.strategy == "diff":
                tgt_table = tgt_extractor.extract_table(tgt_schema or schema, name)

                # 检查主键是否被调整
                if DDLGenerator.is_pk_changed(src_table, tgt_table):
                    self.signals.log("WARN", f"表 {src_table.full_name} 检测到主键变动，自动触发【先删后建兜底方案】...")
                    fks = tgt_extractor.get_table_foreign_keys_referencing(tgt_schema or schema, name)
                    drop_stmts = DDLGenerator.generate_drop_table(
                        tgt_schema or schema, name, fks, target_db_type=self.target_db_type
                    )
                    for sql in drop_stmts:
                        tgt_conn.execute(sql)
                    create_stmts = DDLGenerator.generate_create_table(
                        src_table, target_db_type=self.target_db_type,
                        target_schema=tgt_schema,
                    )
                    for sql in create_stmts:
                        tgt_conn.execute(sql)
                    table_recreated = True
                    self.signals.log("INFO", f"表 {src_table.full_name} 重构完成。")
                else:
                    # 增量差异 ALTER
                    diff_stmts = DDLGenerator.generate_diff_statements(
                        src_table, tgt_table, target_db_type=self.target_db_type,
                        target_schema=tgt_schema,
                    )
                    if diff_stmts:
                        self.signals.log("INFO", f"表 {src_table.full_name} 发现结构差异，执行 {len(diff_stmts)} 条增量更新语句...")
                        for sql in diff_stmts:
                            tgt_conn.execute(sql)
                        self.signals.log("INFO", f"表 {src_table.full_name} 增量同步完成。")
                    else:
                        self.signals.log("INFO", f"表 {src_table.full_name} 结构无变动。")
        else:
            # 目标库不存在，直接全新建表
            self.signals.log("INFO", f"目标表 {src_table.full_name} 不存在，全新创建...")
            create_stmts = DDLGenerator.generate_create_table(
                src_table, target_db_type=self.target_db_type,
                target_schema=tgt_schema,
            )
            for sql in create_stmts:
                tgt_conn.execute(sql)
            self.signals.log("INFO", f"表 {src_table.full_name} 创建成功。")

        # 数据迁移逻辑
        rows_copied = 0
        if migrate_data:
            rows_copied = self._copy_table_data(
                src_conn, tgt_conn, src_table, table_recreated, tgt_schema or schema, name
            )

        return rows_copied

    def _apply_column_mappings(
        self,
        src_table: TableMetadata,
        object_config: Optional[Dict[str, Any]],
    ):
        """把表结构对照中用户确认的目标类型应用到列上（override_type）。"""
        if not object_config:
            return
        mappings = object_config.get("column_mappings") or {}
        if not isinstance(mappings, dict) or not mappings:
            return
        applied = 0
        for col in src_table.columns:
            key = col.name.lower()
            target_type = mappings.get(key) or mappings.get(col.name)
            if target_type:
                col.override_type = target_type
                applied += 1
        if applied:
            self.signals.log(
                "INFO", f"表 {src_table.full_name} 已应用 {applied} 项自定义字段类型对照。"
            )

    def _resolve_shared_columns(
        self, src_table: TableMetadata, tgt_table: TableMetadata
    ) -> List[str]:
        """求源表与目标表的同名可写入列（保持源表列顺序，忽略计算列）。"""
        tgt_names = {
            col.name.lower() for col in tgt_table.columns
            if not getattr(col, "is_computed", False)
        }
        shared = [
            col.name for col in src_table.columns
            if not getattr(col, "is_computed", False)
            and col.name.lower() in tgt_names
        ]
        if len(shared) < len(src_table.columns):
            missing = [
                col.name for col in src_table.columns
                if col.name.lower() not in tgt_names
            ]
            if missing:
                self.signals.log(
                    "WARN",
                    f"表 {src_table.full_name} 有 {len(missing)} 个列在目标表中不存在，"
                    f"本次数据写入将忽略: {', '.join(missing)}",
                )
        return shared

    def _copy_table_data(
        self,
        src_conn: DatabaseConnection,
        tgt_conn: DatabaseConnection,
        table: TableMetadata,
        table_was_recreated: bool,
        schema: str = "",
        name: str = "",
        columns: Optional[List[str]] = None,
        force_clear: bool = False,
    ) -> int:
        """高效批量迁移单表数据（支持跨数据库类型）

        columns: 指定实际写入的列（缺省取源表全部列）
        force_clear: 强制清空目标表数据（用于【数据先删后增】策略）
        """
        col_names = list(columns) if columns else [col.name for col in table.columns]
        if not col_names:
            return 0

        # 文本列判定：仅对这些列做「bytes → 文本」的兜底解码，二进制列原样透传
        text_cols = {
            col.name for col in table.columns
            if _is_text_column(col)
        }
        # 列名来源于源表，需尊重源表中该列的自增属性
        source_col_map = {col.name: col for col in table.columns}
        has_identity = any(
            getattr(source_col_map.get(c), "is_identity", False) for c in col_names
        )

        tgt_dialect = self.target_dialect
        src_dialect = self.source_dialect
        tgt_full = tgt_dialect.quote_full(schema or None, name or table.name)
        src_full = src_dialect.quote_full(table.schema or None, table.name)

        cols_str = ", ".join([tgt_dialect.quote(c) for c in col_names])
        placeholders = ", ".join(["%s"] * len(col_names))
        insert_sql = f"INSERT INTO {tgt_full} ({cols_str}) VALUES ({placeholders})"
        select_cols = ", ".join([src_dialect.quote(c) for c in col_names])
        select_sql = f"SELECT {select_cols} FROM {src_full}"

        # 若未重建且目标表已有数据，可以先清空目标表以保证幂等
        if force_clear or not table_was_recreated:
            cleared = False
            try:
                tgt_conn.execute(tgt_dialect.truncate_table_sql(tgt_full))
                cleared = True
            except Exception:
                # MySQL 的 TRUNCATE 对含外键引用的表可能失败，降级为 DELETE
                try:
                    tgt_conn.execute(f"DELETE FROM {tgt_full};")
                    cleared = True
                except Exception as exc:
                    if force_clear:
                        raise RuntimeError(
                            f"目标表 {tgt_full} 数据清空失败，【数据先删后增】策略已中止: {exc}"
                        ) from exc
            if cleared and force_clear:
                self.signals.log("INFO", f"目标表 {tgt_full} 现有数据已清空，准备重新写入源表数据。")

        # 开启自增列显式插入（仅 SQL Server 需要）
        identity_on = None
        identity_off = None
        if has_identity and tgt_dialect.supports_identity_insert():
            identity_on = tgt_dialect.identity_insert_on_sql(tgt_full, col_names)
            identity_off = tgt_dialect.identity_insert_off_sql(tgt_full, col_names)
            if identity_on:
                tgt_conn.execute(identity_on)

        total_rows = 0
        batch_size = 2000
        try:
            # 获取原始 cursor 流式读取
            src_cursor = src_conn._conn.cursor()
            tgt_cursor = tgt_conn._conn.cursor()
            try:
                src_cursor.execute(select_sql)
                while True:
                    if self.is_cancelled:
                        break
                    rows = src_cursor.fetchmany(batch_size)
                    if not rows:
                        break

                    # 将 row 字典转换为按字段顺序的值元组（并做编码纠偏，杜绝乱码入库）
                    val_tuples = []
                    for r in rows:
                        if isinstance(r, dict):
                            val_tuples.append(tuple(
                                normalize_cell(r[c], c in text_cols) for c in col_names
                            ))
                        else:
                            val_tuples.append(tuple(
                                normalize_cell(v, col in text_cols)
                                for v, col in zip(r, col_names)
                            ))

                    tgt_cursor.executemany(insert_sql, val_tuples)
                    tgt_conn._conn.commit()
                    total_rows += len(rows)
            finally:
                try:
                    src_cursor.close()
                except Exception:
                    pass
                try:
                    tgt_cursor.close()
                except Exception:
                    pass

            self.signals.log("INFO", f"表 {tgt_full} 数据迁移完成，共写入 {total_rows} 行。")
        finally:
            if identity_off:
                try:
                    tgt_conn.execute(identity_off)
                except Exception:
                    pass

        return total_rows

    def _migrate_single_view(
        self,
        src_extractor: DatabaseMetadataExtractor,
        tgt_conn: DatabaseConnection,
        schema: str,
        name: str,
        custom_sql: Optional[str] = None
    ):
        """迁移单视图（强制仅结构，支持自定义 SQL 覆盖）"""
        if custom_sql and custom_sql.strip():
            desc = None
            try:
                view = src_extractor.extract_view(schema, name)
                desc = view.description
            except Exception:
                pass
            stmts = DDLGenerator.generate_create_view_from_sql(
                schema, name, custom_sql.strip(), description=desc,
                target_db_type=self.target_db_type,
            )
            self.signals.log("INFO", f"正在使用自定义 SQL 创建视图 [{schema}].[{name}]...")
            for sql in stmts:
                tgt_conn.execute(sql)
            self.signals.log("INFO", f"视图 [{schema}].[{name}] (使用自定义SQL) 迁移成功。")
        else:
            view = src_extractor.extract_view(schema, name)
            stmts = DDLGenerator.generate_create_view(
                view, target_db_type=self.target_db_type
            )
            for sql in stmts:
                tgt_conn.execute(sql)
            self.signals.log("INFO", f"视图 [{schema}].[{name}] 迁移成功。")

