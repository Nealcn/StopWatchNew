#!/usr/bin/env python3
"""待机形体呼吸自检：窄条长短 / 小球胀缩 / 状态门控 / 性能约束

用法：cd desktop && python verify_breath.py
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from PyQt5.QtWidgets import QApplication
from PyQt5.QtCore import Qt, QPoint

app = QApplication(sys.argv)

from voicestick.ui import floatball as fb  # noqa: E402
from voicestick.ui.floatball import (  # noqa: E402
    FloatingBallWindow,
    BREATH_PERIOD_MS, BREATH_TICK_MS, BREATH_RAMP_MS,
    BREATH_STRIP_AMP, BREATH_BALL_AMP,
    DOCK_STRIP_H, DOCK_STRIP_W, BALL_R,
)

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


def new_ball(x, y):
    b = FloatingBallWindow()
    b.show()
    app.processEvents()
    b.move(x, y)
    b._sync_pos()
    OPEN_WINDOWS.append(b)
    return b


def close_ball(b):
    try:
        b._breath_timer.stop()
        b._blink_timer.stop()
        b._anim_timer.stop()
        b.close()
        b.deleteLater()
    except Exception:
        pass
    if b in OPEN_WINDOWS:
        OPEN_WINDOWS.remove(b)
    app.processEvents()


def _is_painted(c):
    # grab() 背景为 240 灰，球/窄条是彩色或深色的
    return abs(c.red() - 240) > 10 or abs(c.blue() - 240) > 10


def ball_extent(img):
    xs = []
    for yy in range(img.height()):
        for xx in range(img.width()):
            if _is_painted(img.pixelColor(xx, yy)):
                xs.append(xx)
    if not xs:
        return 0, 0, 0
    return max(xs) - min(xs) + 1, min(xs), max(xs)


def strip_vertical_extent(img, x):
    ys = [y for y in range(img.height()) if _is_painted(img.pixelColor(x, y))]
    if not ys:
        return 0, 0, 0
    return max(ys) - min(ys) + 1, min(ys), max(ys)


def strip_horizontal_extent(img, y):
    xs = [x for x in range(img.width()) if _is_painted(img.pixelColor(x, y))]
    if not xs:
        return 0, 0, 0
    return max(xs) - min(xs) + 1, min(xs), max(xs)


def case_constants():
    print("\n[用例] 呼吸参数（性能优先）")
    check("周期 4 秒（约 15 次/分钟慢呼吸）", BREATH_PERIOD_MS == 4000.0)
    check("刷新 25fps（40ms，低于 60fps 弹簧动画帧率）",
          BREATH_TICK_MS == 40)
    check("启停渐入渐出 280ms", BREATH_RAMP_MS == 280.0)
    check("参数符合设计：窄条 ±18% / 小球 ±9%",
          BREATH_STRIP_AMP == 0.18 and BREATH_BALL_AMP == 0.09)
    check("窄条最长仍在 96px 停靠窗口内",
          DOCK_STRIP_H * (1 + BREATH_STRIP_AMP) <= fb.DOCK_WIN_H,
          f"max_len={DOCK_STRIP_H * (1 + BREATH_STRIP_AMP)}")
    check("小球最大半径仍在 56x56 控件内",
          BALL_R * (1 + BREATH_BALL_AMP) < 28.0)


def case_ball_breath():
    print("\n[用例] 自由小球：径向胀缩呼吸 + 门控")
    scr = app.primaryScreen().availableGeometry()
    b = new_ball(scr.left() + 240, scr.top() + 240)
    b.set_connected(True)
    app.processEvents()
    check("已连接就绪：启动待机呼吸定时器",
          b._breath_active and b._breath_timer.isActive()
          and b._breath_timer.interval() == 40,
          f"active={b._breath_active} timer={b._breath_timer.isActive()} "
          f"ms={b._breath_timer.interval()}")
    check("待机呼吸使用独立定时器，不唤醒 60fps 弹簧动画定时器",
          not b._anim_timer.isActive())

    # 驱动逻辑：相位 +1 附近为正（放大），-1 附近为负（缩小），停用后归零
    b._breath_timer.stop()
    b._breath_active = True
    b._breath_env = 1.0
    b._breath_phase = BREATH_PERIOD_MS / 4.0
    b._breath_clock.restart()
    b._breath_tick()
    v_long = b._main._breath
    b._breath_phase = BREATH_PERIOD_MS * 3.0 / 4.0
    b._breath_clock.restart()
    b._breath_tick()
    v_short = b._main._breath
    check("相位驱动：四分之一周期为正值，四分之三周期为负值",
          v_long > 0.9 and v_short < -0.9,
          f"long={v_long:.2f} short={v_short:.2f}")

    # 实际渲染：直径随呼吸变化，圆心不动
    b._breath_active = True
    b._breath_env = 1.0
    b._main.set_blink(1.0)
    b._main.set_breath(1.0)
    im_long = b._main.grab().toImage()
    w_long, l1, r1 = ball_extent(im_long)
    b._main.set_breath(0.0)
    im_mid = b._main.grab().toImage()
    w_mid, l0, r0 = ball_extent(im_mid)
    b._main.set_breath(-1.0)
    im_short = b._main.grab().toImage()
    w_short, l2, r2 = ball_extent(im_short)
    check("小球呼吸直径变化约 ±4px（含描边/抗锯齿：中≈46、长≈50、短≈42）",
          2 <= w_long - w_mid <= 5 and 2 <= w_mid - w_short <= 5
          and 45 <= w_mid <= 47,
          f"long={w_long} mid={w_mid} short={w_short}")
    check("呼吸只改大小不改圆心（左右边界围绕中心对称变化）",
          (l1 + r1) == (l0 + r0) == (l2 + r2) and w_long > w_mid > w_short,
          f"centers={(l1 + r1, l0 + r0, l2 + r2)} widths={(w_long, w_mid, w_short)}")
    b._main.set_breath(0.0)

    # 状态门控：非就绪暂停，渐出后停表归零
    b._sync_breath()
    check("恢复就绪后重新启动呼吸", b._breath_active and b._breath_timer.isActive())
    b._on_status("录音中…")
    check("录音中：目标呼吸暂停", not b._breath_active)
    pump(420)
    check("录音中渐出后完全停止定时器且呼吸归零（不空转）",
          not b._breath_timer.isActive() and b._main._breath == 0.0,
          f"timer={b._breath_timer.isActive()} breath={b._main._breath:.3f}")
    b._on_status("识别中…")
    b._on_status("成稿中…")
    b._on_status("翻译中…")
    check("思考态（识别/成稿/翻译）不呼吸", not b._breath_active)
    b._on_status("错误: 超时")
    check("错误红不呼吸", not b._breath_active)
    b._on_status("已复制")
    check("成功绿不呼吸", not b._breath_active)
    b._on_status("就绪")
    check("回到就绪恢复呼吸", b._breath_active and b._breath_timer.isActive())

    b._llm_busy = True
    b._apply_status_visual()
    check("手动 LLM 等待（思考态）暂停呼吸", not b._breath_active)
    b._llm_busy = False
    b._apply_status_visual()
    check("手动 LLM 完成恢复呼吸", b._breath_active)

    b._drag_mode = "free"
    b._sync_breath()
    check("拖拽中暂停呼吸", not b._breath_active)
    b._drag_mode = None
    b._sync_breath()
    check("松手后恢复呼吸", b._breath_active)

    b.set_connected(False)
    check("断开连接后仍以同幅度运行待机呼吸（离线不再停表）",
          b._breath_active and b._breath_timer.isActive()
          and not b._pulse.isActive(),
          f"active={b._breath_active} timer={b._breath_timer.isActive()} "
          f"pulse={b._pulse.isActive()}")
    # 离线边框透明度随呼吸正弦平滑变化（不再是 100/200 跳变）
    b._breath_timer.stop()
    b._breath_active = True
    b._breath_env = 1.0
    b._main.set_blink(1.0)
    alphas = []
    for phase_v in (0.0, BREATH_PERIOD_MS / 4.0, BREATH_PERIOD_MS * 3.0 / 4.0):
        b._breath_phase = phase_v
        b._breath_clock.restart()
        b._breath_tick()
        alphas.append(b._main._border.alpha() if b._main._border else -1)
    check("离线边框透明度随呼吸平滑变化（约 150 → 200 → 100）",
          146 <= alphas[0] <= 154 and 195 <= alphas[1] <= 201
          and 99 <= alphas[2] <= 105,
          f"alphas={alphas}")
    check("离线边框颜色取自当前主题雾面离线色",
          b._main._border is not None
          and (b._main._border.rgb() & 0xFFFFFF)
          == (b._main._color.rgb() & 0xFFFFFF),
          f"border={b._main._border.rgb() if b._main._border else None} "
          f"color={b._main._color.rgb()}")
    b.set_connected(True)
    check("重新连接恢复呼吸并清除离线边框",
          b._breath_active and b._breath_timer.isActive()
          and b._main._border is None)

    b.hide()
    app.processEvents()
    check("窗口隐藏时暂停呼吸", not b._breath_active)
    pump(420)
    check("隐藏后呼吸定时器停止", not b._breath_timer.isActive())
    b.show()
    app.processEvents()
    check("窗口重新显示恢复呼吸",
          b._breath_active and b._breath_timer.isActive())
    close_ball(b)


def case_strip_breath():
    print("\n[用例] 贴边窄条：沿边长度伸缩，厚度/中心/窗口不动")
    scr = app.primaryScreen().availableGeometry()
    b = new_ball(scr.left() + 300, scr.top() + 300)
    b._dock_edge = "right"
    b._dock_y = scr.top() + 320
    b._dock_screen = app.primaryScreen().name()
    b._restore_docked_strip()
    app.processEvents()
    b.set_connected(True)
    app.processEvents()
    check("准备：右侧贴边窄条已连接并启动呼吸",
          b._main.paint_mode == "strip" and b._docked
          and b._breath_active and b._breath_timer.isActive(),
          f"mode={b._main.paint_mode} docked={b._docked} active={b._breath_active}")

    win_before = (b.x(), b.y(), b.width(), b.height())
    m_before = (b._main.x(), b._main.y(), b._main.width(), b._main.height())
    b._breath_timer.stop()
    b._breath_active = True
    b._breath_env = 1.0
    b._main.set_blink(1.0)
    rect = fb._strip_rect("right", fb.DOCK_WIN_W, fb.DOCK_WIN_H, 0.0, 0.0)
    sx, sy, sw, sh = rect
    x_probe = int(round(sx + sw / 2.0))

    b._main.set_breath(1.0)
    e_long, a1, c1 = strip_vertical_extent(b._main.grab().toImage(), x_probe)
    b._main.set_breath(0.0)
    e_mid, a0, c0 = strip_vertical_extent(b._main.grab().toImage(), x_probe)
    b._main.set_breath(-1.0)
    e_short, a2, c2 = strip_vertical_extent(b._main.grab().toImage(), x_probe)
    check("竖条长度：基准约 80px，最长约 94px，最短约 66px",
          78 <= e_mid <= 82 and 91 <= e_long <= 96 and 63 <= e_short <= 69,
          f"long={e_long} mid={e_mid} short={e_short}")
    check("竖条呼吸围绕停靠锚点中心伸缩（不偏移）",
          (a1 + c1) == (a0 + c0) == (a2 + c2) and e_long > e_mid > e_short,
          f"centers={(a1 + c1, a0 + c0, a2 + c2)} lens={(e_long, e_mid, e_short)}")
    check("窄条呼吸仅改绘制：窗口/子控件几何完全不变",
          (b.x(), b.y(), b.width(), b.height()) == win_before
          and (b._main.x(), b._main.y(), b._main.width(), b._main.height()) == m_before,
          f"win={(b.x(), b.y(), b.width(), b.height())} vs {win_before}")

    # 水平窄条（上边）：长度沿 x 伸缩
    b._main.set_breath(0.0)
    b._dock_edge = "top"
    b._dock_y = -1
    b._dock_x = scr.left() + 400
    b._restore_docked_strip()
    app.processEvents()
    b._breath_timer.stop()
    b._breath_active = True
    b._breath_env = 1.0
    recth = fb._strip_rect("top", 96, 24, 0.0, 0.0)
    hsx, hsy, hsw, hsh = recth
    y_probe = int(round(hsy + hsh / 2.0))
    b._main.set_breath(1.0)
    he_long, ha1, hc1 = strip_horizontal_extent(b._main.grab().toImage(), y_probe)
    b._main.set_breath(-1.0)
    he_short, ha2, hc2 = strip_horizontal_extent(b._main.grab().toImage(), y_probe)
    check("横条长度同样沿边伸缩（约 94 ↔ 66）且中心不动",
          91 <= he_long <= 96 and 63 <= he_short <= 69
          and (ha1 + hc1) == (ha2 + hc2),
          f"long={he_long} short={he_short} centers={(ha1 + hc1, ha2 + hc2)}")
    check("横条最长仍在 96px 窗口内，未越界",
          hc1 <= b._main.width() - 1 and ha1 >= 0,
          f"extent={ha1}..{hc1} width={b._main.width()}")

    # 悬停变粗不影响呼吸（厚度仍随 hover 变化，长度呼吸照常）
    b._main.set_breath(0.0)
    b._main.set_strip_hover(1.0)
    im_hover = b._main.grab().toImage()
    thick_cols = [x for x in range(b._main.width())
                  if _is_painted(im_hover.pixelColor(x, y_probe))]
    check("悬停时厚度恢复 16px（呼吸不改变厚度逻辑）",
          len(thick_cols) >= 15,
          f"painted_cols={len(thick_cols)}")
    b._main.set_strip_hover(0.0)

    # 暂停/恢复：录音时窄条呼吸同样停止
    b._breath_timer.stop()
    b.set_connected(True)
    b._sync_breath()
    b._on_status("录音中…")
    pump(420)
    check("录音时窄条暂停呼吸并停止定时器",
          not b._breath_timer.isActive() and b._main._breath == 0.0)
    b.set_connected(False)
    close_ball(b)


def case_idle_cost():
    print("\n[用例] 静止/非就绪时无额外定时器空转")
    scr = app.primaryScreen().availableGeometry()
    b = new_ball(scr.left() + 260, scr.top() + 260)
    # 未连接默认同样运行待机呼吸（幅度与连接时一致）
    check("未连接空闲：同样运行待机形体呼吸（与连接时同幅度）",
          b._breath_timer.isActive() and b._breath_active
          and b._breath_timer.interval() == 40,
          f"active={b._breath_active} timer={b._breath_timer.isActive()}")
    check("未连接空闲：弹簧动画定时器也停止", not b._anim_timer.isActive())
    b.set_connected(True)
    app.processEvents()
    check("已连接就绪：仅呼吸定时器低频运行（25fps），弹簧动画仍停止",
          b._breath_timer.isActive() and b._breath_timer.interval() == 40
          and not b._anim_timer.isActive())
    # 运行一小段时间，确认呼吸值真实在变化（最多 ~0.4s 内从 0 开始起幅）
    vals = []
    end = time.time() + 0.5
    while time.time() < end:
        app.processEvents()
        vals.append(b._main._breath)
        time.sleep(0.004)
    check("呼吸值随时间平滑变化（非静止常量）",
          max(vals) - min(vals) > 0.1 and all(-1.0 <= v <= 1.0 for v in vals),
          f"min={min(vals):.2f} max={max(vals):.2f} n={len(vals)}")
    close_ball(b)


def main():
    try:
        case_constants()
        case_ball_breath()
        case_strip_breath()
        case_idle_cost()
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
