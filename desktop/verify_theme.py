#!/usr/bin/env python3
"""悬浮球色系主题 + 圆球双眼/眨眼 + 设置页色系选择 自检"""
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from PyQt5.QtWidgets import QApplication
from PyQt5.QtCore import Qt, QPoint, QRect
from PyQt5.QtGui import QColor

app = QApplication(sys.argv)

from voicestick.config import AppConfig
from voicestick import themes
from voicestick.ui import floatball as fb
from voicestick.ui.floatball import (
    FloatingBallWindow, BALL_EYE_W, BALL_EYE_H, BALL_EYE_GAP,
)
from voicestick.ui.settings import SettingsDialog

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
        b._blink_timer.stop()
        b._anim_timer.stop()
        b.close()
        b.deleteLater()
    except Exception:
        pass
    if b in OPEN_WINDOWS:
        OPEN_WINDOWS.remove(b)
    app.processEvents()


def case_themes_and_config():
    print("\n[用例] 主题表与配置兼容")
    check("提供 4 个色系", len(themes.BALL_THEMES) == 4,
          f"keys={list(themes.BALL_THEMES)}")
    check("包含冰蓝/薄荷/樱花/暖杏",
          set(themes.BALL_THEMES) == {"ice_blue", "mint", "sakura", "amber"})
    check("默认主题为冰蓝", themes.DEFAULT_THEME == "ice_blue")
    check("未知主题回退冰蓝",
          themes.normalize_theme_key("nope") == "ice_blue"
          and themes.theme_rgba("nope") == themes.theme_rgba("ice_blue"))

    c = AppConfig()
    check("config 默认主题字段", c.floatball_theme == "ice_blue", f"{c.floatball_theme!r}")

    tmp = Path(tempfile.mkdtemp(prefix="vs_theme_cfg_"))
    old_path = AppConfig.CONFIG_PATH
    try:
        p = tmp / "config.json"
        p.write_text(json.dumps({"floatball_x": 10, "floatball_y": 20}), encoding="utf-8")
        AppConfig.CONFIG_PATH = p
        old_cfg = AppConfig.load()
        check("旧配置无主题字段时默认冰蓝", old_cfg.floatball_theme == "ice_blue")
        p.write_text(json.dumps({"floatball_theme": "sakura"}), encoding="utf-8")
        new_cfg = AppConfig.load()
        check("配置可读取保存的主题", new_cfg.floatball_theme == "sakura")
    finally:
        AppConfig.CONFIG_PATH = old_path
        shutil.rmtree(tmp, ignore_errors=True)


def case_offline_palette():
    print("\n[用例] 主题雾面离线色表")
    expected = {
        "ice_blue": (168, 198, 214, 160),
        "mint": (170, 204, 194, 160),
        "sakura": (212, 188, 198, 160),
        "amber": (220, 200, 176, 160),
    }
    check("四种主题都有雾面离线色且值符合设计",
          {k: themes.offline_rgba(k) for k in themes.BALL_THEMES} == expected,
          f"{ {k: themes.offline_rgba(k) for k in themes.BALL_THEMES} }")
    check("四种离线色互不相同",
          len({themes.offline_rgba(k) for k in themes.BALL_THEMES}) == 4)
    for k in themes.BALL_THEMES:
        off = themes.offline_rgba(k)
        ready = themes.theme_rgba(k)
        chroma_off = max(off[:3]) - min(off[:3])
        chroma_ready = max(ready[:3]) - min(ready[:3])
        check(f"{k} 离线色不同于就绪主题色且更灰（低饱和）",
              off[:3] != ready[:3] and chroma_off < chroma_ready
              and off[3] == 160,
              f"off={off} ready={ready} chroma={chroma_off}/{chroma_ready}")
    check("未知主题离线色回退冰蓝",
          themes.offline_rgba("nope") == expected["ice_blue"])


