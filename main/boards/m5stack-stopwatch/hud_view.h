#ifndef HUD_VIEW_H
#define HUD_VIEW_H

#include <lvgl.h>

#include <atomic>
#include <cstdint>

#include "output_envelope.h"

namespace stopwatch_hud {

// 语音包络的跨线程通道（实现在音频层，两侧共用同一个原子变量）。
//
// 硬约束：音频任务只允许向这里写一个浮点数；显示线程只允许读。
// 任何一侧都不得借此访问画布或调用绘制接口 —— LVGL 非线程安全。
inline std::atomic<float>& EnvelopeRef() { return stopwatch::OutputEnvelope(); }
inline std::atomic<float>& InputEnvelopeRef() { return stopwatch::InputEnvelope(); }

// HUD 状态：待机 / 连接中 / 聆听 / 播报 / 错误
enum class HudState : uint8_t {
    Idle = 0,
    Connecting,
    Listening,
    Speaking,
    Error,
};

// 环形 HUD 渲染器（从 StackChan HudRenderer 移植，360x360 版本）：
//   静态层  4 条导引环 + 180 根外刻度 + 120 根内刻度 + 8 段弧槽
//   动态层  8 段彩色进度弧（自行呼吸）+ 高斯辉光点阵 + 音节涟漪
//
// 资源归属：复用表情渲染器已分配的那块画布与其缓冲，HUD 只额外
// 持有自己的静态层缓冲。因此不存在第二块全屏画布。
//
// 静态层开机绘制一次后不再重画；每帧只把"脏区"（内圆 + 弧带）
// 从静态层恢复，再叠加动态图元。
class HudView {
public:
    ~HudView() { Release(); }

    // 初始化：接管既有画布，额外分配一张静态层缓冲。
    // 任一分配失败都会返回 false，调用方据此退回表情脸，不得崩溃。
    bool Init(lv_obj_t* canvas, uint8_t* canvas_buf, int w, int h);

    void Release();

    bool Ready() const { return canvas_ != nullptr && static_ != nullptr; }

    // 状态由板级状态机写入（atomic）。可在任意任务调用。
    void SetState(HudState s) {
        state_.store(static_cast<uint8_t>(s), std::memory_order_relaxed);
    }
    HudState State() const {
        return static_cast<HudState>(state_.load(std::memory_order_relaxed));
    }

    // 绘制一帧。内部按状态选择 TTS / 麦克风包络。
    // 只允许在显示线程（LVGL 定时器回调）内调用。
    void Tick();

    // 暂停/恢复动画时间轴（省电时用）。暂停期间由调用方跳过 Tick；
    // 恢复时把暂停时长从动画时间里扣掉，使弧与点阵从暂停前的相位继续。
    void SetPaused(bool paused);

    // 把静态层整帧推回画布。每次从表情脸切回 HUD 时必须调用：
    // 表情绘制会整屏覆盖画布，仅靠脏区恢复会丢失静止的刻度环。
    void RefreshStatic();

private:
    // 静态层：绘制导引环 / 刻度 / 弧槽，并把结果推到画布
    void RenderStaticRing();
    // 清除上一帧的动态图元（点阵贴片 + 涟漪像素），避免整圆 memset
    void ClearDynamic();
    // 从静态层逐像素恢复弧带 [a0,a1]：弧收缩时用来露出弧槽
    void RestoreArcRange(float a0, float a1);
    // 内圈导引环状态色：以静态层为基准混合，避免逐帧叠加变亮
    void PaintInnerRing(uint16_t color, int intensity);
    void RestoreInnerRing();
    // 动态层：8 段进度弧（t 为开机后的秒数）
    void DrawArcs(float t);
    // 动态层：中心辉光点阵（t 秒、env 包络）
    void DrawDots(float t, float env);
    // 动态层：音节涟漪（env > 0.35 才画）
    void DrawRipple(float t, float env);
    // 预烘三档高斯辉光贴片到内部 RAM 常量表
    static void BakeGlowPatches();

    // 上一帧动态图元的位置/尺寸，用于逐块清除（点阵最多 60，涟漪最多 220 点）
    struct GhostDot {
        int16_t x;
        int16_t y;
        uint8_t n;
    };
    GhostDot ghosts_[64] = {};
    int16_t ripple_x_[220] = {};
    int16_t ripple_y_[220] = {};
    int ripple_count_ = 0;

    lv_obj_t* canvas_ = nullptr;
    uint8_t*  canvas_buf_ = nullptr;  // 画布原始像素缓冲（RGB565）
    uint8_t*  static_ = nullptr;      // 静态层缓冲（RGB565，与画布同尺寸）
    int w_ = 360;
    int h_ = 360;
    int cx_ = 180;
    int cy_ = 180;
    float env_ = 0.0f;
    std::atomic<uint8_t> state_{static_cast<uint8_t>(HudState::Idle)};
    bool ring_tinted_ = false;
    // 每段弧上一帧的进度。增长/收缩时只画增量扇区，避免整条弧带重绘。
    float last_prog_[8] = {-1, -1, -1, -1, -1, -1, -1, -1};
    uint32_t tick_ = 0;      // 帧计数
    int64_t start_us_ = 0;   // 首帧时间戳，用于计算 t（秒）
    int64_t paused_us_ = 0;  // 暂停时刻（0 = 未暂停），恢复时补偿进 start_us_
};

}  // namespace stopwatch_hud

#endif  // HUD_VIEW_H
