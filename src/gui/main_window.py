import logging
import os
import sys
from datetime import datetime
from typing import Optional, Dict, Any, List

from PySide6.QtWidgets import (
    QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QLabel,
    QPushButton, QComboBox, QStackedWidget, QFrame, QMessageBox,
    QFileDialog, QRadioButton, QButtonGroup, QCheckBox,
    QProgressBar, QPlainTextEdit, QInputDialog, QGridLayout,
    QScrollArea, QDialog, QSizePolicy
)
from PySide6.QtCore import Qt, QThread, Signal, Slot
from PySide6.QtGui import QTextCursor, QColor, QPixmap

from ..core.config import AppConfig
from ..core.storage import AppStorage
from ..db.connection import DatabaseConnection, MSSQLConnection  # MSSQLConnection 为向后兼容别名
from ..db.dialects import get_dialect
from ..db.metadata import DatabaseMetadataExtractor
from ..db.migrator import MigrationEngine, MigrationTaskConfig, MigrationProgressSignal
from .theme import MODERN_STYLE
from .datasource_dialog import DataSourceDialog
from .plan_dialog import PlanDialog, SavePlanDialog
from .widgets import (
    ObjectSelectorTable,
    DatabaseComboBox,
    SchemaComboBox,
    datasource_type_label,
    format_datasource_item,
)
from .icons import get_icon, get_pixmap, get_app_icon, get_app_icon_path
from .notify import Notifier
from .toolbox_widget import ToolboxWidget
from .export_widget import ExportWidget

logger = logging.getLogger(__name__)

# ==================== 步骤指示器（可点击导航）四态样式 ====================
# 使用 QPushButton 选择器形式，避免全局主题的 :hover / :disabled 规则覆盖高亮块。
STEP_NAV_STYLE_CURRENT = (
    "QPushButton { font-weight: 700; font-size: 13px; color: #1d4ed8;"
    " background-color: #eff6ff; border: 1px solid #bfdbfe;"
    " border-radius: 6px; padding: 4px 10px; }"
    " QPushButton:hover { background-color: #dbeafe; border-color: #93c5fd; }"
    " QPushButton:disabled { font-weight: 700; color: #1d4ed8;"
    " background-color: #eff6ff; border: 1px solid #bfdbfe; }"
)
STEP_NAV_STYLE_VISITED = (
    "QPushButton { font-weight: 600; font-size: 13px; color: #15803d;"
    " background-color: #f0fdf4; border: 1px solid #bbf7d0;"
    " border-radius: 6px; padding: 4px 10px; }"
    " QPushButton:hover { background-color: #dcfce7; border-color: #86efac; }"
)
STEP_NAV_STYLE_LOCKED = (
    "QPushButton { font-weight: normal; font-size: 13px; color: #94a3b8;"
    " background-color: transparent; border: 1px solid transparent;"
    " border-radius: 6px; padding: 4px 10px; }"
    " QPushButton:hover { background-color: transparent; border-color: transparent; }"
    " QPushButton:disabled { color: #94a3b8; background-color: transparent;"
    " border: 1px solid transparent; }"
)




class MigrationWorkerThread(QThread):
    """后台异步迁移执行线程"""
    sig_log = Signal(str, str)  # level, msg
    sig_progress = Signal(int, int, str)  # current, total, text
    sig_finished = Signal(bool, dict)  # success, summary

    def __init__(self, task_config: MigrationTaskConfig):
        super().__init__()
        self.task_config = task_config
        self.engine: Optional[MigrationEngine] = None

    def run(self):
        signals = MigrationProgressSignal()
        signals.log_callback = lambda lvl, msg: self.sig_log.emit(lvl, msg)
        signals.progress_callback = lambda cur, tot, txt: self.sig_progress.emit(cur, tot, txt)
        signals.finished_callback = lambda succ, summ: self.sig_finished.emit(succ, summ)

        self.engine = MigrationEngine(self.task_config, signals)
        self.engine.execute()

    def cancel(self):
        if self.engine:
            self.engine.cancel()


