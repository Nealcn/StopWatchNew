#include "hud_view.h"

#include <esp_heap_caps.h>
#include <esp_log.h>
#include <esp_timer.h>

#include <cmath>
#include <cstring>

namespace stopwatch_hud {

static const char* TAG = "HudView";

// ---------------------------------------------------------------------------
// 几何：由 StackChan 320x240 版本按 1.5 倍换算到 360x360。
//
//   导引环  164.25 / 141.75 / 139.5 / 105
//   外刻度  151.5..162（宽 2.25），每 15 根加长到 145.5..163.5（宽 3.0）
//   内刻度  132.75..141（宽 1.65，比外刻度暗）
//   进度弧  中心线 130、半宽 3.0，8 段，每段 32°，段间 13° 缝
//   点阵    半径上限 90（内圈 R=105 以内）
// ---------------------------------------------------------------------------
static constexpr int kRArc = 130;
static constexpr int kArcSegments = 8;
static constexpr int kDotCount = 60;  // 规格 78；StackChan 实机调低到 60，沿用
static constexpr float kArcStartDeg = -83.0f;  // 第 0 段起点，0° = 正右，顺时针为正
static constexpr float kArcSegDeg = 45.0f;     // 相邻段起点间隔
static constexpr float kArcSpanDeg = 32.0f;    // 每段自身跨度（不是 45°）
static constexpr float kArcHalfW = 3.0f;       // 半宽：AA 覆盖 127..133
// 点阵外扩上限：360 画布下取 90（文档 §2 的 R4-15），9x9 贴片最远
// 到 90+4=94，仍在内圈纯黑区内，距内圈导引环（105）留 11px。
static constexpr float kDotMaxRadius = 90.0f;
static constexpr float kDotRadiusScale = 1.5f;  // r4 是 320x240 下的 0.25px 单位
static constexpr float kDeg2Rad = 0.01745329252f;
static constexpr float kPi = 3.14159265358979323846f;

// 调色板（RGB565，规格第 5 节）。8 段弧与点阵共用，颜色按索引取。
static const uint16_t kPalette[8] = {
    0xFAD9,  // 0 粉紫  #FF5AC8
    0x7EFF,  // 1 青蓝  #78DCFF
    0x97EF,  // 2 绿    #96FF78
    0xFEEF,  // 3 暖黄  #FFDC78
    0xFCAB,  // 4 橙    #FF965A
    0xBC7F,  // 5 紫    #BE8CFF
    0x5F9A,  // 6 水绿  #5AF0D2
    0xFB72,  // 7 玫红  #FF6E96
};

static constexpr uint16_t kTickBright = 0xD71D;  // #D7E4F0
static constexpr uint16_t kTickDim    = 0x7C73;  // #788C9E
static constexpr uint16_t kTickInner  = 0x4B0E;  // #4E6070
static constexpr uint16_t kGuideRing  = 0x4AED;  // #465C6E
static constexpr uint16_t kRing93     = 0x2167;  // #222E3A
static constexpr uint16_t kArcGroove  = 0x1905;  // #1C222C
static constexpr uint16_t kInnerRing  = 0x322B;  // #344658
static constexpr uint16_t kRipple     = 0x1905;  // #1A212E（很暗，只是"荡一下"）

// 状态色（内圈导引环 / 聆听点阵 / 错误提示）
static constexpr uint16_t kListenColor = 0x7EFF;  // 青蓝 #78DCFF
static constexpr uint16_t kConnColor   = 0xFEEF;  // 暖黄 #FFDC78
static constexpr uint16_t kErrorColor  = 0xF800;  // 红 #FF0000

// 点阵参数：theta10 (0.1°) / r4 (0.25px) / 相位 b / 尺寸档 s / 调色板索引
struct DotSpec {
    uint16_t theta10;
    uint8_t r4;
    uint8_t b;
    uint8_t s;
    uint8_t color;
};  // 2+1+1+1+1 = 6 字节，天然 2 字节对齐，无填充

#include "dottable.inc"

// 三档高斯辉光贴片（预烘到内部 RAM 常量表）。沿用参考实现的 5/7/9：
// 360 画布经屏幕放大后，点的物理尺寸仍略大于 StackChan，同时把每帧
// 点阵写入量压到 ~2.5k 像素，是帧耗时达标的关键。
// 权重是 0..255，必须用 uint8_t：用 int8_t 时中心权重 255 会变成 -1，
// 被绘制循环当成"无覆盖"跳过，点会画成空心方块。
static uint8_t s_glow5[25];
static uint8_t s_glow7[49];
static uint8_t s_glow9[81];

// ---------------------------------------------------------------------------
// 像素混合
// ---------------------------------------------------------------------------

// RGB565 不透明混合：cov 0..256（256 = 完全替换）
static inline uint16_t Blend565(uint16_t dst, uint16_t src, int cov) {
    const int dr = (dst >> 11) & 0x1F, dg = (dst >> 5) & 0x3F, db = dst & 0x1F;
    const int sr = (src >> 11) & 0x1F, sg = (src >> 5) & 0x3F, sb = src & 0x1F;
    int r = dr + (((sr - dr) * cov) >> 8);
    int g = dg + (((sg - dg) * cov) >> 8);
    int b = db + (((sb - db) * cov) >> 8);
    return (uint16_t)((r << 11) | (g << 5) | b);
}

// RGB565 加法混合（注意 565 的位宽：R5 G6 B5）。k 允许 >255，靠饱和裁剪。
static inline uint16_t Add565(uint16_t dst, uint16_t src, int k) {
    int r = ((dst >> 11) & 0x1F) + ((((src >> 11) & 0x1F) * k) >> 8);
    int g = ((dst >> 5) & 0x3F) + ((((src >> 5) & 0x3F) * k) >> 8);
    int b = (dst & 0x1F) + (((src & 0x1F) * k) >> 8);
    if (r > 31) r = 31;
    if (g > 63) g = 63;
    if (b > 31) b = 31;
    return (uint16_t)((r << 11) | (g << 5) | b);
}

// ---------------------------------------------------------------------------
// 静态层光栅化（只在开机时跑一次，允许用浮点）
// ---------------------------------------------------------------------------

static void PaintRing(uint16_t* buf, int w, int h, int cx, int cy,
                      float radius, float width, uint16_t color) {
    const float half = width * 0.5f;
    const float rr = radius + half + 1.0f;
    int x0 = cx - (int)ceilf(rr), x1 = cx + (int)ceilf(rr);
    int y0 = cy - (int)ceilf(rr), y1 = cy + (int)ceilf(rr);
    if (x0 < 0) x0 = 0;
    if (y0 < 0) y0 = 0;
    if (x1 > w - 1) x1 = w - 1;
    if (y1 > h - 1) y1 = h - 1;

    for (int y = y0; y <= y1; y++) {
        const int dy = y - cy;
        for (int x = x0; x <= x1; x++) {
            const int dx = x - cx;
            const float d = sqrtf((float)(dx * dx + dy * dy));
            float cov = half + 0.5f - fabsf(d - radius);
            if (cov <= 0.0f) continue;
            if (cov > 1.0f) cov = 1.0f;
            buf[(size_t)y * w + x] = Blend565(buf[(size_t)y * w + x], color,
                                              (int)(cov * 256.0f));
        }
    }
}

// 径向刻度线：从 r0 到 r1 的一段，宽 width，带抗锯齿
static void PaintTick(uint16_t* buf, int w, int h, int cx, int cy,
                      float ang_deg, float r0, float r1, float width,
                      uint16_t color) {
    const float ca = cosf(ang_deg * kDeg2Rad);
    const float sa = sinf(ang_deg * kDeg2Rad);
    const float half = width * 0.5f;
    const float nx = -sa, ny = ca;  // 法向

    // 包围盒：矩形四个角
    const float ax = ca * r0, ay = sa * r0;
    const float bx = ca * r1, by = sa * r1;
    float minx = fminf(fminf(ax - nx * half, ax + nx * half),
                       fminf(bx - nx * half, bx + nx * half));
    float maxx = fmaxf(fmaxf(ax - nx * half, ax + nx * half),
                       fmaxf(bx - nx * half, bx + nx * half));
    float miny = fminf(fminf(ay - ny * half, ay + ny * half),
                       fminf(by - ny * half, by + ny * half));
    float maxy = fmaxf(fmaxf(ay - ny * half, ay + ny * half),
                       fmaxf(by - ny * half, by + ny * half));

    int x0 = cx + (int)floorf(minx) - 1, x1 = cx + (int)ceilf(maxx) + 1;
    int y0 = cy + (int)floorf(miny) - 1, y1 = cy + (int)ceilf(maxy) + 1;
    if (x0 < 0) x0 = 0;
    if (y0 < 0) y0 = 0;
    if (x1 > w - 1) x1 = w - 1;
    if (y1 > h - 1) y1 = h - 1;

    for (int y = y0; y <= y1; y++) {
        const float dy = (float)(y - cy);
        for (int x = x0; x <= x1; x++) {
            const float dx = (float)(x - cx);
            const float t = dx * ca + dy * sa;   // 沿半径方向
            if (t < r0 - 0.5f || t > r1 + 0.5f) continue;
            const float p = fabsf(-dx * sa + dy * ca);  // 到中心线的距离
            float cov_w = half + 0.5f - p;
            if (cov_w <= 0.0f) continue;
            float cov_l = fminf(t - r0 + 0.5f, r1 - t + 0.5f);
            if (cov_l <= 0.0f) continue;
            if (cov_w > 1.0f) cov_w = 1.0f;
            if (cov_l > 1.0f) cov_l = 1.0f;
            buf[(size_t)y * w + x] = Blend565(
                buf[(size_t)y * w + x], color, (int)(cov_w * cov_l * 256.0f));
        }
    }
}

// 圆弧带：中心线 radius、半宽 half_w，角度区间 [a0, a1]（度，跨度 < 180）
static void PaintArc(uint16_t* buf, int w, int h, int cx, int cy,
                     float radius, float half_w, float a0, float a1,
                     uint16_t color) {
    if (!(a1 > a0)) return;
    const float ca0 = cosf(a0 * kDeg2Rad), sa0 = sinf(a0 * kDeg2Rad);
    const float ca1 = cosf(a1 * kDeg2Rad), sa1 = sinf(a1 * kDeg2Rad);
    const float r_in = radius - half_w - 1.0f;
    const float r_out = radius + half_w + 1.0f;
    const float r_in2 = r_in * r_in, r_out2 = r_out * r_out;

    // 包围盒：两端内外缘四点 + 扇区跨过的坐标轴极点
    float minx = 1e9f, maxx = -1e9f, miny = 1e9f, maxy = -1e9f;
    auto add = [&](float x, float y) {
        if (x < minx) minx = x;
        if (x > maxx) maxx = x;
        if (y < miny) miny = y;
        if (y > maxy) maxy = y;
    };
    add(ca0 * r_out, sa0 * r_out);
    add(ca0 * r_in, sa0 * r_in);
    add(ca1 * r_out, sa1 * r_out);
    add(ca1 * r_in, sa1 * r_in);
    for (int k = 0; k < 4; k++) {
        const float a = k * 90.0f * kDeg2Rad;
        const float c = cosf(a), s = sinf(a);
        if (ca0 * s - sa0 * c < 0.0f) continue;  // sin(a - a0) < 0
        if (ca1 * s - sa1 * c > 0.0f) continue;  // sin(a - a1) > 0
        add(c * r_out, s * r_out);
        break;
    }

    int x0 = cx + (int)floorf(minx) - 1, x1 = cx + (int)ceilf(maxx) + 1;
    int y0 = cy + (int)floorf(miny) - 1, y1 = cy + (int)ceilf(maxy) + 1;
    if (x0 < 0) x0 = 0;
    if (y0 < 0) y0 = 0;
    if (x1 > w - 1) x1 = w - 1;
    if (y1 > h - 1) y1 = h - 1;

    for (int y = y0; y <= y1; y++) {
        const int dy = y - cy;
        for (int x = x0; x <= x1; x++) {
            const int dx = x - cx;
            const float d2 = (float)(dx * dx + dy * dy);
            if (d2 < r_in2 || d2 > r_out2) continue;
            // 扇区判据：sin(theta-a0) >= 0 且 sin(theta-a1) <= 0
            if (ca0 * dy - sa0 * dx < 0.0f) continue;
            if (ca1 * dy - sa1 * dx > 0.0f) continue;
            const float d = sqrtf(d2);
            float cov = half_w + 0.5f - fabsf(d - radius);
            if (cov <= 0.0f) continue;
            if (cov > 1.0f) cov = 1.0f;
            buf[(size_t)y * w + x] = Blend565(buf[(size_t)y * w + x], color,
                                              (int)(cov * 256.0f));
        }
    }
}

void HudView::BakeGlowPatches() {
    // 二维高斯核，σ 与 StackChan 的 5/7/9 档一致
    auto bake = [](int n, float sigma, uint8_t* dst) {
        const float c = (n - 1) * 0.5f;
        const float inv = 1.0f / (2.0f * sigma * sigma);
        for (int yy = 0; yy < n; yy++) {
            for (int xx = 0; xx < n; xx++) {
                const float dx = xx - c, dy = yy - c;
                const float v = expf(-(dx * dx + dy * dy) * inv);
                int q = (int)(v * 255.0f + 0.5f);
                if (q > 255) q = 255;
                if (q < 0) q = 0;
                dst[yy * n + xx] = (uint8_t)q;
            }
        }
    };
    bake(5, 1.25f, s_glow5);
    bake(7, 1.55f, s_glow7);
    bake(9, 2.05f, s_glow9);
}

// ---------------------------------------------------------------------------
// 生命周期
// ---------------------------------------------------------------------------

bool HudView::Init(lv_obj_t* canvas, uint8_t* canvas_buf, int w, int h) {
    if (canvas == nullptr || canvas_buf == nullptr || w <= 0 || h <= 0) {
        return false;
    }
    if (canvas_ != nullptr) return true;  // 已初始化

    canvas_ = canvas;
    canvas_buf_ = canvas_buf;
    w_ = w;
    h_ = h;
    cx_ = w / 2;
    cy_ = h / 2;

    // 静态层：与画布同尺寸同格式（RGB565，2 字节/像素）
    size_t bytes = (size_t)w * h * 2;
    static_ = (uint8_t*)heap_caps_malloc(bytes, MALLOC_CAP_SPIRAM);
    if (static_ == nullptr) {
        ESP_LOGE(TAG, "static layer alloc failed (%u bytes), keep face mode", (unsigned)bytes);
        canvas_ = nullptr;
        canvas_buf_ = nullptr;
        return false;  // 降级：退回表情脸，不重试
    }

    BakeGlowPatches();
    RenderStaticRing();
    start_us_ = 0;
    ESP_LOGI(TAG, "init ok: canvas %dx%d, static layer %u bytes", w, h, (unsigned)bytes);
    return true;
}

void HudView::Release() {
    if (static_ != nullptr) {
        heap_caps_free(static_);
        static_ = nullptr;
    }
    canvas_ = nullptr;
    canvas_buf_ = nullptr;
}

void HudView::RenderStaticRing() {
    if (static_ == nullptr || canvas_buf_ == nullptr) return;

    memset(static_, 0, (size_t)w_ * h_ * 2);
    uint16_t* buf = (uint16_t*)static_;

    // 第 1 层：四条导引环（最外层两条一样色，139.5 更暗，105 是点阵区内圈）
    PaintRing(buf, w_, h_, cx_, cy_, 164.25f, 2.1f, kGuideRing);
    PaintRing(buf, w_, h_, cx_, cy_, 141.75f, 2.1f, kGuideRing);
    PaintRing(buf, w_, h_, cx_, cy_, 139.5f, 1.5f, kRing93);
    PaintRing(buf, w_, h_, cx_, cy_, 105.0f, 1.8f, kInnerRing);

    // 外刻度：180 根，每 2° 一根；亮暗交替，每 15 根加长
    // 全部等长纯白是规格点名的典型画错，别简化。
    for (int i = 0; i < 180; i++) {
        const float ang = i * 2.0f;
        if (i % 15 == 0) {
            PaintTick(buf, w_, h_, cx_, cy_, ang, 145.5f, 163.5f, 3.0f, kTickBright);
        } else {
            PaintTick(buf, w_, h_, cx_, cy_, ang, 151.5f, 162.0f, 2.25f,
                      (i & 1) ? kTickDim : kTickBright);
        }
    }

    // 内刻度：120 根，每 3° 一根，比外刻度更暗更短
    for (int i = 0; i < 120; i++) {
        PaintTick(buf, w_, h_, cx_, cy_, i * 3.0f, 132.75f, 141.0f, 1.65f, kTickInner);
    }

    // 第 2 层：8 段弧槽（静态）。动态层只覆盖填充部分，未填充部分由它显形。
    for (int s = 0; s < kArcSegments; s++) {
        const float a0 = kArcStartDeg + s * kArcSegDeg;
        PaintArc(buf, w_, h_, cx_, cy_, (float)kRArc, kArcHalfW,
                 a0, a0 + kArcSpanDeg, kArcGroove);
    }

    // 首帧直接可见（此后每帧只恢复脏区）
    memcpy(canvas_buf_, static_, (size_t)w_ * h_ * 2);
    lv_obj_invalidate(canvas_);
}

void HudView::RefreshStatic() {
    if (!Ready()) return;
    memcpy(canvas_buf_, static_, (size_t)w_ * h_ * 2);
    // 整帧已恢复，丢弃上一帧动态图元的记录，下一帧重画完整弧
    ripple_count_ = 0;
    for (auto& g : ghosts_) g.n = 0;
    for (auto& p : last_prog_) p = -1.0f;
    ring_tinted_ = false;
    lv_obj_invalidate(canvas_);
}

// 清除上一帧的动态图元：点阵贴片与涟漪像素都在内圈纯黑区（r <= 96），
// 直接写黑即可。这样就不用每帧 memset 整个内圆（~65KB PSRAM），
// 是 360x360 下把帧耗时压到 10ms 以内的关键优化。
// 内圈导引环（静态层 r=105、宽 1.8）的状态色叠加。
// 每帧都从 static 层取基准像素再混合，因此不会逐帧累积变亮。
void HudView::PaintInnerRing(uint16_t color, int intensity) {
    if (!Ready() || intensity <= 0) return;
    const float radius = 105.0f;
    const int r_in = 103, r_out = 107;
    uint16_t* dst = (uint16_t*)canvas_buf_;
    const uint16_t* src = (const uint16_t*)static_;

    auto tint_pixel = [&](int x, int y, int dx, int dy) {
        const float d = sqrtf((float)(dx * dx + dy * dy));
        float cov = 0.9f + 0.5f - fabsf(d - radius);  // 半宽 0.9 + AA
        if (cov <= 0.0f) return;
        if (cov > 1.0f) cov = 1.0f;
        const int k = ((int)(cov * 256.0f) * intensity) >> 8;
        if (k <= 0) return;
        const size_t idx = (size_t)y * w_ + x;
        dst[idx] = Blend565(src[idx], color, k);
    };

    for (int y = cy_ - r_out; y <= cy_ + r_out; y++) {
        if (y < 0 || y >= h_) continue;
        const int dy = y - cy_;
        const int ady = dy < 0 ? -dy : dy;
        const int d_out = (int)sqrtf((float)(r_out * r_out - dy * dy));
        if (ady >= r_in) {
            int xa = cx_ - d_out, xb = cx_ + d_out;
            if (xa < 0) xa = 0;
            if (xb > w_ - 1) xb = w_ - 1;
            for (int x = xa; x <= xb; x++) tint_pixel(x, y, x - cx_, dy);
        } else {
            const int d_in = (int)sqrtf((float)(r_in * r_in - dy * dy));
            int xa = cx_ - d_out, xb = cx_ - d_in;
            if (xa < 0) xa = 0;
            if (xb > w_ - 1) xb = w_ - 1;
            for (int x = xa; x <= xb; x++) tint_pixel(x, y, x - cx_, dy);
            xa = cx_ + d_in;
            xb = cx_ + d_out;
            if (xa < 0) xa = 0;
            if (xb > w_ - 1) xb = w_ - 1;
            for (int x = xa; x <= xb; x++) tint_pixel(x, y, x - cx_, dy);
        }
    }
    ring_tinted_ = true;
}

// 把内圈导引环恢复成静态层原样（退出聆听/连接/错误状态时调用一次）
void HudView::RestoreInnerRing() {
    if (!Ready()) return;
    const int r_in = 103, r_out = 107;
    uint16_t* dst = (uint16_t*)canvas_buf_;
    const uint16_t* src = (const uint16_t*)static_;

    for (int y = cy_ - r_out; y <= cy_ + r_out; y++) {
        if (y < 0 || y >= h_) continue;
        const int dy = y - cy_;
        const int ady = dy < 0 ? -dy : dy;
        const int d_out = (int)sqrtf((float)(r_out * r_out - dy * dy));
        if (ady >= r_in) {
            int xa = cx_ - d_out, xb = cx_ + d_out;
            if (xa < 0) xa = 0;
            if (xb > w_ - 1) xb = w_ - 1;
            for (int x = xa; x <= xb; x++) {
                const size_t idx = (size_t)y * w_ + x;
                dst[idx] = src[idx];
            }
        } else {
            const int d_in = (int)sqrtf((float)(r_in * r_in - dy * dy));
            int xa = cx_ - d_out, xb = cx_ - d_in;
            if (xa < 0) xa = 0;
            if (xb > w_ - 1) xb = w_ - 1;
            for (int x = xa; x <= xb; x++) {
                const size_t idx = (size_t)y * w_ + x;
                dst[idx] = src[idx];
            }
            xa = cx_ + d_in;
            xb = cx_ + d_out;
            if (xa < 0) xa = 0;
            if (xb > w_ - 1) xb = w_ - 1;
            for (int x = xa; x <= xb; x++) {
                const size_t idx = (size_t)y * w_ + x;
                dst[idx] = src[idx];
            }
        }
    }
    ring_tinted_ = false;
}

void HudView::ClearDynamic() {
    if (canvas_buf_ == nullptr) return;
    uint16_t* buf = (uint16_t*)canvas_buf_;

    for (int i = 0; i < 64; i++) {
        GhostDot& g = ghosts_[i];
        if (g.n == 0) continue;
        const int c = g.n / 2;
        for (int yy = 0; yy < g.n; yy++) {
            const int y = g.y + yy - c;
            if (y < 0 || y >= h_) continue;
            int x0 = g.x - c;
            int x1 = x0 + g.n - 1;
            if (x0 < 0) x0 = 0;
            if (x1 >= w_) x1 = w_ - 1;
            if (x1 >= x0) {
                memset(&buf[(size_t)y * w_ + x0], 0, (size_t)(x1 - x0 + 1) * 2);
            }
        }
        g.n = 0;
    }

    for (int i = 0; i < ripple_count_; i++) {
        const int x = ripple_x_[i], y = ripple_y_[i];
        if ((unsigned)x < (unsigned)w_ && (unsigned)y < (unsigned)h_) {
            buf[(size_t)y * w_ + x] = 0;
        }
    }
    ripple_count_ = 0;
}

// 把弧带 [a0,a1] 的像素从静态层原样拷回画布（弧槽颜色/AA 与开机时完全一致）。
// 只用于弧收缩时让出的那一小段扇区，因此每帧扫描量只有几度弧。
void HudView::RestoreArcRange(float a0, float a1) {
    if (static_ == nullptr || canvas_buf_ == nullptr) return;
    if (!(a1 > a0)) return;
    const float ca0 = cosf(a0 * kDeg2Rad), sa0 = sinf(a0 * kDeg2Rad);
    const float ca1 = cosf(a1 * kDeg2Rad), sa1 = sinf(a1 * kDeg2Rad);
    const float r_in = (float)kRArc - kArcHalfW - 1.0f;
    const float r_out = (float)kRArc + kArcHalfW + 1.0f;
    const float r_in2 = r_in * r_in, r_out2 = r_out * r_out;

    // 包围盒：两端内外缘四点 + 扇区跨过的坐标轴极点（与 PaintArc 一致）
    float minx = 1e9f, maxx = -1e9f, miny = 1e9f, maxy = -1e9f;
    auto add = [&](float x, float y) {
        if (x < minx) minx = x;
        if (x > maxx) maxx = x;
        if (y < miny) miny = y;
        if (y > maxy) maxy = y;
    };
    add(ca0 * r_out, sa0 * r_out);
    add(ca0 * r_in, sa0 * r_in);
    add(ca1 * r_out, sa1 * r_out);
    add(ca1 * r_in, sa1 * r_in);
    for (int k = 0; k < 4; k++) {
        const float a = k * 90.0f * kDeg2Rad;
        const float c = cosf(a), s = sinf(a);
        if (ca0 * s - sa0 * c < 0.0f) continue;  // sin(a - a0) < 0
        if (ca1 * s - sa1 * c > 0.0f) continue;  // sin(a - a1) > 0
        add(c * r_out, s * r_out);
        break;
    }

    int x0 = cx_ + (int)floorf(minx) - 1, x1 = cx_ + (int)ceilf(maxx) + 1;
    int y0 = cy_ + (int)floorf(miny) - 1, y1 = cy_ + (int)ceilf(maxy) + 1;
    if (x0 < 0) x0 = 0;
    if (y0 < 0) y0 = 0;
    if (x1 > w_ - 1) x1 = w_ - 1;
    if (y1 > h_ - 1) y1 = h_ - 1;

    uint16_t* dst = (uint16_t*)canvas_buf_;
    const uint16_t* src = (const uint16_t*)static_;
    for (int y = y0; y <= y1; y++) {
        const int dy = y - cy_;
        for (int x = x0; x <= x1; x++) {
            const int dx = x - cx_;
            const float d2 = (float)(dx * dx + dy * dy);
            if (d2 < r_in2 || d2 > r_out2) continue;
            if (ca0 * dy - sa0 * dx < 0.0f) continue;
            if (ca1 * dy - sa1 * dx > 0.0f) continue;
            const size_t idx = (size_t)y * w_ + x;
            dst[idx] = src[idx];
        }
    }
}

// ---------------------------------------------------------------------------
// 动态层
// ---------------------------------------------------------------------------

void HudView::DrawArcs(float t) {
    if (canvas_buf_ == nullptr) return;
    uint16_t* buf = (uint16_t*)canvas_buf_;
    const HudState state = State();

    // 每段独立呼吸：prog_i = 0.28 + 0.68 * (0.5 + 0.5*sin(t*0.9 + i*0.9))
    // 周期约 7 秒，28%~96% 之间摆动。这是"仪表盘呼吸"，不是示波器。
    // 其它状态压低进度，让中心点阵/状态色成为主视觉。
    //
    // 关键优化：弧的颜色是固定的，位置也固定，只有"填充到哪"在缓慢变化。
    // 因此每帧只画增量扇区（增长时画新增段，收缩时从静态层恢复让出的段），
    // 不再每帧重绘整条弧带。
    for (int i = 0; i < kArcSegments; i++) {
        float prog;
        switch (state) {
            case HudState::Connecting:
                prog = 0.16f + 0.06f * (0.5f + 0.5f * sinf(t * 1.3f + i * 0.4f));
                break;
            case HudState::Listening:
                prog = 0.12f + 0.03f * (0.5f + 0.5f * sinf(t * 0.8f + i * 0.5f));
                break;
            case HudState::Error:
                prog = 0.10f;
                break;
            default:
                prog = 0.28f + 0.68f *
                       (0.5f + 0.5f * sinf(t * 0.9f + i * 0.9f));
                break;
        }
        const float a0 = kArcStartDeg + i * kArcSegDeg;
        const float prev = last_prog_[i];
        if (prev < 0.0f) {
            // 首次绘制（或整帧恢复后）：画出完整已填充段
            PaintArc(buf, w_, h_, cx_, cy_, (float)kRArc, kArcHalfW,
                     a0, a0 + kArcSpanDeg * prog, kPalette[i]);
        } else if (prog > prev) {
            // 增长：只画新增扇区
            PaintArc(buf, w_, h_, cx_, cy_, (float)kRArc, kArcHalfW,
                     a0 + kArcSpanDeg * prev, a0 + kArcSpanDeg * prog,
                     kPalette[i]);
        } else if (prog < prev) {
            // 收缩：把让出的扇区恢复成静态弧槽
            RestoreArcRange(a0 + kArcSpanDeg * prog, a0 + kArcSpanDeg * prev);
        }
        last_prog_[i] = prog;
    }
}

void HudView::DrawDots(float t, float env) {
    if (canvas_buf_ == nullptr) return;
    uint16_t* buf = (uint16_t*)canvas_buf_;
    const HudState state = State();
    const float base = 0.30f + 0.62f * env;  // 包络决定基础亮度

    for (int i = 0; i < kDotCount; i++) {
        const DotSpec& d = kDotTable[i];
        const float b = d.b * (1.0f / 255.0f);
        const float sz = 0.7f + d.s * (0.65f / 255.0f);

        // 半径随包络外扩（最多 +55%），但绝不越过 kDotMaxRadius
        float r = d.r4 * 0.25f * kDotRadiusScale *
                  (1.0f + 0.55f * env * (0.6f + 0.4f * sinf(t * 3.0f + b * 6.0f)));
        if (r > kDotMaxRadius) r = kDotMaxRadius;
        // 缓慢公转：约 63 秒一圈，不是快速旋转
        const float th = d.theta10 * 0.1f + 0.10f * t * (0.4f + b);
        const float tw = 0.55f + 0.45f * sinf(t * 4.0f + b * 9.0f);
        float k = base * (0.55f + 0.45f * tw) * sz;

        // 状态动效：连接中旋转扫掠；错误时红色慢闪
        if (state == HudState::Connecting) {
            float delta = d.theta10 * 0.1f * kDeg2Rad - t * 2.0f;
            delta = remainderf(delta, 2.0f * kPi);
            const float sweep = expf(-(delta * delta) * 4.0f);
            k *= 0.12f + 0.88f * sweep;
        } else if (state == HudState::Error) {
            k *= 0.35f + 0.65f * fabsf(sinf(t * 3.0f));
        }

        uint16_t dot_color = kPalette[d.color & 7];
        if (state == HudState::Listening) {
            dot_color = kListenColor;
        } else if (state == HudState::Error) {
            dot_color = kErrorColor;
        }

        const int px = cx_ + (int)lroundf(r * cosf(th * kDeg2Rad));
        const int py = cy_ + (int)lroundf(r * sinf(th * kDeg2Rad));

        // 贴片档位：高包络 + 大点时用 9x9，其余按尺寸分档
        int n;
        const uint8_t* patch;
        if (env > 0.6f && sz > 1.1f) {
            n = 9; patch = s_glow9;
        } else if (sz > 0.9f) {
            n = 7; patch = s_glow7;
        } else {
            n = 5; patch = s_glow5;
        }

        const int c = n / 2;
        const int kk = (int)(k * 255.0f);
        if (kk <= 0) continue;

        // 记录本帧贴片位置，下一帧由 ClearDynamic() 清除
        ghosts_[i].x = (int16_t)px;
        ghosts_[i].y = (int16_t)py;
        ghosts_[i].n = (uint8_t)n;
        for (int yy = 0; yy < n; yy++) {
            const int y = py + yy - c;
            if (y < 0 || y >= h_) continue;
            for (int xx = 0; xx < n; xx++) {
                const int x = px + xx - c;
                if (x < 0 || x >= w_) continue;
                const int wgt = patch[yy * n + xx];
                if (wgt <= 0) continue;
                const int add = (wgt * kk) >> 8;
                if (add <= 0) continue;
                uint16_t* p = &buf[(size_t)y * w_ + x];
                *p = Add565(*p, dot_color, add);
            }
        }
    }
}

void HudView::DrawRipple(float t, float env) {
    // 音节涟漪：只在播报状态、env>0.35 时出现，一圈很暗的点，半径从 43 荡到 96。
    // 上限压在 96：始终位于内圈纯黑区，下一帧可以逐点清黑，不碰 r=105 导引环。
    if (State() != HudState::Speaking || env <= 0.35f || canvas_buf_ == nullptr) return;
    float u = t * 1.7f;
    u -= floorf(u);
    const float r = 96.0f * (0.45f + 0.55f * u);
    const int k = (int)(env * 255.0f);
    if (k <= 0) return;

    uint16_t* buf = (uint16_t*)canvas_buf_;
    const float step = 2.0f * kPi / 220.0f;
    const float dc = cosf(step), ds = sinf(step);
    float c = 1.0f, s = 0.0f;
    for (int i = 0; i < 220; i++) {
        const int x = cx_ + (int)lroundf(r * c);
        const int y = cy_ + (int)lroundf(r * s);
        if ((unsigned)x < (unsigned)w_ && (unsigned)y < (unsigned)h_) {
            uint16_t* p = &buf[(size_t)y * w_ + x];
            *p = Add565(*p, kRipple, k);
            if (ripple_count_ < 220) {
                ripple_x_[ripple_count_] = (int16_t)x;
                ripple_y_[ripple_count_] = (int16_t)y;
                ripple_count_++;
            }
        }
        const float nc = c * dc - s * ds;
        const float ns = s * dc + c * ds;
        c = nc;
        s = ns;
    }
}

// ---------------------------------------------------------------------------
// 每帧
// ---------------------------------------------------------------------------

void HudView::SetPaused(bool paused) {
    if (paused) {
        if (paused_us_ == 0) paused_us_ = esp_timer_get_time();
        return;
    }
    if (paused_us_ != 0) {
        // 暂停期间没有 Tick，动画时间 t 不能把这段算进去，否则唤醒瞬间
        // 弧与点会跳到"时间已经过去"的位置。把暂停时长加进起点即可。
        if (start_us_ != 0) start_us_ += esp_timer_get_time() - paused_us_;
        paused_us_ = 0;
    }
}

void HudView::Tick() {
    if (!Ready()) return;

    const HudState state = State();

    // 按状态选择包络：聆听用麦克风输入、播报用 TTS 输出，其余状态不读包络。
    float raw = 0.0f;
    if (state == HudState::Listening) {
        raw = InputEnvelopeRef().load(std::memory_order_relaxed);
        if (raw < 0.10f) raw = 0.0f;  // 噪声门限：环境底噪不点亮点阵
    } else if (state == HudState::Speaking) {
        raw = EnvelopeRef().load(std::memory_order_relaxed);
    }

    // 静音时 env 停在 0.06 附近：归零会让点阵彻底死掉（规格第 4 节）。
    // attack 快、release 慢：起音立刻跟上，停止后缓慢回落。
    float target = raw;
    if (target < 0.06f) target = 0.06f;
    if (target > 1.0f) target = 1.0f;
    env_ += (target - env_) * (target > env_ ? 0.35f : 0.08f);
    tick_++;

    const int64_t now = esp_timer_get_time();
    if (start_us_ == 0) start_us_ = now;
    const float t = (float)(now - start_us_) * 1e-6f;

    int64_t t0 = esp_timer_get_time();

    ClearDynamic();
    const int64_t t_clear = esp_timer_get_time();
    DrawArcs(t);
    const int64_t t_arcs = esp_timer_get_time();

    // 内圈导引环状态色：聆听青色（随输入包络呼吸）、连接中暖黄慢闪、错误红色闪烁
    uint16_t tint_color = 0;
    int tint_intensity = 0;
    switch (state) {
        case HudState::Listening:
            tint_color = kListenColor;
            tint_intensity = 120 + (int)(env_ * 135.0f);
            break;
        case HudState::Connecting:
            tint_color = kConnColor;
            tint_intensity = 90 + (int)(165.0f * (0.5f + 0.5f * sinf(t * 3.0f)));
            break;
        case HudState::Error:
            tint_color = kErrorColor;
            tint_intensity = sinf(t * 4.0f) > 0.0f ? 220 : 50;
            break;
        default:
            break;
    }
    if (tint_intensity > 0) {
        PaintInnerRing(tint_color, tint_intensity);
    } else if (ring_tinted_) {
        RestoreInnerRing();
    }
    const int64_t t_ring = esp_timer_get_time();

    DrawDots(t, env_);
    const int64_t t_dots = esp_timer_get_time();
    DrawRipple(t, env_);
    const int64_t t_ripple = esp_timer_get_time();

    // 关键：这些图元是直接写进画布缓冲的，LVGL 并不知道内容变了。
    // 必须主动失效一次，否则屏幕永远停在初始化时渲染的那一帧
    // （表现为只看得见静态刻度环，弧与点阵完全不出现）。
    // 只失效动态区所在的方形（弧带外缘 135 外扩），避免整屏重推。
    {
        const int r = 137;
        lv_area_t inv = { cx_ - r, cy_ - r, cx_ + r, cy_ + r };
        lv_obj_invalidate_area(canvas_, &inv);
    }

    const int64_t cost_us = esp_timer_get_time() - t0;
    // 每 20 帧（1 秒）输出一次耗时，避免刷屏
    if (tick_ % 20 == 0) {
        ESP_LOGI(TAG, "frame %u: %d us (clear=%d arcs=%d ring=%d dots=%d ripple=%d env=%.2f)",
                 (unsigned)tick_, (int)cost_us,
                 (int)(t_clear - t0), (int)(t_arcs - t_clear),
                 (int)(t_ring - t_arcs), (int)(t_dots - t_ring),
                 (int)(t_ripple - t_dots), env_);
    }
}

}  // namespace stopwatch_hud