def case_success_palette():
    print("\n[用例] 主题派生成功色表")
    expected = {
        "ice_blue": (98, 205, 250, 160),
        "mint": (101, 235, 181, 160),
        "sakura": (255, 140, 182, 160),
        "amber": (255, 180, 89, 160),
    }
    check("四种主题都有派生成功色且值符合设计",
          {k: themes.success_rgba(k) for k in themes.BALL_THEMES} == expected,
          f"{ {k: themes.success_rgba(k) for k in themes.BALL_THEMES} }")
    check("四种成功色互不相同",
          len({themes.success_rgba(k) for k in themes.BALL_THEMES}) == 4)
    for k in themes.BALL_THEMES:
        suc = themes.success_rgba(k)
        ready = themes.theme_rgba(k)
        off = themes.offline_rgba(k)
        chroma_suc = max(suc[:3]) - min(suc[:3])
        chroma_ready = max(ready[:3]) - min(ready[:3])
        chroma_off = max(off[:3]) - min(off[:3])
        check(f"{k} 成功色由主题色高饱和派生（区别于就绪/离线且更醒目不偏绿）",
              suc[:3] != ready[:3] and suc[:3] != off[:3]
              and chroma_suc > chroma_ready > chroma_off
              and suc[3] == 160,
              f"suc={suc} ready={ready} off={off} chroma={chroma_suc}/{chroma_ready}/{chroma_off}")
    check("未知主题成功色回退冰蓝",
          themes.success_rgba("nope") == expected["ice_blue"])


