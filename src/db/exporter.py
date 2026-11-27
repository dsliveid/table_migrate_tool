import os
import time
import shutil
import tempfile
import zipfile
import traceback
from datetime import datetime, date, time as dt_time
from decimal import Decimal
from uuid import UUID
from typing import List, Dict, Any, Optional, Callable
from dataclasses import dataclass, field

from .connection import DatabaseConnection, MSSQLConnection  # MSSQLConnection 为向后兼容别名
from .dialects import (
    DB_TYPE_MYSQL,
    DB_TYPE_POSTGRESQL,
    DB_TYPE_SQLSERVER,
    get_dialect,
    normalize_db_type,
)
from .metadata import DatabaseMetadataExtractor, TableMetadata, ViewMetadata
from .generator import DDLGenerator


@dataclass
class ExportTaskConfig:
    source_ds: Dict[str, Any]
    source_db: str
    objects: List[Dict[str, Any]]
    output_path: str
    export_mode: str = "single_sql"  # "single_sql" or "zip"
    batch_size: int = 1000
    include_drop: bool = True
    include_skip: bool = False
    include_comments: bool = True
    include_indexes: bool = True


class ExportProgressSignal:
    """导出进度与日志信号回调"""

    def __init__(self):
        self.log_callback: Optional[Callable[[str, str], None]] = None
        self.progress_callback: Optional[Callable[[int, int, str], None]] = None
        self.finished_callback: Optional[Callable[[bool, Dict[str, Any]], None]] = None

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


def format_sql_literal(val: Any) -> str:
    """将 Python 对象安全转换为符合 T-SQL 规范的字面量表示"""
    if val is None:
        return "NULL"
    if isinstance(val, bool):
        return "1" if val else "0"
    if isinstance(val, (int, float)):
        return str(val)
    if isinstance(val, Decimal):
        return str(val)
    if isinstance(val, str):
        escaped = val.replace("'", "''")
        return f"N'{escaped}'"
    if isinstance(val, (bytes, bytearray)):
        return "0x" + val.hex()
    if isinstance(val, datetime):
        # 兼容毫秒显示
        return f"'{val.strftime('%Y-%m-%d %H:%M:%S.%f')[:-3]}'"
    if isinstance(val, date):
        return f"'{val.strftime('%Y-%m-%d')}'"
    if isinstance(val, dt_time):
        return f"'{val.strftime('%H:%M:%S.%f')[:-3]}'"
    if isinstance(val, UUID):
        return f"'{val}'"
    escaped = str(val).replace("'", "''")
    return f"N'{escaped}'"


