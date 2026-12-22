"""悬浮球色系主题定义（供悬浮球绘制与设置页共用）"""
import colorsys
from collections import OrderedDict

DEFAULT_THEME = "ice_blue"

# key -> 中文名 + RGBA 基础色（浅色粉彩，保证深色眼睛/按钮文字对比度）
BALL_THEMES = OrderedDict([
    ("ice_blue", {"name": "冰蓝（默认）", "color": (160, 220, 245, 200)}),
    ("mint", {"name": "薄荷绿", "color": (155, 230, 200, 200)}),
    ("sakura", {"name": "樱花粉", "color": (250, 195, 215, 200)}),
    ("amber", {"name": "暖杏橙", "color": (255, 210, 155, 200)}),
])


def normalize_theme_key(key) -> str:
    return key if key in BALL_THEMES else DEFAULT_THEME


def theme_rgba(key):
    return BALL_THEMES[normalize_theme_key(key)]["color"]


# 离线态（未连接/断开）配色：跟随色系的低饱和雾面色
OFFLINE_COLORS = {
    "ice_blue": (168, 198, 214, 160),
    "mint": (170, 204, 194, 160),
    "sakura": (212, 188, 198, 160),
    "amber": (220, 200, 176, 160),
}


def offline_rgba(key):
    return OFFLINE_COLORS[normalize_theme_key(key)]


def success_rgba(key):
    """成功态（已复制/已粘贴）配色：由主题色提高饱和度/亮度派生，随色系变化，
    比就绪态更醒目但不再固定为绿色"""
    r, g, b, _ = theme_rgba(key)
    h, s, v = colorsys.rgb_to_hsv(r / 255.0, g / 255.0, b / 255.0)
    s2 = min(0.65, max(0.45, s * 1.75))
    v2 = min(1.0, v + 0.02)
    r2, g2, b2 = colorsys.hsv_to_rgb(h, s2, v2)
    return (int(round(r2 * 255)), int(round(g2 * 255)),
            int(round(b2 * 255)), 160)


def theme_name(key) -> str:
    return BALL_THEMES[normalize_theme_key(key)]["name"]


def panel_colors(key):
    """生成文字面板配色：对应色系的浅色背景 (r,g,b) 与聚焦边框色 (r,g,b)"""
    r, g, b, _ = theme_rgba(key)

    def lighten(c):
        return int(round(c + (255 - c) * 0.68))

    return (lighten(r), lighten(g), lighten(b)), (
        int(round(r * 0.82)), int(round(g * 0.82)), int(round(b * 0.82)))