def case_theme_apply():
    print("\n[用例] 主题应用：圆球/窄条/按钮 + 状态语义色 + 雾面离线色与慢呼吸")
    scr = app.primaryScreen().availableGeometry()
    b = new_ball(scr.left() + 300, scr.top() + 300)
    # 未连接：不管当前状态名，使用当前主题的雾面离线色 + 慢呼吸
    b._on_status("就绪")
    check("未连接设备时默认显示冰蓝雾面离线色",
          b._main._color.getRgb() == themes.offline_rgba("ice_blue"),
          f"color={b._main._color.getRgb()}")
    check("未连接时以同幅度平滑呼吸（_breath_timer 40ms，无 1600ms 跳变脉冲）",
          b._breath_active and b._breath_timer.isActive()
          and b._breath_timer.interval() == 40
          and not b._pulse.isActive()
          and b._main._border is not None,
          f"active={b._breath_active} timer={b._breath_timer.isActive()} "
          f"pulse={b._pulse.isActive()}")

    # 连接后用主题色
    b.set_connected(True)
    check("已连接就绪状态使用主题默认色（冰蓝）",
          b._main._color.getRgb() == themes.theme_rgba("ice_blue"),
          f"color={b._main._color.getRgb()}")
    check("连接成功切回就绪色并清除离线边框（继续平滑形体呼吸）",
          not b._pulse.isActive() and b._pulse_kind is None
          and b._breath_active and b._main._border is None,
          f"pulse={b._pulse.isActive()} breath={b._breath_active} "
          f"border={b._main._border}")
    for key in ("mint", "sakura", "amber", "ice_blue"):
        b.set_theme(key)
        check(f"切换到主题 {key} 圆球取主题色",
              b._main._color.getRgb() == themes.theme_rgba(key),
              f"{b._main._color.getRgb()} vs {themes.theme_rgba(key)}")
    check("主题 key 已记录", b._theme_key == "ice_blue")

    # 生成文字面板背景跟随主题浅色
    (lr, lg, lb), (br, bg, bb) = themes.panel_colors("ice_blue")
    css0 = b._edit.styleSheet()
    check("冰蓝主题文字面板背景为对应浅蓝",
          f"rgba({lr},{lg},{lb},235)" in css0
          and f"border-color:rgba({br},{bg},{bb},150)" in css0,
          f"css={css0[:120]!r}")
    b.set_theme("sakura")
    (sr, sg, sb), _ = themes.panel_colors("sakura")
    css1 = b._edit.styleSheet()
    check("切换樱花粉后文字面板背景变为浅粉",
          f"rgba({sr},{sg},{sb},235)" in css1
          and f"rgba({lr},{lg},{lb},235)" not in css1,
          f"css={css1[:120]!r}")
    check("四种主题文字面板浅色互不相同",
          len({themes.panel_colors(k)[0] for k in themes.BALL_THEMES}) == 4)
    b.set_theme("ice_blue")

    # 按钮跟随主题
    b.set_theme("amber")
    rgba = themes.theme_rgba("amber")
    btn = b._btn_by_label["复制"]
    check("按钮基础色跟随主题",
          btn._base_color.getRgb() == (rgba[0], rgba[1], rgba[2], rgba[3]),
          f"{btn._base_color.getRgb()} vs {rgba}")
    check("按钮悬停/边框色由主题派生",
          btn._hover_color.rgb() != btn._base_color.rgb()
          and btn._hover_color.alpha() == 220 and btn._border_color.alpha() == 80)

    # 语义状态色不受主题影响（录音=珊瑚橙，快脉冲 500ms）
    b._on_status("录音中…")
    check("录音状态为珊瑚橙（不跟主题）",
          b._main._color.getRgb() == (255, 120, 70, 160),
          f"{b._main._color.getRgb()}")
    check("录音脉冲 500ms 激活",
          b._pulse.isActive() and b._pulse.interval() == 500
          and b._pulse_kind == "recording",
          f"active={b._pulse.isActive()} ms={b._pulse.interval()} kind={b._pulse_kind}")
    b.set_theme("mint")
    check("录音中切主题仍保持珊瑚橙",
          b._main._color.getRgb() == (255, 120, 70, 160),
          f"{b._main._color.getRgb()}")

    # 思考色：识别/成稿/整理/翻译统一紫色 + 900ms 慢呼吸
    for st in ("识别中…", "成稿中…", "整理中…", "翻译中…"):
        b._on_status(st)
        check(f"{st} 显示思考紫",
              b._main._color.getRgb() == (155, 123, 255, 160),
              f"color={b._main._color.getRgb()}")
        check(f"{st} 慢呼吸 900ms",
              b._pulse.isActive() and b._pulse.interval() == 900
              and b._pulse_kind == "thinking",
              f"active={b._pulse.isActive()} ms={b._pulse.interval()} kind={b._pulse_kind}")

    # 成功：主题派生高饱和成功色 + 停止脉冲（“已复制（已润色）”不能被当成思考中）
    for key in ("ice_blue", "mint", "sakura", "amber"):
        b.set_theme(key)
        b._on_status("已复制（已润色）")
        check(f"{key} 已复制（已润色）显示该色系成功色",
              b._main._color.getRgb() == themes.success_rgba(key),
              f"{b._main._color.getRgb()} vs {themes.success_rgba(key)}")
    check("成功状态停止脉冲", not b._pulse.isActive() and b._pulse_kind is None)
    b.set_theme("mint")
    b._on_status("已粘贴")
    check("已粘贴状态保持当前色系成功色",
          b._main._color.getRgb() == themes.success_rgba("mint"),
          f"{b._main._color.getRgb()}")
    check("成功色与就绪主题色可区分",
          b._main._color.getRgb() != themes.theme_rgba("mint"))

    # 错误：红（静态）
    for st in ("错误: 超时", "ASR 会话失败", "复制失败", "连接失败"):
        b._on_status(st)
        check(f"{st} 显示错误红",
              b._main._color.getRgb() == (255, 77, 79, 160)
              and not b._pulse.isActive(),
              f"color={b._main._color.getRgb()} pulse={b._pulse.isActive()}")

    b._on_status("就绪")
    check("回到就绪恢复当前主题色并停掉脉冲",
          b._main._color.getRgb() == themes.theme_rgba("mint")
          and not b._pulse.isActive() and b._pulse_kind is None,
          f"{b._main._color.getRgb()} pulse={b._pulse.isActive()}")

    # 断开连接 / 断开状态 → 当前主题雾面离线色 + 慢呼吸 + 闭眼、停止眨眼
    b.set_theme("sakura")
    b.set_connected(False)
    check("断开连接后圆球变为樱花雾粉离线色",
          b._main._color.getRgb() == themes.offline_rgba("sakura"),
          f"{b._main._color.getRgb()} vs {themes.offline_rgba('sakura')}")
    check("断开后仍同幅度平滑呼吸，边框取樱花离线色",
          b._breath_active and b._breath_timer.isActive()
          and not b._pulse.isActive()
          and b._main._border is not None
          and (b._main._border.red(), b._main._border.green(),
               b._main._border.blue()) == themes.offline_rgba("sakura")[:3],
          f"breath={b._breath_active} pulse={b._pulse.isActive()} "
          f"border={b._main._border.getRgb() if b._main._border else None}")
    b._on_status("已断开（重连中…）")
    check("断开状态文字也保持樱花离线色与平滑呼吸",
          b._main._color.getRgb() == themes.offline_rgba("sakura")
          and b._breath_active and b._breath_timer.isActive()
          and not b._pulse.isActive())
    b._on_status("就绪")
    check("未连接时就绪仍显示离线色并保持呼吸",
          b._main._color.getRgb() == themes.offline_rgba("sakura")
          and b._breath_active and b._breath_timer.isActive()
          and not b._pulse.isActive(),
          f"{b._main._color.getRgb()} breath={b._breath_active}")

    # 离线时切换主题：主体色与呼吸边框色同步变化
    b.set_theme("mint")
    check("离线时切到薄荷主题，主体色与边框呼吸色同步变为雾绿灰",
          b._main._color.getRgb() == themes.offline_rgba("mint")
          and b._breath_active and b._breath_timer.isActive()
          and not b._pulse.isActive()
          and b._main._border is not None
          and (b._main._border.red(), b._main._border.green(),
               b._main._border.blue()) == themes.offline_rgba("mint")[:3],
          f"color={b._main._color.getRgb()} "
          f"border={b._main._border.getRgb() if b._main._border else None}")
    b.set_theme("sakura")

    b.set_connected(True)
    check("重新连接恢复主题色并清除离线边框（继续平滑呼吸）",
          b._main._color.getRgb() == themes.theme_rgba("sakura")
          and not b._pulse.isActive() and b._pulse_kind is None
          and b._breath_active and b._main._border is None,
          f"color={b._main._color.getRgb()} pulse={b._pulse.isActive()}")

    # 离线态被录音/错误状态覆盖时，呼吸切换/停止符合语义
    b.set_connected(False)
    b._on_status("录音中…")
    check("离线中开始录音：切为珊瑚橙快脉冲 500ms 并暂停形体呼吸",
          b._main._color.getRgb() == (255, 120, 70, 160)
          and b._pulse.isActive() and b._pulse.interval() == 500
          and b._pulse_kind == "recording" and not b._breath_active,
          f"color={b._main._color.getRgb()} ms={b._pulse.interval()} kind={b._pulse_kind}")
    b._on_status("错误: 超时")
    check("离线中错误态：红色静态、停止离线呼吸",
          b._main._color.getRgb() == (255, 77, 79, 160)
          and not b._pulse.isActive() and not b._breath_active,
          f"color={b._main._color.getRgb()} pulse={b._pulse.isActive()}")
    b.set_theme("sakura")
    b.set_connected(True)
    b._on_status("就绪")
    app.processEvents()

    # 恢复兜底用主题色
    b._on_status("录音中…")
    b._recover_reset()
    check("15s 兜底恢复到主题色",
          b._main._color.getRgb() == themes.theme_rgba("sakura"),
          f"{b._main._color.getRgb()}")

    # 未知主题回退冰蓝
    b.set_theme("does-not-exist")
    check("未知主题回退冰蓝", b._main._color.getRgb() == themes.theme_rgba("ice_blue"))

    # 成稿按钮显隐：独立开关，关闭后按钮不出现在可见列表
    btn_polish = b._btn_by_label["成稿"]
    check("默认显示成稿按钮", btn_polish in b._visible_btns())
    b.set_polish_enabled(False)
    check("关闭成稿按钮开关后按钮隐藏", btn_polish not in b._visible_btns())
    b.set_polish_enabled(True)
    check("重新打开后成稿按钮恢复显示", btn_polish in b._visible_btns())
    close_ball(b)


