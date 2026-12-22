#!/usr/bin/env python3
"""悬浮球弹性 + 边缘吸附/贴边窄条自检

覆盖：
  · 弹簧积分参数：过冲 ≤4px、~0.6s 收敛、大 dt 稳定
  · config 新字段与旧 JSON 兼容
  · 多屏坐标下的 _clamp / _relayout 象限
  · 磁吸强度/方向/不累积漂移
  · 拖到边缘松手 → 停靠动画 → 窄条形态、紧贴边缘
  · 停靠动画期间 position_changed 只在收敛后发一次、静止后定时器停止
  · 窄条悬停弹性变宽、移开恢复
  · 窄条点击 → 展开为自由圆球（一次 position_changed）
  · 窄条橡皮筋拖动（5~20px 回弹 / >20px 剥离）
  · 停靠时来文字 → 面板从边缘向屏幕内展开、球贴边锚定；清空 → 收回窄条
  · 停靠展开态拖动 → 解除停靠、球坐标不跳
  · 停靠持久化恢复 / 旧配置启动
  · 三种绘制模式（ball/strip/blob）冒烟
"""
import json
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from PyQt5.QtWidgets import QApplication
from PyQt5.QtCore import Qt, QPoint, QRect, QElapsedTimer
from PyQt5.QtGui import QColor

app = QApplication(sys.argv)

from voicestick.ui import floatball as fb
from voicestick.ui.floatball import (
    FloatingBallWindow, _spring_step,
    SPRING_K_POS, SPRING_C_POS, SPRING_K_DEFORM, SPRING_C_DEFORM,
    JELLY_PICKUP_V, CARRY_VEL_MAX, SNAP_DIST,
    EYE_W, EYE_H, EYE_GAP, EYE_GAP_HORIZONTAL,
    DOCK_WIN_W, DOCK_WIN_H, DOCK_STRIP_W, DOCK_STRIP_H,
    PEEL_DIST, CLICK, SHADOW_R,
)
from voicestick.config import AppConfig

PASSED = []
FAILED = []
OPEN_WINDOWS = []


def check(name, cond, detail=""):
    if cond:
        PASSED.append(name)
        print(f"  [PASS] {name}")
    else:
        FAILED.append((name, detail))
        print(f"  [FAIL] {name}  {detail}")


def pump(ms):
    end = time.time() + ms / 1000.0
    while time.time() < end:
        app.processEvents()
        time.sleep(0.004)


def wait_anim_done(b, timeout_ms=1500):
    """等动画定时器自己停下；返回等待毫秒数"""
    t0 = time.time()
    end = t0 + timeout_ms / 1000.0
    while time.time() < end:
        app.processEvents()
        if not b._anim_timer.isActive() and b._dock_anim is None and not b._sp_active:
            break
        time.sleep(0.004)
    return (time.time() - t0) * 1000.0


def new_ball(x=None, y=None):
    b = FloatingBallWindow()
    b.show()
    app.processEvents()
    if x is not None and y is not None:
        b.move(x, y)
        b._sync_pos()
    OPEN_WINDOWS.append(b)
    return b


def close_ball(b):
    try:
        b._anim_timer.stop()
        b.close()
        b.deleteLater()
    except Exception:
        pass
    if b in OPEN_WINDOWS:
        OPEN_WINDOWS.remove(b)
    app.processEvents()


class FakeMouse:
    def __init__(self, pos, button=Qt.LeftButton):
        self._pos = pos
        self._btn = button

    def globalPos(self):
        return self._pos

    def button(self):
        return self._btn


def press(b, gpos):
    b.mousePressEvent(FakeMouse(gpos))


def move(b, gpos):
    b.mouseMoveEvent(FakeMouse(gpos))


def release(b, gpos):
    b.mouseReleaseEvent(FakeMouse(gpos))


def drag_free(b, dx, dy, steps=1):
    """从小球中心按住拖动 (dx,dy)，返回最后的鼠标位置"""
    start = b.pos() + QPoint(44, 44)
    press(b, start)
    cur = QPoint(start)
    for i in range(steps):
        nxt = QPoint(start.x() + round(dx * (i + 1) / steps),
                     start.y() + round(dy * (i + 1) / steps))
        move(b, nxt)
        cur = nxt
    return cur


def dock_right(b, scr):
    """直接把球拖到右边缘并完成停靠，返回停靠后的 dock_y"""
    R = scr.left() + scr.width()
    # 先把球放到右边缘附近的屏幕内，再用拖拽命中磁吸
    target_cx = R - 20
    target_cy = scr.top() + scr.height() // 2
    b.move(R - 88, target_cy - 44)
    b._sync_pos()
    cur = drag_free(b, target_cx - (b.x() + 44), target_cy - (b.y() + 44))
    release(b, cur)
    wait_anim_done(b)
    app.processEvents()
    return b._dock_y


def dock_tb(b, edge, scr):
    """把自由球拖到上/下边缘并完成停靠，返回停靠后窄条中心 x"""
    L, T = scr.left(), scr.top()
    R, B = L + scr.width(), T + scr.height()
    target_cx = L + scr.width() // 2
    if edge == "top":
        target_cy = T + 20
        b.move(target_cx - 44, T + 100)
        b._sync_pos()
        cur = drag_free(b, 0, target_cy - (b.y() + 44))
    else:
        target_cy = B - 20
        b.move(target_cx - 44, B - 164)
        b._sync_pos()
        cur = drag_free(b, 0, target_cy - (b.y() + 44))
    release(b, cur)
    wait_anim_done(b)
    app.processEvents()
    return b._dock_x


