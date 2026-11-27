"""表结构对照对话框。

用于处理跨数据库类型迁移时字段类型不一致的问题：
默认按映射矩阵自动对照，允许用户逐字段查看与手动调整目标类型。
"""

from typing import Dict, List, Optional, Any

from PySide6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QTableWidget, QTableWidgetItem, QHeaderView, QComboBox,
    QAbstractItemView, QMessageBox, QFrame, QWidget,
)
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QBrush

from ..db.dialects import get_dialect, normalize_db_type
from ..db.type_mapping import (
    ColumnMapping,
    build_column_mappings,
    get_type_suggestions,
    is_type_compatible,
)
from .icons import get_icon
from .notify import Notifier


class TypeMappingDialog(QDialog):
    """表结构对照对话框（自动对照 + 手动调整）"""

    COL_CHECK = 0
    COL_NAME = 1
    COL_SOURCE = 2
    COL_AUTO = 3
    COL_TARGET = 4
    COL_STATUS = 5
    COL_COMMENT = 6

    def __init__(
        self,
        parent=None,
        table_name: str = "",
        columns: Optional[List[Any]] = None,
        source_db_type: str = "sqlserver",
        target_db_type: str = "sqlserver",
        existing_overrides: Optional[Dict[str, str]] = None,
    ):
        super().__init__(parent)
        self.table_name = table_name
        self.source_db_type = normalize_db_type(source_db_type)
        self.target_db_type = normalize_db_type(target_db_type)
        self.source_dialect = get_dialect(self.source_db_type)
        self.target_dialect = get_dialect(self.target_db_type)
        self.columns = columns or []
        self.existing_overrides = existing_overrides or {}
        self.mappings: List[ColumnMapping] = []

        self.setWindowTitle(f"表结构对照 - {table_name}")
        self.resize(980, 620)

        self._build_mappings()
        self._init_ui()

    # ---------------- 数据准备 ----------------
    def _build_mappings(self):
        """按类型映射矩阵自动构建对照结果，并叠加已有手动调整。"""
        self.mappings = build_column_mappings(
            self.columns,
            source_db_type=self.source_db_type,
            target_db_type=self.target_db_type,
            overrides=self.existing_overrides,
        )

    def _init_ui(self):
        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        layout.setContentsMargins(12, 10, 12, 10)

        # ---------- 顶部说明条 ----------
        info_card = QFrame()
        info_card.setObjectName("CardPanel")
        info_layout = QHBoxLayout(info_card)
        info_layout.setContentsMargins(10, 8, 10, 8)

        src_label = QLabel(
            f"源端类型：<b style='color:#1e40af'>{self.source_dialect.display_name}</b>"
        )
        arrow = QLabel("➜")
        arrow.setStyleSheet("color:#64748b; font-weight:bold;")
        tgt_label = QLabel(
            f"目标端类型：<b style='color:#047857'>{self.target_dialect.display_name}</b>"
        )
        info_layout.addWidget(src_label)
        info_layout.addWidget(arrow)
        info_layout.addWidget(tgt_label)
        info_layout.addSpacing(16)

        if self.source_db_type == self.target_db_type:
            hint = QLabel("同类型数据库迁移，默认保持原始字段类型不变。")
            hint.setStyleSheet("color:#64748b;")
        else:
            hint = QLabel("已按跨库类型规则自动对照，可逐字段手动调整目标类型。")
            hint.setStyleSheet("color:#b45309;")
        info_layout.addWidget(hint, 1)
        layout.addWidget(info_card)

        # ---------- 对照表格 ----------
        self.table = QTableWidget()
        self.table.setColumnCount(7)
        self.table.setHorizontalHeaderLabels([
            "启用", "字段名", "源端类型", "自动对照类型", "目标类型（可调整）", "状态", "字段注释"
        ])
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)

        header = self.table.horizontalHeader()
        header.setSectionResizeMode(self.COL_CHECK, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(self.COL_NAME, QHeaderView.Stretch)
        header.setSectionResizeMode(self.COL_SOURCE, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(self.COL_AUTO, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(self.COL_TARGET, QHeaderView.Interactive)
        self.table.setColumnWidth(self.COL_TARGET, 190)
        header.setSectionResizeMode(self.COL_STATUS, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(self.COL_COMMENT, QHeaderView.Stretch)

        layout.addWidget(self.table, 1)
        self._fill_table()

        # ---------- 底部操作栏 ----------
        bottom = QHBoxLayout()

        self.btn_select_all = QPushButton("全选")
        self.btn_select_all.setIcon(get_icon("check_square", "#2563eb", 13))
        self.btn_select_all.clicked.connect(lambda: self._set_all_checked(True))
        bottom.addWidget(self.btn_select_all)

        self.btn_unselect_all = QPushButton("全不选")
        self.btn_unselect_all.setIcon(get_icon("square", "#64748b", 13))
        self.btn_unselect_all.clicked.connect(lambda: self._set_all_checked(False))
        bottom.addWidget(self.btn_unselect_all)

        self.btn_reset_auto = QPushButton("全部恢复自动对照")
        self.btn_reset_auto.setIcon(get_icon("refresh", "#2563eb", 13))
        self.btn_reset_auto.setToolTip("清除所有手动调整，按映射规则重新自动对照")
        self.btn_reset_auto.clicked.connect(self._reset_all_to_auto)
        bottom.addWidget(self.btn_reset_auto)

        bottom.addStretch()

        self.lbl_stats = QLabel("")
        self.lbl_stats.setStyleSheet("color:#64748b; font-weight:500;")
        bottom.addWidget(self.lbl_stats)

        bottom.addSpacing(10)

        self.btn_cancel = QPushButton("取消")
        self.btn_cancel.clicked.connect(self.reject)
        bottom.addWidget(self.btn_cancel)

        self.btn_confirm = QPushButton("确认对照结果")
        self.btn_confirm.setObjectName("PrimaryBtn")
        self.btn_confirm.setIcon(get_icon("save", "#ffffff", 14))
        self.btn_confirm.clicked.connect(self._on_confirm)
        bottom.addWidget(self.btn_confirm)

        layout.addLayout(bottom)
        self._update_stats()

    # ---------------- 表格渲染 ----------------
    def _fill_table(self):
        suggestions = get_type_suggestions(self.target_db_type)
        self.table.setRowCount(len(self.mappings))

        for row, mapping in enumerate(self.mappings):
            # 0. 启用勾选
            chk = QTableWidgetItem()
            chk.setCheckState(Qt.Checked)
            self.table.setItem(row, self.COL_CHECK, chk)
            chk.setToolTip("取消勾选表示该字段不采用自定义类型，按默认自动对照结果处理")

            # 1. 字段名
            name_item = QTableWidgetItem(mapping.column_name)
            self.table.setItem(row, self.COL_NAME, name_item)

            # 2. 源端类型
            src_item = QTableWidgetItem(mapping.source_type)
            src_item.setTextAlignment(Qt.AlignCenter)
            src_item.setForeground(QBrush(QColor("#1e40af")))
            self.table.setItem(row, self.COL_SOURCE, src_item)

            # 3. 自动对照类型
            auto_item = QTableWidgetItem(mapping.auto_target_type)
            auto_item.setTextAlignment(Qt.AlignCenter)
            auto_item.setForeground(QBrush(QColor("#64748b")))
            self.table.setItem(row, self.COL_AUTO, auto_item)

            # 4. 目标类型下拉（可编辑，支持任意类型手填）
            combo = QComboBox()
            combo.setEditable(True)
            combo.addItems(suggestions)
            combo.setCurrentText(mapping.target_type)
            combo.currentTextChanged.connect(
                lambda text, r=row: self._on_target_type_changed(r, text)
            )
            self.table.setCellWidget(row, self.COL_TARGET, combo)

            # 5. 状态
            self.table.setItem(row, self.COL_STATUS, QTableWidgetItem(""))

            # 6. 注释
            comment_item = QTableWidgetItem(mapping.description or "")
            comment_item.setForeground(QBrush(QColor("#94a3b8")))
            self.table.setItem(row, self.COL_COMMENT, comment_item)

            self._refresh_row_status(row)

    def _on_target_type_changed(self, row: int, text: str):
        if row >= len(self.mappings):
            return
        mapping = self.mappings[row]
        new_type = (text or "").strip()
        if not new_type:
            return
        if new_type == mapping.auto_target_type:
            mapping.reset_to_auto()
        else:
            mapping.set_manual(new_type)
        self._refresh_row_status(row)
        self._update_stats()

    def _refresh_row_status(self, row: int):
        if row >= len(self.mappings):
            return
        mapping = self.mappings[row]
        status_item = self.table.item(row, self.COL_STATUS)
        if status_item is None:
            status_item = QTableWidgetItem("")
            self.table.setItem(row, self.COL_STATUS, status_item)
        status_item.setTextAlignment(Qt.AlignCenter)

        if mapping.is_manual:
            compatible = is_type_compatible(
                mapping.source_type, mapping.target_type, self.target_db_type
            )
            if compatible:
                status_item.setText("手动")
                status_item.setForeground(QBrush(QColor("#b45309")))
                status_item.setToolTip("已手动调整目标类型")
            else:
                status_item.setText("⚠ 类型不兼容")
                status_item.setForeground(QBrush(QColor("#dc2626")))
                status_item.setToolTip(
                    "源字段与目标类型语义类别不同（如数字->字符），可能导致数据转换失败，请确认"
                )
        else:
            status_item.setText("自动")
            status_item.setForeground(QBrush(QColor("#16a34a")))
            status_item.setToolTip("使用映射规则自动对照的结果")

    # ---------------- 批量操作 ----------------
    def _set_all_checked(self, checked: bool):
        state = Qt.Checked if checked else Qt.Unchecked
        for row in range(self.table.rowCount()):
            item = self.table.item(row, self.COL_CHECK)
            if item:
                item.setCheckState(state)
        self._update_stats()

    def _reset_all_to_auto(self):
        for row, mapping in enumerate(self.mappings):
            mapping.reset_to_auto()
            combo = self.table.cellWidget(row, self.COL_TARGET)
            if isinstance(combo, QComboBox):
                combo.blockSignals(True)
                combo.setCurrentText(mapping.auto_target_type)
                combo.blockSignals(False)
            self._refresh_row_status(row)
        self._update_stats()

    def _update_stats(self):
        total = len(self.mappings)
        manual = sum(1 for m in self.mappings if m.is_manual)
        incompatible = 0
        for m in self.mappings:
            if m.is_manual and not is_type_compatible(
                m.source_type, m.target_type, self.target_db_type
            ):
                incompatible += 1
        text = f"共 {total} 个字段 ｜ 手动调整 {manual} 个"
        if incompatible:
            text += f" ｜ ⚠ 类型不兼容 {incompatible} 个"
        self.lbl_stats.setText(text)

    # ---------------- 结果获取 ----------------
    def _on_confirm(self):
        incompatible = [
            m for m in self.mappings
            if m.is_manual and not is_type_compatible(
                m.source_type, m.target_type, self.target_db_type
            )
        ]
        if incompatible:
            names = "、".join(m.column_name for m in incompatible[:5])
            more = "等" if len(incompatible) > 5 else ""
            ans = Notifier.question(
                self,
                "类型兼容性提醒",
                f"以下字段的目标类型与源类型语义类别不一致：\n{names}{more}\n\n"
                f"继续保存可能导致数据转换失败，是否仍要使用这些设置？",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if ans != QMessageBox.Yes:
                return
        self.accept()

    def get_column_overrides(self) -> Dict[str, str]:
        """返回 {列名(小写): 目标类型}，仅包含启用的字段。

        未勾选的字段、以及未做手动调整的字段都不返回，
        让迁移引擎按自动映射处理，保持配置精简。
        """
        overrides: Dict[str, str] = {}
        for row, mapping in enumerate(self.mappings):
            chk = self.table.item(row, self.COL_CHECK)
            if chk is not None and chk.checkState() != Qt.Checked:
                continue
            if mapping.is_manual:
                overrides[mapping.column_name.lower()] = mapping.target_type
        return overrides

    def get_all_target_types(self) -> Dict[str, str]:
        """返回当前表格中所有字段的目标类型（含自动对照结果），用于预览。"""
        result: Dict[str, str] = {}
        for row, mapping in enumerate(self.mappings):
            chk = self.table.item(row, self.COL_CHECK)
            if chk is not None and chk.checkState() != Qt.Checked:
                continue
            result[mapping.column_name.lower()] = mapping.target_type
        return result

    def has_any_mapping_applied(self) -> bool:
        return any(m.is_manual for m in self.mappings)