def case_manual_llm_thinking():
    print("\n[用例] 手动成稿/翻译等待时显示思考色，完成后恢复")
    from voicestick.llm_translation_client import LLMTranslationResult
    scr = app.primaryScreen().availableGeometry()
    b = new_ball(scr.left() + 350, scr.top() + 300)
    b.set_connected(True)
    b.set_theme("mint")
    b._on_status("就绪")
    b._show("原文内容")
    app.processEvents()
    check("准备：就绪为主题色", b._main._color.getRgb() == themes.theme_rgba("mint"))

    def slow_polish(text):
        time.sleep(0.15)
        return LLMTranslationResult(text="成稿内容")

    b._polish_cb = slow_polish
    b._on_btn("成稿")
    check("手动成稿等待中显示思考紫并慢呼吸",
          b._llm_busy and b._main._color.getRgb() == (155, 123, 255, 160)
          and b._pulse.isActive() and b._pulse.interval() == 900,
          f"busy={b._llm_busy} color={b._main._color.getRgb()} pulse={b._pulse.isActive()}")
    pump(450)
    check("手动成稿完成后恢复主题色并停脉冲",
          not b._llm_busy and b._main._color.getRgb() == themes.theme_rgba("mint")
          and not b._pulse.isActive(),
          f"busy={b._llm_busy} color={b._main._color.getRgb()} pulse={b._pulse.isActive()}")
    close_ball(b)


