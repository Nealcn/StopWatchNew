"""设置对话框 — 分组模块化排版"""
from PyQt5.QtWidgets import (
    QApplication, QDialog, QVBoxLayout, QHBoxLayout,
    QLineEdit, QTextEdit, QCheckBox, QPushButton,
    QLabel, QGroupBox, QWidget, QComboBox,
    QScrollArea, QFrame, QSizePolicy,
)
from PyQt5.QtCore import Qt
from PyQt5.QtGui import QPainter, QColor, QPen, QCursor
from ..config import AppConfig, TRANSLATION_STYLES, normalize_translation_style
from ..themes import BALL_THEMES, DEFAULT_THEME, normalize_theme_key, theme_rgba


class _ThemeSwatch(QWidget):
    """设置页色系预览小圆点"""
    def __init__(self, parent=None):
        super().__init__(parent)
        self._color = QColor(*theme_rgba(DEFAULT_THEME))
        self.setFixedSize(30, 30)

    def set_rgba(self, rgba):
        self._color = QColor(*rgba)
        self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        c = QColor(self._color)
        c.setAlpha(255)
        p.setBrush(c)
        p.setPen(QPen(c.darker(118), 1))
        p.drawEllipse(5, 5, 20, 20)


class _PasswordLine(QWidget):
    """带显示/隐藏按钮的密码输入框"""
    def __init__(self, text="", placeholder=""):
        super().__init__()
        self._visible = False
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        self._edit = QLineEdit(text)
        self._edit.setPlaceholderText(placeholder)
        self._edit.setEchoMode(QLineEdit.Password)
        self._btn = QPushButton("👁")
        self._btn.setFixedSize(28, 28)
        self._btn.setToolTip("显示/隐藏")
        self._btn.clicked.connect(self._toggle)
        layout.addWidget(self._edit)
        layout.addWidget(self._btn)

    def _toggle(self):
        self._visible = not self._visible
        self._edit.setEchoMode(QLineEdit.Normal if self._visible else QLineEdit.Password)

    def text(self):
        return self._edit.text()

    def setText(self, t):
        self._edit.setText(t)

    def clear(self):
        self._edit.clear()


