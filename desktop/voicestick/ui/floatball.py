"""悬浮球交互界面 — 主球 + 弹性拖拽 / 屏幕边缘磁吸 / 贴边窄条 + 居中文本编辑框"""
import logging
import math
import random
import threading
import time
from PyQt5.QtWidgets import QWidget, QLabel, QTextEdit, QApplication, QPushButton
from PyQt5.QtCore import (
    Qt, QTimer, QPoint, QEvent, pyqtSignal, pyqtSlot, QObject,
    QRect, QRectF, QElapsedTimer,
)
from PyQt5.QtGui import QPainter, QColor, QPen, QRadialGradient, QFont, QTextCursor, QCursor
import ctypes.wintypes
import ctypes

from ..themes import (
    DEFAULT_THEME, normalize_theme_key, offline_rgba, panel_colors, success_rgba,
    theme_rgba,
)

logger = logging.getLogger(__name__)

# ============ WinAPI 置顶 ============
# 注意：ctypes 默认把 Python int 按 32 位传参，HWND 在 64 位下是 64 位指针。
# HWND_TOPMOST 必须显式转成 wintypes.HWND，否则 SetWindowPos 静默失败（返回 0）。
_user32 = ctypes.windll.user32
_user32.GetWindowLongW.argtypes = [ctypes.wintypes.HWND, ctypes.c_int]
_user32.GetWindowLongW.restype = ctypes.c_long
_user32.SetWindowPos.argtypes = [
    ctypes.wintypes.HWND, ctypes.wintypes.HWND,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    ctypes.wintypes.UINT,
]
_user32.SetWindowPos.restype = ctypes.wintypes.BOOL
_user32.GetWindow.argtypes = [ctypes.wintypes.HWND, ctypes.wintypes.UINT]
_user32.GetWindow.restype = ctypes.wintypes.HWND
_user32.IsWindowVisible.argtypes = [ctypes.wintypes.HWND]
_user32.IsWindowVisible.restype = ctypes.wintypes.BOOL
_user32.GetWindowThreadProcessId.argtypes = [
    ctypes.wintypes.HWND, ctypes.POINTER(ctypes.wintypes.DWORD)]
_user32.GetWindowThreadProcessId.restype = ctypes.wintypes.DWORD
_user32.GetWindowRect.argtypes = [
    ctypes.wintypes.HWND, ctypes.POINTER(ctypes.wintypes.RECT)]
_user32.GetWindowRect.restype = ctypes.wintypes.BOOL
_user32.GetForegroundWindow.argtypes = []
_user32.GetForegroundWindow.restype = ctypes.wintypes.HWND
_user32.SetForegroundWindow.argtypes = [ctypes.wintypes.HWND]
_user32.SetForegroundWindow.restype = ctypes.wintypes.BOOL

GWL_EXSTYLE = -20
WS_EX_TOPMOST = 0x00000008
# HWND_TOPMOST 在 64 位下是 (HWND)-1，必须按指针类型传
HWND_TOPMOST = ctypes.wintypes.HWND(-1)
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOACTIVATE = 0x0010
SWP_NOOWNERZORDER = 0x0200
GW_HWNDPREV = 0x0003          # 取 z 序中位于本窗口之上的窗口
_OWN_PID = ctypes.windll.kernel32.GetCurrentProcessId()


def _rects_overlap(a, b):
    """两个 RECT 是否相交"""
    return not (a.right <= b.left or b.right <= a.left or
                a.bottom <= b.top or b.bottom <= a.top)


BALL_R = 22           # 44px diameter（稍放大一点）
TEXT_W = 280
TEXT_H = 100
GAP = 4               # vertical gap between elements
CLICK = 5             # drag threshold
SHADOW_R = 16         # padding between ball and window edge
PARTIAL_MS = 30       # partial 文本合并刷新间隔（~33fps 上限）

# ---- 弹性 / 停靠参数 ----
SNAP_DIST = 60.0          # 距左右屏幕边缘多少逻辑像素内松手会吸附
MAGNET_PULL = 14.0        # 拖拽时磁吸最大提前量（px）
DOCK_WIN_W = 24           # 停靠态窗口宽（含透明命中区）
DOCK_WIN_H = 96           # 停靠态窗口高
DOCK_STRIP_W = 12.0       # 可见窄条厚度（左/右为宽，上/下为高）
DOCK_STRIP_HOVER_W = 16.0 # 悬停时可见窄条厚度
DOCK_STRIP_H = 80.0       # 可见窄条长度（左/右为高，上/下为宽）
PEEL_DIST = 20.0          # 从窄条拖离多少像素算剥离
ANIM_MS = 16              # 动画帧间隔（~60fps），静止时定时器停止

# 贴边窄条上的“两只眼睛”表情
EYE_W = 3.2               # 单只眼睛宽（逻辑像素）
EYE_H = 4.2               # 睁眼时眼睛高
EYE_GAP = 2.2             # 左右竖条两眼间距（受 12px 宽度限制）
EYE_GAP_HORIZONTAL = 4.0  # 上下横条两眼间距（长度空间充足，稍宽一点更顺眼）
BALL_EYE_W = 6.8          # 自由圆球眼睛宽
BALL_EYE_H = 8.4          # 自由圆球眼睛高
BALL_EYE_GAP = 5.0        # 自由圆球两眼间距
BLINK_MS = 180.0          # 一次眨眼时长
BLINK_MIN_MS = 3200       # 两次眨眼最小间隔
BLINK_MAX_MS = 5600       # 两次眨眼最大间隔

# 待机形体呼吸（仅已连接且空闲时运行；独立低频定时器，暂停即停，性能优先）
BREATH_PERIOD_MS = 4000.0  # 一次完整长短/胀缩周期（约 15 次/分钟）
BREATH_TICK_MS = 40        # 25fps：4s 慢变化足够顺滑，比 60fps 省 37% 刷新
BREATH_RAMP_MS = 280.0     # 启停渐入渐出时长，避免形变突兀
BREATH_STRIP_AMP = 0.18    # 窄条长度 80px ↔ 约 66~94px
BREATH_BALL_AMP = 0.09     # 小球直径 44px ↔ 约 40~48px

SPRING_K_POS = 260.0      # 位置弹簧刚度（ω0≈16.1）
SPRING_C_POS = 26.0       # 位置阻尼（ζ≈0.81，60px 吸附过冲约 1.7px）
SPRING_K_MORPH = 220.0    # 停靠形变过渡（ζ≈0.74，约 2.9% 过冲）
SPRING_C_MORPH = 22.0
SPRING_K_HOVER = 420.0    # 悬停变宽跟手
SPRING_C_HOVER = 30.0
SPRING_K_DEFORM = 240.0   # 拖拽形变 / 果冻抖动（ω0≈15.5）
SPRING_C_DEFORM = 9.5     # 阻尼比 ζ≈0.31：欠阻尼，松手/停顿后来回弹几下
JELLY_PICKUP_V = 2.8      # 按住小球时的形变初速度（“弹一下”）
CARRY_VEL_MAX = 150.0     # 松手携带速度上限（对应位置过冲 ≤4px）


def _spring_step(pos, vel, target, k, c, dt):
    """半隐式欧拉弹簧积分；dt 截断并按 ≤8ms 子步切分保证稳定。返回 (pos, vel)。"""
    if dt <= 0.0:
        return pos, vel
    dt = min(dt, 0.032)
    n = max(1, int(dt / 0.008) + 1)
    h = dt / n
    for _ in range(n):
        a = k * (target - pos) - c * vel
        vel += a * h
        pos += vel * h
    return pos, vel


def _lerp(a, b, t):
    return a + (b - a) * t


def _clampf(v, lo, hi):
    return lo if v < lo else (hi if v > hi else v)


def _dock_win_size(edge):
    """停靠态窗口尺寸（含透明命中区）：左右为竖条 24x96，上下为横条 96x24。"""
    if edge in ("top", "bottom"):
        return DOCK_WIN_H, DOCK_WIN_W
    return DOCK_WIN_W, DOCK_WIN_H


def _strip_size(edge, hover_t=0.0, peel=0.0):
    """可见窄条尺寸：thickness 沿垂直边缘方向随悬停/剥离变化，长度沿边缘方向固定 72。"""
    thick = (DOCK_STRIP_W
             + (DOCK_STRIP_HOVER_W - DOCK_STRIP_W) * _clampf(hover_t, 0.0, 1.05)
             + 5.0 * peel)
    thick = max(2.0, thick)
    if edge in ("top", "bottom"):
        return DOCK_STRIP_H, thick
    return thick, DOCK_STRIP_H


def _strip_rect(edge, ww, wh, hover_t=0.0, peel=0.0):
    """可见窄条在给定窗口/控件内的矩形 (x, y, w, h)，紧贴对应边。"""
    sw, sh = _strip_size(edge, hover_t, peel)
    sw = min(sw, float(ww))
    sh = min(sh, float(wh))
    if edge == "left":
        sx, sy = 0.0, (wh - sh) / 2.0
    elif edge == "right":
        sx, sy = ww - sw, (wh - sh) / 2.0
    elif edge == "top":
        sx, sy = (ww - sw) / 2.0, 0.0
    else:  # bottom
        sx, sy = (ww - sw) / 2.0, wh - sh
    return sx, sy, sw, sh


# Colors
C_BALL1 = QColor(160, 220, 245, 200)
C_BALL2 = QColor(135, 206, 235, 140)
C_TEXT = QColor(15, 36, 51)
C_RECT_FILL = QColor(190, 225, 245, 30)
C_RECT_BORDER = QColor(150, 200, 230, 64)
C_TOAST_BG = QColor(40, 40, 40, 165)

# 语义状态色（圆球/窄条主体色）：录音珊瑚橙、思考紫、错误红；成功色随主题派生、离线色随主题雾面色
STATUS_COLOR_RECORDING = QColor(255, 120, 70, 160)
STATUS_COLOR_THINKING = QColor(155, 123, 255, 160)
STATUS_COLOR_ERROR = QColor(255, 77, 79, 160)
PULSE_COLOR_RECORDING = QColor(255, 120, 70)
PULSE_COLOR_THINKING = QColor(155, 123, 255)
PULSE_MS_RECORDING = 500
PULSE_MS_THINKING = 900

# ---- cross-thread bridge ----
class _Bridge(QObject):
    text_signal = pyqtSignal(str, bool, int)
    clear_signal = pyqtSignal()
    status_signal = pyqtSignal(str)
    llm_done_signal = pyqtSignal(object, str, str)  # (payload, 原文, 功能名)


