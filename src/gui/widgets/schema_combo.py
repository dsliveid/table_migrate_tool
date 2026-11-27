from typing import List, Optional

from PySide6.QtWidgets import QComboBox, QCompleter
from PySide6.QtCore import Qt


class SchemaComboBox(QComboBox):
    """模式（Schema）选择控件：支持下拉选择 + 模糊输入过滤。

    与 DatabaseComboBox 保持一致的 API 风格，便于在来源端/目标端复用。
    历史数据多为 SQL Server，默认模式为 dbo；非 SQL Server 数据源
    由调用方按方言 default_schema() 传入（如 PostgreSQL 的 public）。
    """

    def __init__(self, parent=None, placeholder: str = ""):
        super().__init__(parent)
        self.setEditable(True)
        self.setInsertPolicy(QComboBox.NoInsert)
        if placeholder:
            self.setPlaceholderText(placeholder)
            self.setCurrentIndex(-1)
        self._setup_completer()

    def _setup_completer(self):
        """配置模糊包含匹配补全器"""
        comp = self.completer()
        if comp:
            comp.setFilterMode(Qt.MatchContains)
            comp.setCaseSensitivity(Qt.CaseInsensitive)
            comp.setCompletionMode(QCompleter.PopupCompletion)

    def setModel(self, model):
        super().setModel(model)
        self._setup_completer()

    def addItems(self, texts: List[str]):
        super().addItems(texts)
        self._setup_completer()

    def clear_items(self):
        """清空下拉项与当前输入（数据源切换时重置）。"""
        self.blockSignals(True)
        self.clear()
        self.setCurrentIndex(-1)
        self.blockSignals(False)

    def set_schemas(self, schemas: List[str], default_text: Optional[str] = None):
        """更新模式列表并优先选中默认模式（如 dbo）

        :param schemas: 模式名称列表
        :param default_text: 期望选中的模式；不在列表中时会作为编辑文本保留（允许用户手动输入新模式）
        """
        current = self.currentText().strip()
        self.blockSignals(True)
        self.clear()
        if schemas:
            self.addItems(schemas)
            self._setup_completer()
        else:
            self._setup_completer()

        target = (default_text or "").strip() or current
        if target:
            idx = self.findText(target, Qt.MatchFixedString)
            if idx >= 0:
                self.setCurrentIndex(idx)
            else:
                self.setEditText(target)
        else:
            self.setCurrentIndex(-1)
        self.blockSignals(False)

    def current_schema(self) -> str:
        """当前选中的模式名（去除首尾空格）。"""
        return self.currentText().strip()