def ball_center_screen(b):
    m = b._main
    # 注意：QRect.center() 对偶数尺寸取 (w-1)/2，圆是画在 w/2 处
    wc = m.mapTo(b, QPoint(m.width() // 2, m.height() // 2))
    return QPoint(b.x() + wc.x(), b.y() + wc.y())


def anchor_center_screen(b):
    """当前可见锚点中心：停靠展开态是窄条中心，自由态是圆球/球心"""
    m = b._main
    if m.paint_mode == "strip":
        if m._edge == "right":
            x = b.x() + m.x() + m.width() - DOCK_STRIP_W / 2.0
        else:
            x = b.x() + m.x() + DOCK_STRIP_W / 2.0
        y = b.y() + m.y() + m.height() / 2.0
        return QPoint(int(round(x)), int(round(y)))
    return ball_center_screen(b)


# ========== 用例 ==========

def case_spring():
    print("\n[用例] 弹簧积分参数")
    # 阶跃 0 → 60px
    pos, vel, target = 0.0, 0.0, 60.0
    dt = 1.0 / 60.0
    max_over = 0.0
    t_settle = None
    t = 0.0
    for _ in range(120):
        pos, vel = _spring_step(pos, vel, target, SPRING_K_POS, SPRING_C_POS, dt)
        t += dt
        max_over = max(max_over, pos - target)
        if t_settle is None and abs(pos - target) < 0.3 and abs(vel) < 2.5:
            t_settle = t
            break
    check("位置弹簧吸附 60px 过冲 ≤4px", 0.0 < max_over <= 4.0,
          f"过冲={max_over:.2f}px")
    check("位置弹簧约 0.6s 内收敛", t_settle is not None and t_settle <= 0.6,
          f"收敛={t_settle}")

    # 松手携带最大速度 150px/s（target=0，初始速度 150）
    pos, vel, target = 0.0, CARRY_VEL_MAX, 0.0
    max_disp = 0.0
    t_settle = None
    t = 0.0
    for _ in range(120):
        pos, vel = _spring_step(pos, vel, target, SPRING_K_POS, SPRING_C_POS, dt)
        t += dt
        max_disp = max(max_disp, abs(pos))
        if t_settle is None and abs(pos) < 0.3 and abs(vel) < 2.5:
            t_settle = t
            break
    check("松手携带速度过冲 ≤4px", 0.0 < max_disp <= 4.0,
          f"最大位移={max_disp:.2f}px")
    check("松手滑行 ~0.6s 内收敛", t_settle is not None and t_settle <= 0.6,
          f"收敛={t_settle}")

    # 大 dt 稳定（不炸）
    pos, vel = 0.0, 0.0
    for _ in range(40):
        pos, vel = _spring_step(pos, vel, 60.0, SPRING_K_POS, SPRING_C_POS, 0.5)
    check("dt=0.5 被钳制且稳定收敛", abs(pos - 60.0) < 0.5 and abs(vel) < 5.0,
          f"pos={pos:.2f} vel={vel:.2f}")


def case_config_compat():
    print("\n[用例] 配置字段与旧配置兼容")
    c = AppConfig()
    check("默认 dock_edge 为空", c.floatball_dock_edge == "")
    check("默认 dock_y 为 -1", c.floatball_dock_y == -1)
    check("默认 dock_screen 为空", c.floatball_dock_screen == "")

    tmp = Path(tempfile.mkdtemp(prefix="vs_cfg_"))
    old_path = AppConfig.CONFIG_PATH
    try:
        p = tmp / "config.json"
        p.write_text(json.dumps({"floatball_x": 123, "floatball_y": 234}, ensure_ascii=False),
                     encoding="utf-8")
        AppConfig.CONFIG_PATH = p
        loaded = AppConfig.load()
        check("旧 JSON 可加载", loaded.floatball_x == 123 and loaded.floatball_y == 234)
        check("旧 JSON 缺省为未停靠",
              loaded.floatball_dock_edge == "" and loaded.floatball_dock_y == -1
              and loaded.floatball_dock_screen == "")
    finally:
        AppConfig.CONFIG_PATH = old_path
    try:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)
    except Exception:
        pass


def case_multiscreen_geom():
    print("\n[用例] 多屏坐标 clamp / 象限")
    b = new_ball(100, 100)
    orig_geom = b._current_geom
    fake = QRect(1920, 0, 1920, 1080)
    b._current_geom = lambda: fake
    try:
        b.move(100, 50)
        b._clamp()
        check("次屏左下夹取到 left", b.x() == 1920 and b.y() == 50,
              f"pos=({b.x()},{b.y()})")
        b.move(5000, 3000)
        b._clamp()
        check("次屏右下夹取到 right/bottom",
              b.x() == 1920 + 1920 - b.width() and b.y() == 1080 - b.height(),
              f"pos=({b.x()},{b.y()})")
        # 象限判定：次屏右半区
        b._layout_key = None
        b.move(1920 + 1300, 80)
        b._sync_pos()
        b._show("多屏文字")
        check("次屏右半区判定为 right", b._layout_key and b._layout_key[0] is True,
              f"key={b._layout_key}")
        b._on_clear()
        b._layout_key = None
        b.move(1920 + 100, 80)
        b._sync_pos()
        b._show("多屏文字左")
        check("次屏左半区判定为 left", b._layout_key and b._layout_key[0] is False,
              f"key={b._layout_key}")
    finally:
        b._current_geom = orig_geom
        close_ball(b)


def case_magnet():
    print("\n[用例] 磁吸判定")
    scr = QRect(0, 0, 1000, 800)
    s_l, e_l, p_l = FloatingBallWindow._magnet_for(30.0, 400.0, scr)
    check("左边缘 30px 内磁吸生效", e_l == "left" and s_l > 0 and p_l > 0,
          f"s={s_l:.3f} e={e_l} p={p_l:.2f}")
    s_r, e_r, p_r = FloatingBallWindow._magnet_for(970.0, 400.0, scr)
    check("右边缘 30px 内磁吸生效", e_r == "right" and s_r > 0 and p_r > 0,
          f"s={s_r:.3f} e={e_r} p={p_r:.2f}")
    s_t, e_t, p_t = FloatingBallWindow._magnet_for(500.0, 30.0, scr)
    check("上边缘 30px 内磁吸生效", e_t == "top" and s_t > 0 and p_t > 0,
          f"s={s_t:.3f} e={e_t} p={p_t:.2f}")
    s_b, e_b, p_b = FloatingBallWindow._magnet_for(500.0, 770.0, scr)
    check("下边缘 30px 内磁吸生效", e_b == "bottom" and s_b > 0 and p_b > 0,
          f"s={s_b:.3f} e={e_b} p={p_b:.2f}")
    s_m, e_m, p_m = FloatingBallWindow._magnet_for(500.0, 400.0, scr)
    check("中间区域无磁吸", e_m is None and s_m == 0 and p_m == 0)
    s_far, e_far, _ = FloatingBallWindow._magnet_for(500.0, 900.0, scr)
    check("远离所有边缘不触发磁吸", e_far is None and s_far == 0.0)
    # 离边越近吸力越大
    _, _, p_near = FloatingBallWindow._magnet_for(5.0, 400.0, scr)
    _, _, p_far = FloatingBallWindow._magnet_for(50.0, 400.0, scr)
    check("越靠近边缘吸力越大", p_near > p_far > 0,
          f"near={p_near:.2f} far={p_far:.2f}")
    check("最大磁吸提前量 ≤14px", p_near <= fb.MAGNET_PULL + 1e-6,
          f"p={p_near:.3f}")


def case_jelly():
    print("\n[用例] 果冻抖动（欠阻尼形变弹簧）")
    dt = 1.0 / 60.0
    # 纯弹簧：中性位置受初速度脉冲 → 来回振荡几次后停稳
    pos, vel, target = 1.0, JELLY_PICKUP_V, 1.0
    vals = []
    t = 0.0
    t_settle = None
    for _ in range(120):
        pos, vel = _spring_step(pos, vel, target, SPRING_K_DEFORM, SPRING_C_DEFORM, dt)
        t += dt
        vals.append(pos)
        if abs(pos - target) < 0.01 and abs(vel) < 0.05:
            t_settle = t
            break
    mx, mn = max(vals), min(vals)
    crossings = 0
    prev = vals[0] - 1.0
    for v in vals[1:]:
        cur = v - 1.0
        if prev == 0 or (cur != 0 and (cur > 0) != (prev > 0)):
            if prev != 0:
                crossings += 1
            prev = cur
    check("形变弹簧欠阻尼：明显过冲/回弹", mx > 1.07 and mn < 0.985,
          f"max={mx:.3f} min={mn:.3f}")
    check("形变弹簧来回振荡（≥3 次过零）", crossings >= 3, f"过零={crossings}")
    check("形变弹簧 ~0.9s 内停稳", t_settle is not None and t_settle <= 0.9,
          f"收敛={t_settle}")

    scr = app.primaryScreen().availableGeometry()
    cx = scr.left() + scr.width() // 2
    cy = scr.top() + scr.height() // 2
    b = new_ball(cx - 44, cy - 44)
    emitted = []
    b.position_changed.connect(lambda: emitted.append(1))
    center = QPoint(b.x() + 44, b.y() + 44)
    press(b, center)
    check("按住小球触发形变脉冲",
          b._def_active and abs(b._def_vel[2]) > 0.5 and abs(b._def_vel[3]) > 0.5,
          f"vel={[round(v, 2) for v in b._def_vel]}")
    # 单击不移动窗口，只弹一下
    samples = []
    end = time.time() + 0.55
    while time.time() < end:
        app.processEvents()
        samples.append(b._def_curr[2])
        time.sleep(0.004)
    mx = max(samples)
    mn = min(samples)
    check("单击时小球有可见的果冻弹动", mx > 1.05 and mn < 0.99,
          f"max={mx:.3f} min={mn:.3f}")
    release(b, center)
    pump(500)
    check("弹动后形变归零且定时器停止",
          b._def_curr == [0.0, 0.0, 1.0, 1.0] and not b._def_active
          and not b._anim_timer.isActive(),
          f"def={b._def_curr} active={b._def_active}")
    check("单击不移动窗口也不发位置信号", len(emitted) == 0 and b.pos() == QPoint(cx - 44, cy - 44),
          f"emitted={len(emitted)} pos={b.pos()}")

    # 快速拖动 → 沿运动方向拉长；松手后抖动收敛
    press(b, center)
    move(b, QPoint(center.x() + 90, center.y()))
    app.processEvents()
    vals = []
    t_end = time.time() + 0.12
    while time.time() < t_end:
        app.processEvents()
        vals.append((b._def_curr[2], b._def_curr[3]))
        time.sleep(0.003)
    if not vals:
        vals = [(b._def_curr[2], b._def_curr[3])]
    best_sx = max(v[0] for v in vals + [(b._def_curr[2], b._def_curr[3])])
    best_sy = min(v[1] for v in vals + [(b._def_curr[2], b._def_curr[3])])
    check("快速右拖时沿运动方向拉长、垂直方向压扁",
          best_sx > 1.02 and best_sy < 1.0,
          f"sx_max={best_sx:.3f} sy_min={best_sy:.3f}")
    release(b, QPoint(center.x() + 90, center.y()))
    wait_anim_done(b)
    check("松手后形变抖完归零且定时器停止",
          b._def_curr == [0.0, 0.0, 1.0, 1.0] and not b._anim_timer.isActive(),
          f"def={b._def_curr} timer={b._anim_timer.isActive()}")
    close_ball(b)


def case_drag_magnet_no_drift():
    print("\n[用例] 拖动磁吸与不累积漂移")
    scr = app.primaryScreen().availableGeometry()
    L, T = scr.left(), scr.top()
    R, B = L + scr.width(), T + scr.height()
    b = new_ball(L + scr.width() // 2 - 44, T + scr.height() // 2 - 44)
    start_cx = b.x() + 44
    start_cy = b.y() + 44
    press(b, QPoint(start_cx, start_cy))
    # 目标 raw 球心：距左边缘 30px
    target_raw_cx = L + 30
    target_cy = T + scr.height() // 2
    move(b, QPoint(target_raw_cx, target_cy))
    disp_cx = b.x() + 44
    _, _, pull = FloatingBallWindow._magnet_for(target_raw_cx, target_cy, scr)
    check("靠近左边缘时窗口被磁吸提前拉向边缘",
          disp_cx <= target_raw_cx and abs((target_raw_cx - disp_cx) - round(pull)) <= 1,
          f"raw_cx={target_raw_cx} disp_cx={disp_cx} pull={pull:.2f}")
    # 再来一次零位移事件，位置不能累计漂移
    p1 = b.pos()
    move(b, QPoint(target_raw_cx, target_cy))
    check("同一鼠标位置重复事件不累积漂移", b.pos() == p1,
          f"{p1} -> {b.pos()}")
    check("拖动中形变弹簧被激活", b._def_active is True or b._def_curr != [0.0, 0.0, 1.0, 1.0])
    # 松手 → 吸附停靠左边缘
    emitted = []
    b.position_changed.connect(lambda: emitted.append(1))
    release(b, QPoint(target_raw_cx, target_cy))
    check("松手进入停靠动画", b._dock_anim is not None and b._dock_anim["kind"] == "dock")
    check("停靠边为 left", b._dock_edge == "left")
    pump(80)
    check("动画途中尚未发 position_changed", len(emitted) == 0,
          f"实际 {len(emitted)} 次")
    wait_anim_done(b)
    check("停靠完成：窄条形态", b._docked and b._dock_edge == "left" and not b._anim_timer.isActive())
    check("窄条紧贴左边缘", b.x() == L and b.width() == DOCK_WIN_W and b.height() == DOCK_WIN_H,
          f"x={b.x()} L={L} size=({b.width()},{b.height()})")
    check("停靠收敛后 position_changed 只发一次", len(emitted) == 1,
          f"实际 {len(emitted)} 次")
    check("形变收敛归零",
          b._def_curr == [0.0, 0.0, 1.0, 1.0] and not b._def_active,
          f"def={b._def_curr}")
    st = b.save_state()
    check("save_state 记录停靠状态",
          st[2] == "left" and st[3] == b._dock_y, f"state={st}")
    close_ball(b)


def case_dock_right_and_restore():
    print("\n[用例] 停靠右边缘 + 重启恢复 + 旧配置启动")
    scr = app.primaryScreen().availableGeometry()
    L, T = scr.left(), scr.top()
    R, B = L + scr.width(), T + scr.height()
    b = new_ball()
    emitted = []
    b.position_changed.connect(lambda: emitted.append(1))
    dock_y = dock_right(b, scr)
    check("停靠后状态正确", b._docked and b._dock_edge == "right")
    check("窗口右缘贴齐屏幕右边界", b.x() + b.width() == R,
          f"right={b.x() + b.width()} R={R}")
    check("窗口尺寸 24x96", b.width() == DOCK_WIN_W and b.height() == DOCK_WIN_H,
          f"({b.width()},{b.height()})")
    check("停靠后动画定时器停止", not b._anim_timer.isActive())
    check("停靠只发过一次位置信号", len(emitted) == 1, f"{len(emitted)} 次")
    x, y, edge, dy, screen_name, dx_state = b.save_state()
    check("save_state 字段完整",
          edge == "right" and dy == dock_y and isinstance(screen_name, str) and len(screen_name) > 0,
          f"edge={edge} dy={dy} screen={screen_name!r}")

    # 新窗口按持久化状态恢复
    b3 = FloatingBallWindow()
    b3.load_pos(x, y, edge, dy, screen_name)
    b3.show()
    app.processEvents()
    OPEN_WINDOWS.append(b3)
    check("重启恢复为停靠窄条",
          b3._docked and b3._dock_edge == "right" and b3.x() + b3.width() == R
          and b3.width() == DOCK_WIN_W,
          f"docked={b3._docked} edge={b3._dock_edge} pos=({b3.x()},{b3.y()}) w={b3.width()}")
    check("重启恢复纵向位置", abs(b3._dock_y - dy) <= 1,
          f"{b3._dock_y} vs {dy}")
    close_ball(b3)

    # 旧配置：只有 x,y，没有停靠字段
    b4 = FloatingBallWindow()
    b4.load_pos(L + 300, T + 200)
    b4.show()
    app.processEvents()
    OPEN_WINDOWS.append(b4)
    check("旧配置启动为未停靠圆球",
          not b4._docked and b4._dock_edge is None and b4.width() == 88
          and b4.save_state()[2] == "")
    close_ball(b4)
    close_ball(b)


def case_free_release_spring():
    print("\n[用例] 自由区域松手弹簧收敛")
    scr = app.primaryScreen().availableGeometry()
    L, T = scr.left(), scr.top()
    R, B = L + scr.width(), T + scr.height()
    cx0 = scr.left() + scr.width() // 2
    cy0 = scr.top() + scr.height() // 2
    b = new_ball(cx0 - 44, cy0 - 44)
    emitted = []
    b.position_changed.connect(lambda: emitted.append(1))
    end = drag_free(b, 80, 30)
    release(b, end)
    check("自由松手进入位置弹簧", b._sp_active is True and b._pending_emit is True)
    check("松手瞬间未发 position_changed", len(emitted) == 0, f"{len(emitted)} 次")
    wait_anim_done(b)
    check("弹簧收敛后位置正确", b.x() == cx0 - 44 + 80 and b.y() == cy0 - 44 + 30,
          f"pos=({b.x()},{b.y()}) expect=({cx0 - 44 + 80},{cy0 - 44 + 30})")
    check("弹簧收敛后发一次 position_changed", len(emitted) == 1, f"{len(emitted)} 次")
    check("静止后动画定时器停止", not b._anim_timer.isActive())
    close_ball(b)


def case_hover():
    print("\n[用例] 窄条悬停弹性变宽")
    scr = app.primaryScreen().availableGeometry()
    b = new_ball()
    dock_right(b, scr)
    pos0, size0 = b.pos(), b.size()
    b._on_strip_hover(True)
    pump(260)
    check("悬停后 hover_t 接近 1", b._hover_t > 0.9, f"hover_t={b._hover_t:.3f}")
    check("悬停驱动窄条绘制参数", b._main._hover_t > 0.9,
          f"ball hover={b._main._hover_t:.3f}")
    check("悬停不改变窗口位置/尺寸", b.pos() == pos0 and b.size() == size0,
          f"pos={b.pos()} size={b.size()}")
    b._on_strip_hover(False)
    wait_anim_done(b)
    check("移开后 hover_t 回到 0", abs(b._hover_t) < 0.02, f"hover_t={b._hover_t:.3f}")
    check("移开后动画定时器停止", not b._anim_timer.isActive())
    close_ball(b)


def case_strip_click_undock():
    print("\n[用例] 点击窄条展开为自由圆球")
    scr = app.primaryScreen().availableGeometry()
    L, T = scr.left(), scr.top()
    R, B = L + scr.width(), T + scr.height()
    b = new_ball()
    dock_right(b, scr)
    dock_x = b.x()
    emitted = []
    b.position_changed.connect(lambda: emitted.append(1))
    center = QPoint(b.x() + DOCK_WIN_W // 2, b.y() + DOCK_WIN_H // 2)
    press(b, center)
    release(b, center)
    check("点击后进入展开动画", b._dock_anim is not None and b._dock_anim["kind"] == "undock")
    pump(60)
    check("展开动画途中未发 position_changed", len(emitted) == 0, f"{len(emitted)} 次")
    wait_anim_done(b)
    check("展开后回到自由圆球", not b._docked and b._dock_edge is None
          and b.width() == 88 and b.height() == 88,
          f"docked={b._docked} edge={b._dock_edge} size=({b.width()},{b.height()})")
    check("展开后窗口在屏幕内", L <= b.x() <= R - 88 and T <= b.y() <= B - 88,
          f"pos=({b.x()},{b.y()})")
    check("展开后发一次 position_changed", len(emitted) == 1, f"{len(emitted)} 次")
    check("save_state 已清空停靠", b.save_state()[2] == "")
    close_ball(b)


def case_strip_peel():
    print("\n[用例] 窄条橡皮筋拖动 / 剥离")
    scr = app.primaryScreen().availableGeometry()
    L, T = scr.left(), scr.top()
    R, B = L + scr.width(), T + scr.height()
    b = new_ball()
    dock_right(b, scr)
    dock_pos = b.pos()

    # 5~20px：橡皮筋跟随、松手回弹，仍停靠
    press(b, QPoint(b.x() + 18, b.y() + 48))
    move(b, QPoint(b.x() + 18 - 10, b.y() + 48))
    check("橡皮筋阶段窗口按 30% 跟随", b.x() == dock_pos.x() - 3, f"x={b.x()} vs {dock_pos.x() - 3}")
    check("橡皮筋阶段窄条被拉伸", b._main._peel > 0.4, f"peel={b._main._peel:.2f}")
    release(b, QPoint(b.x() + 18 - 10, b.y() + 48))
    wait_anim_done(b)
    check("松手后回贴原位且仍停靠",
          b.pos() == dock_pos and b._docked and b._dock_edge == "right",
          f"pos={b.pos()} docked={b._docked}")
    check("回弹后 peel 归零", b._main._peel == 0.0)

    # >20px：剥离成自由圆球
    press(b, QPoint(b.x() + 18, b.y() + 48))
    move(b, QPoint(b.x() + 18 - 30, b.y() + 48))
    check("超过剥离阈值进入自由拖拽",
          b._dock_edge is None and not b._docked and b.width() == 88 and b._drag_mode == "free",
          f"edge={b._dock_edge} docked={b._docked} w={b.width()} mode={b._drag_mode}")
    check("剥离后未停靠动画", b._dock_anim is None)
    # 继续拖远，松手
    emitted = []
    b.position_changed.connect(lambda: emitted.append(1))
    move(b, QPoint(b.x() + 18 - 30 - 120, b.y() + 48))
    release(b, QPoint(b.x() + 18 - 30 - 120, b.y() + 48))
    wait_anim_done(b)
    check("拖远松手保持自由圆球", not b._docked and b._dock_edge is None and b.width() == 88)
    check("自由松手收敛发一次 position_changed", len(emitted) == 1, f"{len(emitted)} 次")
    close_ball(b)


def case_text_anchor_right():
    print("\n[用例] 停靠右边缘时来文字 → 锚定展开 → 清空收回窄条")
    scr = app.primaryScreen().availableGeometry()
    L, T = scr.left(), scr.top()
    R, B = L + scr.width(), T + scr.height()
    b = new_ball()
    dock_y = dock_right(b, scr)
    b._dock_y = T + scr.height() // 2  # 放在中线附近，确保展开不被屏幕上下夹取
    b._restore_docked_strip()
    dock_y = b._dock_y
    check("准备：窄条在右边缘中部", b._docked and b._dock_edge == "right", f"y={dock_y}")

    emitted = []
    b.position_changed.connect(lambda: emitted.append(1))
    b._show("第一段识别文字")
    app.processEvents()
    check("展开后为文字态且不在窄条态", b._has_text and not b._docked)
    check("展开布局为右侧", b._layout_key and b._layout_key[0] is True,
          f"key={b._layout_key}")
    check("停靠展开窗口贴屏幕右缘且完全在屏内",
          b.x() + b.width() == R and b.width() == 324 and b.x() >= L,
          f"pos=({b.x()},{b.y()}) w={b.width()} R={R}")
    check("停靠展开态保持窄条形态（不变回圆球）",
          b._main.paint_mode == "strip",
          f"paint_mode={b._main.paint_mode}")
    bc = anchor_center_screen(b)
    check("窄条贴屏幕右边缘", bc.x() == R - int(DOCK_STRIP_W // 2), f"strip_cx={bc.x()} expect={R - int(DOCK_STRIP_W // 2)}")
    check("窄条纵向对齐停靠锚点", abs(bc.y() - dock_y) <= 1,
          f"strip_cy={bc.y()} dock_y={dock_y}")
    check("文字框完全在屏幕内", b.x() + b._edit.x() >= L and b.x() + b._edit.x() + b._edit.width() <= R,
          f"edit_x={b.x() + b._edit.x()} edit_r={b.x() + b._edit.x() + b._edit.width()}")
    win_pos1 = b.pos()

    b._show("第二段文字，中间结果刷新")
    app.processEvents()
    check("后续 _show 不改变窗口位置、锚点且仍为窄条",
          b.pos() == win_pos1 and anchor_center_screen(b) == bc
          and b._main.paint_mode == "strip",
          f"pos={b.pos()} vs {win_pos1} mode={b._main.paint_mode}")
    check("展开过程中不发 position_changed", len(emitted) == 0, f"{len(emitted)} 次")

    b._on_clear()
    app.processEvents()
    check("清空后回到窄条形态", b._docked and b.width() == DOCK_WIN_W and b.height() == DOCK_WIN_H,
          f"docked={b._docked} size=({b.width()},{b.height()})")
    check("窄条贴右边缘", b.x() + b.width() == R, f"x={b.x()}")
    check("窄条纵向锚点保持", abs(b._dock_y - dock_y) <= 1, f"{b._dock_y} vs {dock_y}")
    check("清空回窄条发一次 position_changed", len(emitted) == 1, f"{len(emitted)} 次")
    close_ball(b)


def case_text_anchor_left():
    print("\n[用例] 停靠左边缘时来文字 → 锚定展开（对称）")
    scr = app.primaryScreen().availableGeometry()
    L, T = scr.left(), scr.top()
    R, B = L + scr.width(), T + scr.height()
    b = FloatingBallWindow()
    target_cy = scr.top() + scr.height() // 2
    b.load_pos(L, target_cy - DOCK_WIN_H // 2, "left", target_cy, app.primaryScreen().name())
    b.show()
    app.processEvents()
    OPEN_WINDOWS.append(b)
    dock_y = b._dock_y
    check("准备：窄条在左边缘", b._docked and b._dock_edge == "left" and b.x() == L,
          f"x={b.x()} L={L} edge={b._dock_edge} docked={b._docked}")
    b._show("左侧文字")
    app.processEvents()
    check("左侧展开布局为 left", b._layout_key and b._layout_key[0] is False,
          f"key={b._layout_key}")
    check("停靠展开窗口贴屏幕左缘且完全在屏内",
          b.x() == L and b.width() == 324,
          f"x={b.x()} w={b.width()} L={L}")
    check("左停靠展开态保持窄条形态（不变回圆球）",
          b._main.paint_mode == "strip",
          f"paint_mode={b._main.paint_mode}")
    bc = anchor_center_screen(b)
    check("窄条贴屏幕左边缘", bc.x() == L + int(DOCK_STRIP_W // 2), f"strip_cx={bc.x()} expect={L + int(DOCK_STRIP_W // 2)}")
    check("窄条纵向对齐锚点", abs(bc.y() - dock_y) <= 1, f"{bc.y()} vs {dock_y}")
    b._on_clear()
    app.processEvents()
    check("清空收回左边缘窄条", b._docked and b.x() == L and b.width() == DOCK_WIN_W,
          f"x={b.x()} docked={b._docked} w={b.width()} L={L}")
    close_ball(b)


def case_left_anchor_relayout_and_drag():
    print("\n[用例] 左停靠展开：重排不丢尺寸、拖动解除停靠")
    scr = app.primaryScreen().availableGeometry()
    L, T = scr.left(), scr.top()
    cy = scr.top() + scr.height() // 2
    b = FloatingBallWindow()
    b.load_pos(L, cy - DOCK_WIN_H // 2, "left", cy, app.primaryScreen().name())
    b.show()
    app.processEvents()
    OPEN_WINDOWS.append(b)
    b._show("左侧文字")
    app.processEvents()
    dock_y = b._dock_y
    bc0 = anchor_center_screen(b)
    # 强制重排：尺寸不能被混合 DPI 缩放，且仍保持窄条
    b._layout_key = None
    b._relayout()
    b._position_docked_text()
    app.processEvents()
    check("左停靠展开强制重排后尺寸不变", b.width() == 324 and b.height() == 224,
          f"size=({b.width()},{b.height()})")
    check("左停靠展开强制重排后锚点不变且仍为窄条",
          anchor_center_screen(b) == bc0 and b._main.paint_mode == "strip",
          f"{bc0} -> {anchor_center_screen(b)} mode={b._main.paint_mode}")
    emitted = []
    b.position_changed.connect(lambda: emitted.append(1))
    press(b, bc0)
    move(b, QPoint(bc0.x() + 100, bc0.y()))
    app.processEvents()
    bc1 = anchor_center_screen(b)
    check("左停靠展开拖动解除停靠且锚点不跳",
          b._dock_edge is None and bc1.x() == bc0.x() + 100 and bc1.y() == bc0.y(),
          f"edge={b._dock_edge} {bc0} -> {bc1}")
    check("解除停靠后切回标准布局尺寸", b.width() == 376 and b.height() == 224,
          f"size=({b.width()},{b.height()})")
    release(b, QPoint(bc0.x() + 100, bc0.y()))
    app.processEvents()
    check("左停靠展开拖动松手发一次信号", len(emitted) == 1, f"{len(emitted)} 次")
    close_ball(b)


def case_invalid_dock_config():
    print("\n[用例] 非法停靠字段回退自由位置")
    b = FloatingBallWindow()
    b.load_pos(300, 200, "left", -1, "")
    b.show()
    app.processEvents()
    OPEN_WINDOWS.append(b)
    check("dock_y 非法时按未停靠恢复",
          not b._docked and b._dock_edge is None and b.width() == 88
          and abs(b.x() - 300) <= 1 and abs(b.y() - 200) <= 1,
          f"docked={b._docked} edge={b._dock_edge} pos=({b.x()},{b.y()})")
    close_ball(b)


def case_strip_vertical_slide():
    print("\n[用例] 贴边窄条沿边上下滑动")
    scr = app.primaryScreen().availableGeometry()
    L, T = scr.left(), scr.top()
    R, B = L + scr.width(), T + scr.height()
    b = new_ball()
    dock_right(b, scr)
    base_x, base_y = b.x(), b.y()
    emitted = []
    b.position_changed.connect(lambda: emitted.append(1))

    # 正常向下滑动 60px：贴边 x 不变、保留停靠、新纵向位置持久化
    center = QPoint(b.x() + 18, b.y() + 48)
    press(b, center)
    move(b, QPoint(center.x(), center.y() + 60))
    app.processEvents()
    check("向下滑动后窗口纵向移动 60px", b.y() == base_y + 60 and b.x() == base_x,
          f"pos=({b.x()},{b.y()}) base=({base_x},{base_y})")
    check("滑动中仍保持停靠并有新 dock_y",
          b._docked and b._dock_edge == "right" and b._dock_y == b.y() + DOCK_WIN_H // 2,
          f"docked={b._docked} edge={b._dock_edge} dock_y={b._dock_y}")
    release(b, QPoint(center.x(), center.y() + 60))
    app.processEvents()
    check("滑动松手停在原地不回弹", b.pos() == QPoint(base_x, base_y + 60),
          f"pos={b.pos()}")
    check("滑动松手发一次 position_changed", len(emitted) == 1, f"{len(emitted)} 次")
    st = b.save_state()
    check("save_state 保存新 dock_y", st[2] == "right" and st[3] == base_y + 60 + DOCK_WIN_H // 2,
          f"state={st}")

    # 向上拖到顶：夹在屏幕可用区域顶部
    cur_center = QPoint(b.x() + 18, b.y() + 48)
    press(b, cur_center)
    move(b, QPoint(cur_center.x(), cur_center.y() - 5000))
    app.processEvents()
    check("向上滑到顶被夹在可用区域顶部", b.y() == T and b.x() == base_x,
          f"y={b.y()} T={T}")
    release(b, QPoint(cur_center.x(), cur_center.y() - 5000))
    app.processEvents()
    check("顶部夹取松手后位置保持且已保存",
          b.y() == T and b._dock_y == T + DOCK_WIN_H // 2 and len(emitted) == 2,
          f"y={b.y()} dock_y={b._dock_y} emitted={len(emitted)}")

    # 向下拖到底：夹在可用区域底部
    cur_center = QPoint(b.x() + 18, b.y() + 48)
    press(b, cur_center)
    move(b, QPoint(cur_center.x(), cur_center.y() + 5000))
    app.processEvents()
    check("向下滑到底被夹在可用区域底部", b.y() == B - DOCK_WIN_H,
          f"y={b.y()} B={B}")
    release(b, QPoint(cur_center.x(), cur_center.y() + 5000))
    app.processEvents()
    check("底部夹取松手后位置保持且已保存",
          b.y() == B - DOCK_WIN_H and b._dock_y == B - DOCK_WIN_H + DOCK_WIN_H // 2
          and len(emitted) == 3,
          f"y={b.y()} dock_y={b._dock_y} emitted={len(emitted)}")
    close_ball(b)

    # 斜向拖动（横向橡皮筋 10px + 纵向 40px）：松手后横向弹回贴边、纵向停在新位置
    b2 = new_ball()
    dock_right(b2, scr)
    bx, by = b2.x(), b2.y()
    em2 = []
    b2.position_changed.connect(lambda: em2.append(1))
    c2 = QPoint(b2.x() + 18, b2.y() + 48)
    press(b2, c2)
    move(b2, QPoint(c2.x() - 10, c2.y() + 40))
    app.processEvents()
    check("斜向拖动：横向橡皮筋 30% + 纵向滑动",
          b2.x() == bx - 3 and b2.y() == by + 40,
          f"pos=({b2.x()},{b2.y()}) expect=({bx - 3},{by + 40})")
    release(b2, QPoint(c2.x() - 10, c2.y() + 40))
    wait_anim_done(b2)
    check("松手后横向回贴、纵向停在新位置",
          b2.pos() == QPoint(bx, by + 40) and b2._dock_y == by + 40 + DOCK_WIN_H // 2,
          f"pos={b2.pos()} dock_y={b2._dock_y}")
    check("斜向滑动收敛后发一次 position_changed", len(em2) == 1, f"{len(em2)} 次")
    check("收敛后定时器停止", not b2._anim_timer.isActive())
    # 滑动后仍可点击展开
    cc = QPoint(b2.x() + 18, b2.y() + 48)
    press(b2, cc)
    release(b2, cc)
    check("滑动后单击窄条仍能展开", b2._dock_anim is not None and b2._dock_anim["kind"] == "undock")
    b2._finish_animation_now(emit=False)
    close_ball(b2)


def case_expanded_vertical_slide():
    print("\n[用例] 停靠展开面板沿边上下滑动")
    scr = app.primaryScreen().availableGeometry()
    L, T = scr.left(), scr.top()
    R, B = L + scr.width(), T + scr.height()
    b = new_ball()
    dock_right(b, scr)
    b._dock_y = T + scr.height() // 2
    b._restore_docked_strip()
    b._show("停靠展开文字")
    app.processEvents()
    bc0 = anchor_center_screen(b)
    base_x, base_y = b.x(), b.y()
    layout0 = b._layout_key
    check("准备：展开态为窄条面板", b._main.paint_mode == "strip" and b._has_text)

    emitted = []
    b.position_changed.connect(lambda: emitted.append(1))
    press(b, bc0)
    move(b, QPoint(bc0.x(), bc0.y() + 40))
    app.processEvents()
    bc1 = anchor_center_screen(b)
    check("竖向拖动沿边滑动 40px、x 不变",
          b.x() == base_x and b.y() == base_y + 40,
          f"pos=({b.x()},{b.y()}) base=({base_x},{base_y})")
    check("滑动中保持停靠展开、窄条形态与布局不翻面",
          b._dock_edge == "right" and b._has_text and b._main.paint_mode == "strip"
          and b._layout_key == layout0,
          f"edge={b._dock_edge} key={b._layout_key} layout0={layout0}")
    check("锚点随窗口同步下移 40px", bc1.x() == bc0.x() and bc1.y() == bc0.y() + 40,
          f"{bc0} -> {bc1}")
    check("滑动中窗口不超出屏幕", b.y() >= T and b.y() + b.height() <= B,
          f"y={b.y()} h={b.height()} B={B}")
    release(b, QPoint(bc0.x(), bc0.y() + 40))
    app.processEvents()
    check("滑动松手发一次 position_changed", len(emitted) == 1, f"{len(emitted)} 次")
    st = b.save_state()
    check("新 dock_y 已记录", st[2] == "right" and st[3] == b._dock_y,
          f"state={st} dock_y={b._dock_y}")

    # 后续文字刷新不跳位、不翻面
    b._show("后续刷新文字")
    app.processEvents()
    check("后续文字刷新窗口与锚点不跳",
          b.pos() == QPoint(base_x, base_y + 40) and anchor_center_screen(b) == bc1
          and b._main.paint_mode == "strip",
          f"pos={b.pos()} anchor={anchor_center_screen(b)} vs {bc1}")

    # 向上拖到顶：面板夹在屏幕内
    press(b, bc1)
    move(b, QPoint(bc1.x(), bc1.y() - 5000))
    app.processEvents()
    check("展开面板向上滑到顶被夹在屏幕内", b.y() == T, f"y={b.y()} T={T}")
    release(b, QPoint(bc1.x(), bc1.y() - 5000))
    app.processEvents()
    check("顶部松手再发一次 position_changed", len(emitted) == 2, f"{len(emitted)} 次")
    close_ball(b)


def case_drag_from_docked_text_undocks():
    print("\n[用例] 停靠展开态拖动 → 解除停靠、球坐标不跳")
    scr = app.primaryScreen().availableGeometry()
    L, T = scr.left(), scr.top()
    R, B = L + scr.width(), T + scr.height()
    b = new_ball()
    dock_right(b, scr)
    b._dock_y = T + scr.height() // 2
    b._restore_docked_strip()
    b._show("停靠展开文字")
    app.processEvents()
    check("展开文字后仍为窄条形态", b._main.paint_mode == "strip",
          f"mode={b._main.paint_mode}")
    bc0 = anchor_center_screen(b)
    emitted = []
    b.position_changed.connect(lambda: emitted.append(1))
    press(b, bc0)
    move(b, QPoint(bc0.x() - 40, bc0.y()))
    app.processEvents()
    check("开始拖动即解除停靠", b._dock_edge is None and b._has_text)
    bc1 = anchor_center_screen(b)
    check("首帧拖动锚点位移=鼠标位移（无跳变）",
          bc1.x() == bc0.x() - 40 and bc1.y() == bc0.y(),
          f"{bc0} -> {bc1}")
    release(b, QPoint(bc0.x() - 40, bc0.y()))
    app.processEvents()
    check("松手后立即发一次 position_changed", len(emitted) == 1, f"{len(emitted)} 次")
    check("保存状态为自由位置", b.save_state()[2] == "", f"state={b.save_state()}")
    check("拖动后仍显示文字", b._has_text and b._edit.isVisible())
    close_ball(b)


def case_dock_top_bottom():
    print("\n[用例] 上/下边缘停靠、悬停、沿边滑动、剥离、展开与持久化")
    scr = app.primaryScreen().availableGeometry()
    L, T = scr.left(), scr.top()
    R, B = L + scr.width(), T + scr.height()
    for edge in ("top", "bottom"):
        b = new_ball()
        emitted = []
        b.position_changed.connect(lambda: emitted.append(1))
        dock_x = dock_tb(b, edge, scr)
        win_w, win_h = DOCK_WIN_H, DOCK_WIN_W  # 96, 24
        check(f"{edge} 停靠后状态正确",
              b._docked and b._dock_edge == edge and b.width() == win_w
              and b.height() == win_h,
              f"docked={b._docked} edge={b._dock_edge} size=({b.width()},{b.height()})")
        flush_ok = (b.y() == T) if edge == "top" else (b.y() + b.height() == B)
        check(f"{edge} 窗口紧贴屏幕边缘", flush_ok and L <= b.x() <= R - win_w,
              f"pos=({b.x()},{b.y()}) TR=({L},{T},{R},{B})")
        check(f"{edge} 记录 dock_x / 清空 dock_y",
              b._dock_x == b.x() + win_w // 2 and b._dock_y == -1,
              f"dock_x={b._dock_x} x={b.x()} dock_y={b._dock_y}")
        check(f"{edge} 停靠只发一次位置信号且定时器停止",
              len(emitted) == 1 and not b._anim_timer.isActive(),
              f"emitted={len(emitted)} timer={b._anim_timer.isActive()}")
        check(f"{edge} 停靠态为横向窄条绘制",
              b._main.paint_mode == "strip" and b._main._edge == edge
              and b._main.width() == win_w and b._main.height() == win_h,
              f"mode={b._main.paint_mode} edge={b._main._edge}")

        # 持久化
        st = b.save_state()
        check(f"{edge} save_state 字段",
              len(st) == 6 and st[2] == edge and st[3] == -1 and st[5] == dock_x
              and isinstance(st[4], str) and len(st[4]) > 0,
              f"state={st}")
        b2 = FloatingBallWindow()
        b2.load_pos(st[0], st[1], st[2], st[3], st[4], st[5])
        b2.show()
        app.processEvents()
        OPEN_WINDOWS.append(b2)
        flush2 = (b2.y() == T) if edge == "top" else (b2.y() + b2.height() == B)
        check(f"{edge} 重启恢复横向窄条",
              b2._docked and b2._dock_edge == edge and b2.width() == win_w
              and b2.height() == win_h and flush2 and abs(b2._dock_x - dock_x) <= 1,
              f"docked={b2._docked} edge={b2._dock_edge} size=({b2.width()},{b2.height()}) dock_x={b2._dock_x}")
        close_ball(b2)

        # 悬停变粗（垂直厚度 10→14），窗口不动
        pos0, size0 = b.pos(), b.size()
        b._on_strip_hover(True)
        pump(260)
        check(f"{edge} 悬停厚度接近 1 且窗口不动",
              b._hover_t > 0.9 and b.pos() == pos0 and b.size() == size0,
              f"hover_t={b._hover_t:.3f}")
        img = b._main.grab().toImage()
        y_probe = 14 if edge == "top" else 10
        check(f"{edge} 悬停后窄条向内变厚可见",
              img.pixelColor(win_w // 2, y_probe).alpha() > 0,
              f"alpha={img.pixelColor(win_w // 2, y_probe).alpha()}")
        b._on_strip_hover(False)
        wait_anim_done(b)
        check(f"{edge} 移开悬停恢复", abs(b._hover_t) < 0.02 and not b._anim_timer.isActive())

        # 沿边缘横向滑动 40px
        bc = QPoint(int(round(b._visible_strip_center()[0])), int(round(b._visible_strip_center()[1])))
        base_x, base_y = b.x(), b.y()
        delta_x = 40 if base_x + 40 <= R - win_w else -40
        emitted.clear()
        press(b, bc)
        move(b, QPoint(bc.x() + delta_x, bc.y()))
        app.processEvents()
        check(f"{edge} 沿边缘横向滑动 40px",
              b.x() == base_x + delta_x and b.y() == base_y
              and b._dock_x == b.x() + win_w // 2 and b._dock_edge == edge,
              f"pos=({b.x()},{b.y()}) base=({base_x},{base_y}) dock_x={b._dock_x}")
        release(b, QPoint(bc.x() + delta_x, bc.y()))
        app.processEvents()
        check(f"{edge} 滑动松手停在新位置并保存一次",
              b.pos() == QPoint(base_x + delta_x, base_y) and len(emitted) == 1
              and b.save_state()[5] == b._dock_x,
              f"pos={b.pos()} emitted={len(emitted)} st={b.save_state()}")

        # 垂直边方向橡皮筋（10px）→ 松手回贴
        bc = QPoint(int(round(b._visible_strip_center()[0])), int(round(b._visible_strip_center()[1])))
        base_x, base_y = b.x(), b.y()
        outward = 10 if edge == "top" else -10
        emitted.clear()
        press(b, bc)
        move(b, QPoint(bc.x(), bc.y() + outward))
        app.processEvents()
        rub = 3 if edge == "top" else -3
        check(f"{edge} 向外橡皮筋 30% 跟随并被拉长",
              b.y() == base_y + rub and b.x() == base_x and b._main._peel > 0.4,
              f"y={b.y()} expect={base_y + rub} peel={b._main._peel:.2f}")
        release(b, QPoint(bc.x(), bc.y() + outward))
        wait_anim_done(b)
        check(f"{edge} 橡皮筋松手回贴且不保存",
              b.pos() == QPoint(base_x, base_y) and b._docked and len(emitted) == 0,
              f"pos={b.pos()} emitted={len(emitted)}")

        # 向外拉 >20px → 剥离自由圆球
        bc = QPoint(int(round(b._visible_strip_center()[0])), int(round(b._visible_strip_center()[1])))
        press(b, bc)
        move(b, QPoint(bc.x(), bc.y() + (30 if edge == "top" else -30)))
        check(f"{edge} 向外拉 >20px 剥离为自由圆球",
              b._dock_edge is None and not b._docked and b.width() == 88
              and b._drag_mode == "free",
              f"edge={b._dock_edge} docked={b._docked} w={b.width()} mode={b._drag_mode}")
        # 往回拖到屏幕内再松手
        cur = QPoint(bc.x(), bc.y() + (30 if edge == "top" else -30))
        move(b, QPoint(cur.x(), cur.y() + (100 if edge == "top" else -100)))
        release(b, QPoint(cur.x(), cur.y() + (100 if edge == "top" else -100)))
        wait_anim_done(b)
        check(f"{edge} 剥离后保持自由圆球",
              not b._docked and b._dock_edge is None and b.width() == 88)
        close_ball(b)

        # 展开文字：保持横向窄条贴边，面板向内展开
        dx0 = L + scr.width() // 2
        b3 = FloatingBallWindow()
        b3.load_pos(0, 0, edge, -1, app.primaryScreen().name(), dx0)
        b3.show()
        app.processEvents()
        OPEN_WINDOWS.append(b3)
        em3 = []
        b3.position_changed.connect(lambda: em3.append(1))
        check(f"{edge} 准备：窄条贴边", b3._docked and b3._dock_edge == edge)
        b3._show("上下边缘展开文字")
        app.processEvents()
        check(f"{edge} 展开后窗口尺寸 312x176 且贴边",
              b3.width() == 312 and b3.height() == 176
              and ((b3.y() == T) if edge == "top" else (b3.y() + b3.height() == B)),
              f"pos={b3.pos()} size=({b3.width()},{b3.height()})")
        check(f"{edge} 展开后仍保持横向窄条形态",
              b3._main.paint_mode == "strip" and b3._main._edge == edge
              and b3._main.width() == win_w and b3._main.height() == win_h,
              f"mode={b3._main.paint_mode} edge={b3._main._edge} size=({b3._main.width()},{b3._main.height()})")
        check(f"{edge} 展开布局方向正确",
              b3._layout_key and b3._layout_key[1] == (edge == "bottom"),
              f"key={b3._layout_key}")
        bc3 = QPoint(int(round(b3._visible_strip_center()[0])), int(round(b3._visible_strip_center()[1])))
        exp_y = (T + DOCK_STRIP_W / 2.0) if edge == "top" else (B - DOCK_STRIP_W / 2.0)
        exp_x = b3.x() + 156
        check(f"{edge} 窄条中心贴边且水平对齐锚点",
              abs(bc3.x() - exp_x) <= 1 and abs(bc3.y() - exp_y) <= 1
              and b3._dock_x == b3.x() + 156,
              f"bc={bc3} expect=({exp_x},{exp_y}) dock_x={b3._dock_x}")
        check(f"{edge} 文字框在屏幕内",
              b3.x() + b3._edit.x() >= L and b3.x() + b3._edit.x() + b3._edit.width() <= R,
              f"edit_x={b3.x() + b3._edit.x()}")

        # 展开态沿边横向滑动 40px
        base_x, base_y = b3.x(), b3.y()
        dx = 40 if base_x + 40 <= R - 312 else -40
        press(b3, bc3)
        move(b3, QPoint(bc3.x() + dx, bc3.y()))
        app.processEvents()
        check(f"{edge} 展开态沿边滑动",
              b3.x() == base_x + dx and b3.y() == base_y and b3._dock_edge == edge
              and b3._main.paint_mode == "strip",
              f"pos=({b3.x()},{b3.y()}) base=({base_x},{base_y}) edge={b3._dock_edge}")
        release(b3, QPoint(bc3.x() + dx, bc3.y()))
        app.processEvents()
        check(f"{edge} 展开态滑动松手发一次位置信号",
              len(em3) == 1, f"{len(em3)} 次")
        bc3 = QPoint(int(round(b3._visible_strip_center()[0])), int(round(b3._visible_strip_center()[1])))
        # 向内垂直拖动 → 解除停靠，锚点不跳
        inward = 40 if edge == "top" else -40
        press(b3, bc3)
        move(b3, QPoint(bc3.x(), bc3.y() + inward))
        app.processEvents()
        bc3_after = QPoint(int(round(anchor_center_screen(b3).x())),
                           int(round(anchor_center_screen(b3).y())))
        check(f"{edge} 展开态向内拖动解除停靠且锚点不跳",
              b3._dock_edge is None and b3._has_text
              and bc3_after.x() == bc3.x() and bc3_after.y() == bc3.y() + inward,
              f"edge={b3._dock_edge} {bc3} -> {bc3_after}")
        release(b3, QPoint(bc3.x(), bc3.y() + inward))
        app.processEvents()
        close_ball(b3)

        # 展开后清空 → 收回横向窄条
        b4 = FloatingBallWindow()
        b4.load_pos(0, 0, edge, -1, app.primaryScreen().name(), dx0)
        b4.show()
        app.processEvents()
        OPEN_WINDOWS.append(b4)
        b4._show("待清空")
        app.processEvents()
        em4 = []
        b4.position_changed.connect(lambda: em4.append(1))
        dock_x_before = b4._dock_x
        b4._on_clear()
        app.processEvents()
        flush4 = (b4.y() == T) if edge == "top" else (b4.y() + b4.height() == B)
        check(f"{edge} 清空收回横向窄条并保持锚点",
              b4._docked and b4.width() == win_w and b4.height() == win_h
              and flush4 and abs(b4._dock_x - dock_x_before) <= 1 and len(em4) == 1,
              f"docked={b4._docked} size=({b4.width()},{b4.height()}) dock_x={b4._dock_x} vs {dock_x_before}")
        close_ball(b4)


def case_tb_strip_click_undock():
    print("\n[用例] 上/下边缘窄条点击展开为自由圆球")
    scr = app.primaryScreen().availableGeometry()
    L, T = scr.left(), scr.top()
    R, B = L + scr.width(), T + scr.height()
    for edge in ("top", "bottom"):
        b = new_ball()
        dock_tb(b, edge, scr)
        emitted = []
        b.position_changed.connect(lambda: emitted.append(1))
        c = QPoint(int(round(b._visible_strip_center()[0])), int(round(b._visible_strip_center()[1])))
        press(b, c)
        release(b, c)
        check(f"{edge} 点击进入展开动画",
              b._dock_anim is not None and b._dock_anim["kind"] == "undock")
        wait_anim_done(b)
        check(f"{edge} 点击后回到自由圆球且干净",
              not b._docked and b._dock_edge is None and b.width() == 88
              and b.height() == 88 and len(emitted) == 1
              and b.save_state()[2] == "",
              f"docked={b._docked} edge={b._dock_edge} size=({b.width()},{b.height()}) em={len(emitted)}")
        close_ball(b)


def case_persist_no_disk_during_anim():
    print("\n[用例] 动画期间不写盘（position_changed 计数）")
    scr = app.primaryScreen().availableGeometry()
    L, T = scr.left(), scr.top()
    R, B = L + scr.width(), T + scr.height()
    b = new_ball()
    emitted = []
    b.position_changed.connect(lambda: emitted.append(1))
    # 拖到距右边缘 30px（触发吸附）
    target_cx = R - 30
    target_cy = T + scr.height() // 2
    b.move(R - 88, target_cy - 44)
    b._sync_pos()
    cur = drag_free(b, target_cx - (b.x() + 44), target_cy - (b.y() + 44))
    release(b, cur)
    check("进入停靠动画", b._dock_anim is not None)
    tick_times = []

    def on_tick():
        tick_times.append(time.perf_counter())

    b._anim_timer.timeout.connect(on_tick)
    t0 = time.perf_counter()
    end = time.time() + 1.2
    emitted_mid = None
    while time.time() < end:
        app.processEvents()
        if emitted_mid is None and len(tick_times) >= 3:
            emitted_mid = len(emitted)
        if b._dock_anim is None and b._docked and not b._anim_timer.isActive():
            break
        time.sleep(0.002)
    settle_ms = (time.perf_counter() - t0) * 1000.0
    intervals = [(tick_times[i] - tick_times[i - 1]) * 1000.0 for i in range(1, len(tick_times))]
    check("动画多帧期间未发 position_changed", emitted_mid == 0,
          f"中途发出 {emitted_mid} 次")
    check("动画收敛后仅发一次", len(emitted) == 1, f"共 {len(emitted)} 次")
    check("收敛后定时器停止", not b._anim_timer.isActive())
    check("停靠动画在合理时长内收敛", settle_ms < 900, f"{settle_ms:.1f}ms")
    if intervals:
        avg = sum(intervals) / len(intervals)
        mx = max(intervals)
        print(f"    [info] 停靠动画 {len(tick_times)} 帧，总耗时 {settle_ms:.0f}ms，"
              f"平均帧间隔 {avg:.1f}ms，最大 {mx:.1f}ms")
    close_ball(b)


def case_strip_eyes():
    print("\n[用例] 窄条双眼表情与眨眼")
    scr = app.primaryScreen().availableGeometry()
    # 自由圆球（未停靠）不启动眨眼
    b0 = new_ball(scr.left() + 200, scr.top() + 200)
    check("未连接自由圆球不启动眨眼", not b0._blink_timer.isActive())
    b0.set_connected(True)
    check("已连接自由圆球启动眨眼定时器", b0._blink_timer.isActive())
    b0._blink_timer.stop()
    b0._blink_active = False
    b0._main.set_blink(1.0)
    app.processEvents()
    img_ball = b0._main.grab().toImage()
    xs = []
    for yy in range(56):
        for xx in range(56):
            c = img_ball.pixelColor(xx, yy)
            # grab() 背景为 240 灰；球体是浅蓝色（绿色通道/蓝色通道明显不同）
            if abs(c.red() - 240) > 10 or abs(c.blue() - 240) > 10:
                xs.append(xx)
    bw = (max(xs) - min(xs) + 1) if xs else 0
    check("自由圆球放大后直径约 44px", 42 <= bw <= 48,
          f"width={bw}")
    close_ball(b0)

    b = new_ball()
    dock_right(b, scr)
    check("准备：贴边窄条尺寸已放大（可见 12×80）",
          b._docked and DOCK_STRIP_W == 12.0 and DOCK_STRIP_H == 80.0)
    # 已连接：两只眼睛居中并排、睁眼
    b.set_connected(True)
    check("已连接窄条启动眨眼定时器", b._blink_timer.isActive())
    b._blink_timer.stop()  # 测试期间固定睁眼，避免随机眨眼干扰取样
    b._blink_active = False
    b._main.set_blink(1.0)
    app.processEvents()
    im = b._main.grab().toImage()
    rect = fb._strip_rect("right", DOCK_WIN_W, DOCK_WIN_H, 0.0, 0.0)
    cx = rect[0] + rect[2] / 2.0
    cy = rect[1] + rect[3] / 2.0
    dx = EYE_GAP / 2.0 + EYE_W / 2.0
    ex1, ex2 = int(round(cx - dx)), int(round(cx + dx))
    ey = int(round(cy))
    c1 = im.pixelColor(ex1, ey)
    c2 = im.pixelColor(ex2, ey)
    cmid = im.pixelColor(int(round(cx)), ey)
    check("两只眼睛左右居中且呈深色",
          c1.red() < 90 and c2.red() < 90 and c1.alpha() > 200 and c2.alpha() > 200,
          f"left=({c1.red()},{c1.green()},{c1.blue()}) right=({c2.red()},{c2.green()},{c2.blue()})")
    check("两眼之间为窄条本体颜色（不是绿点/不是居中单点）",
          cmid.red() > 90 and cmid.green() > c1.green(),
          f"mid=({cmid.red()},{cmid.green()},{cmid.blue()})")
    # 断开连接：闭眼变淡
    b.set_connected(False)
    check("断开连接后停掉眨眼定时器", not b._blink_timer.isActive())
    app.processEvents()
    im_off = b._main.grab().toImage()
    off1 = im_off.pixelColor(ex1, ey)
    off2 = im_off.pixelColor(ex2, ey)
    check("断开连接时闭眼变淡（颜色明显浅于睁眼）",
          off1.red() > c1.red() + 20 and off2.red() > c2.red() + 20,
          f"open_r={c1.red()},{c2.red()} closed_r={off1.red()},{off2.red()}")

    # 眨眼：几帧内眼睛高度收窄再恢复
    b.set_connected(True)
    b._blink_timer.stop()
    b._start_blink()
    check("触发一次眨眼进入动画", b._blink_active and b._anim_timer.isActive())
    mins = []
    t_end = time.time() + 0.45
    while time.time() < t_end:
        app.processEvents()
        mins.append(b._main._blink)
        if not b._blink_active and len(mins) > 4:
            break
        time.sleep(0.004)
    check("眨眼过程中眼睛收窄又恢复", min(mins) < 0.4 and b._main._blink == 1.0,
          f"min={min(mins):.2f} final={b._main._blink:.2f}")
    check("眨眼结束后恢复定时并停止动画定时器",
          not b._blink_active and b._blink_timer.isActive() and not b._anim_timer.isActive(),
          f"active={b._blink_active} blink_timer={b._blink_timer.isActive()} anim={b._anim_timer.isActive()}")

    # 停靠展开态仍保持眨眼（窄条可见）
    b._blink_timer.stop()
    b._show("展开时也要眨眼")
    app.processEvents()
    check("停靠展开态保持窄条并继续眨眼调度",
          b._main.paint_mode == "strip" and b._blink_timer.isActive())
    # 点击窄条展开为圆球后停止眨眼
    b._on_clear()
    app.processEvents()
    c = QPoint(int(round(b._visible_strip_center()[0])),
               int(round(b._visible_strip_center()[1])))
    press(b, c)
    release(b, c)
    wait_anim_done(b)
    check("回到自由圆球后仍保持眨眼（圆球也有眼睛）",
          not b._docked and b._main.paint_mode == "ball" and b._blink_timer.isActive(),
          f"docked={b._docked} mode={b._main.paint_mode} timer={b._blink_timer.isActive()}")
    b.set_connected(False)
    check("断开连接后圆球停止眨眼",
          not b._blink_timer.isActive() and not b._blink_active,
          f"timer={b._blink_timer.isActive()} active={b._blink_active}")
    close_ball(b)

    # 上下横条：眼睛间距比竖条更大
    scr = app.primaryScreen().availableGeometry()
    bh = new_ball()
    dock_tb(bh, "top", scr)
    bh.set_connected(True)
    bh._blink_timer.stop()
    bh._blink_active = False
    bh._main.set_blink(1.0)
    app.processEvents()
    imh = bh._main.grab().toImage()
    rh = fb._strip_rect("top", DOCK_WIN_W, DOCK_WIN_H, 0.0, 0.0) if False else fb._strip_rect("top", 96, 24, 0.0, 0.0)
    hcx = rh[0] + rh[2] / 2.0
    hcy = rh[1] + rh[3] / 2.0
    hdx = EYE_GAP_HORIZONTAL / 2.0 + EYE_W / 2.0
    hx1, hx2 = int(round(hcx - hdx)), int(round(hcx + hdx))
    hy = int(round(hcy))
    hc1 = imh.pixelColor(hx1, hy)
    hc2 = imh.pixelColor(hx2, hy)
    hmid = imh.pixelColor(int(round(hcx)), hy)
    check("横条两眼间距增大且仍居中",
          EYE_GAP_HORIZONTAL > EYE_GAP and hc1.red() < 90 and hc2.red() < 90
          and hmid.red() > 90,
          f"gap={EYE_GAP_HORIZONTAL} eye_r={hc1.red()},{hc2.red()} mid_r={hmid.red()}")
    # 距中心 1.5px 处：旧间距（2.2）时落在眼睛内，新间距（4.0）时落在两眼之间空白
    inner_l = imh.pixelColor(int(hcx - 1.5), hy).red()
    inner_r = imh.pixelColor(int(hcx + 1.5), hy).red()
    check("横条两眼之间空隙更大（中心附近不再是眼睛）",
          inner_l > 90 and inner_r > 90, f"inner_r={inner_l},{inner_r}")
    bh.close()


def case_paint_modes():
    print("\n[用例] 三种绘制模式冒烟")
    scr = app.primaryScreen().availableGeometry()
    b = new_ball(scr.left() + 200, scr.top() + 200)
    b.set_connected(True)
    b._main.set_color(QColor(255, 100, 100, 160))
    img = b._main.grab()
    c = img.toImage().pixelColor(28, 28)
    check("ball 模式绘制有内容", img.width() == 56 and img.height() == 56 and c.alpha() > 0,
          f"size=({img.width()},{img.height()}) alpha={c.alpha()}")
    b._main.set_deform(-3.0, 0.0, 1.1, 0.95)
    b._main.set_magnet(0.8, "right")
    b._main.set_border(QColor(255, 100, 100, 200))
    img2 = b._main.grab()
    check("ball 模式形变/磁吸/边框绘制不报错", not img2.isNull())
    close_ball(b)

    b2 = new_ball()
    dock_right(b2, scr)
    b2.set_connected(True)
    b2._main.set_border(QColor(255, 100, 100, 200))
    img3 = b2._main.grab()
    im3 = img3.toImage()
    sc = im3.pixelColor(DOCK_WIN_W - 5, DOCK_WIN_H // 2)
    check("strip 模式窄条贴边绘制有内容",
          img3.width() == DOCK_WIN_W and img3.height() == DOCK_WIN_H and sc.alpha() > 0,
          f"size=({img3.width()},{img3.height()}) alpha={sc.alpha()}")
    # 悬停变宽后仍贴边
    b2._main.set_strip_hover(1.0)
    im4 = b2._main.grab().toImage()
    left_edge_px = im4.pixelColor(DOCK_WIN_W - 13, DOCK_WIN_H // 2)
    check("strip 悬停变宽向屏幕内侧延伸且贴边不动",
          left_edge_px.alpha() > 0 and im4.pixelColor(DOCK_WIN_W - 5, DOCK_WIN_H // 2).alpha() > 0,
          f"hover_px_alpha={left_edge_px.alpha()}")
    close_ball(b2)

    # blob 模式：动画中途抓一帧
    b3 = new_ball(scr.left() + 300, scr.top() + 300)
    b3._start_dock("right", app.primaryScreen())
    check("_start_dock 进入 blob 模式", b3._main.paint_mode == "blob" and b3._dock_anim is not None)
    b3._apply_dock_anim_frame(0.5)
    img5 = b3._main.grab()
    check("blob 模式中途绘制不报错", not img5.isNull() and img5.width() > 0)
    b3._finish_animation_now(emit=False)
    check("立即收尾后变回窄条",
          b3._docked and b3._main.paint_mode == "strip" and b3.width() == DOCK_WIN_W)
    close_ball(b3)


def main():
    try:
        case_spring()
        case_config_compat()
        case_multiscreen_geom()
        case_magnet()
        case_jelly()
        case_drag_magnet_no_drift()
        case_dock_right_and_restore()
        case_dock_top_bottom()
        case_tb_strip_click_undock()
        case_free_release_spring()
        case_hover()
        case_strip_click_undock()
        case_strip_peel()
        case_strip_vertical_slide()
        case_text_anchor_right()
        case_text_anchor_left()
        case_left_anchor_relayout_and_drag()
        case_invalid_dock_config()
        case_drag_from_docked_text_undocks()
        case_expanded_vertical_slide()
        case_persist_no_disk_during_anim()
        case_strip_eyes()
        case_paint_modes()
    finally:
        for b in list(OPEN_WINDOWS):
            close_ball(b)

    print(f"\n{'=' * 46}")
    print(f"通过 {len(PASSED)} 项，失败 {len(FAILED)} 项")
    if FAILED:
        print("\n失败明细：")
        for name, detail in FAILED:
            print(f"  - {name}  {detail}")
        sys.exit(1)
    print("全部通过")


if __name__ == "__main__":
    main()