class ExportEngine:
    """数据库对象与数据导出引擎"""

    def __init__(self, config: ExportTaskConfig, signals: Optional[ExportProgressSignal] = None):
        self.config = config
        self.signals = signals or ExportProgressSignal()
        self.is_cancelled = False
        self.source_db_type = normalize_db_type((config.source_ds or {}).get("db_type"))
        self.source_dialect = get_dialect(self.source_db_type)

    def cancel(self):
        self.is_cancelled = True
        self.signals.log("WARN", "收到取消请求，正在安全停止导出任务...")

    def execute(self) -> Dict[str, Any]:
        start_time = time.time()
        summary = {
            "success": True,
            "total_objects": len(self.config.objects),
            "tables_processed": 0,
            "views_processed": 0,
            "success_count": 0,
            "failed_count": 0,
            "total_rows_exported": 0,
            "errors": [],
            "elapsed_seconds": 0,
            "output_file": self.config.output_path,
            "file_size_bytes": 0
        }

        self.signals.log("INFO", "=== 导出任务启动 ===")
        self.signals.log("INFO", f"数据源: {self.config.source_ds.get('name')} [{self.config.source_db}] ({self.source_dialect.display_name})")
        self.signals.log("INFO", f"导出模式: {'单 SQL 文件' if self.config.export_mode == 'single_sql' else '多表独立脚本打包 ZIP'}")
        self.signals.log("INFO", f"目标输出路径: {self.config.output_path}")
        self.signals.log("INFO", f"待导出对象: {len(self.config.objects)} 项")

        # 确保输出目录存在
        out_dir = os.path.dirname(os.path.abspath(self.config.output_path))
        if out_dir and not os.path.exists(out_dir):
            os.makedirs(out_dir, exist_ok=True)

        source_conn = DatabaseConnection(self.config.source_ds, database=self.config.source_db)

        try:
            source_conn.connect()
            src_extractor = DatabaseMetadataExtractor(source_conn)

            tables = [obj for obj in self.config.objects if obj.get("type", "TABLE") == "TABLE"]
            views = [obj for obj in self.config.objects if obj.get("type") == "VIEW"]
            total_items = len(tables) + len(views)

            if self.config.export_mode == "zip":
                self._execute_zip_export(src_extractor, source_conn, tables, views, total_items, summary)
            else:
                self._execute_single_sql_export(src_extractor, source_conn, tables, views, total_items, summary)

            if os.path.exists(self.config.output_path):
                summary["file_size_bytes"] = os.path.getsize(self.config.output_path)

        except Exception as e:
            summary["success"] = False
            err_msg = f"导出过程出现严重异常: {e}"
            summary["errors"].append(err_msg)
            self.signals.log("ERROR", err_msg)
            self.signals.log("DEBUG", traceback.format_exc())
        finally:
            try:
                source_conn.close()
            except Exception:
                pass

        elapsed = round(time.time() - start_time, 2)
        summary["elapsed_seconds"] = elapsed

        if self.is_cancelled:
            summary["success"] = False
            self.signals.log("WARN", f"导出任务已被取消，耗时 {elapsed} 秒。")
        elif summary["success"] and summary["failed_count"] == 0:
            size_mb = summary["file_size_bytes"] / (1024 * 1024)
            self.signals.log("INFO", f"=== 导出圆满完成！耗时: {elapsed} 秒, 生成大小: {size_mb:.2f} MB ===")
        else:
            self.signals.log("WARN", f"=== 导出完成但存在失败项 (失败 {summary['failed_count']} 项) ===")

        self.signals.finish(summary["success"], summary)
        return summary

    def _build_use_statement(self, db_name: str) -> str:
        """按源方言生成切换数据库的语句（PG 无 USE 概念，返回空串）。"""
        if self.source_db_type == DB_TYPE_POSTGRESQL:
            return ""
        if self.source_db_type == DB_TYPE_MYSQL:
            return f"USE `{db_name}`;"
        return f"USE [{db_name}];\nGO"

    def _go(self) -> str:
        """批处理分隔符：仅 SQL Server 使用 GO。"""
        return "GO" if self.source_db_type == DB_TYPE_SQLSERVER else ""

    @staticmethod
    def _extract_index_name(index_stmt: str) -> str:
        """从 CREATE INDEX 语句中提取索引名（去掉标识符引号）。"""
        import re
        m = re.search(r"INDEX\s+(.+?)\s+ON\s", index_stmt, re.IGNORECASE | re.DOTALL)
        if not m:
            return ""
        raw = m.group(1).strip()
        return raw.strip("[]\"`")

    @staticmethod
    def _build_extended_property_guard(
        stmt: str, full_name: str, schema: str, table: str
    ) -> Optional[str]:
        """为 sp_addextendedproperty 生成 IF NOT EXISTS 存在性判断前缀。"""
        import re
        # 判断是表级还是列级注释
        col_match = re.search(r"@level2name\s*=\s*N?'([^']*)'", stmt, re.IGNORECASE)
        if col_match:
            col = col_match.group(1)
            return (
                "IF NOT EXISTS (SELECT 1 FROM sys.fn_listextendedproperty("
                f"N'MS_Description', N'SCHEMA', N'{schema}', N'TABLE', N'{table}', "
                f"N'COLUMN', N'{col}'))\n"
            )
        return (
            "IF NOT EXISTS (SELECT 1 FROM sys.fn_listextendedproperty("
            f"N'MS_Description', N'SCHEMA', N'{schema}', N'TABLE', N'{table}', NULL, NULL))\n"
        )

    # ---------------- 单 SQL 文件导出 ----------------
    def _execute_single_sql_export(
        self,
        extractor: DatabaseMetadataExtractor,
        conn: MSSQLConnection,
        tables: List[Dict[str, Any]],
        views: List[Dict[str, Any]],
        total_items: int,
        summary: Dict[str, Any]
    ):
        target_path = self.config.output_path
        current_item = 0

        with open(target_path, "w", encoding="utf-8-sig") as f:
            # 写入全局头部注释
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            dialect_name = self.source_dialect.display_name
            f.write(f"-- ========================================================\n")
            f.write(f"-- {dialect_name} 表结构与数据导出脚本\n")
            f.write(f"-- 来源数据库: {self.source_db_type}:{self.config.source_db}\n")
            f.write(f"-- 导出生成时间: {now_str}\n")
            f.write(f"-- 表总数: {len(tables)} 张, 视图总数: {len(views)} 个\n")
            f.write(f"-- ========================================================\n\n")
            use_stmt = self._build_use_statement(self.config.source_db)
            if use_stmt:
                f.write(use_stmt)
                f.write("\n\n")

            # 1. 导出表结构及数据
            for item in tables:
                if self.is_cancelled:
                    break
                current_item += 1
                schema = item.get("schema", "dbo")
                name = item["name"]
                export_data = bool(item.get("export_data") or item.get("migrate_data", False))
                self.signals.progress(current_item, total_items, f"正在导出表 [{schema}].[{name}]...")

                try:
                    rows = self._export_table_to_stream(extractor, conn, schema, name, export_data, f)
                    summary["tables_processed"] += 1
                    summary["success_count"] += 1
                    summary["total_rows_exported"] += rows
                except Exception as e:
                    summary["tables_processed"] += 1
                    summary["failed_count"] += 1
                    err_msg = f"表 [{schema}].[{name}] 导出失败: {e}"
                    summary["errors"].append(err_msg)
                    self.signals.log("ERROR", err_msg)
                    self.signals.log("DEBUG", traceback.format_exc())

            # 2. 导出视图结构
            if views and not self.is_cancelled:
                f.write("\n-- ========================================================\n")
                f.write("-- 视图定义部分\n")
                f.write("-- ========================================================\n\n")

                for v_item in views:
                    if self.is_cancelled:
                        break
                    current_item += 1
                    v_schema = v_item.get("schema", "dbo")
                    v_name = v_item["name"]
                    custom_sql = v_item.get("custom_sql")
                    self.signals.progress(current_item, total_items, f"正在导出视图 [{v_schema}].[{v_name}]...")

                    try:
                        self._export_view_to_stream(extractor, v_schema, v_name, custom_sql, f)
                        summary["views_processed"] += 1
                        summary["success_count"] += 1
                    except Exception as e:
                        summary["views_processed"] += 1
                        summary["failed_count"] += 1
                        err_msg = f"视图 [{v_schema}].[{v_name}] 导出失败: {e}"
                        summary["errors"].append(err_msg)
                        self.signals.log("ERROR", err_msg)
                        self.signals.log("DEBUG", traceback.format_exc())

    # ---------------- 多表分文件并打包 ZIP 压缩包 ----------------
    def _execute_zip_export(
        self,
        extractor: DatabaseMetadataExtractor,
        conn: MSSQLConnection,
        tables: List[Dict[str, Any]],
        views: List[Dict[str, Any]],
        total_items: int,
        summary: Dict[str, Any]
    ):
        current_item = 0
        temp_dir = tempfile.mkdtemp(prefix="export_db_")
        dialect_name = self.source_dialect.display_name
        manifest_lines = [
            f"{dialect_name} 导出清单摘要",
            f"来源数据库: {self.config.source_db}",
            f"导出时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
            f"导出对象总数: {total_items}",
            "",
            "--- 表清单 ---"
        ]

        try:
            # 1. 为每个表生成独立的 SQL 脚本
            for item in tables:
                if self.is_cancelled:
                    break
                current_item += 1
                schema = item.get("schema", "")
                name = item["name"]
                export_data = bool(item.get("export_data") or item.get("migrate_data", False))
                self.signals.progress(current_item, total_items, f"正在生成表脚本 {schema}.{name}...")

                table_filename = f"{schema}.{name}.sql" if schema else f"{name}.sql"
                table_filepath = os.path.join(temp_dir, table_filename)

                try:
                    with open(table_filepath, "w", encoding="utf-8-sig") as f:
                        f.write(f"-- 表脚本: {schema}.{name}\n")
                        f.write(f"-- 包含数据: {'是' if export_data else '否'}\n")
                        use_stmt = self._build_use_statement(self.config.source_db)
                        if use_stmt:
                            f.write(use_stmt + "\n\n")
                        rows = self._export_table_to_stream(extractor, conn, schema, name, export_data, f)

                    summary["tables_processed"] += 1
                    summary["success_count"] += 1
                    summary["total_rows_exported"] += rows
                    manifest_lines.append(f"- {schema}.{name}: {table_filename} ({'含数据 ' + str(rows) + ' 行' if export_data else '仅结构'})")
                except Exception as e:
                    summary["tables_processed"] += 1
                    summary["failed_count"] += 1
                    err_msg = f"表 [{schema}].[{name}] 生成失败: {e}"
                    summary["errors"].append(err_msg)
                    self.signals.log("ERROR", err_msg)
                    self.signals.log("DEBUG", traceback.format_exc())

            # 2. 生成视图脚本
            if views and not self.is_cancelled:
                manifest_lines.append("")
                manifest_lines.append("--- 视图清单 ---")
                views_filename = "views.sql"
                views_filepath = os.path.join(temp_dir, views_filename)

                with open(views_filepath, "w", encoding="utf-8-sig") as f:
                    f.write(f"-- 视图汇总脚本 (共 {len(views)} 个)\n")
                    use_stmt = self._build_use_statement(self.config.source_db)
                    if use_stmt:
                        f.write(use_stmt + "\n\n")

                    for v_item in views:
                        if self.is_cancelled:
                            break
                        current_item += 1
                        v_schema = v_item.get("schema", "")
                        v_name = v_item["name"]
                        custom_sql = v_item.get("custom_sql")
                        self.signals.progress(current_item, total_items, f"正在生成视图脚本 [{v_schema}].[{v_name}]...")

                        try:
                            self._export_view_to_stream(extractor, v_schema, v_name, custom_sql, f)
                            summary["views_processed"] += 1
                            summary["success_count"] += 1
                            manifest_lines.append(f"- 视图 [{v_schema}].[{v_name}] ({'已自定义' if custom_sql else '源库原始'})")
                        except Exception as e:
                            summary["views_processed"] += 1
                            summary["failed_count"] += 1
                            err_msg = f"视图 [{v_schema}].[{v_name}] 导出失败: {e}"
                            summary["errors"].append(err_msg)
                            self.signals.log("ERROR", err_msg)
                            self.signals.log("DEBUG", traceback.format_exc())

            # 3. 写入说明清单文件
            manifest_path = os.path.join(temp_dir, "_README.txt")
            with open(manifest_path, "w", encoding="utf-8") as f:
                f.write("\n".join(manifest_lines) + "\n")

            # 4. 打包为 ZIP 压缩包
            if not self.is_cancelled:
                self.signals.log("INFO", f"正在将所有脚本合并打包为 ZIP 压缩包: {self.config.output_path}...")
                with zipfile.ZipFile(self.config.output_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                    for root, _, files in os.walk(temp_dir):
                        for file in files:
                            full_f = os.path.join(root, file)
                            rel_f = os.path.relpath(full_f, temp_dir)
                            zf.write(full_f, arcname=rel_f)
                self.signals.log("INFO", f"ZIP 压缩包打包完成！共封装 {len(tables) + (1 if views else 0) + 1} 个文件。")

        finally:
            try:
                shutil.rmtree(temp_dir, ignore_errors=True)
            except Exception:
                pass

    # ---------------- 单表导出核心流处理 ----------------
    def _export_table_to_stream(
        self,
        extractor: DatabaseMetadataExtractor,
        conn: DatabaseConnection,
        schema: str,
        name: str,
        export_data: bool,
        f
    ) -> int:
        table = extractor.extract_table(schema, name)
        dialect = self.source_dialect
        tgt_db = self.source_db_type
        go = self._go()
        go_line = f"\nGO\n\n" if go else "\n\n"
        full = table.full_name

        f.write(f"-- --------------------------------------------------------\n")
        f.write(f"-- 表: {full}\n")
        f.write(f"-- --------------------------------------------------------\n")

        # 1. DROP 语句（若配置启用）
        if self.config.include_drop:
            f.write(dialect.drop_table_sql(schema or None, name))
            f.write(go_line)

        # 2. CREATE TABLE 语句
        create_stmts = DDLGenerator.generate_create_table(table, target_db_type=tgt_db)
        # 第一条是与表结构直接相关的 CREATE TABLE（PG 可能前置 CREATE SCHEMA）
        create_table_sql = ""
        tail_stmts = []
        for stmt in create_stmts:
            if stmt.upper().lstrip().startswith("CREATE TABLE"):
                create_table_sql = stmt.strip()
            elif create_table_sql:
                tail_stmts.append(stmt)

        if self.config.include_skip:
            if tgt_db == DB_TYPE_SQLSERVER:
                f.write(f"IF OBJECT_ID(N'{full}', 'U') IS NULL\nBEGIN\n{create_table_sql}\nEND")
                f.write(go_line)
            elif tgt_db == DB_TYPE_MYSQL:
                f.write(f"CREATE TABLE IF NOT EXISTS {full} (\n")
                # 复用生成语句，替换头部以保留 IF NOT EXISTS
                body = create_table_sql.split("(", 1)[1] if "(" in create_table_sql else ""
                f.write(body)
                f.write(go_line)
            else:
                f.write(create_table_sql.replace("CREATE TABLE", "CREATE TABLE IF NOT EXISTS", 1))
                f.write(go_line)
        else:
            if create_table_sql:
                f.write(f"{create_table_sql}")
                f.write(go_line)

        # 3. 索引与注释等附属语句
        if tail_stmts:
            for stmt in tail_stmts:
                is_index = "INDEX" in stmt.upper() and stmt.upper().lstrip().startswith("CREATE")
                if not self.config.include_indexes and is_index:
                    continue
                if not self.config.include_comments and (
                    "COMMENT" in stmt.upper() or "sp_addextendedproperty" in stmt.lower()
                ):
                    continue

                # SQL Server 的 IF NOT EXISTS 幂等包裹（索引判存在、注释判是否已定义）
                if self.config.include_skip and tgt_db == DB_TYPE_SQLSERVER:
                    if is_index:
                        idx_name = self._extract_index_name(stmt)
                        f.write(
                            "IF NOT EXISTS (SELECT 1 FROM sys.indexes "
                            f"WHERE object_id = OBJECT_ID(N'{full}') AND name = N'{idx_name}')\n"
                        )
                        f.write(f"    {stmt}")
                        f.write(go_line)
                        continue
                    if "sp_addextendedproperty" in stmt.lower():
                        comment_guard = self._build_extended_property_guard(
                            stmt, full, schema or "dbo", name
                        )
                        if comment_guard:
                            f.write(comment_guard)
                            f.write(f"    {stmt}")
                            f.write(go_line)
                            continue

                f.write(stmt)
                f.write(go_line)

        # 4. 数据导出
        total_rows = 0
        if export_data:
            col_names = [col.name for col in table.columns]
            if col_names:
                has_identity = any(col.is_identity for col in table.columns)
                cols_quoted = ", ".join([dialect.quote(c) for c in col_names])

                identity_off = None
                if has_identity and dialect.supports_identity_insert():
                    on_sql = dialect.identity_insert_on_sql(full, col_names)
                    off_sql = dialect.identity_insert_off_sql(full, col_names)
                    if on_sql:
                        f.write(on_sql + go_line)
                    identity_off = off_sql

                select_sql = f"SELECT {cols_quoted} FROM {full}"
                cursor = conn._conn.cursor()
                try:
                    cursor.execute(select_sql)
                    chunk_size = 1000 if tgt_db == DB_TYPE_SQLSERVER else 500
                    while True:
                        if self.is_cancelled:
                            break
                        rows = cursor.fetchmany(self.config.batch_size)
                        if not rows:
                            break

                        val_lines = []
                        for r in rows:
                            if isinstance(r, dict):
                                row_vals = [format_sql_literal(r[c]) for c in col_names]
                            else:
                                row_vals = [format_sql_literal(v) for v in r]
                            val_lines.append(f"({', '.join(row_vals)})")

                        if val_lines:
                            for i in range(0, len(val_lines), chunk_size):
                                chunk = val_lines[i:i + chunk_size]
                                f.write(f"INSERT INTO {full} ({cols_quoted}) VALUES\n")
                                f.write(",\n".join(chunk) + ";")
                                f.write(go_line)
                            total_rows += len(val_lines)
                finally:
                    try:
                        cursor.close()
                    except Exception:
                        pass

                if identity_off:
                    f.write(identity_off + go_line)

        self.signals.log("INFO", f"表 {full} 导出完成 ({'结构+数据 ' + str(total_rows) + ' 行' if export_data else '仅结构'})。")
        return total_rows

    # ---------------- 单视图导出核心流处理 ----------------
    def _export_view_to_stream(
        self,
        extractor: DatabaseMetadataExtractor,
        schema: str,
        name: str,
        custom_sql: Optional[str],
        f
    ):
        dialect = self.source_dialect
        tgt_db = self.source_db_type
        go_line = "\nGO\n\n" if self._go() else "\n\n"
        label = dialect.quote_full(schema or None, name)

        f.write(f"-- --------------------------------------------------------\n")
        f.write(f"-- 视图: {label}\n")
        f.write(f"-- --------------------------------------------------------\n")

        if custom_sql and custom_sql.strip():
            view_definition = custom_sql.strip()
            desc = None
            try:
                view = extractor.extract_view(schema, name)
                desc = view.description
            except Exception:
                pass
        else:
            view = extractor.extract_view(schema, name)
            view_definition = (view.definition or "").strip()
            desc = view.description

        # 1. DROP 语句（若配置启用）
        if self.config.include_drop:
            if tgt_db == DB_TYPE_SQLSERVER:
                f.write(f"IF OBJECT_ID(N'{label}', 'V') IS NOT NULL\n")
                f.write(f"    DROP VIEW {label};")
                f.write(go_line)
            else:
                f.write(f"DROP VIEW IF EXISTS {label};")
                f.write(go_line)

        # 2. CREATE VIEW 语句
        if self.config.include_skip:
            if tgt_db == DB_TYPE_SQLSERVER:
                escaped_sql = view_definition.replace("'", "''")
                f.write(f"IF OBJECT_ID(N'{label}', 'V') IS NULL\n")
                f.write(f"BEGIN\n")
                f.write(f"    EXEC sp_executesql N'{escaped_sql}';\n")
                f.write(f"END")
                f.write(go_line)
            else:
                # MySQL / PostgreSQL 统一使用 CREATE OR REPLACE 天然幂等
                batches = DDLGenerator._split_sql_batches(view_definition)
                for b in batches:
                    f.write(b.strip())
                    f.write(go_line)
        else:
            batches = DDLGenerator._split_sql_batches(view_definition)
            for b in batches:
                f.write(b.strip())
                f.write(go_line)

        # 3. 视图注释
        if self.config.include_comments and desc:
            if tgt_db == DB_TYPE_SQLSERVER:
                desc_val = desc.replace("'", "''")
                comment_sql = (
                    f"EXEC sys.sp_addextendedproperty "
                    f"@name = N'MS_Description', @value = N'{desc_val}', "
                    f"@level0type = N'SCHEMA', @level0name = N'{schema}', "
                    f"@level1type = N'VIEW', @level1name = N'{name}';"
                )
                if self.config.include_skip:
                    f.write(f"IF NOT EXISTS (SELECT 1 FROM sys.fn_listextendedproperty(N'MS_Description', N'SCHEMA', N'{schema}', N'VIEW', N'{name}', NULL, NULL))\n")
                    f.write(f"    {comment_sql}")
                    f.write(go_line)
                else:
                    f.write(comment_sql)
                    f.write(go_line)
            else:
                comment_sql = dialect.comment_on_table_sql(schema or None, name, desc)
                if comment_sql:
                    f.write(comment_sql)
                    f.write(go_line)

        self.signals.log("INFO", f"视图 {label} 导出完成 ({'已使用自定义SQL' if custom_sql else '源库原始定义'})。")