class SettingsDialog(QDialog):
    def __init__(self, config: AppConfig, parent=None):
        super().__init__(parent)
        self._config = config
        self._changed = False
        self.setWindowTitle("VoiceStick 设置")
        # 可调整大小 + 内容区滚动；初始尺寸按屏幕可用区域夹取，避免在
        # 小屏 / 125% 等高缩放下（如 816 逻辑高度）窗口上下超出屏幕、
        # 底部保存/取消按钮看不见。
        screen = None
        if parent is not None and hasattr(parent, "screen"):
            screen = parent.screen()
        if screen is None:
            screen = QApplication.screenAt(QCursor.pos()) or QApplication.primaryScreen()
        avail = screen.availableGeometry() if screen is not None else None
        if avail is not None:
            # 上下预留标题栏与边距空间；内容区自带滚动条，压缩高度不丢控件
            max_w = max(480, avail.width() - 64)
            max_h = max(360, avail.height() - 72)
            w = min(660, max_w)
            h = min(820, max_h)
            x = avail.x() + max(0, (avail.width() - w) // 2)
            y = avail.y() + 36 + max(0, (avail.height() - 72 - h) // 2)
        else:
            w, h, x, y = 660, 820, 0, 0
        self.setMinimumSize(min(620, w), min(520, h))
        self.resize(w, h)
        if avail is not None:
            self.move(x, y)
        self._setup_ui()

    # ---- 统一样式 ----

    STYLE = """
        QDialog { background: #f5f6f8; }
        QScrollArea { background: transparent; border: none; }
        QWidget#formContent { background: transparent; }
        QWidget#buttonBar {
            background: #ffffff;
            border-top: 1px solid #e4e8ed;
        }

        QGroupBox {
            font-weight: 600;
            font-size: 13px;
            color: #34404d;
            background: #ffffff;
            border: 1px solid #e4e8ed;
            border-radius: 10px;
            margin-top: 4px;
            /* 标题画在卡片内部，避免被圆角边框裁掉 */
            padding: 30px 14px 14px 14px;
        }
        QGroupBox::title {
            subcontrol-origin: padding;
            subcontrol-position: top left;
            left: 14px;
            top: 7px;
            padding: 0 2px;
            color: #3a4654;
        }

        QLabel { color: #4a5764; font-size: 13px; }

        QLineEdit, QTextEdit, QComboBox {
            background: #ffffff;
            border: 1px solid #d6dbe2;
            border-radius: 6px;
            padding: 5px 9px;
            font-size: 13px;
            color: #1f2933;
            selection-background-color: #2f88d8;
        }
        QLineEdit { min-height: 22px; }
        QLineEdit:focus, QTextEdit:focus, QComboBox:focus {
            border: 1px solid #3d9be9;
            background: #fbfdff;
        }
        QLineEdit:disabled, QTextEdit:disabled {
            background: #f2f4f7; color: #9aa5b1;
        }

        QCheckBox { font-size: 13px; color: #2c3742; spacing: 8px; }

        QPushButton {
            background: #ffffff;
            border: 1px solid #d0d6dd;
            border-radius: 6px;
            padding: 6px 18px;
            font-size: 13px;
            color: #2c3742;
        }
        QPushButton:hover { background: #f2f6fb; border-color: #b9c4cf; }
        QPushButton:pressed { background: #e6eef7; }
        QPushButton#primaryButton {
            background: #2f88d8;
            border: 1px solid #2f88d8;
            color: #ffffff;
            font-weight: 600;
        }
        QPushButton#primaryButton:hover { background: #2a7cc4; border-color: #2a7cc4; }
        QPushButton#primaryButton:pressed { background: #256ba8; }

        QScrollBar:vertical {
            background: transparent;
            width: 10px;
            margin: 2px;
        }
        QScrollBar::handle:vertical {
            background: #cbd3db;
            border-radius: 4px;
            min-height: 30px;
        }
        QScrollBar::handle:vertical:hover { background: #b3bec9; }
        QScrollBar::add-line, QScrollBar::sub-line { height: 0; }
        QScrollBar::add-page, QScrollBar::sub-page { background: transparent; }
    """

    # ---- 统一表单行：左侧标签固定宽度 ----
    @staticmethod
    def _row(widget, label=""):
        """标准表单行：标签 + 控件水平排列"""
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(10)
        if label:
            lbl = QLabel(label)
            lbl.setFixedWidth(96)
            lbl.setAlignment(Qt.AlignRight | Qt.AlignTop)
            lbl.setContentsMargins(0, 6, 0, 0)
            row.addWidget(lbl)
        row.addWidget(widget, 1)
        return row

    @staticmethod
    def _row_check(widget):
        """复选框行：与标签列左边缘对齐"""
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.addSpacing(106)  # 96 标签宽 + 10 间距
        row.addWidget(widget)
        row.addStretch()
        return row

    # ---- 构建 ----

    def _setup_ui(self):
        self.setStyleSheet(self.STYLE)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)

        content = QWidget()
        content.setObjectName("formContent")
        outer = QVBoxLayout(content)
        outer.setSpacing(12)
        outer.setContentsMargins(16, 6, 16, 16)

        # ========== 0. 外观 ==========
        appear_box = QGroupBox("外观")
        appear_layout = QVBoxLayout(appear_box)
        appear_layout.setSpacing(10)
        appear_layout.setContentsMargins(10, 12, 10, 10)
        self._theme_combo = QComboBox()
        for key, meta in BALL_THEMES.items():
            self._theme_combo.addItem(meta["name"], key)
        cur_theme = normalize_theme_key(self._config.floatball_theme)
        idx = self._theme_combo.findData(cur_theme)
        self._theme_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self._theme_combo.setToolTip("调整悬浮球、贴边窄条与按钮的色系")
        self._theme_swatch = _ThemeSwatch()
        self._theme_swatch.set_rgba(theme_rgba(cur_theme))
        self._theme_combo.currentIndexChanged.connect(self._on_theme_changed)
        theme_wrap = QWidget()
        theme_row = QHBoxLayout(theme_wrap)
        theme_row.setContentsMargins(0, 0, 0, 0)
        theme_row.setSpacing(8)
        theme_row.addWidget(self._theme_combo, 1)
        theme_row.addWidget(self._theme_swatch)
        appear_layout.addLayout(self._row(theme_wrap, "悬浮球色系："))
        outer.addWidget(appear_box)

        # ========== 1. 语音识别 ==========
        asr_box = QGroupBox("语音识别")
        asr_layout = QVBoxLayout(asr_box)
        asr_layout.setSpacing(10)
        asr_layout.setContentsMargins(10, 12, 10, 10)
        self._asr_url = QLineEdit(self._config.asr_server_url)
        self._asr_url.setPlaceholderText("wss://openspeech.bytedance.com/api/v3/sauc/bigmodel")
        asr_layout.addLayout(self._row(self._asr_url, "ASR 服务器："))
        self._asr_key = _PasswordLine(self._config.asr_api_key, "火山引擎控制台的 APP Key")
        asr_layout.addLayout(self._row(self._asr_key, "API Key："))
        outer.addWidget(asr_box)

        # ========== 2. 输入配置 ==========
        inp_box = QGroupBox("输入配置")
        inp_layout = QVBoxLayout(inp_box)
        inp_layout.setSpacing(10)
        inp_layout.setContentsMargins(10, 12, 10, 10)
        self._paste_check = QCheckBox("自动复制文字")
        self._paste_check.setChecked(self._config.paste_on_final)
        self._paste_check.setToolTip("识别完成后自动复制到剪贴板，你手动 Ctrl+V 粘贴")
        inp_layout.addLayout(self._row_check(self._paste_check))
        self._paired_ids = QLineEdit(", ".join(self._config.paired_device_ids))
        self._paired_ids.setPlaceholderText("例如: E3F6, A1B2")
        inp_layout.addLayout(self._row(self._paired_ids, "已配对设备："))
        outer.addWidget(inp_box)

        # ========== 3. LLM 大模型 ==========
        llm_box = QGroupBox("LLM 大模型")
        llm_layout = QVBoxLayout(llm_box)
        llm_layout.setSpacing(10)
        llm_layout.setContentsMargins(10, 12, 10, 10)
        self._llm_url = QLineEdit(self._config.llm_base_url)
        self._llm_url.setPlaceholderText("https://api.deepseek.com/v1")
        llm_layout.addLayout(self._row(self._llm_url, "API 地址："))
        self._llm_key = _PasswordLine(self._config.llm_api_key, "sk-...")
        llm_layout.addLayout(self._row(self._llm_key, "API Key："))
        self._llm_model = QLineEdit(self._config.llm_model)
        self._llm_model.setPlaceholderText("deepseek-chat")
        self._llm_model.setToolTip(
            "自动成稿建议用 deepseek-chat；deepseek-flash 会走思考模式，更慢且有返回空内容的风险")
        llm_layout.addLayout(self._row(self._llm_model, "模型："))
        outer.addWidget(llm_box)

        # ========== 4. 成稿 ==========
        # 自动成稿与悬浮球「成稿」按钮共用一份提示词，但开关相互独立
        auto_box = QGroupBox("成稿")
        auto_layout = QVBoxLayout(auto_box)
        auto_layout.setSpacing(10)
        auto_layout.setContentsMargins(10, 12, 10, 10)
        self._auto_polish_check = QCheckBox("识别完成后自动成稿（失败时静默用原文）")
        self._auto_polish_check.setChecked(self._config.enable_auto_polish)
        self._auto_polish_check.setToolTip(
            "关闭后识别完成不再自动整理，仅使用原始识别文字；不影响下方成稿按钮显隐")
        auto_layout.addLayout(self._row_check(self._auto_polish_check))
        self._polish_button_check = QCheckBox("显示悬浮球「成稿」按钮")
        self._polish_button_check.setChecked(self._config.show_polish_button)
        self._polish_button_check.setToolTip(
            "独立控制悬浮球是否显示「成稿」按钮，用于手动整理/重新整理当前文字")
        auto_layout.addLayout(self._row_check(self._polish_button_check))
        self._auto_polish_prompt = QTextEdit()
        self._auto_polish_prompt.setPlainText(self._config.auto_polish_prompt)
        self._auto_polish_prompt.setPlaceholderText("你是语音转写的成稿助手...")
        self._auto_polish_prompt.setFixedHeight(160)
        auto_layout.addLayout(self._row(self._auto_polish_prompt, "成稿提示词："))
        self._auto_polish_timeout = QLineEdit(str(self._config.auto_polish_timeout))
        self._auto_polish_timeout.setPlaceholderText("8.0")
        auto_layout.addLayout(self._row(self._auto_polish_timeout, "超时秒数："))
        outer.addWidget(auto_box)

        # ========== 5. 翻译 ==========
        trans_box = QGroupBox("翻译")
        trans_layout = QVBoxLayout(trans_box)
        trans_layout.setSpacing(10)
        trans_layout.setContentsMargins(10, 12, 10, 10)
        self._trans_check = QCheckBox("启用 LLM 翻译")
        self._trans_check.setChecked(self._config.enable_translation)
        trans_layout.addLayout(self._row_check(self._trans_check))
        self._trans_target = QLineEdit(self._config.translation_target)
        self._trans_target.setPlaceholderText("English, Japanese, 日本語...")
        trans_layout.addLayout(self._row(self._trans_target, "目标语言："))
        self._trans_style = QComboBox()
        for key, meta in TRANSLATION_STYLES.items():
            self._trans_style.addItem(meta["name"], key)
        cur_style = normalize_translation_style(self._config.translation_style)
        style_idx = self._trans_style.findData(cur_style)
        self._trans_style.setCurrentIndex(style_idx if style_idx >= 0 else 0)
        self._trans_style.setToolTip(
            "在固定的翻译规则之上追加语气指令：跟随原文 / 口语自然 / 书面正式 / 商务简洁")
        trans_layout.addLayout(self._row(self._trans_style, "语气风格："))
        self._trans_extra = QLineEdit(self._config.translation_extra)
        self._trans_extra.setPlaceholderText("可选，例如：人名保留拼音；不要用缩写；术语用 XXX")
        self._trans_extra.setToolTip(
            "附加到翻译提示词末尾的额外要求（不会替换“只输出译文、不增删内容”等基础规则）")
        trans_layout.addLayout(self._row(self._trans_extra, "补充要求："))
        outer.addWidget(trans_box)

        outer.addStretch(1)
        scroll.setWidget(content)
        root.addWidget(scroll, 1)

        # ========== 保存/取消（固定在底部，不随内容滚动）==========
        bar = QWidget()
        bar.setObjectName("buttonBar")
        bar.setFixedHeight(58)
        btn_row = QHBoxLayout(bar)
        btn_row.setContentsMargins(16, 11, 16, 11)
        btn_row.addStretch()
        cancel_btn = QPushButton("取消")
        cancel_btn.setFixedWidth(96)
        cancel_btn.setCursor(Qt.PointingHandCursor)
        cancel_btn.clicked.connect(self.reject)
        save_btn = QPushButton("保存")
        save_btn.setObjectName("primaryButton")
        save_btn.setFixedWidth(96)
        save_btn.setCursor(Qt.PointingHandCursor)
        save_btn.clicked.connect(self._save)
        btn_row.addWidget(cancel_btn)
        btn_row.addSpacing(10)
        btn_row.addWidget(save_btn)
        root.addWidget(bar)

    def _on_theme_changed(self, idx):
        key = self._theme_combo.itemData(idx)
        self._theme_swatch.set_rgba(theme_rgba(key))

    # ---- 保存 ----

    def _save(self):
        ids_text = self._paired_ids.text().strip()
        if ids_text:
            self._config.paired_device_ids = [
                pid.strip() for pid in ids_text.replace("，", ",").split(",") if pid.strip()
            ]
        else:
            self._config.paired_device_ids = []
        self._config.asr_server_url = self._asr_url.text().strip()
        self._config.asr_api_key = self._asr_key.text().strip()
        self._config.paste_on_final = self._paste_check.isChecked()
        self._config.llm_base_url = self._llm_url.text().strip()
        self._config.llm_api_key = self._llm_key.text().strip()
        self._config.llm_model = self._llm_model.text().strip()
        self._config.enable_auto_polish = self._auto_polish_check.isChecked()
        self._config.show_polish_button = self._polish_button_check.isChecked()
        self._config.auto_polish_prompt = self._auto_polish_prompt.toPlainText().strip()
        try:
            timeout = float(self._auto_polish_timeout.text().strip())
            if timeout > 0:
                self._config.auto_polish_timeout = timeout
        except ValueError:
            pass  # 输入非法时保留原值
        self._config.enable_translation = self._trans_check.isChecked()
        self._config.translation_target = self._trans_target.text().strip()
        self._config.translation_style = normalize_translation_style(
            self._trans_style.currentData())
        self._config.translation_extra = self._trans_extra.text().strip()
        self._config.floatball_theme = normalize_theme_key(self._theme_combo.currentData())
        self._config.save()
        self._changed = True
        self.accept()

    @property
    def changed(self) -> bool:
        return self._changed