def case_ball_eyes():
    print("\n[用例] 自由圆球双眼表情与眨眼")
    scr = app.primaryScreen().availableGeometry()
    b = new_ball(scr.left() + 400, scr.top() + 300)
    b.set_theme("ice_blue")
    # 未连接：灰色 + 闭眼 + 不眨眼
    b.set_connected(False)
    check("未连接圆球不启动眨眼", not b._blink_timer.isActive())
    b._blink_timer.stop()
    app.processEvents()
    im_off = b._main.grab().toImage()
    # 睁眼取样点
    cx0, cy0 = 28, 28
    dx = BALL_EYE_GAP / 2.0 + BALL_EYE_W / 2.0
    ex1, ex2 = int(round(cx0 - dx)), int(round(cx0 + dx))
    ey = cy0
    off_l = im_off.pixelColor(ex1, ey)
    off_r = im_off.pixelColor(ex2, ey)
    off_mid = im_off.pixelColor(cx0, ey)
    check("未连接圆球绘制闭眼（左右各一条淡色眼线，中间非深色）",
          off_l.alpha() > 0 and off_r.alpha() > 0
          and off_mid.red() > off_l.red() and off_mid.red() > off_r.red(),
          f"l=({off_l.red()},{off_l.green()}) r=({off_r.red()},{off_r.green()}) mid={off_mid.red()}")

    # 已连接：主题色身体 + 居中双眼 + 眨眼定时器
    b.set_connected(True)
    check("已连接圆球启动眨眼", b._blink_timer.isActive())
    b._blink_timer.stop()
    b._blink_active = False
    b._main.set_blink(1.0)
    app.processEvents()
    im_on = b._main.grab().toImage()
    on_l = im_on.pixelColor(ex1, ey)
    on_r = im_on.pixelColor(ex2, ey)
    on_mid = im_on.pixelColor(cx0, ey)
    check("已连接圆球显示居中并排的深色双眼",
          on_l.red() < 90 and on_r.red() < 90 and on_l.alpha() > 200 and on_r.alpha() > 200,
          f"l=({on_l.red()},{on_l.green()}) r=({on_r.red()},{on_r.green()})")
    check("两眼中间是球体本色（不是原绿点/单点）",
          on_mid.red() > 90 and on_mid.green() > on_l.green(),
          f"mid=({on_mid.red()},{on_mid.green()},{on_mid.blue()})")
    check("睁眼明显深于闭眼",
          on_l.red() + 20 < off_l.red() and on_r.red() + 20 < off_r.red(),
          f"open=({on_l.red()},{on_r.red()}) closed=({off_l.red()},{off_r.red()})")

    # 球体眼睛不再是绿色圆点：检查球心区域不含明显纯绿像素
    green_like = 0
    for yy in range(20, 37):
        for xx in range(20, 37):
            c = im_on.pixelColor(xx, yy)
            if c.green() > 170 and c.red() < 120 and c.blue() < 120:
                green_like += 1
    check("原绿色圆点已移除", green_like == 0, f"green_pixels={green_like}")

    # 眨眼动画
    b._start_blink()
    check("触发眨眼动画", b._blink_active and b._anim_timer.isActive())
    mins = []
    end = time.time() + 0.45
    while time.time() < end:
        app.processEvents()
        mins.append(b._main._blink)
        if not b._blink_active and len(mins) > 4:
            break
        time.sleep(0.004)
    check("圆球眨眼收窄并恢复", min(mins) < 0.4 and b._main._blink == 1.0,
          f"min={min(mins):.2f} final={b._main._blink:.2f}")
    check("眨眼结束后继续调度下一次", b._blink_timer.isActive())

    # 切换主题时圆球颜色变化
    b.set_theme("amber")
    im_amber = b._main.grab().toImage()
    # 取球体边缘内一点（非眼睛区域）看颜色变化
    edge_on = im_on.pixelColor(28, 12)
    edge_amber = im_amber.pixelColor(28, 12)
    check("切主题后圆球渲染颜色变化",
          edge_on.rgb() != edge_amber.rgb(),
          f"blue={edge_on.rgb()} amber={edge_amber.rgb()}")
    close_ball(b)