class MainWindow(QMainWindow):
    """迁移工具主窗口"""

    def __init__(self):
        super().__init__()
        self.setWindowTitle("SQL Server 数据库迁移与导出工具箱 (便携版)")
        self.resize(980, 700)
        self.setStyleSheet(MODERN_STYLE)

        # 设置主窗口图标
        icon = get_app_icon()
        if not icon.isNull():
            self.setWindowIcon(icon)

        self.storage = AppStorage()
        self.current_worker: Optional[MigrationWorkerThread] = None

        # 缓存数据
        self.all_datasources: List[Dict[str, Any]] = []
        self.loaded_objects: List[Dict[str, Any]] = []
        self.current_plan_id: Optional[int] = None
        self._loaded_ds_key: Optional[tuple] = None  # (src_ds_id, src_db, src_schema)
        self._current_step_idx: int = 0
        self._max_reached_step: int = 0  # 已解锁的最远步骤（点击导航门控依据）
        self._step_nav_locked: bool = False  # 迁移执行期间锁定导航

        self._init_ui()
        self._init_notifier()
        self._refresh_datasources()

    def _init_notifier(self):
        """把非阻塞提示（后台自动流程的错误）统一落到状态栏，避免反复模态弹窗。"""
        Notifier.set_status_sink(self._notify_status)

    def _notify_status(self, message: str):
        """状态栏提示出口（Notifier 非阻塞模式的落地实现）。"""
        try:
            self.statusBar().showMessage(message, 8000)
        except Exception:
            logger.debug("状态栏提示失败", exc_info=True)

    def _init_ui(self):
        central_widget = QWidget()
        self.setCentralWidget(central_widget)
        window_layout = QVBoxLayout(central_widget)
        window_layout.setContentsMargins(0, 0, 0, 0)
        window_layout.setSpacing(0)

        # 顶层栈式容器：0-工具箱首页，1-表结构迁移，2-表结构导出
        self.root_stack = QStackedWidget()
        window_layout.addWidget(self.root_stack)

        # ---------------- 页面 0: 工具箱首页 ----------------
        self.toolbox_widget = ToolboxWidget()
        self.toolbox_widget.request_open_migration.connect(lambda: self.root_stack.setCurrentIndex(1))
        self.toolbox_widget.request_open_export.connect(self._on_open_export)
        self.toolbox_widget.request_open_datasource.connect(self._open_datasource_dialog)
        self.toolbox_widget.request_open_migration_plans.connect(self._open_plan_dialog)
        self.toolbox_widget.request_open_export_plans.connect(lambda: self.export_widget._open_plan_dialog())
        self.root_stack.addWidget(self.toolbox_widget)

        # ---------------- 页面 1: 表结构迁移页面 ----------------
        self.migration_page = QWidget()
        root_layout = QVBoxLayout(self.migration_page)
        root_layout.setContentsMargins(16, 16, 16, 16)
        root_layout.setSpacing(12)

        # ==================== 1. 顶部导航与快捷栏 ====================
        header_card = QFrame()
        header_card.setObjectName("HeaderCard")
        h_layout = QHBoxLayout(header_card)
        h_layout.setContentsMargins(14, 10, 14, 10)

        # 返回工具箱按钮
        self.btn_back_to_toolbox = QPushButton("返回工具箱")
        self.btn_back_to_toolbox.setIcon(get_icon("home", "#2563eb", 14))
        self.btn_back_to_toolbox.setToolTip("返回工具箱主界面")
        self.btn_back_to_toolbox.clicked.connect(lambda: self.root_stack.setCurrentIndex(0))
        h_layout.addWidget(self.btn_back_to_toolbox)
        h_layout.addSpacing(6)

        # 标题与副标题（左侧嵌入专属品牌 Logo 徽标）
        logo_label = QLabel()
        png_path = get_app_icon_path("png")
        if png_path and os.path.exists(png_path):
            logo_pix = QPixmap(png_path).scaled(42, 42, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            logo_label.setPixmap(logo_pix)
        else:
            logo_label.setPixmap(get_pixmap("database", "#2563eb", 28))
        h_layout.addWidget(logo_label)
        h_layout.addSpacing(4)

        title_box = QVBoxLayout()
        lbl_app_title = QLabel("SQL Server 表结构与数据迁移")
        lbl_app_title.setObjectName("StepTitle")
        lbl_sub = QLabel("绿色免安装 ｜ 增量比对与兜底支持 ｜ 配置随身携带")
        lbl_sub.setObjectName("StepDesc")
        title_box.addWidget(lbl_app_title)
        title_box.addWidget(lbl_sub)
        h_layout.addLayout(title_box)

        h_layout.addStretch()

        # 快捷管理按钮
        self.btn_manage_ds = QPushButton("数据源配置")
        self.btn_manage_ds.setIcon(get_icon("settings", "#2563eb", 15))
        self.btn_manage_ds.clicked.connect(self._open_datasource_dialog)

        self.btn_manage_plans = QPushButton("迁移方案")
        self.btn_manage_plans.setIcon(get_icon("clipboard", "#2563eb", 15))
        self.btn_manage_plans.clicked.connect(self._open_plan_dialog)

        h_layout.addWidget(self.btn_manage_ds)
        h_layout.addWidget(self.btn_manage_plans)

        root_layout.addWidget(header_card)

        # ==================== 2. 步骤指示器（可点击切换） ====================
        step_indicator_card = QFrame()
        step_indicator_card.setObjectName("CardPanel")
        s_layout = QHBoxLayout(step_indicator_card)
        s_layout.setContentsMargins(12, 8, 12, 8)

        self.step_buttons = []
        self.step_labels = self.step_buttons  # 向后兼容别名
        step_names = ["1. 数据源与库", "2. 筛选对象与规则", "3. 冲突与更新策略", "4. 确认与保存", "5. 执行与监控"]
        for i, name in enumerate(step_names):
            btn = QPushButton(name)
            btn.setFlat(True)
            btn.setCursor(Qt.PointingHandCursor)
            btn.setFocusPolicy(Qt.NoFocus)
            btn.setToolTip(f"点击切换到【{name.split('. ', 1)[-1]}】")
            btn.setStyleSheet(STEP_NAV_STYLE_LOCKED)
            btn.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            btn.clicked.connect(lambda _checked=False, idx=i: self._on_step_nav_clicked(idx))
            self.step_buttons.append(btn)
            s_layout.addWidget(btn, 1)
            if i < len(step_names) - 1:
                sep = QLabel("›")
                sep.setStyleSheet("color: #cbd5e1; font-weight: bold; font-size: 16px;")
                s_layout.addWidget(sep)

        root_layout.addWidget(step_indicator_card)

        # ==================== 3. 步骤主内容容器 (QStackedWidget) ====================
        self.stacked_widget = QStackedWidget()
        root_layout.addWidget(self.stacked_widget, 1)

        self._create_step1_widget()
        self._create_step2_widget()
        self._create_step3_widget()
        self._create_step4_widget()
        self._create_step5_widget()

        self._update_step_indicator(0)
        self.root_stack.addWidget(self.migration_page)

        # ---------------- 页面 2: 表结构与数据导出页面 ----------------
        self.export_widget = ExportWidget(storage=self.storage)
        self.export_widget.request_back_to_toolbox.connect(lambda: self.root_stack.setCurrentIndex(0))
        self.root_stack.addWidget(self.export_widget)

        # 默认呈现工具箱主页
        self.root_stack.setCurrentIndex(0)

    # ---------------- 步骤 1: 数据源与数据库选择 ----------------
    def _create_step1_widget(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setSpacing(10)
        layout.setContentsMargins(10, 6, 10, 6)

        grid_card = QFrame()
        grid_card.setObjectName("CardPanel")
        grid = QGridLayout(grid_card)
        grid.setSpacing(8)
        grid.setContentsMargins(12, 8, 12, 8)
        # 压缩标题行与表单行的垂直间距，消除标题区过高留白
        grid.setVerticalSpacing(6)

        # 来源端（标题与首行数据源合并为紧凑单行，避免独立标题行抬高整体高度）
        lbl_src_title = QLabel("来源端")
        lbl_src_title.setStyleSheet("font-weight: 700; color: #1e40af; font-size: 13px;")
        lbl_src_title.setFixedHeight(18)
        grid.addWidget(lbl_src_title, 0, 0)

        src_ds_layout = QHBoxLayout()
        src_ds_layout.setContentsMargins(0, 0, 0, 0)
        src_ds_layout.setSpacing(6)
        src_ds_layout.addWidget(QLabel("数据源:"))
        self.combo_src_ds = QComboBox()
        self.combo_src_ds.currentIndexChanged.connect(self._on_src_ds_changed)
        src_ds_layout.addWidget(self.combo_src_ds, 1)
        self.lbl_src_db_type = QLabel("-")
        self.lbl_src_db_type.setStyleSheet(
            "color: #1e40af; background: #dbeafe; border: 1px solid #bfdbfe;"
            " border-radius: 8px; padding: 1px 8px; font-size: 12px;"
        )
        self.lbl_src_db_type.setToolTip("来源端数据库类型")
        self.lbl_src_db_type.setMinimumWidth(84)
        src_ds_layout.addWidget(self.lbl_src_db_type)
        self.btn_refresh_src_ds = QPushButton()
        self.btn_refresh_src_ds.setObjectName("IconButton")
        self.btn_refresh_src_ds.setIcon(get_icon("refresh", "#2563eb", 14))
        self.btn_refresh_src_ds.setToolTip("刷新数据源列表")
        self.btn_refresh_src_ds.clicked.connect(self._refresh_datasources)
        src_ds_layout.addWidget(self.btn_refresh_src_ds)
        grid.addLayout(src_ds_layout, 0, 1)

        grid.addWidget(QLabel("来源数据库:"), 1, 0)
        src_db_layout = QHBoxLayout()
        src_db_layout.setContentsMargins(0, 0, 0, 0)
        src_db_layout.setSpacing(6)
        self.combo_src_db = DatabaseComboBox(placeholder="选择已有数据库或输入库名搜索")
        self.btn_refresh_src_db = QPushButton()
        self.btn_refresh_src_db.setObjectName("IconButton")
        self.btn_refresh_src_db.setIcon(get_icon("refresh", "#2563eb", 14))
        self.btn_refresh_src_db.setToolTip("刷新数据库列表")
        self.btn_refresh_src_db.clicked.connect(self._load_src_databases)
        src_db_layout.addWidget(self.combo_src_db, 1)
        src_db_layout.addWidget(self.btn_refresh_src_db)
        grid.addLayout(src_db_layout, 1, 1)

        grid.addWidget(QLabel("来源模式:"), 2, 0)
        src_schema_layout = QHBoxLayout()
        src_schema_layout.setContentsMargins(0, 0, 0, 0)
        src_schema_layout.setSpacing(6)
        self.combo_src_schema = SchemaComboBox(placeholder="选择模式（默认 dbo）")
        self.combo_src_schema.setToolTip(
            "选择来源数据库的模式（Schema）。历史 SQL Server 数据默认使用 dbo。"
        )
        self.btn_refresh_src_schema = QPushButton()
        self.btn_refresh_src_schema.setObjectName("IconButton")
        self.btn_refresh_src_schema.setIcon(get_icon("refresh", "#2563eb", 14))
        self.btn_refresh_src_schema.setToolTip("刷新模式列表")
        self.btn_refresh_src_schema.clicked.connect(self._load_src_schemas)
        src_schema_layout.addWidget(self.combo_src_schema, 1)
        src_schema_layout.addWidget(self.btn_refresh_src_schema)
        grid.addLayout(src_schema_layout, 2, 1)

        # 分割（压缩上下留白）
        line = QFrame()
        line.setFrameShape(QFrame.HLine)
        line.setFrameShadow(QFrame.Sunken)
        line.setFixedHeight(6)
        line.setStyleSheet("color: #e2e8f0; margin: 0px;")
        grid.addWidget(line, 3, 0, 1, 2)

        # 目标端（同样与首行合并，保持紧凑）
        lbl_tgt_title = QLabel("目标端")
        lbl_tgt_title.setStyleSheet("font-weight: 700; color: #047857; font-size: 13px;")
        lbl_tgt_title.setFixedHeight(18)
        grid.addWidget(lbl_tgt_title, 4, 0)

        tgt_ds_layout = QHBoxLayout()
        tgt_ds_layout.setContentsMargins(0, 0, 0, 0)
        tgt_ds_layout.setSpacing(6)
        tgt_ds_layout.addWidget(QLabel("数据源:"))
        self.combo_tgt_ds = QComboBox()
        self.combo_tgt_ds.currentIndexChanged.connect(self._on_tgt_ds_changed)
        tgt_ds_layout.addWidget(self.combo_tgt_ds, 1)
        self.lbl_tgt_db_type = QLabel("-")
        self.lbl_tgt_db_type.setStyleSheet(
            "color: #047857; background: #d1fae5; border: 1px solid #a7f3d0;"
            " border-radius: 8px; padding: 1px 8px; font-size: 12px;"
        )
        self.lbl_tgt_db_type.setToolTip("目标端数据库类型")
        self.lbl_tgt_db_type.setMinimumWidth(84)
        tgt_ds_layout.addWidget(self.lbl_tgt_db_type)
        self.btn_refresh_tgt_ds = QPushButton()
        self.btn_refresh_tgt_ds.setObjectName("IconButton")
        self.btn_refresh_tgt_ds.setIcon(get_icon("refresh", "#047857", 14))
        self.btn_refresh_tgt_ds.setToolTip("刷新数据源列表")
        self.btn_refresh_tgt_ds.clicked.connect(self._refresh_datasources)
        tgt_ds_layout.addWidget(self.btn_refresh_tgt_ds)
        grid.addLayout(tgt_ds_layout, 4, 1)

        grid.addWidget(QLabel("目标数据库:"), 5, 0)
        tgt_db_layout = QHBoxLayout()
        tgt_db_layout.setContentsMargins(0, 0, 0, 0)
        tgt_db_layout.setSpacing(6)
        self.combo_tgt_db = DatabaseComboBox(placeholder="选择已有数据库或直接输入新建库名")
        self.btn_refresh_tgt_db = QPushButton()
        self.btn_refresh_tgt_db.setObjectName("IconButton")
        self.btn_refresh_tgt_db.setIcon(get_icon("refresh", "#047857", 14))
        self.btn_refresh_tgt_db.setToolTip("刷新数据库列表")
        self.btn_refresh_tgt_db.clicked.connect(self._load_tgt_databases)
        tgt_db_layout.addWidget(self.combo_tgt_db, 1)
        tgt_db_layout.addWidget(self.btn_refresh_tgt_db)
        grid.addLayout(tgt_db_layout, 5, 1)

        grid.addWidget(QLabel("目标模式:"), 6, 0)
        tgt_schema_layout = QHBoxLayout()
        tgt_schema_layout.setContentsMargins(0, 0, 0, 0)
        tgt_schema_layout.setSpacing(6)
        self.combo_tgt_schema = SchemaComboBox(placeholder="选择或输入目标模式（默认 dbo）")
        self.combo_tgt_schema.setToolTip(
            "表将迁移到该模式（Schema）。可下拉选择已有模式，也可直接输入新模式名；\n"
            "PostgreSQL 会自动执行 CREATE SCHEMA，SQL Server 会自动建模式。"
        )
        self.btn_refresh_tgt_schema = QPushButton()
        self.btn_refresh_tgt_schema.setObjectName("IconButton")
        self.btn_refresh_tgt_schema.setIcon(get_icon("refresh", "#047857", 14))
        self.btn_refresh_tgt_schema.setToolTip("刷新模式列表")
        self.btn_refresh_tgt_schema.clicked.connect(self._load_tgt_schemas)
        tgt_schema_layout.addWidget(self.combo_tgt_schema, 1)
        tgt_schema_layout.addWidget(self.btn_refresh_tgt_schema)
        grid.addLayout(tgt_schema_layout, 6, 1)

        grid.setColumnStretch(0, 0)
        grid.setColumnStretch(1, 1)

        # 库变更时联动刷新模式列表（activated 仅在用户真实选择时触发，避免逐字查询数据库）
        self.combo_src_db.activated.connect(lambda _=0: self._load_src_schemas())
        self.combo_tgt_db.activated.connect(lambda _=0: self._load_tgt_schemas())

        # 初始即展示默认模式（历史数据均为 SQL Server，默认 dbo）
        self._reset_schema_combo(self.combo_src_schema, None)
        self._reset_schema_combo(self.combo_tgt_schema, None)

        layout.addWidget(grid_card)

        # 底部导航
        bottom_bar = QHBoxLayout()
        bottom_bar.addStretch()
        self.btn_step1_next = QPushButton("下一步：选择迁移对象")
        self.btn_step1_next.setObjectName("PrimaryBtn")
        self.btn_step1_next.setIcon(get_icon("arrow_right", "#ffffff", 14))
        self.btn_step1_next.setLayoutDirection(Qt.RightToLeft)
        self.btn_step1_next.clicked.connect(self._goto_step2)
        bottom_bar.addWidget(self.btn_step1_next)

        layout.addLayout(bottom_bar)
        self.stacked_widget.addWidget(page)

    # ---------------- 步骤 2: 对象筛选与规则设置 ----------------
    def _create_step2_widget(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setSpacing(10)

        card = QFrame()
        card.setObjectName("CardPanel")
        c_layout = QVBoxLayout(card)

        self.object_selector = ObjectSelectorTable()
        c_layout.addWidget(self.object_selector)
        layout.addWidget(card, 1)

        # 底部导航
        bottom_bar = QHBoxLayout()
        btn_prev = QPushButton("上一步")
        btn_prev.setIcon(get_icon("arrow_left", "#334155", 14))
        btn_prev.clicked.connect(lambda: self._set_current_step(0))
        bottom_bar.addWidget(btn_prev)

        self.btn_rescan_source = QPushButton("重新扫描源库")
        self.btn_rescan_source.setIcon(get_icon("refresh", "#2563eb", 14))
        self.btn_rescan_source.setToolTip("从源库重新读取表与视图，自动保留您现有的勾选及SQL自定义调整")
        self.btn_rescan_source.clicked.connect(self._on_rescan_step2_objects)
        bottom_bar.addWidget(self.btn_rescan_source)

        bottom_bar.addStretch()

        self.btn_step2_next = QPushButton("下一步：配置冲突策略")
        self.btn_step2_next.setObjectName("PrimaryBtn")
        self.btn_step2_next.setIcon(get_icon("arrow_right", "#ffffff", 14))
        self.btn_step2_next.setLayoutDirection(Qt.RightToLeft)
        self.btn_step2_next.clicked.connect(self._goto_step3)
        bottom_bar.addWidget(self.btn_step2_next)

        layout.addLayout(bottom_bar)
        self.stacked_widget.addWidget(page)

    # ---------------- 步骤 3: 冲突处理与更新策略 ----------------
    def _create_step3_widget(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setSpacing(14)

        card = QFrame()
        card.setObjectName("CardPanel")
        c_layout = QVBoxLayout(card)
        c_layout.setSpacing(12)

        lbl_title = QLabel("目标表已存在时的处理策略 (多次重复迁移支持)")
        lbl_title.setStyleSheet("font-weight: bold; font-size: 14px;")
        c_layout.addWidget(lbl_title)

        self.rb_strategy_diff = QRadioButton("策略 A：智能增量对比更新 (Smart Alter / Diff) - 【推荐】")
        self.rb_strategy_diff.setChecked(True)
        lbl_diff_desc = QLabel("    • 自动比对新增列、修改字段长度/类型（ALTER TABLE ADD / ALTER COLUMN）。\n    • 遇主键变更时，若勾选下方自动兜底，将自动触发安全重建。")
        lbl_diff_desc.setStyleSheet("color: #64748b; font-size: 12px; margin-bottom: 6px;")

        self.rb_strategy_recreate = QRadioButton("策略 B：表结构先删后建兜底方案 (Drop and Recreate) - 【强力兜底】")
        lbl_recreate_desc = QLabel("    • 彻底解决主键类型重构、复杂约束冲突等普通 ALTER 无法处理的问题。\n    • 自动解除引用该表的外键约束，执行 DROP TABLE 后全新建立结构。")
        lbl_recreate_desc.setStyleSheet("color: #64748b; font-size: 12px; margin-bottom: 6px;")

        self.rb_strategy_truncate = QRadioButton("策略 C：仅数据先删后增 (Truncate and Reload) - 【数据全量重灌】")
        lbl_truncate_desc = QLabel("    • 目标表已存在时，保持其现有表结构、索引与约束不变，只清空数据后按源表重新写入。\n    • 适合同步表结构不变、仅需定期全量刷新存量数据的场景；未勾选“迁移数据”的表结构保持不变。")
        lbl_truncate_desc.setStyleSheet("color: #64748b; font-size: 12px; margin-bottom: 6px;")

        self.rb_strategy_skip = QRadioButton("策略 D：目标表已存在则跳过 (Skip If Exists)")
        lbl_skip_desc = QLabel("    • 目标库已存在的表保持原样，只迁移目标库缺失的新表。")
        lbl_skip_desc.setStyleSheet("color: #64748b; font-size: 12px; margin-bottom: 6px;")

        self.strategy_group = QButtonGroup()
        self.strategy_group.addButton(self.rb_strategy_diff)
        self.strategy_group.addButton(self.rb_strategy_recreate)
        self.strategy_group.addButton(self.rb_strategy_truncate)
        self.strategy_group.addButton(self.rb_strategy_skip)

        c_layout.addWidget(self.rb_strategy_diff)
        c_layout.addWidget(lbl_diff_desc)
        c_layout.addWidget(self.rb_strategy_recreate)
        c_layout.addWidget(lbl_recreate_desc)
        c_layout.addWidget(self.rb_strategy_truncate)
        c_layout.addWidget(lbl_truncate_desc)
        c_layout.addWidget(self.rb_strategy_skip)
        c_layout.addWidget(lbl_skip_desc)

        # 危险警告框（当勾选先删后建时显示）
        self.warning_card = QFrame()
        self.warning_card.setObjectName("WarningCard")
        w_layout = QHBoxLayout(self.warning_card)
        w_layout.setContentsMargins(12, 10, 12, 10)
        w_layout.setSpacing(10)

        warn_icon = QLabel()
        warn_icon.setPixmap(get_pixmap("alert_triangle", "#d97706", 24))
        warn_icon.setAlignment(Qt.AlignTop)

        lbl_warn = QLabel("数据丢失风险提示：\n若选择【先删后建兜底方案】，且对应表设置为【仅迁移结构】（不迁移数据），目标表现存的所有数据将被永久清空！请谨慎选择。")
        lbl_warn.setStyleSheet("color: #b45309; font-weight: 600; line-height: 1.4;")
        w_layout.addWidget(warn_icon)
        w_layout.addWidget(lbl_warn, 1)
        c_layout.addWidget(self.warning_card)

        # 自动兜底复选框
        self.chk_auto_recreate_on_pk = QCheckBox("在智能增量更新时，若检测到主键变动无法直接 ALTER，自动允许执行先删后建兜底")
        self.chk_auto_recreate_on_pk.setChecked(True)
        c_layout.addWidget(self.chk_auto_recreate_on_pk)

        layout.addWidget(card)
        layout.addStretch()

        # 底部导航
        bottom_bar = QHBoxLayout()
        btn_prev = QPushButton("上一步")
        btn_prev.setIcon(get_icon("arrow_left", "#334155", 14))
        btn_prev.clicked.connect(lambda: self._set_current_step(1))
        bottom_bar.addWidget(btn_prev)

        bottom_bar.addStretch()

        self.btn_step3_next = QPushButton("下一步：方案确认与保存")
        self.btn_step3_next.setObjectName("PrimaryBtn")
        self.btn_step3_next.setIcon(get_icon("arrow_right", "#ffffff", 14))
        self.btn_step3_next.setLayoutDirection(Qt.RightToLeft)
        self.btn_step3_next.clicked.connect(self._goto_step4)
        bottom_bar.addWidget(self.btn_step3_next)

        layout.addLayout(bottom_bar)
        self.stacked_widget.addWidget(page)

    # ---------------- 步骤 4: 方案确认与保存 ----------------
    def _create_step4_widget(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setSpacing(14)

        card = QFrame()
        card.setObjectName("CardPanel")
        c_layout = QVBoxLayout(card)
        c_layout.setSpacing(12)

        lbl_title = QLabel("本次迁移任务配置总览")
        lbl_title.setStyleSheet("font-weight: bold; font-size: 15px;")
        c_layout.addWidget(lbl_title)

        self.lbl_summary_info = QLabel()
        self.lbl_summary_info.setStyleSheet("line-height: 1.6; font-size: 13px;")
        c_layout.addWidget(self.lbl_summary_info)

        # 方案保存与复用栏
        plan_action_box = QHBoxLayout()
        self.btn_save_plan = QPushButton("保存当前配置为迁移方案/规则（方便后续一键复用）")
        self.btn_save_plan.setIcon(get_icon("save", "#2563eb", 14))
        self.btn_save_plan.clicked.connect(self._on_save_plan)
        plan_action_box.addWidget(self.btn_save_plan)
        plan_action_box.addStretch()
        c_layout.addLayout(plan_action_box)

        layout.addWidget(card)

        # 清单快速预览卡片
        preview_card = QFrame()
        preview_card.setObjectName("CardPanel")
        p_layout = QVBoxLayout(preview_card)
        p_layout.addWidget(QLabel("待迁移对象清单详情："))
        self.txt_preview_objects = QPlainTextEdit()
        self.txt_preview_objects.setReadOnly(True)
        self.txt_preview_objects.setStyleSheet("background-color: #f8fafc; font-family: Consolas, monospace;")
        p_layout.addWidget(self.txt_preview_objects)
        layout.addWidget(preview_card, 1)

        # 底部导航
        bottom_bar = QHBoxLayout()
        btn_prev = QPushButton("上一步")
        btn_prev.setIcon(get_icon("arrow_left", "#334155", 14))
        btn_prev.clicked.connect(lambda: self._set_current_step(2))
        bottom_bar.addWidget(btn_prev)

        bottom_bar.addStretch()

        self.btn_start_migration = QPushButton("确认并开始自动迁移")
        self.btn_start_migration.setObjectName("PrimaryBtn")
        self.btn_start_migration.setIcon(get_icon("rocket", "#ffffff", 16))
        self.btn_start_migration.setStyleSheet("padding: 8px 24px; font-size: 14px; font-weight: 600;")
        self.btn_start_migration.clicked.connect(self._start_migration)
        bottom_bar.addWidget(self.btn_start_migration)

        layout.addLayout(bottom_bar)
        self.stacked_widget.addWidget(page)

    # ---------------- 步骤 5: 执行与实时监控 ----------------
    def _create_step5_widget(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setSpacing(12)

        card = QFrame()
        card.setObjectName("CardPanel")
        c_layout = QVBoxLayout(card)
        c_layout.setSpacing(10)

        # 状态与进度
        top_status_box = QHBoxLayout()
        top_status_box.setSpacing(8)
        self.lbl_exec_icon = QLabel()
        self.lbl_exec_icon.setPixmap(get_pixmap("rocket", "#2563eb", 18))
        self.lbl_exec_status = QLabel("正在准备执行迁移...")
        self.lbl_exec_status.setStyleSheet("font-size: 14px; font-weight: bold; color: #1e293b;")
        top_status_box.addWidget(self.lbl_exec_icon)
        top_status_box.addWidget(self.lbl_exec_status)
        top_status_box.addStretch()
        c_layout.addLayout(top_status_box)

        self.progress_bar = QProgressBar()
        self.progress_bar.setValue(0)
        c_layout.addWidget(self.progress_bar)

        self.lbl_exec_item = QLabel("")
        self.lbl_exec_item.setStyleSheet("color: #64748b; font-size: 12px;")
        c_layout.addWidget(self.lbl_exec_item)

        layout.addWidget(card)

        # 日志终端
        log_card = QFrame()
        log_card.setObjectName("CardPanel")
        l_layout = QVBoxLayout(log_card)
        l_layout.setSpacing(8)

        log_toolbar = QHBoxLayout()
        log_toolbar.addWidget(QLabel("实时执行日志控制台："))
        log_toolbar.addStretch()

        btn_copy_log = QPushButton("复制日志")
        btn_copy_log.setIcon(get_icon("copy", "#334155", 13))
        btn_copy_log.clicked.connect(self._copy_log)
        btn_export_log = QPushButton("导出日志文件")
        btn_export_log.setIcon(get_icon("download", "#334155", 13))
        btn_export_log.clicked.connect(self._export_log)
        btn_clear_log = QPushButton("清空")
        btn_clear_log.setIcon(get_icon("trash", "#334155", 13))
        btn_clear_log.clicked.connect(self._clear_log)

        log_toolbar.addWidget(btn_copy_log)
        log_toolbar.addWidget(btn_export_log)
        log_toolbar.addWidget(btn_clear_log)
        l_layout.addLayout(log_toolbar)

        self.log_console = QPlainTextEdit()
        self.log_console.setObjectName("LogConsole")
        self.log_console.setReadOnly(True)
        l_layout.addWidget(self.log_console)

        layout.addWidget(log_card, 1)

        # 底部控制栏
        bottom_bar = QHBoxLayout()
        self.btn_cancel_migration = QPushButton("中止迁移")
        self.btn_cancel_migration.setObjectName("DangerBtn")
        self.btn_cancel_migration.setIcon(get_icon("stop", "#ffffff", 14))
        self.btn_cancel_migration.clicked.connect(self._cancel_migration)
        bottom_bar.addWidget(self.btn_cancel_migration)

        bottom_bar.addStretch()

        self.btn_back_to_step2 = QPushButton("返回筛选对象与规则 (步骤2)")
        self.btn_back_to_step2.setIcon(get_icon("undo", "#334155", 14))
        self.btn_back_to_step2.setEnabled(False)
        self.btn_back_to_step2.clicked.connect(lambda: self._set_current_step(1))
        bottom_bar.addWidget(self.btn_back_to_step2)

        self.btn_finish_migration = QPushButton("完成并返回工具箱")
        self.btn_finish_migration.setObjectName("PrimaryBtn")
        self.btn_finish_migration.setIcon(get_icon("home", "#ffffff", 14))
        self.btn_finish_migration.setEnabled(False)
        self.btn_finish_migration.clicked.connect(self._on_finish_migration_to_toolbox)
        bottom_bar.addWidget(self.btn_finish_migration)

        layout.addLayout(bottom_bar)
        self.stacked_widget.addWidget(page)

    # ==================== 逻辑处理与导航 ====================

    def _update_step_indicator(self, current_step: int):
        self._current_step_idx = current_step
        for i, btn in enumerate(self.step_buttons):
            reachable = (i <= self._max_reached_step) and not self._step_nav_locked
            if i == current_step:
                style = STEP_NAV_STYLE_CURRENT
            elif i < current_step or reachable:
                style = STEP_NAV_STYLE_VISITED
            else:
                style = STEP_NAV_STYLE_LOCKED
            btn.setStyleSheet(style)
            # 执行期间整排禁用；未到达的步骤同样禁用
            btn.setEnabled((not self._step_nav_locked) and (i == current_step or reachable))
            btn.setCursor(Qt.PointingHandCursor if btn.isEnabled() else Qt.ArrowCursor)
            if self._step_nav_locked:
                btn.setToolTip("迁移任务执行中，暂不可切换步骤")
            elif i == current_step:
                btn.setToolTip("当前所处步骤")
            elif reachable:
                btn.setToolTip("点击回到该步骤")
            else:
                btn.setToolTip("请按顺序完成前面的步骤后解锁")

    def _on_step_nav_clicked(self, target_idx: int):
        """步骤指示器点击门控入口：按需复跑前置校验链，避免点出空页面。"""
        if self._step_nav_locked:
            return
        if target_idx == self._current_step_idx:
            return
        if not (0 <= target_idx < self.stacked_widget.count()):
            return
        if target_idx > self._max_reached_step:
            return

        # 回到步骤 1 无需任何校验，已填数据原样保留
        if target_idx == 0:
            self._set_current_step(0)
            return

        # 步骤 5（执行监控）只回看日志，无需复跑前置校验，避免闪切页面
        if target_idx == 4:
            self._set_current_step(4)
            return

        # 依次校验前置步骤，任一未通过则停留在当前页
        if not self._goto_step2():
            return
        if target_idx == 1:
            return
        if not self._goto_step3():
            return
        if target_idx == 2:
            return
        if not self._goto_step4():
            return
        self._set_current_step(3)

    def _on_finish_migration_to_toolbox(self):
        self._set_current_step(0)
        self.root_stack.setCurrentIndex(0)

    def _on_open_export(self):
        self.root_stack.setCurrentIndex(2)
        if self.export_widget.combo_src_db.count() == 0:
            self.export_widget._load_src_databases()

    def _set_current_step(self, step_idx: int):
        self.stacked_widget.setCurrentIndex(step_idx)
        # 记录已解锁的最远步骤（步骤5 执行监控由“开始迁移”触发，不参与点击解锁）
        if step_idx <= 3 and step_idx > self._max_reached_step:
            self._max_reached_step = step_idx
        self._update_step_indicator(step_idx)

    def _refresh_datasources(self):
        """刷新数据源下拉框"""
        self.all_datasources = self.storage.get_datasources()
        
        # 保存当前选中的 ID
        src_id = self.combo_src_ds.currentData()
        tgt_id = self.combo_tgt_ds.currentData()

        self.combo_src_ds.blockSignals(True)
        self.combo_tgt_ds.blockSignals(True)

        self.combo_src_ds.clear()
        self.combo_tgt_ds.clear()

        for ds in self.all_datasources:
            display = format_datasource_item(ds)
            self.combo_src_ds.addItem(display, ds["id"])
            self.combo_tgt_ds.addItem(display, ds["id"])

        self.combo_src_ds.blockSignals(False)
        self.combo_tgt_ds.blockSignals(False)

        # 数据源列表变化后立即同步两端数据库类型徽标
        self._update_db_type_labels()

        # 恢复选择或默认选择第一项与第二项
        if self.all_datasources:
            if src_id:
                idx = self.combo_src_ds.findData(src_id)
                if idx >= 0:
                    self.combo_src_ds.setCurrentIndex(idx)
            else:
                self.combo_src_ds.setCurrentIndex(0)
            self._load_src_databases()

            if tgt_id:
                idx = self.combo_tgt_ds.findData(tgt_id)
                if idx >= 0:
                    self.combo_tgt_ds.setCurrentIndex(idx)
            elif len(self.all_datasources) > 1:
                self.combo_tgt_ds.setCurrentIndex(1)
            else:
                self.combo_tgt_ds.setCurrentIndex(0)
            self._load_tgt_databases()
        else:
            # 无数据源时清空下拉并回落默认模式（SQL Server 默认 dbo）
            self.combo_src_db.clear_items()
            self.combo_tgt_db.clear_items()
            self._reset_schema_combo(getattr(self, "combo_src_schema", None), None)
            self._reset_schema_combo(getattr(self, "combo_tgt_schema", None), None)

        if hasattr(self, "export_widget") and self.export_widget:
            self.export_widget._refresh_datasources()

    def _get_selected_ds(self, combo: QComboBox) -> Optional[Dict[str, Any]]:
        ds_id = combo.currentData()
        if not ds_id:
            return None
        for ds in self.all_datasources:
            if ds["id"] == ds_id:
                return ds
        return None

    def _on_src_ds_changed(self):
        self._update_db_type_labels()
        # 数据源变了，原先的库名属于另一个服务器，必须丢弃重建，
        # 否则会用新数据源去连旧库名（库不存在 → 扫描失败 → 界面残留旧表）。
        self._load_src_databases(reset_db_text=True)

    def _update_db_type_labels(self):
        """同步来源端/目标端数据源的数据库类型徽标展示。"""
        for combo, label in (
            (getattr(self, "combo_src_ds", None), getattr(self, "lbl_src_db_type", None)),
            (getattr(self, "combo_tgt_ds", None), getattr(self, "lbl_tgt_db_type", None)),
        ):
            if combo is None or label is None:
                continue
            type_label = datasource_type_label(self._get_selected_ds(combo))
            label.setText(type_label or "-")

    def _current_target_db_type(self) -> str:
        """获取当前选中目标数据源的数据库类型，缺省按 SQL Server。"""
        ds = self._get_selected_ds(self.combo_tgt_ds)
        if ds:
            return ds.get("db_type") or "sqlserver"
        return "sqlserver"

    def _current_source_db_type(self) -> str:
        """获取当前选中来源数据源的数据库类型，缺省按 SQL Server。"""
        ds = self._get_selected_ds(self.combo_src_ds)
        if ds:
            return ds.get("db_type") or "sqlserver"
        return "sqlserver"

    def _on_tgt_ds_changed(self):
        self._update_db_type_labels()
        self._load_tgt_databases(reset_db_text=True)

    def _load_src_databases(self, reset_db_text: bool = False):
        """加载来源端数据库列表

        :param reset_db_text: 数据源发生切换时置 True，丢弃上一个数据源残留的
            库名，改由新数据源的真实库列表重新选定。
        """
        ds = self._get_selected_ds(self.combo_src_ds)
        if not ds:
            self.combo_src_db.set_databases([])
            self._reset_schema_combo(self.combo_src_schema, None)
            return
        if reset_db_text:
            self.combo_src_db.clear_items()
        try:
            with DatabaseConnection(ds, database=None) as conn:
                dbs = conn.get_databases()
                self.combo_src_db.set_databases(dbs)
            # 数据库列表就绪后联动加载模式
            self._load_src_schemas()
        except Exception as e:
            self.combo_src_db.set_databases([])
            self._reset_schema_combo(self.combo_src_schema, ds.get("db_type"))
            # 自动流程（启动/切换数据源触发），不弹模态框，落日志 + 状态栏
            logger.warning("无法获取来源端数据库列表：%s", e)
            Notifier.warning(
                self, "连接提示",
                f"无法获取来源端数据库列表：\n\n{e}",
                non_blocking=True,
            )

    def _load_tgt_databases(self, reset_db_text: bool = False):
        """加载目标端数据库列表

        :param reset_db_text: 数据源发生切换时置 True，丢弃上一个数据源残留的库名。
        """
        ds = self._get_selected_ds(self.combo_tgt_ds)
        if not ds:
            self.combo_tgt_db.set_databases([])
            self._reset_schema_combo(self.combo_tgt_schema, None)
            return
        if reset_db_text:
            self.combo_tgt_db.clear_items()
        try:
            with DatabaseConnection(ds, database=None) as conn:
                dbs = conn.get_databases()
                self.combo_tgt_db.set_databases(dbs)
            self._load_tgt_schemas()
        except Exception as e:
            # 允许手动输入新库名，不阻断，保留当前可能已输入的内容
            self.combo_tgt_db.set_databases([])
            self._reset_schema_combo(self.combo_tgt_schema, ds.get("db_type"))
            # 目标端同样属于自动流程，仅记录日志与状态栏提示
            logger.warning("无法获取目标端数据库列表：%s", e)
            Notifier.warning(
                self, "连接提示",
                f"无法获取目标端数据库列表：\n\n{e}",
                non_blocking=True,
            )

    # ---------------- 模式（Schema）选择 ----------------
    @staticmethod
    def _default_schema_for(db_type: Optional[str]) -> str:
        """按数据库类型返回默认模式名（SQL Server 历史数据默认 dbo）。"""
        try:
            return get_dialect(db_type).default_schema()
        except Exception:
            return "dbo"

    def _reset_schema_combo(self, combo, db_type: Optional[str]):
        """无数据源/无库时的模式下拉降级：保留默认模式文本。"""
        if combo is None:
            return
        default = self._default_schema_for(db_type)
        combo.set_schemas([], default_text=default)

    def _load_schemas_into(self, combo, ds: Optional[Dict[str, Any]], db: str, side: str):
        """加载指定端数据库的模式列表并默认选中 dbo（若存在）。"""
        if combo is None:
            return
        db_type = (ds or {}).get("db_type")
        default = self._default_schema_for(db_type)
        if not ds or not db:
            # 未选库时保留默认模式（如 dbo），允许用户先看到默认值
            combo.set_schemas([], default_text=default)
            return
        try:
            with DatabaseConnection(ds, database=db) as conn:
                schemas = conn.get_schemas()
            if default and default not in schemas:
                schemas = [default] + list(schemas)
            combo.set_schemas(schemas, default_text=default)
        except Exception as e:
            combo.set_schemas([], default_text=default)
            logger.warning("无法获取%s模式列表：%s", side, e)
            Notifier.warning(
                self, "连接提示",
                f"无法获取{side}模式列表：\n\n{e}",
                non_blocking=True,
            )

    def _load_src_schemas(self):
        ds = self._get_selected_ds(self.combo_src_ds)
        db = self.combo_src_db.currentText().strip()
        self._load_schemas_into(
            getattr(self, "combo_src_schema", None), ds, db, "来源端"
        )

    def _load_tgt_schemas(self):
        ds = self._get_selected_ds(self.combo_tgt_ds)
        db = self.combo_tgt_db.currentText().strip()
        self._load_schemas_into(
            getattr(self, "combo_tgt_schema", None), ds, db, "目标端"
        )

    def _current_source_schema(self) -> str:
        combo = getattr(self, "combo_src_schema", None)
        schema = combo.current_schema() if combo is not None else ""
        return schema or self._default_schema_for(self._current_source_db_type())

    def _current_target_schema(self) -> str:
        combo = getattr(self, "combo_tgt_schema", None)
        schema = combo.current_schema() if combo is not None else ""
        return schema or self._default_schema_for(self._current_target_db_type())


    def _load_source_objects(
        self,
        src_ds: Dict[str, Any],
        src_db: str,
        preserve_config: Optional[List[Dict[str, Any]]] = None,
        target_db_type: Optional[str] = None,
        src_schema: Optional[str] = None,
    ) -> bool:
        """从源数据库拉取表与视图对象清单并注入到选择器中

        契约：表格中呈现的对象必须始终与「本次扫描目标」一致。
        因此扫描失败时会清空旧清单，避免重扫/切换库后界面仍残留上一个库的表，
        让用户误以为「扫描成功但没变化」。
        """
        if src_schema is None:
            src_schema = self._current_source_schema()
        ds_label = format_datasource_item(src_ds) if src_ds else "(未指定)"
        schema_label = src_schema or "(默认)"

        # ---------------- 诊断埋点（SCAN_DIAG，排查「重扫不生效」专用） ----------------
        combo = getattr(self, "combo_src_db", None)
        logger.info(
            "SCAN_DIAG[1/4] 开始扫描 | 数据源id=%s 名称=%r 类型=%s host=%r port=%s | "
            "数据库参数=%r | 模式=%r | 库下拉项数=%s 当前文本=%r | 表格原有行数=%s",
            (src_ds or {}).get("id"), (src_ds or {}).get("name"),
            (src_ds or {}).get("db_type"), (src_ds or {}).get("host"),
            (src_ds or {}).get("port"),
            src_db, src_schema,
            combo.count() if combo is not None else "N/A",
            combo.currentText() if combo is not None else "N/A",
            self.object_selector.table.rowCount(),
        )

        def _fetch_view_sql(schema: str, name: str) -> str:
            with DatabaseConnection(src_ds, database=src_db) as c:
                ext = DatabaseMetadataExtractor(c)
                v_meta = ext.extract_view(schema, name)
                return v_meta.definition

        def _fetch_columns(schema: str, name: str):
            with DatabaseConnection(src_ds, database=src_db) as c:
                ext = DatabaseMetadataExtractor(c)
                table_meta = ext.extract_table(schema, name)
                return table_meta.columns

        try:
            with DatabaseConnection(src_ds, database=src_db) as conn:
                extractor = DatabaseMetadataExtractor(conn)
                # 记录「真正连上的是哪个库」，防止参数正确但连接落到默认库
                logger.info(
                    "SCAN_DIAG[2/4] 连接就绪 | 实际连接库=%r 方言类型=%r 抽取器类型=%r",
                    getattr(conn, "database", "N/A"),
                    getattr(conn, "db_type", "N/A"),
                    getattr(extractor, "db_type", "N/A"),
                )
                objects = extractor.list_objects(schema=src_schema)
        except Exception as e:
            # 失败必须清空旧清单，杜绝界面残留上一个库的旧对象
            rows_before = self.object_selector.table.rowCount()
            self.loaded_objects = []
            self.object_selector.load_objects([])
            self._loaded_ds_key = None
            logger.error(
                "SCAN_DIAG[3/4] 扫描失败（已清空旧清单 %d 行）| 数据源=%s 数据库=%r 模式=%r | "
                "%s: %s",
                rows_before, ds_label, src_db, src_schema,
                type(e).__name__, e,
            )
            Notifier.critical(
                self, "读取数据库对象失败",
                f"无法提取数据库对象元数据：\n\n"
                f"数据源：{ds_label}\n数据库：{src_db or '(未指定)'}\n模式：{schema_label}\n\n"
                f"错误信息：{e}",
            )
            return False

        # 记录 SQL 层真实返回的内容（数量 + 前若干个名字 + 涉及的模式集合）
        sample = [f"[{o.get('schema')}].[{o.get('name')}]" for o in objects[:8]]
        schemas_in_result = sorted({str(o.get("schema")) for o in objects})
        logger.info(
            "SCAN_DIAG[3/4] 元数据查询返回 %d 个对象 | 样例=%s | 结果中出现的模式=%s",
            len(objects), sample, schemas_in_result,
        )

        # UI 注入阶段：必须纳入异常保护。
        # Qt 会吞掉槽函数里的异常，若不在此捕获，渲染出错时界面会静默保留旧表，
        # 表现为「点了重新扫描但表格毫无变化」，且没有任何报错线索。
        old_objects = self.loaded_objects
        old_key = self._loaded_ds_key
        try:
            self.loaded_objects = objects
            self.object_selector.set_source_view_fetcher(_fetch_view_sql)
            self.object_selector.set_column_fetcher(_fetch_columns)
            # 同步源/目标数据库类型，供表结构对照做跨库类型映射
            self.object_selector.set_db_types(
                (src_ds or {}).get("db_type", "sqlserver"),
                target_db_type or self._current_target_db_type(),
            )
            self.object_selector.load_objects(objects, preserve_config=preserve_config)
        except Exception as e:
            # 回滚到注入前状态，避免界面处于「数据与表格不一致」的中间态
            self.loaded_objects = old_objects
            self._loaded_ds_key = old_key
            logger.exception(
                "SCAN_DIAG[4/4] 表格渲染失败 | 数据源=%s 数据库=%r 模式=%r 待渲染对象数=%d | "
                "%s: %s",
                ds_label, src_db, src_schema, len(objects),
                type(e).__name__, e,
            )
            Notifier.critical(
                self, "界面刷新失败",
                f"已成功读取到 {len(objects)} 个对象，但刷新表格时出错：\n\n"
                f"数据源：{ds_label}\n数据库：{src_db or '(未指定)'}\n模式：{schema_label}\n\n"
                f"错误信息：{type(e).__name__}: {e}",
            )
            return False

        self._loaded_ds_key = (src_ds["id"], src_db, src_schema)

        # 统计「表格真实可见行数」——这正是用户眼睛看到的数量。
        # 若与 objects 数量不一致，说明表格处于隐藏行/过滤状态（最常见：没重置搜索框）。
        total_rows = self.object_selector.table.rowCount()
        visible_rows = sum(
            1 for r in range(total_rows) if not self.object_selector.table.isRowHidden(r)
        )
        search_text = getattr(self.object_selector, "edit_search", None)
        search_kw = search_text.text() if search_text is not None else ""
        logger.info(
            "SCAN_DIAG[4/4] 已注入表格 | 扫描结果=%d 表格行数=%d 可见行数=%d | "
            "搜索过滤词=%r | 缓存键=%r",
            len(objects), total_rows, visible_rows, search_kw, self._loaded_ds_key,
        )
        if visible_rows < total_rows:
            logger.warning(
                "SCAN_DIAG[4/4] 表格存在被隐藏的行！共 %d 行中有 %d 行不可见，"
                "搜索过滤词=%r。用户看到的对象数会少于实际扫描结果。",
                total_rows, total_rows - visible_rows, search_kw,
            )
        elif search_kw:
            # 重建表格会重置隐藏状态，但搜索框里的旧过滤词仍然保留着。
            # 这会让人误以为「过滤生效」而实际全部可见，属于易混淆的界面状态。
            logger.warning(
                "SCAN_DIAG[4/4] 搜索框残留旧过滤词=%r，但表格已重建为全部可见（%d 行）；"
                "该过滤词对本次结果未生效，请清空搜索框或重新输入以免误判。",
                search_kw, total_rows,
            )

        if not objects:
            logger.warning(
                "源库 %s（数据源=%s，模式=%s）未发现任何表或视图；"
                "若该库确实有表，请检查上方 SCAN_DIAG 日志中的「实际连接库」与「模式」是否正确",
                src_db, ds_label, schema_label,
            )
            Notifier.warning(
                self, "未发现任何对象",
                f"在以下位置未发现任何表或视图：\n\n"
                f"数据源：{ds_label}\n数据库：{src_db or '(未指定)'}\n模式：{schema_label}\n\n"
                f"请确认：① 数据库名称是否选中了正确的库；"
                f"② 模式（Schema）是否正确（SQL Server 通常为 dbo）。",
            )
        return True

    def _goto_step2(self) -> bool:
        src_ds = self._get_selected_ds(self.combo_src_ds)
        tgt_ds = self._get_selected_ds(self.combo_tgt_ds)
        src_db = self.combo_src_db.currentText().strip()
        tgt_db = self.combo_tgt_db.currentText().strip()

        if not src_ds or not tgt_ds:
            Notifier.warning(self, "提示", "请选择来源和目标数据源！如果尚未配置，请点击右上角【数据源配置】。")
            return False
        if not src_db:
            Notifier.warning(self, "提示", "请选择来源数据库！")
            return False
        if not tgt_db:
            Notifier.warning(self, "提示", "请选择或输入目标数据库！")
            return False

        current_key = (src_ds["id"], src_db, self._current_source_schema())
        # 诊断埋点：缓存键对比是「进入步骤2却不重新拉取」的唯一开关
        logger.info(
            "SCAN_DIAG[goto2] 缓存键对比 | 已有=%r 本次=%r 命中缓存=%s 表格有对象=%s",
            self._loaded_ds_key, current_key,
            self._loaded_ds_key == current_key,
            self.object_selector.has_objects(),
        )
        # 如果来源数据源、库与模式均未变，且已经载入过对象，完整保留用户已做的所有勾选、模式与SQL调整直接进入步骤2
        if self._loaded_ds_key == current_key and self.object_selector.has_objects():
            # 目标库类型可能已变更，需同步给结构对照模块
            self.object_selector.set_db_types(
                src_ds.get("db_type", "sqlserver"),
                tgt_ds.get("db_type", "sqlserver"),
            )
            self._set_current_step(1)
            return True

        if not self._load_source_objects(
            src_ds, src_db, target_db_type=tgt_ds.get("db_type", "sqlserver")
        ):
            return False

        self._set_current_step(1)
        return True

    def _on_rescan_step2_objects(self):
        """步骤2中手动重新扫描源库并保留现有规则与SQL自定义"""
        src_ds = self._get_selected_ds(self.combo_src_ds)
        src_db = self.combo_src_db.currentText().strip()
        # 诊断埋点：确认按钮真的被触发，并记录点击瞬间的界面状态
        logger.info(
            "SCAN_DIAG[0/4] 点击「重新扫描源库」 | 数据源=%r 库文本=%r 模式=%r 当前步骤=%s",
            (src_ds or {}).get("name"), src_db,
            self._current_source_schema(), self._current_step_idx,
        )
        if not src_ds or not src_db:
            logger.warning(
                "SCAN_DIAG[0/4] 重扫被拦截：数据源未选择或库文本为空"
            )
            Notifier.warning(self, "提示", "请先在第一步选择有效的来源数据源与数据库！")
            return

        current_configs = self.object_selector.get_all_objects_config()
        tgt_ds = self._get_selected_ds(self.combo_tgt_ds)
        if self._load_source_objects(
            src_ds, src_db, preserve_config=current_configs,
            target_db_type=(tgt_ds or {}).get("db_type", "sqlserver"),
        ):
            Notifier.information(
                self, "重新扫描成功",
                "已从源数据库重新获取最新表与视图列表，并为您完整保留了已有的规则设置与SQL调整！"
            )

    def _goto_step3(self) -> bool:
        selected = self.object_selector.get_selected_objects()
        if not selected:
            Notifier.warning(self, "提示", "请至少勾选一个要迁移的表或视图！")
            return False
        self._set_current_step(2)
        return True

    def _get_current_strategy(self) -> str:
        if self.rb_strategy_recreate.isChecked():
            return "recreate"
        elif self.rb_strategy_truncate.isChecked():
            return "truncate"
        elif self.rb_strategy_skip.isChecked():
            return "skip"
        return "diff"

    def _goto_step4(self) -> bool:
        src_ds = self._get_selected_ds(self.combo_src_ds)
        tgt_ds = self._get_selected_ds(self.combo_tgt_ds)
        src_db = self.combo_src_db.currentText().strip()
        tgt_db = self.combo_tgt_db.currentText().strip()
        src_schema = self._current_source_schema()
        tgt_schema = self._current_target_schema()
        strategy = self._get_current_strategy()
        selected = self.object_selector.get_selected_objects()

        if not selected:
            Notifier.warning(self, "提示", "请至少勾选一个要迁移的表或视图！")
            return False

        strat_name = {
            "diff": "智能增量比对更新 (Smart Alter / Diff)",
            "recreate": "表结构先删后建兜底方案 (Drop and Recreate)",
            "truncate": "仅数据先删后增 (Truncate and Reload)",
            "skip": "目标已存在则跳过 (Skip If Exists)"
        }[strategy]

        tables = [o for o in selected if o.get("type") == "TABLE"]
        views = [o for o in selected if o.get("type") == "VIEW"]
        tables_with_data = [t for t in tables if t.get("migrate_data")]
        tables_schema_only = [t for t in tables if not t.get("migrate_data")]
        views_with_custom_sql = [v for v in views if v.get("custom_sql")]

        custom_view_info = f"，其中自定义SQL: <b>{len(views_with_custom_sql)}</b> 个" if views_with_custom_sql else ""
        src_str = (
            f"{format_datasource_item(src_ds)}" if src_ds else "(未指定)"
        )
        tgt_str = (
            f"{format_datasource_item(tgt_ds)}" if tgt_ds else "(未指定)"
        )
        summary_text = f"""
        <b>来源环境：</b> {src_str} → 数据库: <code>{src_db or '(未指定)'}</code> → 模式: <code>{src_schema or '(默认)'}</code><br>
        <b>目标环境：</b> {tgt_str} → 数据库: <code>{tgt_db or '(未指定)'}</code> → 模式: <code>{tgt_schema or '(默认)'}</code><br>
        <b>冲突处理策略：</b> <font color="#2563eb"><b>{strat_name}</b></font><br>
        <b>待迁移对象：</b> 共 <b>{len(selected)}</b> 项<br>
        &nbsp;&nbsp;• 普通表: <b>{len(tables)}</b> 张（包含数据: <b>{len(tables_with_data)}</b> 张，仅结构: <b>{len(tables_schema_only)}</b> 张）<br>
        &nbsp;&nbsp;• 视图: <b>{len(views)}</b> 个（<font color="#7c3aed"><b>强制仅迁移结构定义</b></font>{custom_view_info}）
        """
        self.lbl_summary_info.setText(summary_text.strip())

        # 清单文本详情
        lines = []
        lines.append(f"=== 表清单 ({len(tables)} 张) ===")
        for t in tables:
            mode_tag = "[结构+数据]" if t.get("migrate_data") else "[仅结构]"
            lines.append(f"TABLE: [{t['schema']}].[{t['name']}]  {mode_tag}")

        lines.append(f"\n=== 视图清单 ({len(views)} 个) ===")
        for v in views:
            custom_tag = " [自定义SQL]" if v.get("custom_sql") else " [源库定义]"
            lines.append(f"VIEW:  [{v['schema']}].[{v['name']}]  [仅结构]{custom_tag}")

        self.txt_preview_objects.setPlainText("\n".join(lines))
        self._set_current_step(3)
        return True

    def _on_save_plan(self):
        """保存当前配置为方案/规则（支持选择并覆盖已有规则）"""
        dlg = SavePlanDialog(storage=self.storage, current_plan_id=self.current_plan_id, parent=self)
        if dlg.exec() != QDialog.Accepted:
            return

        plan_id, plan_name = dlg.get_save_target()
        if not plan_name:
            return

        src_ds = self._get_selected_ds(self.combo_src_ds)
        tgt_ds = self._get_selected_ds(self.combo_tgt_ds)
        src_db = self.combo_src_db.currentText().strip()
        tgt_db = self.combo_tgt_db.currentText().strip()
        strategy = self._get_current_strategy()
        selected = self.object_selector.get_selected_objects()

        plan_data = {
            "id": plan_id,
            "name": plan_name,
            "source_ds_id": src_ds["id"] if src_ds else None,
            "target_ds_id": tgt_ds["id"] if tgt_ds else None,
            "source_db": src_db,
            "target_db": tgt_db,
            "source_schema": self._current_source_schema(),
            "target_schema": self._current_target_schema(),
            "strategy": strategy,
            "objects_config": selected
        }

        try:
            saved_id = self.storage.save_plan(plan_data)
            self.current_plan_id = saved_id
            Notifier.information(
                self, "成功",
                f"迁移方案/规则 [{plan_name}] 已成功保存！随时可在【方案管理】中复用。"
            )
        except Exception as e:
            Notifier.critical(self, "保存失败", f"保存方案/规则出错: {e}")

    def _open_plan_dialog(self):
        dlg = PlanDialog(self, plan_type="migration")
        dlg.plan_loaded.connect(self._load_saved_plan)
        dlg.exec()

    def _load_saved_plan(self, plan: Dict[str, Any]):
        """从已保存的方案中加载并还原所有配置"""
        self.current_plan_id = plan.get("id")
        self._refresh_datasources()
        
        # 1. 选中数据源
        if plan.get("source_ds_id"):
            idx = self.combo_src_ds.findData(plan["source_ds_id"])
            if idx >= 0:
                self.combo_src_ds.setCurrentIndex(idx)
        if plan.get("target_ds_id"):
            idx = self.combo_tgt_ds.findData(plan["target_ds_id"])
            if idx >= 0:
                self.combo_tgt_ds.setCurrentIndex(idx)

        # 2. 数据库
        self._load_src_databases()
        self._load_tgt_databases()
        src_db_idx = self.combo_src_db.findText(plan.get("source_db", ""))
        if src_db_idx >= 0:
            self.combo_src_db.setCurrentIndex(src_db_idx)
        else:
            self.combo_src_db.setCurrentText(plan.get("source_db", ""))

        tgt_db_idx = self.combo_tgt_db.findText(plan.get("target_db", ""))
        if tgt_db_idx >= 0:
            self.combo_tgt_db.setCurrentIndex(tgt_db_idx)
        else:
            self.combo_tgt_db.setCurrentText(plan.get("target_db", ""))

        # 2.1 模式（Schema）：列表就绪后按方案还原，缺省回落方言默认（dbo）
        self._load_src_schemas()
        self._load_tgt_schemas()
        if plan.get("source_schema"):
            self.combo_src_schema.set_schemas(
                [self.combo_src_schema.itemText(i) for i in range(self.combo_src_schema.count())],
                default_text=plan["source_schema"],
            )
        if plan.get("target_schema"):
            self.combo_tgt_schema.set_schemas(
                [self.combo_tgt_schema.itemText(i) for i in range(self.combo_tgt_schema.count())],
                default_text=plan["target_schema"],
            )

        # 3. 策略
        strat = plan.get("strategy", "diff")
        if strat == "recreate":
            self.rb_strategy_recreate.setChecked(True)
        elif strat == "truncate":
            self.rb_strategy_truncate.setChecked(True)
        elif strat == "skip":
            self.rb_strategy_skip.setChecked(True)
        else:
            self.rb_strategy_diff.setChecked(True)

        # 4. 加载对象列表并恢复选择
        src_ds = self._get_selected_ds(self.combo_src_ds)
        src_db = self.combo_src_db.currentText().strip()
        if src_ds and src_db:
            if self._load_source_objects(src_ds, src_db):
                self.object_selector.restore_selection(plan.get("objects_config", []))

        # 确保切换到迁移页面并直接跳转到确认步骤
        self.root_stack.setCurrentIndex(1)
        self._goto_step4()
        Notifier.information(self, "方案已载入", f"已成功载入方案 [{plan.get('name')}]，已为您自动定位到确认页！")

    def _open_datasource_dialog(self):
        dlg = DataSourceDialog(self)
        dlg.exec()
        self._refresh_datasources()
        if hasattr(self, "export_widget") and self.export_widget:
            self.export_widget._refresh_datasources()

    # ---------------- 开始迁移与异步执行 ----------------
    def _start_migration(self):
        strategy = self._get_current_strategy()
        selected = self.object_selector.get_selected_objects()
        has_recreate = (strategy == "recreate")

        # 危险操作确认弹窗
        if has_recreate:
            ans = Notifier.warning(
                self, "高风险操作二次确认",
                "您当前选择了【表结构先删后建兜底方案】！\n目标表如果存在，将被 DROP 彻底删除并重建。\n"
                "若未勾选“迁移数据”，目标表现存数据将全部清空且无法恢复！\n\n确定要继续执行吗？",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No
            )
            if ans != QMessageBox.Yes:
                return
        elif strategy == "truncate":
            tables_to_reload = [
                o for o in selected
                if o.get("type", "TABLE") == "TABLE" and o.get("migrate_data")
            ]
            if tables_to_reload:
                ans = Notifier.warning(
                    self, "数据覆盖二次确认",
                    f"您当前选择了【仅数据先删后增 (Truncate and Reload)】！\n"
                    f"其中 {len(tables_to_reload)} 张目标库已存在的表，其现有数据将被【全部清空】\n"
                    f"后按源表数据重新写入（表结构、索引与约束保持不变）。\n\n确定要继续执行吗？",
                    QMessageBox.Yes | QMessageBox.No,
                    QMessageBox.No
                )
                if ans != QMessageBox.Yes:
                    return

        src_ds = self._get_selected_ds(self.combo_src_ds)
        tgt_ds = self._get_selected_ds(self.combo_tgt_ds)
        src_db = self.combo_src_db.currentText().strip()
        tgt_db = self.combo_tgt_db.currentText().strip()

        config = MigrationTaskConfig(
            source_ds=src_ds,
            target_ds=tgt_ds,
            source_db=src_db,
            target_db=tgt_db,
            strategy=strategy,
            objects=selected,
            source_schema=self._current_source_schema(),
            target_schema=self._current_target_schema(),
        )

        # 界面初始化
        self._step_nav_locked = True
        self._max_reached_step = max(self._max_reached_step, 4)  # 执行过任务后步骤5 可回看
        self._set_current_step(4)
        self.progress_bar.setValue(0)
        self.lbl_exec_icon.setPixmap(get_pixmap("rocket", "#2563eb", 18))
        self.lbl_exec_status.setText("迁移任务正在执行中...")
        self.lbl_exec_status.setStyleSheet("font-size: 14px; font-weight: bold; color: #2563eb;")
        self.log_console.clear()
        self.btn_cancel_migration.setEnabled(True)
        self.btn_back_to_step2.setEnabled(False)
        self.btn_finish_migration.setEnabled(False)

        # 启动后台线程
        self.current_worker = MigrationWorkerThread(config)
        self.current_worker.sig_log.connect(self._append_log)
        self.current_worker.sig_progress.connect(self._on_worker_progress)
        self.current_worker.sig_finished.connect(self._on_worker_finished)
        self.current_worker.start()

    def _cancel_migration(self):
        if self.current_worker and self.current_worker.isRunning():
            self.current_worker.cancel()
            self.btn_cancel_migration.setEnabled(False)

    @Slot(str, str)
    def _append_log(self, level: str, msg: str):
        now_str = datetime.now().strftime("%H:%M:%S")
        color_map = {
            "INFO": "#f8fafc",
            "WARN": "#fbbf24",
            "ERROR": "#f87171",
            "DEBUG": "#94a3b8"
        }
        color = color_map.get(level, "#f8fafc")
        html = f"<span style='color: #64748b;'>[{now_str}]</span> <span style='color: {color}; font-weight: bold;'>[{level}]</span> <span style='color: {color};'>{msg}</span>"
        self.log_console.appendHtml(html)
        self.log_console.moveCursor(QTextCursor.End)

    @Slot(int, int, str)
    def _on_worker_progress(self, current: int, total: int, text: str):
        pct = int((current / total) * 100) if total > 0 else 0
        self.progress_bar.setValue(pct)
        self.lbl_exec_item.setText(f"进度: ({current}/{total}) - {text}")

    @Slot(bool, dict)
    def _on_worker_finished(self, success: bool, summary: dict):
        self._step_nav_locked = False
        self._update_step_indicator(self._current_step_idx)
        self.progress_bar.setValue(100)
        self.btn_cancel_migration.setEnabled(False)
        self.btn_back_to_step2.setEnabled(True)
        self.btn_finish_migration.setEnabled(True)

        if success and summary.get("failed_count", 0) == 0:
            self.lbl_exec_icon.setPixmap(get_pixmap("check_circle", "#16a34a", 18))
            self.lbl_exec_status.setText("迁移全部圆满完成！")
            self.lbl_exec_status.setStyleSheet("font-size: 14px; font-weight: bold; color: #16a34a;")
            Notifier.information(
                self, "迁移完成",
                f"恭喜！所有选定对象已成功迁移完成。\n"
                f"表: {summary.get('tables_processed', 0)} 张\n"
                f"视图: {summary.get('views_processed', 0)} 个\n"
                f"写入数据行数: {summary.get('total_rows_copied', 0):,} 行\n"
                f"总耗时: {summary.get('elapsed_seconds', 0)} 秒"
            )
        else:
            self.lbl_exec_icon.setPixmap(get_pixmap("alert_triangle", "#dc2626", 18))
            self.lbl_exec_status.setText(f"迁移完成，部分对象存在异常 (失败 {summary.get('failed_count', 0)} 项)")
            self.lbl_exec_status.setStyleSheet("font-size: 14px; font-weight: bold; color: #dc2626;")
            Notifier.warning(
                self, "执行告警",
                f"迁移已结束，但有 {summary.get('failed_count', 0)} 个对象失败。\n"
                f"详情请检查下方控制台日志。"
            )

    def _copy_log(self):
        text = self.log_console.toPlainText()
        from PySide6.QtGui import QGuiApplication
        QGuiApplication.clipboard().setText(text)
        Notifier.information(self, "提示", "日志已复制到剪贴板！")

    def _export_log(self):
        text = self.log_console.toPlainText()
        default_name = f"migration_log_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log"
        default_path = str(AppConfig.get_logs_dir() / default_name)
        
        path, _ = QFileDialog.getSaveFileName(self, "导出迁移日志", default_path, "Log Files (*.log);;Text Files (*.txt)")
        if path:
            try:
                with open(path, "w", encoding="utf-8") as f:
                    f.write(text)
                Notifier.information(self, "成功", f"日志已成功导出至:\n{path}")
            except Exception as e:
                Notifier.critical(self, "失败", f"导出日志失败: {e}")

    def _clear_log(self):
        self.log_console.clear()