class FloatingBallWindow(QWidget):
    position_changed = pyqtSignal()
    reconnect_requested = pyqtSignal()  # 双击小球触发重连

    def __init__(self):
        super().__init__(None)
        self._text = ""
        self._has_text = False
        self._accumulated = []
        self._text_gen = 0
        self._did_drag = False
        self._drag_pt = QPoint()

        self.setWindowFlags(
            Qt.WindowStaysOnTopHint | Qt.FramelessWindowHint
            | Qt.Tool)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setMouseTracking(True)

        self._bridge = _Bridge()
        self._bridge.text_signal.connect(self._on_text)
        self._bridge.clear_signal.connect(self._on_clear)
        self._bridge.status_signal.connect(self._on_status)
        self._bridge.llm_done_signal.connect(self._on_llm_done)

        # ---- 色系主题 ----
        self._theme_key = DEFAULT_THEME
        self._theme_color = QColor(*theme_rgba(DEFAULT_THEME))
        self._last_status = ""

        # ---- children ----
        self._main = _Ball(self, "")
        self._copy = None  # replaced by side button "复制"

        self._edit = QTextEdit(self)
        self._edit.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._edit.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        # 平时只读 + 不抢焦点（键盘输入留在目标窗口）；点击文字后切换为可编辑
        self._edit.setReadOnly(True)
        self._edit.setAcceptRichText(False)
        self._edit.setFocusPolicy(Qt.NoFocus)  # 禁止获取焦点，防止文字被输入到悬浮球自身
        self._edit.setStyleSheet(
            "QTextEdit{background:rgba(255,255,255,0.5);"
            "color:#1a1a1a;font-size:14px;border:1px solid transparent;"
            "border-radius:8px;padding:8px 10px;}"
            "QTextEdit:focus{border-color:rgba(135,206,235,0.55);"
            "background:rgba(255,255,255,0.35);}")
        self._edit.setAttribute(Qt.WA_ShowWithoutActivating)
        self._edit.hide()
        # 点击文字区域 → 就地进入编辑（不再弹独立编辑窗口）
        # QTextEdit 的鼠标事件实际发给 viewport 子控件，过滤器要装在这两处
        self._edit.installEventFilter(self)
        self._edit.viewport().installEventFilter(self)
        # 就地编辑状态
        self._editing = False
        self._edit_backup = ""
        self._prev_foreground = 0   # 进入编辑前的前台窗口句柄，编辑结束后还回去

        # ---- buttons (清除/复制/成稿/翻译/保存) ----
        # 未启用的功能不展示对应按钮（成稿/翻译分别由设置页开关控制）
        self._side_btns = []
        self._btn_by_label = {}
        for label in ("清除", "复制", "成稿", "翻译", "保存"):
            b = _FuncBtn(label, self)
            b.clicked.connect(lambda checked, lbl=label: self._on_btn(lbl))
            b.hide()
            self._side_btns.append(b)
            self._btn_by_label[label] = b

        self._toast = QLabel("", self)
        self._toast.setStyleSheet(
            "QLabel{color:#fff;background:rgba(40,40,40,0.65);font-size:13px;"
            "border-radius:99px;padding:9px 20px;}")
        self._toast.hide()
        self._toast_timer = QTimer(self)
        self._toast_timer.setSingleShot(True)
        self._toast_timer.timeout.connect(self._toast.hide)

        self._ble_connected = False
        self._pulse = QTimer(self)
        self._pulse.timeout.connect(self._pulse_tick)
        self._pulse_on = False
        self._pulse_kind = None
        self._pulse_color = QColor(PULSE_COLOR_RECORDING)

        # 卡死兜底：非空闲状态超过 15 秒自动回蓝
        self._recover = QTimer(self)
        self._recover.setSingleShot(True)
        self._recover.timeout.connect(self._recover_reset)

        # 置顶看护：全屏/游戏/其他置顶窗口会偶尔把球挤到下层，周期性检查恢复
        self._topmost_guard = QTimer(self)
        self._topmost_guard.timeout.connect(self._force_topmost)
        self._topmost_guard.start(2000)

        # LLM callbacks (set externally by app.py)
        self._polish_cb = None
        self._translate_cb = None
        # 清除按钮回调（set externally by app.py）：同步取消在途会话，防止旧结果稍后重现
        self._clear_cb = None
        # 手动 LLM 调用在后台线程跑，避免阻塞 UI
        self._llm_busy = False
        self._llm_seq = 0
        # 功能开关（由设置页控制）：关闭时对应按钮不展示
        self._polish_enabled = True
        self._translate_enabled = True

        # partial 文本合并刷新：ASR 中间结果可能每秒几十次，
        # 不合并的话每次都要 setPlainText + 重排重绘
        self._pending_partial = None
        self._partial_timer = QTimer(self)
        self._partial_timer.setSingleShot(True)
        self._partial_timer.timeout.connect(self._flush_pending_text)

        # ---- 停靠 / 弹性状态 ----
        self._dock_edge = None          # None | "left" | "right" | "top" | "bottom"
        self._dock_y = -1               # 左右停靠时窄条中心的屏幕 y 坐标
        self._dock_x = -1               # 上下停靠时窄条中心的屏幕 x 坐标
        self._dock_screen = ""          # 停靠所在屏幕名
        self._docked = False            # 当前是否为贴边窄条形态（无文字）
        self._win_x = 0.0
        self._win_y = 0.0

        # 拖拽状态
        self._drag_mode = None          # None | "free" | "strip"
        self._drag_raw = [0.0, 0.0]
        self._press_pos = QPoint()
        self._strip_base = [0, 0]
        self._strip_moved = 0.0
        self._drag_vx = 0.0
        self._drag_vy = 0.0
        self._move_clock = QElapsedTimer()
        self._move_clock.start()
        self._last_move_time = 0.0
        self._magnet_strength = 0.0
        self._magnet_edge = None

        # 动画引擎
        self._anim_timer = QTimer(self)
        self._anim_timer.setInterval(ANIM_MS)
        self._anim_timer.timeout.connect(self._anim_tick)
        self._anim_clock = QElapsedTimer()
        self._anim_clock.start()
        self._sp_pos = [0.0, 0.0]
        self._sp_vel = [0.0, 0.0]
        self._sp_target = [0.0, 0.0]
        self._sp_active = False
        self._pending_emit = False
        self._dock_anim = None          # dict | None
        self._hover_t = 0.0
        self._hover_v = 0.0
        self._hover_target = 0.0
        self._hover_active = False
        # 拖拽形变（dx, dy, sx, sy）
        self._def_curr = [0.0, 0.0, 1.0, 1.0]
        self._def_target = [0.0, 0.0, 1.0, 1.0]
        self._def_vel = [0.0, 0.0, 0.0, 0.0]
        self._def_active = False

        # 窄条眨眼动画（仅窄条可见时跑；静止期间只有低频单次定时器）
        self._blink_timer = QTimer(self)
        self._blink_timer.setSingleShot(True)
        self._blink_timer.timeout.connect(self._start_blink)
        self._blink_active = False
        self._blink_start = 0.0

        # 待机形体呼吸：与状态脉冲/眨眼分离，只在已连接 + 就绪时运行
        self._breath_timer = QTimer(self)
        self._breath_timer.setInterval(BREATH_TICK_MS)
        self._breath_timer.timeout.connect(self._breath_tick)
        self._breath_clock = QElapsedTimer()
        self._breath_clock.start()
        self._breath_active = False
        self._breath_env = 0.0
        self._breath_phase = 0.0

        self._apply_theme_panel()

        self._saved_x = self._saved_y = -1
        self._pos_small()
        self._init_pos()

        # 显示器插拔 / 分辨率变化时重新钳制，避免球留在已移除的屏幕区域
        app = QApplication.instance()
        if app is not None:
            app.screenAdded.connect(self._on_screens_changed)
            app.screenRemoved.connect(self._on_screens_changed)

    # ========== public API (thread-safe) ==========

    def set_status(self, s):
        self._bridge.status_signal.emit(s)

    def set_partial_text(self, text):
        if text:
            self._bridge.text_signal.emit(text, False, self._text_gen)

    def set_final_text(self, text):
        if text:
            self._bridge.text_signal.emit(text, True, self._text_gen)

    def clear_text(self):
        """线程安全：清空文字（经主桥排队到主线程执行）"""
        self._bridge.clear_signal.emit()

    @pyqtSlot()
    def _on_clear(self):
        """主线程：执行清空逻辑"""
        if self._editing:
            self._end_edit(commit=False)
        self._invalidate_llm()
        self._partial_timer.stop()
        self._pending_partial = None
        self._text_gen += 1
        self._accumulated.clear()
        self._text = ""
        was_docked_strip = self._docked
        self._has_text = False
        self._edit.clear()
        self._edit.hide()
        for b in self._side_btns:
            b.hide()
        self._toast.hide()
        self._reset_deform()
        if self._dock_edge:
            # 停靠态：回到贴边窄条（保持 _dock_y）
            self._layout_key = None
            self._restore_docked_strip()
            if not was_docked_strip:
                self.position_changed.emit()
        else:
            self._pos_small()

    def set_connected(self, connected: bool):
        """Set BLE connection state: 未连接=灰色/闭眼；连接=主题色/睁眼（可眨眼）"""
        self._ble_connected = connected
        if connected and "断开" in (self._last_status or ""):
            self._last_status = ""
        self._main.set_connected(connected)
        self._apply_status_visual()
        self._sync_blink()

    def set_theme(self, key):
        """切换悬浮球色系（圆球/窄条/按钮/文字面板即时生效；语义状态色不变）"""
        key = normalize_theme_key(key)
        self._theme_key = key
        self._theme_color = QColor(*theme_rgba(key))
        for b in self._side_btns:
            b.set_theme(self._theme_color)
        self._apply_theme_panel()
        self._apply_status_visual()

    def _apply_theme_panel(self):
        """生成文字框背景使用当前色系的浅色，替代原来的灰白半透明"""
        (lr, lg, lb), (br, bg, bb) = panel_colors(self._theme_key)
        self._edit.setStyleSheet(
            f"QTextEdit{{background:rgba({lr},{lg},{lb},235);"
            "color:#1a1a1a;font-size:14px;border:1px solid transparent;"
            "border-radius:8px;padding:8px 10px;}"
            f"QTextEdit:focus{{border-color:rgba({br},{bg},{bb},150);"
            f"background:rgba({lr},{lg},{lb},220);}}")

    def set_llm_callbacks(self, polish_cb=None, translate_cb=None):
        """Set async callbacks for polish and translate"""
        self._polish_cb = polish_cb
        self._translate_cb = translate_cb

    def set_clear_callback(self, cb):
        """「清除」按钮回调（由 app.py 注入，用来取消在途会话）"""
        self._clear_cb = cb

    def set_polish_enabled(self, enabled: bool):
        """设置页「显示悬浮球成稿按钮」开关——关闭后不展示「成稿」按钮"""
        self._polish_enabled = enabled
        self._refresh_btns()

    def set_translate_enabled(self, enabled: bool):
        """设置页「启用 LLM 翻译」——关闭后不展示「翻译」按钮"""
        self._translate_enabled = enabled
        self._refresh_btns()

    def _visible_btns(self):
        """当前应展示的侧边按钮（按功能开关过滤）"""
        visible = []
        for label, b in self._btn_by_label.items():
            if label == "成稿" and not self._polish_enabled:
                continue
            if label == "翻译" and not self._translate_enabled:
                continue
            visible.append(b)
        return visible

    def _refresh_btns(self):
        """开关变化后重排按钮（无文本时不显示任何按钮）"""
        if not self._has_text:
            return
        self._relayout()

    def load_pos(self, x, y, dock_edge="", dock_y=-1, dock_screen="", dock_x=-1):
        self._saved_x, self._saved_y = x, y
        # 注意：副屏坐标可能是负数（例如主屏左侧的屏幕 x<0、上方的屏幕 y<0），
        # 这里只把未设置哨兵 -1 当非法，不能用 >=0 判断。
        edge = None
        if dock_edge in ("left", "right") and dock_y != -1:
            edge = dock_edge
        elif dock_edge in ("top", "bottom") and dock_x != -1:
            edge = dock_edge
        self._dock_edge = edge
        self._dock_y = dock_y if edge in ("left", "right") else -1
        self._dock_x = dock_x if edge in ("top", "bottom") else -1
        self._dock_screen = dock_screen if edge else ""
        # 应用启动时在 show() 前调用：立即把位置/停靠形态恢复到窗口上
        if not self.isVisible():
            self._init_pos()

    def save_pos(self):
        return self.x(), self.y()

    def save_state(self):
        """持久化状态：(x, y, 停靠边, 左右停靠中心 y, 停靠屏幕名, 上下停靠中心 x)"""
        if self._dock_edge:
            dy = int(self._dock_y) if self._dock_edge in ("left", "right") else -1
            dx = int(self._dock_x) if self._dock_edge in ("top", "bottom") else -1
            return (self.x(), self.y(), self._dock_edge, dy,
                    self._dock_screen, dx)
        return (self.x(), self.y(), "", -1, "", -1)

    # ========== slots (main thread) ==========

    @pyqtSlot(str, bool, int)
    def _on_text(self, text, final, gen):
        if gen < self._text_gen:
            return
        if final:
            # 定稿立即显示：丢弃还没刷出的 partial
            self._partial_timer.stop()
            self._pending_partial = None
            self._accumulated.append(text)
            self._text = "\n".join(self._accumulated)
            self._show(self._text)
            return
        # 中间结果：只记住最新的，按 PARTIAL_MS 合并刷新
        self._pending_partial = (text, gen)
        if not self._partial_timer.isActive():
            self._partial_timer.start(PARTIAL_MS)

    def _flush_pending_text(self):
        pending = self._pending_partial
        if not pending:
            return
        self._pending_partial = None
        text, gen = pending
        if gen < self._text_gen:
            return
        if self._accumulated:
            self._text = "\n".join(self._accumulated) + "\n" + text
        else:
            self._text = text
        self._show(self._text)

    def _recover_reset(self):
        """15s 卡死兜底：清掉脉冲，按当前连接/主题回到默认外观"""
        self._last_status = ""
        self._apply_status_visual()

    @pyqtSlot(str)
    def _on_status(self, s):
        self._last_status = s
        self._apply_status_visual()
        # 非空闲状态启动 15s 兜底，空闲状态取消
        # 「（已润色）」只是成稿标记，不代表正在处理 —— 判定前先摘掉
        probe = s.replace("（已润色）", "")
        busy = ("录音" in probe or "识别" in probe or "粘贴" in probe or
                "翻译" in probe or "润色" in probe or "成稿" in probe or
                "整理" in probe)
        if busy:
            self._recover.start(15000)
        else:
            self._recover.stop()

    def _status_kind(self, s):
        """把状态文字归类为语义视觉状态：recording/thinking/error/success/offline/ready"""
        s = s or ""
        if "录音" in s:
            return "recording"
        # 成功要先于“润色”判断：已复制（已润色）属于成功提示
        if "已复制" in s or "已粘贴" in s:
            return "success"
        if "错误" in s or "失败" in s:
            return "error"
        if any(k in s for k in ("识别", "成稿", "整理", "翻译", "润色")):
            return "thinking"
        if "断开" in s or not self._ble_connected:
            return "offline"
        return "ready"

    def _kind_color(self, kind):
        """语义状态对应的主体色；success 跟随当前主题派生的成功色，offline 跟随主题雾面离线色"""
        if kind == "offline":
            return QColor(*offline_rgba(self._theme_key))
        if kind == "success":
            return QColor(*success_rgba(self._theme_key))
        colors = {
            "recording": STATUS_COLOR_RECORDING,
            "thinking": STATUS_COLOR_THINKING,
            "error": STATUS_COLOR_ERROR,
        }
        c = colors.get(kind)
        return QColor(c) if c is not None else None

    def _status_color(self, s):
        c = self._kind_color(self._status_kind(s))
        return c if c is not None else QColor(self._theme_color)

    def _apply_status_visual(self):
        """按当前状态（或手动 LLM 等待）刷新主体颜色与呼吸/脉冲边框"""
        kind = "thinking" if self._llm_busy else self._status_kind(self._last_status)
        c = self._kind_color(kind)
        if c is None:
            c = QColor(self._theme_color)
        self._main.set_color(c)
        if kind == "recording":
            self._start_pulse(PULSE_COLOR_RECORDING, PULSE_MS_RECORDING, "recording")
        elif kind == "thinking":
            self._start_pulse(PULSE_COLOR_THINKING, PULSE_MS_THINKING, "thinking")
        else:
            self._stop_pulse()
        if kind == "offline":
            # 离线态边框透明度由呼吸正弦平滑驱动（复用 _breath_timer，不再 1600ms 跳变）
            self._apply_offline_border(self._main._breath)
        self._sync_breath()

    # ---- 待机形体呼吸（就绪 / 离线空闲均运行；窄条长短 / 小球胀缩）----

    def _breath_wanted(self):
        """当前是否应该运行待机呼吸；就绪与离线空闲均运行，拖拽/停靠变形/其它状态暂停"""
        if self._llm_busy:
            return False
        if self._drag_mode is not None:
            return False
        if self._dock_anim is not None or self._main.paint_mode == "blob":
            return False
        if self._main.paint_mode not in ("ball", "strip"):
            return False
        if not self.isVisible():
            return False
        return self._status_kind(self._last_status) in ("ready", "offline")

    def _sync_breath(self):
        """按当前状态启停待机呼吸定时器（暂停时先渐出到 0 再停表，不空转）"""
        want = self._breath_wanted()
        if want == self._breath_active:
            if want and not self._breath_timer.isActive():
                self._breath_clock.restart()
                self._breath_timer.start()
            return
        self._breath_active = want
        if want:
            if not self._breath_timer.isActive():
                self._breath_clock.restart()
                self._breath_env = 0.0
                self._breath_timer.start()
        elif not self._breath_timer.isActive():
            self._breath_env = 0.0
            self._main.set_breath(0.0)

    def _breath_tick(self):
        dt_ms = self._breath_clock.restart()
        dt_ms = min(max(float(dt_ms), 1.0), 120.0)  # 休眠唤醒后不跳变
        step = dt_ms / BREATH_RAMP_MS
        if self._breath_active:
            self._breath_env = min(1.0, self._breath_env + step)
        else:
            self._breath_env = max(0.0, self._breath_env - step)
        offline = self._status_kind(self._last_status) == "offline"
        if not self._breath_active and self._breath_env <= 0.0:
            self._breath_timer.stop()
            self._main.set_breath(0.0)
            if offline:
                self._apply_offline_border(0.0)
            return
        self._breath_phase = (self._breath_phase + dt_ms) % BREATH_PERIOD_MS
        value = (math.sin(2.0 * math.pi * self._breath_phase / BREATH_PERIOD_MS)
                 * self._breath_env)
        self._main.set_breath(value)
        if offline:
            self._apply_offline_border(value)

    def _apply_offline_border(self, value):
        """离线态边框：与形体呼吸同相位的正弦透明度（100~200），替代原来的跳变脉冲"""
        r, g, b, _ = offline_rgba(self._theme_key)
        c = QColor(r, g, b)
        c.setAlpha(int(round(150.0 + 50.0 * _clampf(value, -1.0, 1.0))))
        self._main.set_border(c)

    def _start_pulse(self, rgb, ms, kind):
        pc = QColor(rgb)
        if (self._pulse.isActive() and self._pulse_kind == kind
                and self._pulse.interval() == ms
                and self._pulse_color.rgb() == pc.rgb()):
            return
        self._pulse.stop()
        self._pulse_kind = kind
        self._pulse_color = pc
        self._pulse_on = False
        self._pulse.setInterval(ms)
        self._main.set_border(None)
        self._pulse.start(ms)

    def _stop_pulse(self):
        self._pulse.stop()
        self._pulse_kind = None
        self._pulse_on = False
        self._main.set_border(None)

    # ========== layout ==========

    def _pos_small(self):
        self._layout_key = None
        self._docked = False
        self._main.use_free_widget()
        self.setFixedSize(88, 88)
        self._main.move(SHADOW_R, SHADOW_R)
        self._sync_pos()
        self._sync_blink()
        self._sync_breath()

    def _show(self, text):
        # 新结果到达时退出编辑态（丢弃未提交的编辑，用新文本覆盖）
        if self._editing:
            self._end_edit(commit=False)
        # 新文本到达作废还在路上的手动 LLM 结果，避免旧结果覆盖新内容
        if self._llm_busy:
            self._invalidate_llm()
        # 动画途中来文字：先收尾动画，再按最终形态布局
        if self._dock_anim is not None or self._sp_active:
            self._finish_animation_now(emit=True)
        was_text = self._has_text
        self._has_text = True
        self._text = text
        if self._edit.toPlainText() != text:
            self._edit.setPlainText(text)
        if not self._edit.isVisible():
            self._edit.show()
        if (not was_text) and self._dock_edge:
            self._enter_docked_text_layout()
            return
        self._relayout()
        # 停靠+文字展开的窗口定位由 _enter_docked_text_layout 锚定，这里不夹取
        if not (self._has_text and self._dock_edge):
            self._clamp()

    # ========== 点击文字 → 就地编辑 ==========

    def eventFilter(self, obj, event):
        if obj is self._edit or obj is self._edit.viewport():
            et = event.type()
            if et == QEvent.MouseButtonPress:
                if event.button() == Qt.LeftButton:
                    if not self._editing:
                        self._begin_edit()
                    # 不拦截：让 QTextEdit 处理这次点击（光标落点 / 选区）
                    return False
            elif et == QEvent.FocusOut:
                if self._editing:
                    self._end_edit(commit=True)
            elif et == QEvent.KeyPress and self._editing:
                key = event.key()
                if key == Qt.Key_Escape:
                    self._end_edit(commit=False)
                    return True
                if key in (Qt.Key_Return, Qt.Key_Enter) and (event.modifiers() & Qt.ControlModifier):
                    self._end_edit(commit=True)
                    return True
        return super().eventFilter(obj, event)

    def _point_on_text(self, gpos: QPoint) -> bool:
        """屏幕坐标 gpos 是否落在文字框上（用 Qt 逻辑坐标，与 HiDPI 缩放一致）"""
        if not self._edit.isVisible():
            return False
        return self._edit.rect().contains(self._edit.mapFromGlobal(gpos))

    def _click_on_text(self) -> bool:
        """鼠标是否落在文字框上（判断这一次 WM_MOUSEACTIVATE 要不要激活窗口）"""
        try:
            return self._point_on_text(QCursor.pos())
        except Exception:
            return False

    def _begin_edit(self):
        """进入就地编辑：解锁文字框、拿键盘焦点"""
        if not self._has_text or self._editing:
            return
        self._editing = True
        self._edit_backup = self._edit.toPlainText()
        self._edit.setReadOnly(False)
        self._edit.setFocusPolicy(Qt.StrongFocus)
        self._edit.setCursor(Qt.IBeamCursor)
        self._edit.setFocus(Qt.MouseFocusReason)
        self.activateWindow()
        # 光标放到末尾，方便接着改
        self._edit.moveCursor(QTextCursor.End)
        self._edit.ensureCursorVisible()

    def _end_edit(self, commit: bool = True):
        """退出就地编辑。commit=True 时把修改写回文本状态与剪贴板"""
        if not self._editing:
            return
        self._editing = False
        new_text = self._edit.toPlainText().strip()
        if commit and new_text and new_text != self._edit_backup.strip():
            self._text = new_text
            if new_text != self._edit.toPlainText():
                self._edit.setPlainText(new_text)
            QApplication.clipboard().setText(new_text)
            self.show_toast("已修改并复制")
        elif not commit or not new_text:
            # Esc 取消 / 被删成空 → 恢复原文本
            self._edit.setPlainText(self._edit_backup)
        self._edit.setReadOnly(True)
        self._edit.setFocusPolicy(Qt.NoFocus)
        self._edit.unsetCursor()
        self._edit.clearFocus()
        self._restore_prev_foreground()

    def _restore_prev_foreground(self):
        """编辑结束：如果焦点还在我们窗口上，还给编辑前的窗口"""
        prev = self._prev_foreground
        self._prev_foreground = 0
        if not prev:
            return
        try:
            fg = _user32.GetForegroundWindow()
            if fg and int(fg) == int(self.winId()):
                _user32.SetForegroundWindow(ctypes.wintypes.HWND(prev))
        except Exception:
            pass

    def _relayout(self):
        """根据屏幕位置重新布局（四象限自适应）"""
        if not self._has_text:
            return
        scr = self._current_geom()
        if scr is None:
            return
        if self._dock_edge:
            # 停靠+文字展开：左右停靠时面板朝屏幕内侧，上下排布在进入展开态时确定，
            # 之后沿边滑动/新文字刷新时保持不变，避免面板翻面或球跳动；
            # 上下停靠时 bottom 表示停在下边缘。
            edge = self._dock_edge
            right = edge == "right"
            prev = self._layout_key
            if edge in ("left", "right"):
                if prev is not None and prev[0] == right:
                    bottom = prev[1]
                else:
                    bottom = self._dock_y > scr.top() + scr.height() // 2
            else:
                bottom = edge == "bottom"
        else:
            # 用球心（而不是窗口中心）判定象限：停靠展开 ↔ 自由拖动切换时布局保持一致
            cx = self.x() + self._main.x() + self._main.width() // 2
            cy = self.y() + self._main.y() + self._main.height() // 2
            right = cx > scr.left() + scr.width() // 2
            bottom = cy > scr.top() + scr.height() // 2

        bw, bh = 48, 28
        m = SHADOW_R
        bsz = 56  # ball widget size

        # 只展示启用的功能按钮；未启用的显式隐藏
        btns = self._visible_btns()

        # 布局只取决于象限与可见按钮集合 —— 没变就不重设尺寸/几何
        # （partial 文本更新和拖动时每帧都会调 _relayout，缓存后只剩一次比较）
        anchored = self._dock_edge in ("left", "right", "top", "bottom")
        key = (right, bottom, self._dock_edge if anchored else None,
               tuple(b.text() for b in btns))
        if key == getattr(self, "_layout_key", None):
            return
        self._layout_key = key

        for b in self._side_btns:
            if b not in btns:
                b.hide()
        n = len(btns)
        total_w = n * bw + max(n - 1, 0) * 4

        if anchored and self._dock_edge in ("top", "bottom"):
            # 停靠+文字展开（上/下边缘）：保持水平窄条贴边，文字面板向内（下方/上方）展开。
            # 窗口宽 312、高 176：窄条命中区 96x24 居中贴边，文字 280x100，按钮一行。
            edge = self._dock_edge
            w = TEXT_W + 2 * m                       # 312
            sw_win, sh_win = _dock_win_size(edge)    # 96, 24
            tx = m
            if bottom:
                # 窄条在窗口底部（贴屏幕下边缘）：按钮/文字在上方
                by = m                               # 16
                ty = m + bh + 4                      # 48
                h = ty + TEXT_H + 4 + sh_win         # 176
                strip_y = h - sh_win                 # 152
            else:
                # 窄条在窗口顶部（贴屏幕上边缘）：文字/按钮在下方
                strip_y = 0
                ty = sh_win + 4                      # 28
                h = ty + TEXT_H + 4 + bh + m         # 176
                by = ty + TEXT_H + 4                 # 132
            strip_x = (w - sw_win) // 2              # 108
            self.setFixedSize(w, h)
            self._main.use_strip_widget(edge, sw_win, sh_win)
            self._main.move(strip_x, strip_y)
            self._main.set_strip_hover(self._hover_t)
            self._edit.setGeometry(tx, ty, TEXT_W, TEXT_H)
            btn_x = tx + (TEXT_W - total_w) // 2
            for i, b in enumerate(btns):
                b.move(btn_x + i * (bw + 4), by)
                b.show()
            self._sync_blink()
            return

        if anchored:
            # 停靠+文字展开（左/右边缘）：保持贴边竖条形态（不变回圆球），面板向屏幕内展开。
            # 窗口整体仍在屏内，窄条紧贴屏幕左/右边缘（避免跨屏触发混合 DPI 缩放）。
            # 右侧：窄条区 24px 贴右边；左侧：贴左边；文字宽 280，两侧留 16px 间隙。
            w = m + TEXT_W + 16 + int(DOCK_STRIP_W)   # 16 + 280 + 16 + 12 = 324
            if right:
                tx = m
                strip_x = w - DOCK_WIN_W         # 298；可见窄条在其右侧 10px，贴屏幕右缘
            else:
                tx = int(DOCK_STRIP_W) + 16      # 26；可见窄条在窗口最左 10px
                strip_x = 0
            h = m + bh + 4 + TEXT_H + 4 + bsz + m  # 224
            if bottom:
                # 窄条控件 24x96 放在窗口底部；可见窄条中心 = 窗口 y + (h-96) + 48 = h-48
                strip_y = h - DOCK_WIN_H         # 128
                ty = m + bh + 4                  # 48
                by = m                           # 按钮在文字上方
            else:
                # 窄条控件 24x96 放在窗口顶部；可见窄条中心 = 窗口 y + 48
                strip_y = 0
                ty = m + bsz + GAP               # 76
                by = ty + TEXT_H + 4             # 按钮在文字下方
            self.setFixedSize(w, h)
            self._main.use_strip_widget(self._dock_edge, DOCK_WIN_W, DOCK_WIN_H)
            self._main.move(strip_x, strip_y)
            self._main.set_strip_hover(self._hover_t)
            self._edit.setGeometry(tx, ty, TEXT_W, TEXT_H)
            btn_x = tx + (TEXT_W - total_w) // 2
            for i, b in enumerate(btns):
                b.move(btn_x + i * (bw + 4), by)
                b.show()
            self._sync_blink()
            return

        # 自由文字态小球回到 56x56 自由绘制控件
        self._main.use_free_widget()
        self._sync_blink()

        if right:
            # 球在右
            bx = m  # text left edge
            if bottom:
                # 右下角：球在右下，文字在球左上方
                w = m + TEXT_W + 8 + bsz + m
                h = m + bh + 4 + TEXT_H + 4 + bsz + m
                self.setFixedSize(w, h)
                self._main.move(w - m - bsz, h - m - bsz)  # bottom-right
                tx, ty = m, m + bh + 4
                self._edit.setGeometry(tx, ty, TEXT_W, TEXT_H)
                # 按钮在文字上方
                btn_x = tx + (TEXT_W - total_w) // 2
                for i, b in enumerate(btns):
                    b.move(btn_x + i * (bw + 4), m)
                    b.show()
            else:
                # 右上角：球在右上，文字在球左下方
                w = m + TEXT_W + 8 + bsz + m
                h = m + bsz + GAP + TEXT_H + 4 + bh + m
                self.setFixedSize(w, h)
                self._main.move(w - m - bsz, m)  # top-right
                tx, ty = m, m + bsz + GAP
                self._edit.setGeometry(tx, ty, TEXT_W, TEXT_H)
                btn_x = tx + (TEXT_W - total_w) // 2
                for i, b in enumerate(btns):
                    b.move(btn_x + i * (bw + 4), ty + TEXT_H + 4)
                    b.show()
        else:
            # 球在左
            if bottom:
                # 左下角：球在左下，文字在球右上方
                w = m + bsz + 8 + TEXT_W + m
                h = m + bh + 4 + TEXT_H + 4 + bsz + m
                self.setFixedSize(w, h)
                self._main.move(m, h - m - bsz)  # bottom-left
                tx, ty = m + bsz + 8, m + bh + 4
                self._edit.setGeometry(tx, ty, TEXT_W, TEXT_H)
                btn_x = tx + (TEXT_W - total_w) // 2
                for i, b in enumerate(btns):
                    b.move(btn_x + i * (bw + 4), m)
                    b.show()
            else:
                # 左上角：球在左上，文字在球右下方（默认）
                w = m + bsz + 8 + TEXT_W + m
                h = m + bsz + GAP + TEXT_H + 4 + bh + m
                self.setFixedSize(w, h)
                self._main.move(m, m)
                tx, ty = m + bsz + 8, m + bsz + GAP
                self._edit.setGeometry(tx, ty, TEXT_W, TEXT_H)
                btn_x = tx + (TEXT_W - total_w) // 2
                for i, b in enumerate(btns):
                    b.move(btn_x + i * (bw + 4), ty + TEXT_H + 4)
                    b.show()

    def _init_pos(self):
        valid_dock = ((self._dock_edge in ("left", "right") and self._dock_y != -1) or
                      (self._dock_edge in ("top", "bottom") and self._dock_x != -1))
        if valid_dock:
            self._restore_docked_strip()
            return
        if self._saved_x > 0:
            self.move(self._saved_x, self._saved_y)
        else:
            self.move(50, 50)
        self._sync_pos()
        self._clamp()

    # ========== 屏幕几何 / 停靠布局 ==========

    def _current_geom(self):
        """当前窗口所在屏幕的可用区域"""
        scr_obj = self.screen()
        if scr_obj is None:
            scr_obj = QApplication.primaryScreen()
        if scr_obj is not None:
            return scr_obj.availableGeometry()
        return QRect(0, 0, 1920, 1080)

    @staticmethod
    def _screen_obj_at(cx, cy):
        """指定屏幕坐标点所在的屏幕对象（多屏用；点越界时取最近的屏幕）"""
        scr_obj = QApplication.screenAt(QPoint(int(cx), int(cy)))
        if scr_obj is not None:
            return scr_obj
        best = None
        best_d = None
        for s in QApplication.screens():
            g = s.availableGeometry()
            dx = max(g.left() - cx, 0.0, cx - (g.left() + g.width() - 1))
            dy = max(g.top() - cy, 0.0, cy - (g.top() + g.height() - 1))
            d = dx * dx + dy * dy
            if best_d is None or d < best_d:
                best, best_d = s, d
        return best or QApplication.primaryScreen()

    def _screen_geom_at(self, cx, cy):
        scr_obj = self._screen_obj_at(cx, cy)
        if scr_obj is not None:
            return scr_obj.availableGeometry()
        return QRect(0, 0, 1920, 1080)

    def _screen_obj_for_dock(self):
        """停靠所在屏幕对象（按保存的屏幕名恢复，找不到则回退当前屏）"""
        if self._dock_screen:
            for s in QApplication.screens():
                if s.name() == self._dock_screen:
                    return s
        scr_obj = self.screen() or QApplication.primaryScreen()
        if scr_obj is not None:
            self._dock_screen = scr_obj.name()
        return scr_obj

    def _screen_for_dock(self):
        scr_obj = self._screen_obj_for_dock()
        if scr_obj is not None:
            return scr_obj.availableGeometry()
        return QRect(0, 0, 1920, 1080)

    def _sync_pos(self):
        self._win_x, self._win_y = float(self.x()), float(self.y())

    def _enter_docked_text_layout(self):
        """停靠窄条收到文字：展开文字面板，贴边位置锚定不跳"""
        self._layout_key = None
        self._docked = False
        self._hover_t = 0.0
        self._hover_v = 0.0
        self._hover_target = 0.0
        self._hover_active = False
        # 先把小窗口移到最终停靠展开位置再 resize：跨在混合 DPI 屏幕交界时
        # 先 resize 再 move 会被系统按旧屏幕 DPI 缩放窗口（尺寸比例错乱）。
        edge = self._dock_edge
        if edge in ("left", "right", "top", "bottom"):
            scr = self._screen_for_dock()
            L, T = scr.left(), scr.top()
            R = L + scr.width()
            B = T + scr.height()
            if edge in ("left", "right"):
                right = edge == "right"
                w = 324
                h = 224
                bottom = self._dock_y > T + scr.height() // 2
                ball_off_y = (h - 48) if bottom else 48
                px = (R - w) if right else L
                py = max(T, min(self._dock_y - ball_off_y, B - h))
            else:
                w = TEXT_W + 2 * SHADOW_R   # 312
                h = 176
                px = max(L, min(self._dock_x - w // 2, R - w))
                py = T if edge == "top" else B - h
            self.move(int(px), int(py))
            self._win_x, self._win_y = float(int(px)), float(int(py))
        self._relayout()
        self._position_docked_text()

    def _position_docked_text(self):
        """停靠+文字展开时定位窗口：窄条贴着停靠边，面板向屏幕内展开"""
        if not (self._has_text and self._dock_edge and self._layout_key):
            return
        scr = self._screen_for_dock()
        edge = self._dock_edge
        w, h = self.width(), self.height()
        L, T = scr.left(), scr.top()
        R = L + scr.width()
        B = T + scr.height()
        if edge in ("top", "bottom"):
            x = max(L, min(self._dock_x - w // 2, R - w))
            y = T if edge == "top" else B - h
            x = int(x)
            y = int(y)
            self.move(x, y)
            self._win_x, self._win_y = float(x), float(y)
            self._dock_x = x + w // 2
            return
        right, bottom, _, _ = self._layout_key
        # 停靠展开态展示的是窄条控件（24x96）：上置时可见中心在窗口 y+48，下置时在 h-48
        ball_off_y = (h - 48) if bottom else 48
        x = (R - w) if right else L
        y = self._dock_y - ball_off_y
        y = max(T, min(y, B - h))
        x = int(x)
        y = int(y)
        self.move(x, y)
        self._win_x, self._win_y = float(x), float(y)
        self._dock_y = y + ball_off_y

    def _restore_docked_strip(self):
        """恢复到贴边窄条形态（左右 24x96 / 上下 96x24，可见条 10x72 贴边）"""
        edge = self._dock_edge
        if edge not in ("left", "right", "top", "bottom"):
            self._pos_small()
            return
        scr = self._screen_for_dock()
        L, T = scr.left(), scr.top()
        R = L + scr.width()
        B = T + scr.height()
        win_w, win_h = _dock_win_size(edge)
        if edge in ("left", "right"):
            y = max(T, min(self._dock_y - win_h // 2, B - win_h))
            x = L if edge == "left" else R - win_w
        else:
            x = max(L, min(self._dock_x - win_w // 2, R - win_w))
            y = T if edge == "top" else B - win_h
        self._layout_key = None
        self._dock_anim = None
        self._sp_active = False
        self._pending_emit = False
        self._docked = True
        self._hover_t = 0.0
        self._hover_v = 0.0
        self._hover_target = 0.0
        self._hover_active = False
        self._reset_deform()
        # 先移动到最终贴边坐标再改尺寸：若窗口此刻跨在 DPI 不同的两块屏幕交界上
        # （例如主屏左缘外挂 24px 展开面板），先 resize 会被系统按混合 DPI 缩放
        self.move(int(x), int(y))
        self._win_x, self._win_y = float(int(x)), float(int(y))
        self.setMinimumSize(0, 0)
        self.setMaximumSize(16777215, 16777215)
        self.setFixedSize(win_w, win_h)
        self._main.use_strip_widget(edge, win_w, win_h)
        if edge in ("left", "right"):
            self._dock_y = int(y) + win_h // 2
            self._dock_x = -1
        else:
            self._dock_x = int(x) + win_w // 2
            self._dock_y = -1
        self._sync_blink()
        self._sync_breath()

    def _clamp(self, emit=True):
        """把窗口夹回屏幕内。只有真的移动了才发 position_changed（避免每次 partial 写盘）"""
        scr = self._current_geom()
        if scr is None:
            return
        L, T = scr.left(), scr.top()
        R = L + scr.width()
        B = T + scr.height()
        xmin, xmax = L, R - self.width()
        ymin, ymax = T, B - self.height()
        x = max(xmin, min(self.x(), xmax))
        y = max(ymin, min(self.y(), ymax))
        if (x, y) != (self.x(), self.y()):
            self.move(x, y)
            self._sync_pos()
            if emit:
                self.position_changed.emit()

    def _on_screens_changed(self, *args):
        """显示器插拔 / 分辨率变化：把悬浮球拉回当前屏幕的可见区域"""
        self._clamp()
        if self._has_text:
            self._relayout()
            self._clamp()

    # ========== 弹性 / 磁吸 helpers ==========

    @staticmethod
    def _magnet_for(cx, cy, scr):
        """球心到屏幕四条边缘的磁吸：返回 (strength 0..1, edge, pull_px)"""
        L = scr.left()
        T = scr.top()
        R = L + scr.width()
        B = T + scr.height()
        dists = (
            ("left", abs(cx - L)),
            ("right", abs(cx - R)),
            ("top", abs(cy - T)),
            ("bottom", abs(cy - B)),
        )
        edge, d = min(dists, key=lambda kv: kv[1])
        if d >= SNAP_DIST:
            return 0.0, None, 0.0
        f = max(0.0, 1.0 - d / SNAP_DIST)
        s = f * f
        return s, edge, MAGNET_PULL * s

    def _visible_strip_center(self):
        """当前可见窄条中心（屏幕坐标）"""
        m = self._main
        edge = self._dock_edge or getattr(m, "_edge", None)
        gx = self.x() + m.x()
        gy = self.y() + m.y()
        if m.paint_mode == "strip":
            sx, sy, sw, sh = _strip_rect(edge, m.width(), m.height(), self._hover_t, 0.0)
            return gx + sx + sw / 2.0, gy + sy + sh / 2.0
        return gx + m.width() / 2.0, gy + m.height() / 2.0

    def _set_deform_target(self, target):
        self._def_target = [float(v) for v in target]
        if self._def_target != self._def_curr or any(abs(v) > 1e-4 for v in self._def_vel):
            self._def_active = True
            self._ensure_anim()

    def _reset_deform(self):
        self._def_curr = [0.0, 0.0, 1.0, 1.0]
        self._def_target = [0.0, 0.0, 1.0, 1.0]
        self._def_vel = [0.0, 0.0, 0.0, 0.0]
        self._def_active = False
        self._magnet_strength = 0.0
        self._magnet_edge = None
        if hasattr(self, "_main"):
            self._main.set_deform(0.0, 0.0, 1.0, 1.0)
            self._main.set_magnet(0.0, None)

    def _update_drag_deform(self, vx, vy, magnet_strength, magnet_edge):
        self._magnet_strength = magnet_strength
        self._magnet_edge = magnet_edge
        speed = math.hypot(vx, vy)
        s = min(1.0, speed / 1500.0)
        if s < 0.04:
            target = [0.0, 0.0, 1.0, 1.0]
        elif abs(vx) >= abs(vy):
            sign = 1.0 if vx > 0 else -1.0
            # 沿运动方向拉长、垂直方向压扁（果冻体积感），配欠阻尼弹簧会来回弹
            target = [-sign * 2.5 * s, 0.0, 1.0 + 0.14 * s, 1.0 - 0.08 * s]
        else:
            sign = 1.0 if vy > 0 else -1.0
            target = [0.0, -sign * 2.5 * s, 1.0 - 0.08 * s, 1.0 + 0.14 * s]
        self._last_move_time = time.perf_counter()
        self._set_deform_target(target)
        if self._main.paint_mode == "ball":
            self._main.set_magnet(magnet_strength, magnet_edge)

    def _pickup_jelly(self):
        """按住自由小球：给形变弹簧一个短促初速度，产生果冻般的“弹一下”"""
        self._def_target = [0.0, 0.0, 1.0, 1.0]
        self._def_vel[2] += JELLY_PICKUP_V
        self._def_vel[3] -= JELLY_PICKUP_V
        self._def_active = True
        self._ensure_anim()

    # ========== 动画引擎 ==========

    def _ensure_anim(self):
        if not self._anim_timer.isActive():
            self._anim_clock.restart()
            self._anim_timer.start()

    def _anim_tick(self):
        dt = self._anim_clock.restart() / 1000.0
        dt = min(max(dt, 0.001), 0.032)
        active = False

        if self._dock_anim is not None:
            a = self._dock_anim
            a["t"], a["v"] = _spring_step(
                a["t"], a["v"], 1.0, SPRING_K_MORPH, SPRING_C_MORPH, dt)
            if abs(a["t"] - 1.0) < 0.006 and abs(a["v"]) < 0.05:
                self._finish_dock_anim()
            else:
                self._apply_dock_anim_frame(a["t"])
                active = True
        elif self._sp_active:
            for i in (0, 1):
                self._sp_pos[i], self._sp_vel[i] = _spring_step(
                    self._sp_pos[i], self._sp_vel[i], self._sp_target[i],
                    SPRING_K_POS, SPRING_C_POS, dt)
            if (all(abs(self._sp_pos[i] - self._sp_target[i]) < 0.3 and
                    abs(self._sp_vel[i]) < 2.5 for i in (0, 1))):
                self._finish_pos_spring()
            else:
                x = int(round(self._sp_pos[0]))
                y = int(round(self._sp_pos[1]))
                if (x, y) != (self.x(), self.y()):
                    self.move(x, y)
                self._win_x, self._win_y = float(x), float(y)
                active = True

        if self._hover_active:
            self._hover_t, self._hover_v = _spring_step(
                self._hover_t, self._hover_v, self._hover_target,
                SPRING_K_HOVER, SPRING_C_HOVER, dt)
            if abs(self._hover_t - self._hover_target) < 0.008 and abs(self._hover_v) < 0.05:
                self._hover_t = self._hover_target
                self._hover_v = 0.0
                self._hover_active = False
            else:
                active = True
            if self._main.paint_mode == "strip":
                self._main.set_strip_hover(self._hover_t)

        if self._def_active:
            # 拖拽停手 60ms 后形变自动回正
            if self._drag_mode is None or (time.perf_counter() - self._last_move_time) > 0.06:
                self._def_target = [0.0, 0.0, 1.0, 1.0]
            settled = True
            for i in range(4):
                self._def_curr[i], self._def_vel[i] = _spring_step(
                    self._def_curr[i], self._def_vel[i], self._def_target[i],
                    SPRING_K_DEFORM, SPRING_C_DEFORM, dt)
                if (abs(self._def_curr[i] - self._def_target[i]) >= 0.01 or
                        abs(self._def_vel[i]) >= 0.05):
                    settled = False
            if settled:
                self._def_curr = list(self._def_target)
                self._def_vel = [0.0, 0.0, 0.0, 0.0]
                self._def_active = False
            else:
                active = True
            self._main.set_deform(*self._def_curr)

        if self._blink_active:
            elapsed = (time.perf_counter() - self._blink_start) * 1000.0
            if elapsed >= BLINK_MS:
                self._blink_active = False
                self._main.set_blink(1.0)
                self._schedule_blink()
            else:
                closed = math.sin(math.pi * elapsed / BLINK_MS)
                self._main.set_blink(max(0.12, 1.0 - 0.95 * closed))
                active = True

        if not active:
            self._anim_timer.stop()

    def _finish_animation_now(self, emit=True):
        """立即收尾所有动画（用户按下/文字到达时调用）"""
        if self._dock_anim is not None:
            self._finish_dock_anim(emit=emit)
        if self._sp_active:
            if not emit:
                self._pending_emit = False
            self._finish_pos_spring()
        if self._hover_active:
            self._hover_t = self._hover_target
            self._hover_v = 0.0
            self._hover_active = False
            if self._main.paint_mode == "strip":
                self._main.set_strip_hover(self._hover_t)
        if self._def_active:
            self._def_curr = list(self._def_target)
            self._def_vel = [0.0, 0.0, 0.0, 0.0]
            self._def_active = False
            self._main.set_deform(*self._def_curr)
        if self._blink_active:
            self._blink_active = False
            self._main.set_blink(1.0)
            self._schedule_blink()
        self._anim_timer.stop()

    # ---- 窄条眨眼 ----

    def _sync_blink(self):
        """按当前形态/连接状态启停眨眼：已连接且圆球/窄条可见时运行"""
        visible_face = self._main.paint_mode in ("ball", "strip")
        if visible_face and self._ble_connected:
            if not self._blink_active and not self._blink_timer.isActive():
                self._schedule_blink()
        else:
            self._blink_timer.stop()
            if self._blink_active:
                self._blink_active = False
                self._main.set_blink(1.0)

    def _schedule_blink(self):
        if self._main.paint_mode not in ("ball", "strip") or not self._ble_connected:
            return
        self._blink_timer.start(random.randint(BLINK_MIN_MS, BLINK_MAX_MS))

    def _start_blink(self):
        if self._main.paint_mode not in ("ball", "strip") or not self._ble_connected:
            return
        self._blink_active = True
        self._blink_start = time.perf_counter()
        self._ensure_anim()

    def _finish_pos_spring(self):
        self._sp_active = False
        tx = int(round(self._sp_target[0]))
        ty = int(round(self._sp_target[1]))
        self.move(tx, ty)
        self._win_x, self._win_y = float(tx), float(ty)
        self._sp_vel = [0.0, 0.0]
        if self._pending_emit:
            self._pending_emit = False
            self.position_changed.emit()

    # ---- 停靠 / 展开形变动画 ----

    def _start_dock(self, edge, scr_obj):
        """自由圆球 → 贴边窄条（窗口矩形 + 形状参数弹簧过渡）"""
        scr = scr_obj.availableGeometry()
        L, T = scr.left(), scr.top()
        R = L + scr.width()
        B = T + scr.height()
        w0, h0 = float(self.width()), float(self.height())
        x0, y0 = float(self.x()), float(self.y())
        # 起始形状（屏幕坐标）：当前圆球（含形变偏移）
        dx, dy, sx, sy = self._def_curr
        sw0 = (BALL_R * 2.0) * sx
        sh0 = (BALL_R * 2.0) * sy
        cx0 = x0 + w0 / 2.0 + dx
        cy0 = y0 + h0 / 2.0 + dy
        start_shape = [cx0 - sw0 / 2.0, cy0 - sh0 / 2.0, sw0, sh0, min(sw0, sh0) / 2.0]
        # 目标窗口 / 目标形状（屏幕坐标）：贴边窄条
        if edge in ("left", "right"):
            ball_cy = y0 + 44.0
            ey = ball_cy - DOCK_WIN_H / 2.0
            ey = float(int(round(max(T, min(ey, B - DOCK_WIN_H)))))
            ex = float(L) if edge == "left" else float(R - DOCK_WIN_W)
            end_rect = [ex, ey, float(DOCK_WIN_W), float(DOCK_WIN_H)]
            sx1, sy1, sw1, sh1 = _strip_rect(edge, DOCK_WIN_W, DOCK_WIN_H)
            end_shape = [ex + sx1, ey + sy1, sw1, sh1, min(sw1, sh1) / 2.0]
            self._dock_y = int(ey) + DOCK_WIN_H // 2
            self._dock_x = -1
        else:
            ball_cx = x0 + 44.0
            ex = ball_cx - DOCK_WIN_H / 2.0   # 横条窗口宽 96
            ex = float(int(round(max(L, min(ex, R - DOCK_WIN_H)))))
            ey = float(T) if edge == "top" else float(B - DOCK_WIN_W)
            end_rect = [ex, ey, float(DOCK_WIN_H), float(DOCK_WIN_W)]
            sx1, sy1, sw1, sh1 = _strip_rect(edge, DOCK_WIN_H, DOCK_WIN_W)
            end_shape = [ex + sx1, ey + sy1, sw1, sh1, min(sw1, sh1) / 2.0]
            self._dock_x = int(ex) + DOCK_WIN_H // 2
            self._dock_y = -1

        self._dock_edge = edge
        self._dock_screen = scr_obj.name()
        self._docked = False
        self._hover_t = 0.0
        self._hover_v = 0.0
        self._hover_target = 0.0
        self._hover_active = False
        self._sp_active = False
        self._pending_emit = False
        self._sp_vel = [0.0, 0.0]
        self._reset_deform()
        self._main.use_blob_widget(int(w0), int(h0))
        self._sync_blink()
        self._sync_breath()
        self.setMinimumSize(0, 0)
        self.setMaximumSize(16777215, 16777215)
        self._dock_anim = {
            "kind": "dock", "edge": edge,
            "start": [x0, y0, w0, h0], "end": end_rect,
            "start_shape": start_shape, "end_shape": end_shape,
            "t": 0.0, "v": 0.0, "emit": True,
        }
        self._apply_dock_anim_frame(0.0)
        self._ensure_anim()

    def _start_undock(self, scr):
        """贴边窄条 → 自由圆球（点击展开）"""
        edge = self._dock_edge
        if edge not in ("left", "right", "top", "bottom"):
            return
        L, T = scr.left(), scr.top()
        R = L + scr.width()
        B = T + scr.height()
        w0, h0 = float(self.width()), float(self.height())
        x0, y0 = float(self.x()), float(self.y())
        # 锚定当前可见窄条中心
        cx_screen, cy_screen = self._visible_strip_center()
        tx = int(round(cx_screen - 44.0))
        ty = int(round(cy_screen - 44.0))
        tx = max(L, min(tx, R - 88))
        ty = max(T, min(ty, B - 88))
        m = self._main
        rsx, rsy, rsw, rsh = _strip_rect(edge, m.width(), m.height(),
                                         self._hover_t, 0.0)
        start_shape = [self.x() + m.x() + rsx, self.y() + m.y() + rsy,
                       rsw, rsh, min(rsw, rsh) / 2.0]
        end_shape = [tx + 24.0, ty + 24.0, 40.0, 40.0, 20.0]
        self._docked = False
        self._hover_t = 0.0
        self._hover_v = 0.0
        self._hover_target = 0.0
        self._hover_active = False
        self._sp_active = False
        self._pending_emit = False
        self._sp_vel = [0.0, 0.0]
        self._reset_deform()
        self._main.use_blob_widget(int(w0), int(h0))
        self._sync_blink()
        self._sync_breath()
        self.setMinimumSize(0, 0)
        self.setMaximumSize(16777215, 16777215)
        self._dock_anim = {
            "kind": "undock", "edge": edge,
            "start": [x0, y0, w0, h0],
            "end": [float(tx), float(ty), 88.0, 88.0],
            "start_shape": start_shape, "end_shape": end_shape,
            "t": 0.0, "v": 0.0, "emit": True,
        }
        self._apply_dock_anim_frame(0.0)
        self._ensure_anim()

    def _apply_dock_anim_frame(self, t):
        a = self._dock_anim
        if a is None:
            return
        # 位置/尺寸不允许过冲（避免窗口飞出屏幕），形状尺寸允许弹簧过冲产生“果冻”回弹
        tg = min(t, 1.0)
        x = _lerp(a["start"][0], a["end"][0], tg)
        y = _lerp(a["start"][1], a["end"][1], tg)
        w = _lerp(a["start"][2], a["end"][2], tg)
        h = _lerp(a["start"][3], a["end"][3], tg)
        iw = max(1, int(round(w)))
        ih = max(1, int(round(h)))
        ix = int(round(x))
        iy = int(round(y))
        self.setGeometry(ix, iy, iw, ih)
        self._win_x, self._win_y = float(ix), float(iy)
        self._main.setGeometry(0, 0, iw, ih)
        s0 = a["start_shape"]
        s1 = a["end_shape"]
        # 形状以屏幕坐标插值，再换算到窗口内坐标
        sx = _lerp(s0[0], s1[0], tg) - ix
        sy = _lerp(s0[1], s1[1], tg) - iy
        sw = max(1.0, _lerp(s0[2], s1[2], t))
        sh = max(1.0, _lerp(s0[3], s1[3], t))
        sr = max(0.5, _lerp(s0[4], s1[4], t))
        self._main.set_blob_rect(sx, sy, sw, sh, sr)

    def _finish_dock_anim(self, emit=True):
        a = self._dock_anim
        if a is None:
            return
        self._dock_anim = None
        self._reset_deform()
        self._main.reset_visual()
        ex = int(round(a["end"][0]))
        ey = int(round(a["end"][1]))
        if a["kind"] == "dock":
            edge = a["edge"]
            win_w, win_h = _dock_win_size(edge)
            self.setMinimumSize(0, 0)
            self.setMaximumSize(16777215, 16777215)
            self.setFixedSize(win_w, win_h)
            self.move(ex, ey)
            self._win_x, self._win_y = float(ex), float(ey)
            self._docked = True
            self._hover_t = 0.0
            self._hover_v = 0.0
            self._hover_target = 0.0
            self._hover_active = False
            self._main.use_strip_widget(edge, win_w, win_h)
            if edge in ("left", "right"):
                self._dock_y = ey + win_h // 2
                self._dock_x = -1
            else:
                self._dock_x = ex + win_w // 2
                self._dock_y = -1
        else:
            self._dock_edge = None
            self._dock_y = -1
            self._dock_x = -1
            self._dock_screen = ""
            self._docked = False
            self._hover_t = 0.0
            self._hover_v = 0.0
            self._hover_target = 0.0
            self._hover_active = False
            self._layout_key = None
            self._pos_small()
            self.move(ex, ey)
            self._win_x, self._win_y = float(ex), float(ey)
        self._sync_blink()
        self._sync_breath()
        if emit and a.get("emit", True):
            self.position_changed.emit()

    # ========== 置顶看护 ==========

    def _force_topmost(self):
        """把窗口提到置顶带最上层。

        两个坑（旧实现踩了全中）：

        1. HWND_TOPMOST 在 64 位下是 (HWND)-1，必须按指针类型传。
           传裸 int -1 会被 ctypes 截成 32 位，SetWindowPos 直接失败（返回 0），
           置顶从未真正生效过。
        2. 只看 WS_EX_TOPMOST 样式位判断"是否置顶"是错的 —— 该位只说明窗口
           属于置顶带，不说明它在置顶带里的位置。别的置顶窗口（如全屏程序、
           其它应用的悬浮窗）盖上来时，我们的样式位仍然是 1，但视觉上已经被压住，
           旧逻辑因此永远不修复。

        现在改成：样式位丢失 → 补上；样式位在但有"别人家的置顶窗口"压在
        上方且与本窗口相交 → 重新提到最上层。
        """
        try:
            hwnd = ctypes.wintypes.HWND(int(self.winId()))
            ex = _user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            need = not (ex & WS_EX_TOPMOST)
            if not need:
                need = self._covered_by_foreign_topmost(hwnd)
            if not need:
                return
            ok = _user32.SetWindowPos(
                hwnd, HWND_TOPMOST, 0, 0, 0, 0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_NOOWNERZORDER)
            if not ok:
                logger.warning("SetWindowPos(HWND_TOPMOST) 失败")
        except Exception:
            logger.exception("强制置顶失败")

    def _covered_by_foreign_topmost(self, hwnd):
        """本窗口上方是否存在别的进程的可见置顶窗口，且与本窗口相交。

        遍历 z 序中位于本窗口之上的窗口（GW_HWNDPREV 往"更靠上"方向走）：
          - 自己的进程（托盘菜单、编辑弹窗等）跳过 —— 那是自家 UI，理应在上层
          - 非置顶窗口跳过 —— 置顶窗口永远压得住普通窗口，压不住我们
          - 与本窗口不相交（不挡着球）跳过 —— 不打扰用户
        """
        my_rect = ctypes.wintypes.RECT()
        if not _user32.GetWindowRect(hwnd, ctypes.byref(my_rect)):
            return False
        above = _user32.GetWindow(hwnd, GW_HWNDPREV)
        guard = 0
        while above and guard < 64:
            guard += 1
            if _user32.IsWindowVisible(above):
                pid = ctypes.wintypes.DWORD()
                _user32.GetWindowThreadProcessId(above, ctypes.byref(pid))
                if pid.value != _OWN_PID:
                    ex = _user32.GetWindowLongW(above, GWL_EXSTYLE)
                    if ex & WS_EX_TOPMOST:
                        r = ctypes.wintypes.RECT()
                        if _user32.GetWindowRect(above, ctypes.byref(r)):
                            if _rects_overlap(my_rect, r):
                                return True
            above = _user32.GetWindow(above, GW_HWNDPREV)
        return False

    def showEvent(self, event):
        super().showEvent(event)
        self._force_topmost()
        self._sync_breath()

    def hideEvent(self, event):
        super().hideEvent(event)
        self._sync_breath()

    # ========== events (drag on main ball only) ==========

    def _on_strip_hover(self, inside):
        """鼠标进入/离开贴边窄条：弹性变宽/恢复（含停靠+文字展开态）"""
        if self._main.paint_mode != "strip" or self._dock_anim is not None:
            return
        self._hover_target = 1.0 if inside else 0.0
        self._hover_active = True
        self._ensure_anim()

    def mousePressEvent(self, e):
        if self._editing:
            self._end_edit(commit=True)
        if e.button() != Qt.LeftButton:
            return
        if self._dock_anim is not None or self._sp_active:
            self._finish_animation_now(emit=True)
        self._sync_pos()
        self._drag_pt = e.globalPos()
        self._press_pos = e.globalPos()
        self._did_drag = False
        self._drag_vx = 0.0
        self._drag_vy = 0.0
        self._move_clock.restart()
        if self._dock_edge and self._docked:
            self._drag_mode = "strip"
            self._strip_base = [self.x(), self.y()]
            self._strip_moved = 0.0
        elif self._has_text and self._dock_edge:
            # 停靠+文字展开态：沿边拖动 = 沿边缘滑动；垂直边缘向内拖 = 解除停靠
            self._drag_mode = "dock_expanded"
            self._strip_base = [self.x(), self.y()]
            if self._dock_edge in ("left", "right"):
                self._anchor_off = self._dock_y - self.y()
            else:
                self._anchor_off = self._dock_x - self.x()
        else:
            self._drag_mode = "free"
            self._drag_raw = [float(self.x()), float(self.y())]
            self._pickup_jelly()
        self._sync_breath()

    def mouseMoveEvent(self, e):
        mode = self._drag_mode
        if mode is None:
            return
        gpos = e.globalPos()
        if mode == "strip":
            self._move_strip_drag(gpos)
            return
        if mode == "dock_expanded":
            delta_p = gpos - self._press_pos
            edge = self._dock_edge
            along_y = edge in ("left", "right")
            if not self._did_drag:
                if delta_p.manhattanLength() <= CLICK:
                    return
                along = delta_p.y() if along_y else delta_p.x()
                perp = delta_p.x() if along_y else delta_p.y()
                if abs(along) > abs(perp):
                    self._did_drag = True
                else:
                    # 垂直边缘向内拖 → 解除停靠，按自由展开面板拖动处理
                    self._drag_mode = "free"
            if self._drag_mode == "dock_expanded":
                scr = self._screen_for_dock()
                L, T = scr.left(), scr.top()
                R = L + scr.width()
                B = T + scr.height()
                bx, by = self._strip_base
                if along_y:
                    nx = bx
                    ny = int(round(max(T, min(by + delta_p.y(), B - self.height()))))
                    self._dock_y = ny + self._anchor_off
                else:
                    nx = int(round(max(L, min(bx + delta_p.x(), R - self.width()))))
                    ny = by
                    self._dock_x = nx + self._anchor_off
                if (nx, ny) != (self.x(), self.y()):
                    self.move(nx, ny)
                    self._win_x, self._win_y = float(nx), float(ny)
                self._did_drag = True
                return

        delta = gpos - self._drag_pt
        if not self._did_drag:
            if delta.manhattanLength() <= CLICK:
                return
            self._did_drag = True
            # 停靠+文字展开态开始拖动：解除停靠并切回标准四象限布局；
            # 重新定位窗口补偿两种布局的锚点差，保证锚点屏幕坐标不跳。
            if self._has_text and self._dock_edge:
                # 停靠展开态显示的是贴边窄条：锚点取可见窄条中心
                ball_cx, ball_cy = self._visible_strip_center()
                self._dock_edge = None
                self._dock_y = -1
                self._dock_x = -1
                self._dock_screen = ""
                self._layout_key = None
                self._relayout()
                off_x = self._main.x() + self._main.width() / 2.0
                off_y = self._main.y() + self._main.height() / 2.0
                nx = int(round(ball_cx - off_x))
                ny = int(round(ball_cy - off_y))
                self.move(nx, ny)
                self._win_x, self._win_y = float(nx), float(ny)
                self._drag_raw = [float(nx), float(ny)]
        self._drag_raw[0] += delta.x()
        self._drag_raw[1] += delta.y()
        self._drag_pt = gpos
        dt = max(0.004, self._move_clock.restart() / 1000.0)
        vx = delta.x() / dt
        vy = delta.y() / dt
        self._drag_vx = 0.5 * self._drag_vx + 0.5 * vx
        self._drag_vy = 0.5 * self._drag_vy + 0.5 * vy

        nx, ny = self._drag_raw
        if not self._has_text:
            scr = self._screen_geom_at(nx + 44.0, ny + 44.0)
            strength, edge, pull = self._magnet_for(nx + 44.0, ny + 44.0, scr)
            if edge == "left":
                nx -= pull
            elif edge == "right":
                nx += pull
            elif edge == "top":
                ny -= pull
            elif edge == "bottom":
                ny += pull
            self._update_drag_deform(self._drag_vx, self._drag_vy, strength, edge)
        else:
            self._update_drag_deform(self._drag_vx, self._drag_vy, 0.0, None)

        x = int(round(nx))
        y = int(round(ny))
        if (x, y) != (self.x(), self.y()):
            self.move(x, y)
        self._win_x, self._win_y = float(x), float(y)
        if self._has_text:
            self._relayout()

    def _move_strip_drag(self, gpos):
        """贴边窄条按住拖动：沿边缘滑动；垂直边缘向外拉为橡皮筋，超过阈值剥离"""
        edge = self._dock_edge
        delta = gpos - self._press_pos
        if edge == "left":
            pull = delta.x()
        elif edge == "right":
            pull = -delta.x()
        elif edge == "top":
            pull = delta.y()
        else:  # bottom
            pull = -delta.y()
        if pull < 0.0:
            pull = 0.0
        if pull > PEEL_DIST:
            self._peel_to_free(gpos)
            return
        move_len = max(pull, float(abs(delta.y())), float(abs(delta.x())))
        if move_len > self._strip_moved:
            self._strip_moved = move_len
        # 沿停靠边滑动（夹在当前停靠屏幕的可用区域内）
        scr = self._screen_for_dock()
        L, T = scr.left(), scr.top()
        R = L + scr.width()
        B = T + scr.height()
        bx, by = self._strip_base
        # 橡皮筋：只跟 30%
        rub = int(round(pull * 0.3))
        if edge in ("left", "right"):
            nx = bx + rub if edge == "left" else bx - rub
            ny = int(round(max(T, min(by + delta.y(), B - DOCK_WIN_H))))
            self._dock_y = ny + DOCK_WIN_H // 2
        else:
            nx = int(round(max(L, min(bx + delta.x(), R - DOCK_WIN_H))))
            ny = by + rub if edge == "top" else by - rub
            self._dock_x = nx + DOCK_WIN_H // 2
        if (nx, ny) != (self.x(), self.y()):
            self.move(nx, ny)
            self._win_x, self._win_y = float(nx), float(ny)
        s = min(1.0, pull / PEEL_DIST)
        self._main.set_strip_peel(s)

    def _peel_to_free(self, gpos):
        """窄条被拉离边缘超过阈值 → 剥离成自由圆球继续拖"""
        cx, cy = self._visible_strip_center()
        self._dock_edge = None
        self._dock_y = -1
        self._dock_x = -1
        self._dock_screen = ""
        self._docked = False
        self._hover_t = 0.0
        self._hover_v = 0.0
        self._hover_target = 0.0
        self._hover_active = False
        self._main.set_strip_peel(0.0)
        self._pos_small()
        nx = int(round(cx - 44.0))
        ny = int(round(cy - 44.0))
        self.move(nx, ny)
        self._win_x, self._win_y = float(nx), float(ny)
        self._drag_mode = "free"
        self._did_drag = True
        self._drag_pt = gpos
        self._press_pos = gpos
        self._drag_raw = [float(nx), float(ny)]
        self._move_clock.restart()
        self._drag_vx = 0.0
        self._drag_vy = 0.0
        self._magnet_strength = 0.0
        self._magnet_edge = None
        self._reset_deform()

    def mouseReleaseEvent(self, e):
        if e.button() != Qt.LeftButton:
            return
        mode = self._drag_mode
        if mode is None:
            return
        self._drag_mode = None
        self._sync_breath()
        if mode == "dock_expanded":
            # 沿边滑动结束：保留新位置并通知保存（向内拖动已在 move 中转 free）
            moved = (self.x(), self.y()) != (self._strip_base[0], self._strip_base[1])
            if self._did_drag and moved:
                self.position_changed.emit()
            self._did_drag = False
            return
        if mode == "strip":
            self._main.set_strip_peel(0.0)
            slid = (self.y() != self._strip_base[1]
                    if self._dock_edge in ("left", "right")
                    else self.x() != self._strip_base[0])
            if self._strip_moved < CLICK:
                # 点击 → 展开为自由圆球
                self._strip_moved = 0.0
                self._on_strip_click()
            elif slid:
                # 沿边滑动后松手 → 停在新位置（若仍有垂直边方向橡皮筋偏移则弹回贴边）
                self._strip_moved = 0.0
                self._settle_strip_slide()
            else:
                # 5~20px 橡皮筋松手 → 弹回停靠位置
                self._strip_moved = 0.0
                self._snap_back_to_dock()
            self._did_drag = False
            return

        self._set_deform_target([0.0, 0.0, 1.0, 1.0])
        self._magnet_strength = 0.0
        self._magnet_edge = None
        self._main.set_magnet(0.0, None)
        if not self._did_drag:
            self._did_drag = False
            return
        self._did_drag = False
        if self._has_text:
            # 文字展开态：保持旧行为（立即夹取 + 重排 + 通知保存一次）
            self._clamp(emit=False)
            self._relayout()
            self.position_changed.emit()
            return

        # 无文字自由圆球松手：吸附判定
        x, y = self._win_x, self._win_y
        cx, cy = x + 44.0, y + 44.0
        scr_obj = self._screen_obj_at(cx, cy)
        scr = scr_obj.availableGeometry() if scr_obj is not None else QRect(0, 0, 1920, 1080)
        strength, edge, _ = self._magnet_for(cx, cy, scr)
        if edge is not None:
            self._start_dock(edge, scr_obj)
            return
        # 夹回可用区域
        L, T = scr.left(), scr.top()
        R = L + scr.width()
        B = T + scr.height()
        w, h = self.width(), self.height()
        tx = int(round(max(L, min(x, R - w))))
        ty = int(round(max(T, min(y, B - h))))
        # 携带少量速度产生轻微滑行回弹（过冲 ≤4px）
        vx = _clampf(self._drag_vx * 0.2, -CARRY_VEL_MAX, CARRY_VEL_MAX)
        vy = _clampf(self._drag_vy * 0.2, -CARRY_VEL_MAX, CARRY_VEL_MAX)
        if (tx, ty) == (self.x(), self.y()) and abs(vx) < 1.0 and abs(vy) < 1.0:
            self._win_x, self._win_y = float(tx), float(ty)
            self.position_changed.emit()
        else:
            self._sp_pos = [x, y]
            self._sp_vel = [vx, vy]
            self._sp_target = [float(tx), float(ty)]
            self._sp_active = True
            self._pending_emit = True
            self._ensure_anim()

    def _snap_back_to_dock(self):
        """窄条橡皮筋松手：弹簧回贴到原位"""
        bx, by = self._strip_base
        if (self.x(), self.y()) == (bx, by):
            return
        self._sp_pos = [self._win_x, self._win_y]
        self._sp_vel = [0.0, 0.0]
        self._sp_target = [float(bx), float(by)]
        self._sp_active = True
        self._pending_emit = False
        self._ensure_anim()

    def _settle_strip_slide(self):
        """窄条沿边滑动松手：记录新停靠位置；若还有垂直边方向橡皮筋偏移则弹回贴边"""
        edge = self._dock_edge
        nx, ny = self.x(), self.y()
        bx, by = self._strip_base
        if edge in ("left", "right"):
            self._dock_y = ny + DOCK_WIN_H // 2
            self._dock_x = -1
            if nx == bx:
                self.position_changed.emit()
                return
            target = [float(bx), float(ny)]
        else:
            self._dock_x = nx + DOCK_WIN_H // 2
            self._dock_y = -1
            if ny == by:
                self.position_changed.emit()
                return
            target = [float(nx), float(by)]
        self._sp_pos = [self._win_x, self._win_y]
        self._sp_vel = [0.0, 0.0]
        self._sp_target = target
        self._sp_active = True
        self._pending_emit = True
        self._ensure_anim()

    def _on_strip_click(self):
        """单击贴边窄条：弹性展开回自由圆球"""
        if not (self._dock_edge and self._docked):
            return
        scr_obj = self._screen_obj_for_dock()
        if scr_obj is None:
            return
        self._start_undock(scr_obj.availableGeometry())

    # ========== handlers ==========

    def _on_btn(self, label):
        if self._editing:
            self._end_edit(commit=True)
        # 若有还没刷出的 partial，先刷出来，保证按钮读到的是最新文字
        if self._pending_partial is not None:
            self._partial_timer.stop()
            self._flush_pending_text()
        if label == "清除":
            self.clear_text()
            if self._clear_cb:
                try:
                    self._clear_cb()
                except Exception:
                    pass
            return
        t = self._edit.toPlainText().strip()
        if label == "复制":
            if not t:
                return
            QApplication.clipboard().setText(t)
            self.show_toast("已复制")
            return
        # 未启用的功能按钮本就不展示，这里只做防御性拦截
        if label == "成稿":
            if not self._polish_enabled:
                return
            if self._polish_cb and t:
                self._start_llm(self._polish_cb, t, "成稿")
            elif not t:
                self.show_toast("暂无内容")
            return
        if label == "翻译":
            if not self._translate_enabled:
                return
            if self._translate_cb and t:
                self._start_llm(self._translate_cb, t, "翻译", "翻译中…")
            elif not t:
                self.show_toast("暂无内容")
            return
        if label == "保存":
            if not t:
                self.show_toast("暂无内容")
                return
            try:
                import os, datetime
                path = os.path.join(os.getcwd(), "notes.md")
                with open(path, "a", encoding="utf-8") as f:
                    f.write(f"\n## {datetime.datetime.now().strftime('%Y-%m-%d %H:%M')}\n\n{t}\n")
                self.show_toast(f"已保存到 notes.md")
            except Exception as e:
                self.show_toast(f"保存失败: {e}")

    def _invalidate_llm(self):
        """作废还在路上的手动 LLM 结果（新文本到达 / 清空时）"""
        was_busy = self._llm_busy
        self._llm_seq += 1
        self._llm_busy = False
        if was_busy:
            self._apply_status_visual()

    def _start_llm(self, cb, text, label="", pending_text="整理中…"):
        """在后台线程跑 LLM 调用，完成后经信号回到主线程更新 UI。

        之前这里在主线程同步等 fut.result(timeout=15) —— 点「成稿」/「翻译」
        会冻结整个界面（最长 15 秒）。现在丢到工作线程，UI 全程可响应。
        """
        if self._llm_busy:
            return
        self._llm_busy = True
        self._llm_seq += 1
        seq = self._llm_seq
        self._edit.setPlainText(pending_text)
        self._apply_status_visual()

        def worker():
            try:
                result = cb(text)
            except Exception as e:
                result = {"__error__": f"失败: {e}"}
            self._bridge.llm_done_signal.emit((result, seq), text, label)

        threading.Thread(target=worker, daemon=True).start()

    @pyqtSlot(object, str, str)
    def _on_llm_done(self, payload, original, label):
        """主线程：收到后台线程的 LLM 结果后更新文字/剪贴板/提示"""
        result, seq = payload
        if seq != self._llm_seq:
            return  # 已被新文本或清除作废
        self._llm_busy = False
        self._apply_status_visual()
        if isinstance(result, dict) and "__error__" in result:
            self._edit.setPlainText(original)
            self.show_toast(result["__error__"])
            return
        if result and result.text and not result.error:
            self._edit.setPlainText(result.text)
            self._text = result.text
            QApplication.clipboard().setText(result.text)
            self.show_toast(f"{label}完成" if label else "完成")
        elif result and result.error:
            self._edit.setPlainText(original)
            self.show_toast(result.error)
        else:
            self._edit.setPlainText(original)

    def show_toast(self, msg):
        self._toast.setText(msg)
        self._toast.adjustSize()
        self._toast.move((self.width() - self._toast.width()) // 2, 8)
        self._toast.show()
        self._toast_timer.start(1500)

    def _pulse_tick(self):
        self._pulse_on = not self._pulse_on
        c = QColor(self._pulse_color)
        c.setAlpha(200 if self._pulse_on else 100)
        self._main.set_border(c)

    # ========== paint (background rect removed) ==========

    def paintEvent(self, event):
        super().paintEvent(event)
        # background rect layer removed per user request

    # ========== Windows native event: 阻止窗口获得焦点 ==========

    def nativeEvent(self, eventType, message):
        """阻止悬浮球窗口成为前台窗口，确保键盘输入始终发往目标窗口。

        例外：鼠标落在文字框上时允许激活 —— 只有窗口被激活，
        文字框才能拿到键盘焦点，才能在其中直接修改生成出来的文字。
        """
        if eventType == "windows_generic_MSG":
            msg = ctypes.wintypes.MSG.from_address(message.__int__())
            if msg.message == 0x0021:  # WM_MOUSEACTIVATE
                if self._click_on_text():
                    if not self._editing:
                        # 记下激活前的窗口，编辑结束后还回去
                        self._prev_foreground = int(_user32.GetForegroundWindow() or 0)
                    return True, 1  # MA_ACTIVATE
                # MA_NOACTIVATE = 3 → 点其它地方不激活窗口
                return True, 3
        return super().nativeEvent(eventType, message)


# ========== Ball widget ==========

class _Ball(QWidget):
    def __init__(self, parent, text=""):
        super().__init__(parent)
        self._text = text
        self._color = QColor(*theme_rgba(DEFAULT_THEME))
        self._border = None
        self._hovered = False
        self._pressed = False
        self._connected = False
        # 绘制模式：ball(自由圆球) | strip(贴边窄条) | blob(停靠/剥离过渡形变)
        self.paint_mode = "ball"
        self._edge = "right"
        self._hover_t = 0.0
        self._peel = 0.0
        self._blob = (0.0, 0.0, 40.0, 40.0, 20.0)
        self._deform = (0.0, 0.0, 1.0, 1.0)
        self._magnet = 0.0
        self._magnet_edge = None
        self._blink = 1.0
        self._breath = 0.0        # 待机呼吸值 -1..1（负=收短/缩小，正=伸长/放大）
        self.setFixedSize(56, 56)  # BALL_R*2 + shadow margin
        self.setCursor(Qt.PointingHandCursor)
        self.setMouseTracking(True)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, False)

    # ---- 形态切换 ----

    def use_free_widget(self):
        self.paint_mode = "ball"
        self._deform = (0.0, 0.0, 1.0, 1.0)
        self._magnet = 0.0
        self._magnet_edge = None
        self._peel = 0.0
        self._blink = 1.0
        self.setFixedSize(56, 56)
        self.update()

    def use_strip_widget(self, edge, win_w, win_h):
        self.paint_mode = "strip"
        self._edge = edge
        self._peel = 0.0
        self._deform = (0.0, 0.0, 1.0, 1.0)
        self._magnet = 0.0
        self._magnet_edge = None
        self._blink = 1.0
        self.setFixedSize(win_w, win_h)
        self.move(0, 0)
        self.update()

    def use_blob_widget(self, w, h):
        self.paint_mode = "blob"
        self.setMinimumSize(0, 0)
        self.setMaximumSize(16777215, 16777215)
        self.setGeometry(0, 0, w, h)

    def set_blob_rect(self, x, y, w, h, r):
        self._blob = (x, y, w, h, r)
        self.update()

    def reset_visual(self):
        self._deform = (0.0, 0.0, 1.0, 1.0)
        self._magnet = 0.0
        self._magnet_edge = None
        self._peel = 0.0
        self._hover_t = 0.0
        self.update()

    def set_deform(self, dx, dy, sx, sy):
        self._deform = (dx, dy, sx, sy)
        if self.paint_mode == "ball":
            self.update()

    def set_magnet(self, strength, edge):
        self._magnet = strength
        self._magnet_edge = edge
        if self.paint_mode == "ball":
            self.update()

    def set_strip_hover(self, t):
        self._hover_t = t
        if self.paint_mode == "strip":
            self.update()

    def set_strip_peel(self, s):
        self._peel = s
        if self.paint_mode == "strip":
            self.update()

    def set_blink(self, openness):
        openness = _clampf(openness, 0.12, 1.0)
        if abs(openness - self._blink) < 0.005:
            self._blink = openness
            return
        self._blink = openness
        if self.paint_mode in ("strip", "ball"):
            self.update()

    def set_breath(self, value):
        """待机形体呼吸：-1..1，ball 缩放半径 / strip 伸缩长度"""
        value = _clampf(value, -1.0, 1.0)
        if value == self._breath:
            return
        self._breath = value
        if self.paint_mode in ("strip", "ball"):
            self.update()

    # ---- 原有接口 ----

    def mouseDoubleClickEvent(self, event):
        """双击小球 → 通知父窗口触发重连"""
        if not self._connected:
            parent = self.parent()
            if hasattr(parent, 'reconnect_requested'):
                parent.reconnect_requested.emit()
        super().mouseDoubleClickEvent(event)

    def set_text(self, t):
        self._text = t
        self.update()

    def set_color(self, c):
        self._color = c
        self.update()

    def set_connected(self, on):
        self._connected = on
        self.update()

    def set_border(self, c):
        self._border = c
        self.update()

    def enterEvent(self, e):
        self._hovered = True
        self.update()
        parent = self.parent()
        if parent is not None and hasattr(parent, "_on_strip_hover"):
            parent._on_strip_hover(True)
        super().enterEvent(e)

    def leaveEvent(self, e):
        self._hovered = False
        self.update()
        parent = self.parent()
        if parent is not None and hasattr(parent, "_on_strip_hover"):
            parent._on_strip_hover(False)
        super().leaveEvent(e)

    # ---- 绘制 ----

    def _paint_body_ball(self, p, base, border):
        w, h = self.width(), self.height()
        dx, dy, sx, sy = self._deform
        if self._magnet > 0.0 and self._magnet_edge:
            m = self._magnet
            if self._magnet_edge in ("left", "right"):
                sx *= 1.0 + 0.07 * m
                sy *= 1.0 - 0.03 * m
            else:
                sy *= 1.0 + 0.07 * m
                sx *= 1.0 - 0.03 * m
        cx = w / 2.0 + dx
        cy = h / 2.0 + dy
        # 待机呼吸：半径缩放（±9%），圆心与双眼保持不动
        breath_scale = 1.0 + BREATH_BALL_AMP * self._breath
        # 限制在控件范围内（拖拽形变 + 磁吸叠加时也不被裁切）
        rx = max(1.0, min(BALL_R * sx * breath_scale, w / 2.0 - abs(dx)))
        ry = max(1.0, min(BALL_R * sy * breath_scale, h / 2.0 - abs(dy)))
        rect = QRectF(cx - rx, cy - ry, rx * 2.0, ry * 2.0)

        # 磁吸提示：轻微外发光
        if self._magnet > 0.02:
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(255, 255, 255, int(45 * self._magnet)))
            p.drawEllipse(rect.adjusted(-2, -2, 2, 2))

        grad = QRadialGradient(cx - rx / 3.0, cy - ry / 3.0, max(rx, ry))
        grad.setColorAt(0, QColor(min(255, base.red() + 40), min(255, base.green() + 40),
                                  min(255, base.blue() + 40), base.alpha()))
        grad.setColorAt(0.8, base)
        grad.setColorAt(1, QColor(base.red() - 20, base.green() - 20, base.blue() - 20, base.alpha()))
        p.setBrush(grad)
        p.setPen(QPen(border, 1))
        p.drawEllipse(rect)

        hl = QRadialGradient(cx - rx / 3.0, cy - ry / 3.0, max(1.0, min(rx, ry) * 0.5))
        hl.setColorAt(0, QColor(255, 255, 255, 60))
        hl.setColorAt(1, QColor(255, 255, 255, 0))
        p.setBrush(hl)
        p.setPen(Qt.NoPen)
        p.drawEllipse(rect)

        # text
        if self._text:
            p.setPen(C_TEXT)
            f = p.font()
            f.setPixelSize(12 if len(self._text) > 2 else 14)
            f.setBold(False)
            f.setWeight(QFont.Medium)
            p.setFont(f)
            p.drawText(self.rect(), Qt.AlignCenter, self._text)

        # 圆球中心同样画两只眼睛（已连接睁眼可眨眼 / 断开闭眼变淡）
        self._paint_face_eyes(p, cx, cy, BALL_EYE_W, BALL_EYE_H, BALL_EYE_GAP)

    def _paint_rounded_body(self, p, rect, rad, base, border):
        cx, cy = rect.center().x(), rect.center().y()
        rw, rh = rect.width(), rect.height()
        grad = QRadialGradient(cx - rw * 0.17, cy - rh * 0.17, max(1.0, max(rw, rh) * 0.55))
        grad.setColorAt(0, QColor(min(255, base.red() + 40), min(255, base.green() + 40),
                                  min(255, base.blue() + 40), base.alpha()))
        grad.setColorAt(0.8, base)
        grad.setColorAt(1, QColor(base.red() - 20, base.green() - 20, base.blue() - 20, base.alpha()))
        p.setBrush(grad)
        p.setPen(QPen(border, 1))
        p.drawRoundedRect(rect, rad, rad)
        hl = QRadialGradient(cx - rw * 0.15, cy - rh * 0.15,
                             max(1.0, min(rw, rh) * 0.5))
        hl.setColorAt(0, QColor(255, 255, 255, 60))
        hl.setColorAt(1, QColor(255, 255, 255, 0))
        p.setBrush(hl)
        p.setPen(Qt.NoPen)
        p.drawRoundedRect(rect, rad, rad)

    def _paint_body_strip(self, p, base, border):
        ww, wh = self.width(), self.height()
        edge = self._edge
        sx, sy, sw, sh = _strip_rect(edge, ww, wh, self._hover_t, self._peel)
        # 待机呼吸：仅沿边长度伸缩（厚度不变），以锚点中心对称，不移动/缩放窗口
        len_scale = 1.0 + BREATH_STRIP_AMP * self._breath
        if edge in ("left", "right"):
            new_sh = sh * len_scale
            sy += (sh - new_sh) / 2.0
            sh = new_sh
        else:
            new_sw = sw * len_scale
            sx += (sw - new_sw) / 2.0
            sw = new_sw
        rect = QRectF(sx, sy, sw, sh)
        rad = min(sw, sh) / 2.0
        self._paint_rounded_body(p, rect, rad, base, border)
        self._paint_strip_eyes(p, rect)

    def _paint_strip_eyes(self, p, rect):
        """窄条上的两只眼睛：居中并排；已连接睁眼（可眨眼），断开闭眼变淡。"""
        gap = EYE_GAP_HORIZONTAL if self._edge in ("top", "bottom") else EYE_GAP
        self._paint_face_eyes(p, rect.center().x(), rect.center().y(),
                              EYE_W, EYE_H, gap)

    def _paint_face_eyes(self, p, cx, cy, ew, eh, gap):
        """通用双眼绘制（圆球与窄条共用）"""
        connected = self._connected
        p.setPen(Qt.NoPen)
        if connected:
            openness = _clampf(self._blink, 0.0, 1.0)
            cur_h = max(1.1, eh * openness)
            eye_color = QColor(15, 36, 51, 230)
            glint_color = QColor(255, 255, 255, 220)
        else:
            openness = 0.0
            cur_h = max(1.1, eh * 0.14)
            eye_color = QColor(15, 36, 51, 120)
            glint_color = None
        for side in (-1.0, 1.0):
            ex = cx + side * (gap / 2.0 + ew / 2.0)
            p.setBrush(eye_color)
            p.drawEllipse(QRectF(ex - ew / 2.0, cy - cur_h / 2.0, ew, cur_h))
            if glint_color is not None and openness > 0.6:
                gs = max(1.1, ew * 0.34)
                p.setBrush(glint_color)
                p.drawEllipse(QRectF(ex - ew * 0.24,
                                     cy - cur_h * 0.26, gs, gs))

    def _paint_body_blob(self, p, base, border):
        x, y, w, h, r = self._blob
        w = max(1.0, w)
        h = max(1.0, h)
        r = max(0.5, min(r, min(w, h) / 2.0))
        self._paint_rounded_body(p, QRectF(x, y, w, h), r, base, border)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        # body: radial gradient (hover only darkens color, no scale)
        base = self._color.darker(110) if self._hovered else self._color
        border = (self._border if self._border else
                  QColor(base.red() - 30, base.green() - 30, base.blue() - 30, base.alpha()))
        if self.paint_mode == "strip":
            self._paint_body_strip(p, base, border)
        elif self.paint_mode == "blob":
            self._paint_body_blob(p, base, border)
        else:
            self._paint_body_ball(p, base, border)


class _FuncBtn(QPushButton):
    def __init__(self, text, parent):
        super().__init__(text, parent)
        self.setFixedSize(44, 28)
        self.setCursor(Qt.PointingHandCursor)
        self._hover = False
        self._base_color = QColor(*theme_rgba(DEFAULT_THEME))
        self._hover_color = QColor(*theme_rgba(DEFAULT_THEME))
        self._border_color = QColor(*theme_rgba(DEFAULT_THEME))
        self.set_theme(QColor(*theme_rgba(DEFAULT_THEME)))
        self.setMouseTracking(True)
        self.setStyleSheet("background:transparent;border:none;color:" + C_TEXT.name() + ";font-size:11px;")

    def set_theme(self, color):
        self._base_color = QColor(color)
        self._hover_color = color.darker(112)
        self._hover_color.setAlpha(220)
        self._border_color = color.darker(96)
        self._border_color.setAlpha(80)
        self.update()

    def enterEvent(self, e):
        self._hover = True
        self.update()
        super().enterEvent(e)

    def leaveEvent(self, e):
        self._hover = False
        self.update()
        super().leaveEvent(e)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        base = self._hover_color if self._hover else self._base_color
        # pill shape
        p.setBrush(base)
        p.setPen(QPen(self._border_color, 1))
        p.drawRoundedRect(2, 2, self.width() - 4, self.height() - 4, 8, 8)
        # text
        p.setPen(C_TEXT)
        f = p.font()
        f.setPixelSize(12)
        p.setFont(f)
        p.drawText(self.rect(), Qt.AlignCenter, self.text())