def case_settings_dialog():
    print("\n[用例] 设置页外观分组与保存")
    tmp = Path(tempfile.mkdtemp(prefix="vs_theme_dlg_"))
    old_path = AppConfig.CONFIG_PATH
    try:
        p = tmp / "config.json"
        p.write_text("{}", encoding="utf-8")
        AppConfig.CONFIG_PATH = p
        cfg = AppConfig()
        dlg = SettingsDialog(cfg)
        check("外观下拉框有 4 个选项", dlg._theme_combo.count() == 4,
              f"count={dlg._theme_combo.count()}")
        check("默认选中冰蓝",
              dlg._theme_combo.currentData() == "ice_blue")
        check("成稿区默认同时勾选自动成稿与显示成稿按钮",
              dlg._auto_polish_check.isChecked()
              and dlg._polish_button_check.isChecked())
        idx = dlg._theme_combo.findData("sakura")
        dlg._theme_combo.setCurrentIndex(idx)
        app.processEvents()
        check("选择樱花粉时预览色块同步更新",
              dlg._theme_swatch._color.getRgb() == themes.theme_rgba("sakura"),
              f"{dlg._theme_swatch._color.getRgb()} vs {themes.theme_rgba('sakura')}")
        dlg._polish_button_check.setChecked(False)
        dlg._save()
        app.processEvents()
        saved = json.loads(p.read_text(encoding="utf-8"))
        check("保存写入 floatball_theme=sakura",
              cfg.floatball_theme == "sakura" and saved.get("floatball_theme") == "sakura",
              f"cfg={cfg.floatball_theme!r} saved={saved.get('floatball_theme')!r}")
        check("关闭成稿按钮开关独立保存，自动成稿仍保持开启",
              cfg.enable_auto_polish is True and cfg.show_polish_button is False
              and saved.get("enable_auto_polish") is True
              and saved.get("show_polish_button") is False,
              f"cfg=({cfg.enable_auto_polish},{cfg.show_polish_button}) saved="
              f"({saved.get('enable_auto_polish')},{saved.get('show_polish_button')})")
        dlg.close()
        dlg.deleteLater()

        # 非法主题值时设置页回退到默认项
        cfg2 = AppConfig()
        cfg2.floatball_theme = "not-a-theme"
        dlg2 = SettingsDialog(cfg2)
        check("非法主题值在设置页回退冰蓝",
              dlg2._theme_combo.currentData() == "ice_blue",
              f"{dlg2._theme_combo.currentData()}")
        dlg2.close()
        dlg2.deleteLater()
    finally:
        AppConfig.CONFIG_PATH = old_path
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    try:
        case_themes_and_config()
        case_offline_palette()
        case_success_palette()
        case_theme_apply()
        case_manual_llm_thinking()
        case_ball_eyes()
        case_settings_dialog()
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
