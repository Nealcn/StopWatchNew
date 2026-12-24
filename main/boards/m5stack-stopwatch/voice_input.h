// 语音输入模式（VoiceCube 兼容）：按住说话 → 云 ASR → 桌面端成稿/复制
// 手表端不预览文字：用 待机/录音/识别/完成/失败 状态反馈 + 触摸手势（按住球说话、上滑取消）
// 协议参考 D:\stopwatch 的 app_voicecube + ble_voice（Nealcn/VoiceCube 兼容）
#ifndef _VOICE_INPUT_H_
#define _VOICE_INPUT_H_

#include <atomic>
#include <cmath>
#include <cstdio>
#include <cstring>
#include <functional>
#include <string>

#include <esp_log.h>
#include <esp_timer.h>
#include <freertos/FreeRTOS.h>
#include <freertos/task.h>

#include <lvgl.h>
#include <cJSON.h>

#include "board.h"
#include "application.h"
#include "ble_voice.h"
#include "output_envelope.h"
#include "display/display.h"
#include "lvgl_theme.h"
#include "codecs/es8311_audio_codec.h"
#include "encoder/impl/esp_opus_enc.h"
#include "esp_ae_rate_cvt.h"

// 中文字体（已编译进固件）
LV_FONT_DECLARE(font_puhui_basic_20_4);

namespace voice_input_detail {
// 图标折线点（相对 80x80 图标容器）
static const lv_point_precise_t kCheckPts[] = {{16, 40}, {32, 56}, {62, 24}};
static const lv_point_precise_t kCrossAPts[] = {{20, 20}, {60, 60}};
static const lv_point_precise_t kCrossBPts[] = {{60, 20}, {20, 60}};
}  // namespace voice_input_detail

class VoiceInputApp {
public:
    VoiceInputApp() = default;

    void Enter() {
        if (active_.load()) return;
        auto& app = Application::GetInstance();

        // 1) mic 独占：停掉 xiaozhi 侧输入（AudioInputTask 阻塞在事件组）
        app.GetAudioService().EnableVoiceProcessing(false);
        app.GetAudioService().EnableWakeWordDetection(false);
        // 语音输入模式：小智链路只收不发（连接保持，麦克风音频不上行、不触发对话）
        app.SetVoiceInputMode(true);

        // 2) 启动 BLE 语音服务
        framework::BleVoice::get().setControlCallback([this](const std::string& json) { OnControl(json); });
        framework::BleVoice::get().setConnectCallback([this](bool connected) {
            // 连接状态变化 → 主任务更新 UI（NimBLE 任务上下文，不可直接操作 LVGL）
            Application::GetInstance().Schedule([this, connected]() {
                if (!active_.load()) return;
                if (connected) {
                    if (state_.load() == State::Idle) RefreshUI();
                    return;
                }
                // 蓝牙断开：进行中的录音/识别不可能完成，回到待机（不发 cancel，链路已断）
                State s = state_.load();
                if (s == State::Rec || s == State::Asr) {
                    CancelCurrent(false);
                } else {
                    RefreshUI();  // 更新顶部连接胶囊为 Waiting for PC
                }
            });
        });
        framework::BleVoice::get().start();

        // 3) 创建 UI（lazy，须在 SetupUI 之后）
        {
            DisplayLockGuard lock(Board::GetInstance().GetDisplay());
            CreateUI();
        }

        // 全屏黑色面板已完全盖住底层表情脸/HUD：暂停其 20fps 画布重绘（省电/减 CPU/QSPI 刷屏）
        Board::GetInstance().GetDisplay()->SetRenderPaused(true);

        active_.store(true);
        SetState(State::Idle);
        ESP_LOGI(TAG, "Voice input mode entered");
    }

    void Exit() {
        if (!active_.load()) return;
        // 录音/识别进行中退出页面：取消本轮会话，避免离开后桌面端再弹出结果
        // （Done/Error 是已完成的反馈态，不取消，避免误清桌面端已复制的文字）
        State s = state_.load();
        if (s == State::Rec || s == State::Asr) {
            CancelCurrent(true);
        }
        // 等录音任务收尾（最多 300ms），确保 codec 输入关闭
        for (int i = 0; i < 30 && record_task_ != nullptr; ++i) {
            vTaskDelay(pdMS_TO_TICKS(10));
        }
        framework::BleVoice::get().stopAdvertising();
        framework::BleVoice::get().setControlCallback(nullptr);
        framework::BleVoice::get().setConnectCallback(nullptr);
        auto& app = Application::GetInstance();
        // 退出语音输入模式：解除小智链路的「只收不发」限制（顺带清 mic 独占标记）
        app.SetVoiceInputMode(false);
        // 恢复 xiaozhi 音频管线（唤醒词由状态机/按键路径恢复）
        if (app.GetDeviceState() == kDeviceStateIdle) {
            app.GetAudioService().EnableWakeWordDetection(true);
        }
        {
            DisplayLockGuard lock(Board::GetInstance().GetDisplay());
            DestroyUI();
        }
        Board::GetInstance().GetDisplay()->SetRenderPaused(false);
        state_.store(State::Idle);
        active_.store(false);
        ESP_LOGI(TAG, "Voice input mode exited");
    }

    bool IsActive() const { return active_.load(); }

    // 按住说话（按键 1 按下/松开）
    void OnRecordButtonDown() {
        if (!active_.load()) return;
        if (state_.load() != State::Idle) return;
        StartRecording();
    }

    void OnRecordButtonUp() {
        if (!active_.load()) return;
        if (state_.load() == State::Rec) {
            StopRecording();
        }
    }

    // 清除（按键 2）：终止本轮录音/识别并通知桌面端取消清空文字；
    // 空闲态也发送 cancel_session，用于清掉桌面端上次残留的结果文字
    void ClearRecording() {
        if (!active_.load()) return;
        if (state_.load() == State::Idle) {
            SendStateJsonRetry("{\"event\":\"cancel_session\"}", 2);
            return;
        }
        CancelCurrent(true);
    }

    // 完整中文字体（assets 加载的 font_puhui_common_20_4.bin，6649 字）；
    // basic 版（800 字）缺常用字（如"识别"的"识/别"）会显示空白
    static const lv_font_t* GetTextFont() {
        auto* display = Board::GetInstance().GetDisplay();
        auto* theme = static_cast<LvglTheme*>(display->GetTheme());
        if (theme && theme->text_font() && theme->text_font()->font()) {
            return theme->text_font()->font();
        }
        return &font_puhui_basic_20_4;
    }

private:
    static constexpr const char* TAG = "VoiceInput";

    enum class State : uint8_t { Idle, Rec, Asr, Done, Error };

    static constexpr int kChunkMs = 100;          // 录音块 100ms
    static constexpr int kSrcChunkSamples = 2400; // 24k * 100ms
    static constexpr int kDstChunkSamples = 1600; // 16k * 100ms
    static constexpr int kFrameSamples = 960;     // 16k * 60ms
    static constexpr uint8_t kFlagStart = 0x01;
    static constexpr uint8_t kFlagEnd = 0x02;

    // 状态时序
    static constexpr uint32_t kAsrTimeoutMs = 20000;  // 桌面端无响应兜底
    static constexpr uint32_t kDoneHoldMs   = 1200;   // Copied 展示时长
    static constexpr uint32_t kErrorHoldMs  = 1500;   // Failed 展示时长
    // 上滑取消手势：上滑 ≥80px 进入取消区，滑回 ≤70px 恢复（10px 滞回）
    static constexpr int kSlideCancelPx = 80;
    static constexpr int kSlideResumePx = 70;
    // 电平环 12 段：中心角 15° + 30°*i（避开 0° 跨越，LVGL arc 角度需在 [0,360] 内）
    static constexpr int kRingArcSize  = 200;
    static constexpr int kOrbSize      = 136;

    // 颜色（与设计草图一致）
    static constexpr uint32_t kColorIce       = 0x78DCFF;
    static constexpr uint32_t kColorCoral     = 0xFF7846;
    static constexpr uint32_t kColorPurple    = 0x9B7BFF;
    static constexpr uint32_t kColorGreen     = 0x32C878;
    static constexpr uint32_t kColorRed       = 0xFF4D4F;
    static constexpr uint32_t kColorMute      = 0x6B7686;
    static constexpr uint32_t kColorDim       = 0x9AA5B5;
    static constexpr uint32_t kColorText      = 0xDDE5EC;
    static constexpr uint32_t kColorOffline   = 0x5A616C;
    static constexpr uint32_t kColorCoralDim  = 0x684846;
    static constexpr uint32_t kColorCancelTxt = 0xFF968C;
    static constexpr uint32_t kColorPillBg    = 0x12161A;
    static constexpr uint32_t kColorPillEdge  = 0x2E3A42;
    static constexpr uint32_t kColorBtnBg     = 0x14161B;
    static constexpr uint32_t kColorBtnEdge   = 0x484E58;
    static constexpr uint32_t kColorBtnText   = 0xCDD5DE;

    // ---- UI ----
    lv_obj_t* panel_ = nullptr;
    lv_obj_t* conn_pill_ = nullptr;
    lv_obj_t* conn_dot_ = nullptr;
    lv_obj_t* conn_label_ = nullptr;
    lv_obj_t* orb_holder_ = nullptr;    // 260x260 透明容器（环 + 球 + 图标）
    lv_obj_t* ring_arcs_[12] = {};      // 12 段电平环
    lv_obj_t* orb_ = nullptr;           // 中心呼吸球
    lv_obj_t* orb_highlight_ = nullptr;
    lv_obj_t* mic_group_ = nullptr;     // 麦克风图标组
    lv_obj_t* icon_group_ = nullptr;    // 完成/失败图标组
    lv_obj_t* check_line_ = nullptr;
    lv_obj_t* cross_a_ = nullptr;
    lv_obj_t* cross_b_ = nullptr;
    lv_obj_t* orb_touch_ = nullptr;     // 透明触摸命中层（260x260，盖在图形上）
    lv_obj_t* status_label_ = nullptr;
    lv_obj_t* hint_label_ = nullptr;
    lv_obj_t* cancel_btn_ = nullptr;
    lv_obj_t* cancel_label_ = nullptr;
    lv_timer_t* wave_timer_ = nullptr;   // 50ms 电平环动画（仅 Rec/Asr 运行）
    lv_timer_t* state_timer_ = nullptr;  // 单次状态定时器（Asr 超时 / Done / Error 自动回待机）
    int32_t wave_phase_ = 0;

    // 触摸手势
    lv_point_t touch_start_{0, 0};
    std::atomic<bool> touch_armed_{false};
    std::atomic<bool> cancel_armed_{false};

    // ---- 录音 ----
    TaskHandle_t record_task_ = nullptr;
    std::atomic<bool> record_stop_{false};
    std::atomic<bool> record_cancelled_{false};
    uint32_t session_id_ = 0;
    uint32_t seq_ = 0;
    int64_t record_start_us_ = 0;
    void* opus_enc_ = nullptr;
    void* rate_cvt_ = nullptr;

    std::atomic<State> state_{State::Idle};
    std::atomic<bool> active_{false};

    // ---- 颜色小工具 ----
    static uint32_t MixColor(uint32_t a, uint32_t b, int b_pct) {
        uint32_t ar = (a >> 16) & 0xFF, ag = (a >> 8) & 0xFF, ab = a & 0xFF;
        uint32_t br = (b >> 16) & 0xFF, bg = (b >> 8) & 0xFF, bb = b & 0xFF;
        uint32_t r = (ar * (100 - b_pct) + br * b_pct) / 100;
        uint32_t g = (ag * (100 - b_pct) + bg * b_pct) / 100;
        uint32_t bl = (ab * (100 - b_pct) + bb * b_pct) / 100;
        return (r << 16) | (g << 8) | bl;
    }

    static void MakeDecorative(lv_obj_t* obj) {
        lv_obj_clear_flag(obj, LV_OBJ_FLAG_CLICKABLE);
        lv_obj_clear_flag(obj, LV_OBJ_FLAG_SCROLLABLE);
    }

    // ---- UI 创建 ----
    void CreateUI() {
        lv_obj_t* screen = lv_screen_active();
        panel_ = lv_obj_create(screen);
        lv_obj_set_size(panel_, 466, 466);
        lv_obj_align(panel_, LV_ALIGN_CENTER, 0, 0);
        lv_obj_set_style_bg_color(panel_, lv_color_hex(0x000000), 0);
        lv_obj_set_style_border_width(panel_, 0, 0);
        lv_obj_set_style_radius(panel_, 0, 0);
        lv_obj_clear_flag(panel_, LV_OBJ_FLAG_SCROLLABLE);

        // ---- 顶部连接胶囊 ----
        conn_pill_ = lv_obj_create(panel_);
        MakeDecorative(conn_pill_);
        lv_obj_set_size(conn_pill_, 190, 28);
        lv_obj_align(conn_pill_, LV_ALIGN_CENTER, 0, -169);  // 中心 y=64
        lv_obj_set_style_bg_color(conn_pill_, lv_color_hex(kColorPillBg), 0);
        lv_obj_set_style_bg_opa(conn_pill_, LV_OPA_COVER, 0);
        lv_obj_set_style_border_width(conn_pill_, 1, 0);
        lv_obj_set_style_border_color(conn_pill_, lv_color_hex(kColorPillEdge), 0);
        lv_obj_set_style_radius(conn_pill_, 14, 0);
        lv_obj_set_style_pad_all(conn_pill_, 0, 0);

        conn_dot_ = lv_obj_create(conn_pill_);
        MakeDecorative(conn_dot_);
        lv_obj_set_size(conn_dot_, 7, 7);
        lv_obj_set_pos(conn_dot_, 13, 10);
        lv_obj_set_style_radius(conn_dot_, LV_RADIUS_CIRCLE, 0);
        lv_obj_set_style_bg_opa(conn_dot_, LV_OPA_COVER, 0);
        lv_obj_set_style_bg_color(conn_dot_, lv_color_hex(kColorGreen), 0);
        lv_obj_set_style_border_width(conn_dot_, 0, 0);

        conn_label_ = lv_label_create(conn_pill_);
        lv_label_set_text(conn_label_, "Waiting for PC...");
        lv_obj_set_style_text_font(conn_label_, &lv_font_montserrat_14, 0);
        lv_obj_set_style_text_color(conn_label_, lv_color_hex(0xC8D2DC), 0);
        lv_obj_set_style_text_align(conn_label_, LV_TEXT_ALIGN_CENTER, 0);
        lv_obj_align(conn_label_, LV_ALIGN_CENTER, 9, 0);  // 避开左侧绿点，在剩余区域居中
        lv_obj_set_width(conn_label_, 156);
        lv_label_set_long_mode(conn_label_, LV_LABEL_LONG_MODE_DOTS);

        // ---- 中心图形容器（260x260，中心 y=205）----
        orb_holder_ = lv_obj_create(panel_);
        lv_obj_remove_style_all(orb_holder_);
        MakeDecorative(orb_holder_);
        lv_obj_set_size(orb_holder_, 260, 260);
        lv_obj_align(orb_holder_, LV_ALIGN_CENTER, 0, -28);
        lv_obj_clear_flag(orb_holder_, LV_OBJ_FLAG_SCROLLABLE);

        // 12 段电平环（lv_arc，背景弧；隐藏 indicator / knob）
        for (int i = 0; i < 12; ++i) {
            lv_obj_t* arc = lv_arc_create(orb_holder_);
            lv_obj_remove_style_all(arc);
            MakeDecorative(arc);
            lv_obj_set_size(arc, kRingArcSize, kRingArcSize);
            lv_obj_align(arc, LV_ALIGN_CENTER, 0, 0);
            lv_obj_set_style_arc_width(arc, 7, LV_PART_MAIN);
            lv_obj_set_style_arc_rounded(arc, true, LV_PART_MAIN);
            lv_obj_set_style_arc_color(arc, lv_color_hex(kColorIce), LV_PART_MAIN);
            lv_obj_set_style_arc_opa(arc, LV_OPA_TRANSP, LV_PART_MAIN);
            lv_obj_set_style_arc_width(arc, 0, LV_PART_INDICATOR);
            lv_obj_set_style_arc_opa(arc, LV_OPA_TRANSP, LV_PART_INDICATOR);
            lv_obj_set_style_arc_opa(arc, LV_OPA_TRANSP, LV_PART_KNOB);
            lv_obj_set_style_bg_opa(arc, LV_OPA_TRANSP, LV_PART_KNOB);
            lv_arc_set_bg_angles(arc, 15.0f, 20.0f);
            lv_arc_set_angles(arc, 0, 0);
            ring_arcs_[i] = arc;
        }

        // 中心呼吸球：竖向渐变 + 状态色柔光
        orb_ = lv_obj_create(orb_holder_);
        lv_obj_remove_style_all(orb_);
        MakeDecorative(orb_);
        lv_obj_set_size(orb_, kOrbSize, kOrbSize);
        lv_obj_align(orb_, LV_ALIGN_CENTER, 0, 0);
        lv_obj_set_style_radius(orb_, LV_RADIUS_CIRCLE, 0);
        lv_obj_set_style_bg_opa(orb_, LV_OPA_COVER, 0);
        lv_obj_set_style_bg_color(orb_, lv_color_hex(kColorIce), 0);
        lv_obj_set_style_bg_grad_color(orb_, lv_color_hex(MixColor(kColorIce, 0xFFFFFF, 22)), 0);
        lv_obj_set_style_bg_grad_dir(orb_, LV_GRAD_DIR_VER, 0);
        lv_obj_set_style_shadow_width(orb_, 48, 0);
        lv_obj_set_style_shadow_spread(orb_, 6, 0);
        lv_obj_set_style_shadow_offset_x(orb_, 0, 0);
        lv_obj_set_style_shadow_offset_y(orb_, 0, 0);
        lv_obj_set_style_shadow_color(orb_, lv_color_hex(kColorIce), 0);
        lv_obj_set_style_shadow_opa(orb_, 96, 0);

        // 顶部高光
        orb_highlight_ = lv_obj_create(orb_);
        lv_obj_remove_style_all(orb_highlight_);
        MakeDecorative(orb_highlight_);
        lv_obj_set_size(orb_highlight_, 88, 60);
        lv_obj_align(orb_highlight_, LV_ALIGN_CENTER, -16, -26);
        lv_obj_set_style_radius(orb_highlight_, LV_RADIUS_CIRCLE, 0);
        lv_obj_set_style_bg_color(orb_highlight_, lv_color_hex(0xFFFFFF), 0);
        lv_obj_set_style_bg_opa(orb_highlight_, 24, 0);

        // 麦克风图标
        mic_group_ = lv_obj_create(orb_);
        lv_obj_remove_style_all(mic_group_);
        MakeDecorative(mic_group_);
        lv_obj_set_size(mic_group_, 120, 120);
        lv_obj_align(mic_group_, LV_ALIGN_CENTER, 0, 0);

        constexpr uint32_t kMicColor = 0x08141A;
        lv_obj_t* mic_cap = lv_obj_create(mic_group_);
        lv_obj_remove_style_all(mic_cap);
        MakeDecorative(mic_cap);
        lv_obj_set_size(mic_cap, 14, 26);
        lv_obj_align(mic_cap, LV_ALIGN_CENTER, 0, -10);
        lv_obj_set_style_radius(mic_cap, 7, 0);
        lv_obj_set_style_bg_color(mic_cap, lv_color_hex(kMicColor), 0);
        lv_obj_set_style_bg_opa(mic_cap, LV_OPA_COVER, 0);

        lv_obj_t* mic_arc = lv_arc_create(mic_group_);
        lv_obj_remove_style_all(mic_arc);
        MakeDecorative(mic_arc);
        lv_obj_set_size(mic_arc, 40, 40);
        lv_obj_align(mic_arc, LV_ALIGN_CENTER, 0, 8);
        lv_obj_set_style_arc_width(mic_arc, 4, LV_PART_MAIN);
        lv_obj_set_style_arc_rounded(mic_arc, true, LV_PART_MAIN);
        lv_obj_set_style_arc_color(mic_arc, lv_color_hex(kMicColor), LV_PART_MAIN);
        lv_obj_set_style_arc_opa(mic_arc, LV_OPA_COVER, LV_PART_MAIN);
        lv_obj_set_style_arc_width(mic_arc, 0, LV_PART_INDICATOR);
        lv_obj_set_style_arc_opa(mic_arc, LV_OPA_TRANSP, LV_PART_INDICATOR);
        lv_obj_set_style_arc_opa(mic_arc, LV_OPA_TRANSP, LV_PART_KNOB);
        lv_obj_set_style_bg_opa(mic_arc, LV_OPA_TRANSP, LV_PART_KNOB);
        lv_arc_set_bg_angles(mic_arc, 20, 160);
        lv_arc_set_angles(mic_arc, 0, 0);

        lv_obj_t* mic_stem = lv_obj_create(mic_group_);
        lv_obj_remove_style_all(mic_stem);
        MakeDecorative(mic_stem);
        lv_obj_set_size(mic_stem, 3, 9);
        lv_obj_align(mic_stem, LV_ALIGN_CENTER, 0, 30);
        lv_obj_set_style_bg_color(mic_stem, lv_color_hex(kMicColor), 0);
        lv_obj_set_style_bg_opa(mic_stem, LV_OPA_COVER, 0);

        lv_obj_t* mic_base = lv_obj_create(mic_group_);
        lv_obj_remove_style_all(mic_base);
        MakeDecorative(mic_base);
        lv_obj_set_size(mic_base, 20, 3);
        lv_obj_align(mic_base, LV_ALIGN_CENTER, 0, 36);
        lv_obj_set_style_radius(mic_base, 2, 0);
        lv_obj_set_style_bg_color(mic_base, lv_color_hex(kMicColor), 0);
        lv_obj_set_style_bg_opa(mic_base, LV_OPA_COVER, 0);

        // 完成 / 失败图标（lv_line 折线）
        icon_group_ = lv_obj_create(orb_);
        lv_obj_remove_style_all(icon_group_);
        MakeDecorative(icon_group_);
        lv_obj_set_size(icon_group_, 80, 80);
        lv_obj_align(icon_group_, LV_ALIGN_CENTER, 0, 0);
        lv_obj_add_flag(icon_group_, LV_OBJ_FLAG_HIDDEN);

        auto make_line = [this](const lv_point_precise_t* pts, uint32_t n, uint32_t color) {
            lv_obj_t* ln = lv_line_create(icon_group_);
            MakeDecorative(ln);
            lv_line_set_points(ln, pts, n);
            lv_obj_set_pos(ln, 0, 0);
            lv_obj_set_style_line_width(ln, 8, 0);
            lv_obj_set_style_line_color(ln, lv_color_hex(color), 0);
            lv_obj_set_style_line_rounded(ln, true, 0);
            lv_obj_add_flag(ln, LV_OBJ_FLAG_HIDDEN);
            return ln;
        };
        check_line_ = make_line(voice_input_detail::kCheckPts, 3, 0x0C281A);
        cross_a_ = make_line(voice_input_detail::kCrossAPts, 2, 0x300A0C);
        cross_b_ = make_line(voice_input_detail::kCrossBPts, 2, 0x300A0C);

        // 透明触摸命中层（盖在图形之上，不遮挡视觉）
        orb_touch_ = lv_obj_create(panel_);
        lv_obj_remove_style_all(orb_touch_);
        lv_obj_set_size(orb_touch_, 260, 260);
        lv_obj_align(orb_touch_, LV_ALIGN_CENTER, 0, -28);
        lv_obj_clear_flag(orb_touch_, LV_OBJ_FLAG_SCROLLABLE);
        lv_obj_add_flag(orb_touch_, LV_OBJ_FLAG_CLICKABLE);
        lv_obj_add_event_cb(orb_touch_, &VoiceInputApp::OnOrbEventCb, LV_EVENT_ALL, this);

        // ---- 文案 ----
        status_label_ = lv_label_create(panel_);
        lv_obj_set_style_text_font(status_label_, GetTextFont(), 0);
        lv_obj_set_style_text_align(status_label_, LV_TEXT_ALIGN_CENTER, 0);
        lv_obj_set_style_text_color(status_label_, lv_color_hex(kColorText), 0);
        lv_obj_set_width(status_label_, 360);
        lv_label_set_text(status_label_, "");
        lv_obj_align(status_label_, LV_ALIGN_CENTER, 0, 110);  // y=343

        hint_label_ = lv_label_create(panel_);
        lv_obj_set_style_text_font(hint_label_, &lv_font_montserrat_14, 0);
        lv_obj_set_style_text_align(hint_label_, LV_TEXT_ALIGN_CENTER, 0);
        lv_obj_set_style_text_color(hint_label_, lv_color_hex(kColorMute), 0);
        lv_obj_set_width(hint_label_, 360);
        lv_label_set_text(hint_label_, "");
        lv_obj_align(hint_label_, LV_ALIGN_CENTER, 0, 160);  // y=393

        // 识别中取消按钮（胶囊，仅 Asr 态显示）
        cancel_btn_ = lv_btn_create(panel_);
        lv_obj_set_size(cancel_btn_, 120, 44);
        lv_obj_align(cancel_btn_, LV_ALIGN_CENTER, 0, 166);  // y=399
        lv_obj_set_style_radius(cancel_btn_, 22, 0);
        lv_obj_set_style_bg_color(cancel_btn_, lv_color_hex(kColorBtnBg), 0);
        lv_obj_set_style_bg_opa(cancel_btn_, LV_OPA_COVER, 0);
        lv_obj_set_style_border_width(cancel_btn_, 1, 0);
        lv_obj_set_style_border_color(cancel_btn_, lv_color_hex(kColorBtnEdge), 0);
        lv_obj_set_style_shadow_width(cancel_btn_, 0, 0);
        lv_obj_add_flag(cancel_btn_, LV_OBJ_FLAG_HIDDEN);
        lv_obj_add_event_cb(cancel_btn_, [](lv_event_t* e) {
            if (lv_event_get_code(e) != LV_EVENT_CLICKED) return;
            auto* self = static_cast<VoiceInputApp*>(lv_event_get_user_data(e));
            Application::GetInstance().Schedule([self]() {
                if (!self->active_.load()) return;
                if (self->state_.load() == State::Asr) {
                    self->CancelCurrent(true);
                }
            });
        }, LV_EVENT_CLICKED, this);
        cancel_label_ = lv_label_create(cancel_btn_);
        lv_label_set_text(cancel_label_, "Cancel");
        lv_obj_set_style_text_font(cancel_label_, &lv_font_montserrat_20, 0);
        lv_obj_set_style_text_color(cancel_label_, lv_color_hex(kColorBtnText), 0);
        lv_obj_center(cancel_label_);

        lv_obj_move_to_index(panel_, lv_obj_get_child_cnt(screen) - 1);

        // 电平环动画：50ms 一帧，仅 Rec/Asr 恢复运行
        wave_timer_ = lv_timer_create(&VoiceInputApp::WaveTimerCb, 50, this);
        lv_timer_pause(wave_timer_);
    }

    void DestroyUI() {
        if (wave_timer_) {
            lv_timer_delete(wave_timer_);
            wave_timer_ = nullptr;
        }
        StopStateTimer();
        if (panel_) {
            lv_obj_delete(panel_);
            panel_ = nullptr;
            conn_pill_ = conn_dot_ = conn_label_ = nullptr;
            orb_holder_ = orb_ = orb_highlight_ = nullptr;
            for (auto& a : ring_arcs_) a = nullptr;
            mic_group_ = icon_group_ = check_line_ = cross_a_ = cross_b_ = nullptr;
            orb_touch_ = status_label_ = hint_label_ = nullptr;
            cancel_btn_ = cancel_label_ = nullptr;
        }
        touch_armed_.store(false);
        cancel_armed_.store(false);
    }

    // ---- 状态与定时器 ----
    void StopStateTimer() {
        if (state_timer_) {
            lv_timer_delete(state_timer_);
            state_timer_ = nullptr;
        }
    }

    void StartStateTimer(uint32_t ms) {
        StopStateTimer();
        state_timer_ = lv_timer_create(&VoiceInputApp::StateTimerCb, ms, this);
        lv_timer_set_repeat_count(state_timer_, 1);  // 单次（回调后 LVGL 自动删除）
    }

    static void StateTimerCb(lv_timer_t* t) {
        auto* self = static_cast<VoiceInputApp*>(lv_timer_get_user_data(t));
        self->state_timer_ = nullptr;  // 单次定时器执行后由 LVGL 自动删除
        if (!self->active_.load()) return;
        State s = self->state_.load();
        if (s == State::Asr) {
            ESP_LOGW(TAG, "voice input result timeout (%ums), back to idle", (unsigned)kAsrTimeoutMs);
            self->SendStateJsonRetry("{\"event\":\"cancel_session\"}", 2);
        }
        self->SetState(State::Idle);
    }

    void SetState(State s) {
        state_.store(s);
        if (!active_.load()) return;
        DisplayLockGuard lock(Board::GetInstance().GetDisplay());
        if (!panel_) return;
        if (s == State::Asr) {
            StartStateTimer(kAsrTimeoutMs);
        } else if (s == State::Done) {
            StartStateTimer(kDoneHoldMs);
        } else if (s == State::Error) {
            StartStateTimer(kErrorHoldMs);
        } else {
            StopStateTimer();
        }
        if (wave_timer_) {
            if (s == State::Rec || s == State::Asr) {
                lv_timer_resume(wave_timer_);
            } else {
                lv_timer_pause(wave_timer_);
            }
        }
        UpdateUI();
    }

    // 仅刷新 UI（不改变状态机），例如连接状态变化 / 触摸取消区切换
    void RefreshUI() {
        if (!active_.load()) return;
        DisplayLockGuard lock(Board::GetInstance().GetDisplay());
        if (!panel_) return;
        UpdateUI();
    }

    // 取消当前会话：停止录音 / 通知桌面端 cancel_session / 回到 Idle
    void CancelCurrent(bool notify_desktop) {
        State s = state_.load();
        if (s == State::Idle) return;
        if (s == State::Rec) {
            record_cancelled_.store(true);
            record_stop_.store(true);
        }
        if (notify_desktop) {
            SendStateJsonRetry("{\"event\":\"cancel_session\"}", 2);
        }
        cancel_armed_.store(false);
        touch_armed_.store(false);
        SetState(State::Idle);
    }

    // ---- UI 更新 ----
    void UpdatePill(bool connected) {
        if (!conn_pill_ || !conn_dot_ || !conn_label_) return;
        lv_obj_set_style_bg_color(conn_dot_, lv_color_hex(connected ? kColorGreen : kColorMute), 0);
        if (connected) {
            lv_label_set_text(conn_label_, "Connected");
        } else {
            lv_label_set_text(conn_label_, "Waiting for PC...");
        }
    }

    void SetArcSegment(int i, float center_deg, float span_deg, uint32_t color, uint8_t opa) {
        lv_obj_t* a = ring_arcs_[i];
        if (!a) return;
        float start = center_deg - span_deg * 0.5f;
        float end = center_deg + span_deg * 0.5f;
        if (start < 0) {
            start += 360.0f;
            end += 360.0f;
        }
        if (end > 360.0f) {
            start -= 360.0f;
            end -= 360.0f;
        }
        if (start < 0) start = 0;
        if (end > 360) end = 360;
        lv_arc_set_bg_angles(a, start, end);
        lv_obj_set_style_arc_color(a, lv_color_hex(color), LV_PART_MAIN);
        lv_obj_set_style_arc_opa(a, static_cast<lv_opa_t>(opa), LV_PART_MAIN);
    }

    void UpdateUI() {
        if (!panel_) return;
        const bool connected = framework::BleVoice::get().isConnected();
        UpdatePill(connected);

        const State s = state_.load();
        const bool armed = cancel_armed_.load();

        uint32_t accent = connected ? kColorIce : kColorOffline;
        uint32_t orb_color = accent;
        uint32_t ring_color = accent;
        uint32_t status_color = kColorText;
        uint32_t hint_color = kColorMute;
        const char* status = "";
        const char* hint = "";
        bool show_mic = true;
        bool show_check = false;
        bool show_cross = false;
        bool show_cancel = false;
        bool animate_ring = false;

        switch (s) {
            case State::Idle:
                if (connected) {
                    status = "Hold the ball to talk";
                    hint = "or hold Button 1";
                } else {
                    status = "Waiting for PC...";
                    hint = "Open the desktop app";
                    status_color = kColorDim;
                }
                orb_color = accent;
                ring_color = accent;
                break;
            case State::Rec:
                orb_color = armed ? kColorCoralDim : kColorCoral;
                ring_color = kColorCoral;
                status_color = armed ? kColorCancelTxt : kColorCoral;
                if (armed) {
                    status = "Release to cancel";
                    hint = "Slide back to keep recording";
                    hint_color = kColorDim;
                } else {
                    status = "Recording...";
                    hint = "Slide up to cancel";
                    hint_color = kColorDim;
                    animate_ring = true;
                }
                break;
            case State::Asr:
                accent = kColorPurple;
                orb_color = kColorPurple;
                ring_color = kColorPurple;
                status_color = kColorPurple;
                status = "Recognizing...";
                hint = "";
                show_cancel = true;
                animate_ring = true;
                break;
            case State::Done:
                accent = kColorGreen;
                orb_color = kColorGreen;
                ring_color = kColorGreen;
                status_color = kColorGreen;
                status = "Copied";
                hint = "Ready for next";
                hint_color = kColorMute;
                show_mic = false;
                show_check = true;
                break;
            case State::Error:
                accent = kColorRed;
                orb_color = kColorRed;
                ring_color = kColorRed;
                status_color = kColorRed;
                status = "Failed";
                hint = "Please try again";
                hint_color = kColorDim;
                show_mic = false;
                show_cross = true;
                break;
        }

        // 球体颜色 / 渐变 / 柔光
        lv_obj_set_style_bg_color(orb_, lv_color_hex(orb_color), 0);
        lv_obj_set_style_bg_grad_color(orb_, lv_color_hex(MixColor(orb_color, 0xFFFFFF, 22)), 0);
        lv_obj_set_style_shadow_color(orb_, lv_color_hex(accent), 0);
        lv_obj_set_style_shadow_opa(orb_, (s == State::Rec && armed) ? 16 : 96, 0);

        // 图标显隐
        if (show_mic) lv_obj_clear_flag(mic_group_, LV_OBJ_FLAG_HIDDEN);
        else lv_obj_add_flag(mic_group_, LV_OBJ_FLAG_HIDDEN);
        if (show_check || show_cross) {
            lv_obj_clear_flag(icon_group_, LV_OBJ_FLAG_HIDDEN);
        } else {
            lv_obj_add_flag(icon_group_, LV_OBJ_FLAG_HIDDEN);
        }
        if (show_check) lv_obj_clear_flag(check_line_, LV_OBJ_FLAG_HIDDEN);
        else lv_obj_add_flag(check_line_, LV_OBJ_FLAG_HIDDEN);
        if (show_cross) {
            lv_obj_clear_flag(cross_a_, LV_OBJ_FLAG_HIDDEN);
            lv_obj_clear_flag(cross_b_, LV_OBJ_FLAG_HIDDEN);
        } else {
            lv_obj_add_flag(cross_a_, LV_OBJ_FLAG_HIDDEN);
            lv_obj_add_flag(cross_b_, LV_OBJ_FLAG_HIDDEN);
        }

        // 文案
        lv_label_set_text(status_label_, status);
        lv_obj_set_style_text_color(status_label_, lv_color_hex(status_color), 0);
        lv_obj_align(status_label_, LV_ALIGN_CENTER, 0, show_cancel ? 107 : 110);
        if (hint && hint[0] != '\0') {
            lv_label_set_text(hint_label_, hint);
            lv_obj_set_style_text_color(hint_label_, lv_color_hex(hint_color), 0);
            lv_obj_clear_flag(hint_label_, LV_OBJ_FLAG_HIDDEN);
        } else {
            lv_obj_add_flag(hint_label_, LV_OBJ_FLAG_HIDDEN);
        }

        // Cancel 按钮
        if (show_cancel) lv_obj_clear_flag(cancel_btn_, LV_OBJ_FLAG_HIDDEN);
        else lv_obj_add_flag(cancel_btn_, LV_OBJ_FLAG_HIDDEN);

        // 电平环静态形态（动画态由 UpdateWave 每 50ms 更新）
        if (s == State::Idle) {
            for (int i = 0; i < 12; ++i) {
                SetArcSegment(i, 15.0f + 30.0f * i, 5.0f, ring_color, 70);
            }
        } else if (s == State::Done) {
            for (int i = 0; i < 12; ++i) {
                SetArcSegment(i, 15.0f + 30.0f * i, 6.0f, ring_color, 200);
            }
        } else if (s == State::Error) {
            for (int i = 0; i < 12; ++i) {
                SetArcSegment(i, 15.0f + 30.0f * i, 5.0f, ring_color, 120);
            }
        } else if (s == State::Rec && armed) {
            for (int i = 0; i < 12; ++i) {
                SetArcSegment(i, 15.0f + 30.0f * i, 5.0f, ring_color, 55);
            }
        }
        if (animate_ring) {
            UpdateWave();
        }
    }

    static void WaveTimerCb(lv_timer_t* t) {
        auto* self = static_cast<VoiceInputApp*>(lv_timer_get_user_data(t));
        self->UpdateWave();
    }

    // 电平环动画：录音随麦克风 RMS 起伏；识别时亮度沿环扫动
    void UpdateWave() {
        if (!active_.load() || !panel_) return;
        const State s = state_.load();
        if (s == State::Rec) {
            if (cancel_armed_.load()) return;
            wave_phase_++;
            const float env = stopwatch::InputEnvelope().load(std::memory_order_relaxed);
            for (int i = 0; i < 12; ++i) {
                float w = env * (0.55f + 0.45f * fabsf(sinf(wave_phase_ * 0.22f + i * 1.3f)));
                if (w < 0.04f) w = 0.04f;
                if (w > 1.0f) w = 1.0f;
                float span = 5.0f + 10.0f * w;
                uint8_t opa = static_cast<uint8_t>(70.0f + 150.0f * w);
                SetArcSegment(i, 15.0f + 30.0f * i, span, kColorCoral, opa);
            }
        } else if (s == State::Asr) {
            wave_phase_++;
            float sweep = fmodf(wave_phase_ * 14.0f, 360.0f);
            for (int i = 0; i < 12; ++i) {
                float ang = 15.0f + 30.0f * i;
                float d = fmodf(ang - sweep + 540.0f, 360.0f) - 180.0f;
                float k = 1.0f - fabsf(d) / 95.0f;
                if (k < 0.0f) k = 0.0f;
                float span = 5.0f + 10.0f * k;
                uint8_t opa = static_cast<uint8_t>(45.0f + 190.0f * k);
                SetArcSegment(i, ang, span, kColorPurple, opa);
            }
        }
    }

    // ---- 触摸手势 ----
    static void OnOrbEventCb(lv_event_t* e) {
        auto* self = static_cast<VoiceInputApp*>(lv_event_get_user_data(e));
        if (self == nullptr || !self->active_.load()) return;
        const lv_event_code_t code = lv_event_get_code(e);
        if (code != LV_EVENT_PRESSED && code != LV_EVENT_PRESSING &&
            code != LV_EVENT_RELEASED && code != LV_EVENT_PRESS_LOST) {
            return;
        }
        lv_point_t p{0, 0};
        lv_indev_t* indev = lv_indev_active();
        if (indev) lv_indev_get_point(indev, &p);

        if (code == LV_EVENT_PRESSED) {
            if (self->state_.load() != State::Idle) return;
            self->touch_start_ = p;
            self->touch_armed_.store(true);
            self->cancel_armed_.store(false);
            // 开始录音涉及 BLE 通知/task 创建，统一转发到主任务，避免在 LVGL 任务上下文做耗时操作
            Application::GetInstance().Schedule([self]() {
                if (!self->active_.load() || !self->touch_armed_) return;
                if (self->state_.load() != State::Idle) return;
                self->StartRecording();
            });
        } else if (code == LV_EVENT_PRESSING) {
            if (!self->touch_armed_.load()) return;
            if (self->state_.load() != State::Rec) return;
            const int dy = self->touch_start_.y - p.y;  // 上滑为正
            const bool armed = self->cancel_armed_.load();
            if (!armed && dy >= kSlideCancelPx) {
                self->cancel_armed_.store(true);
                self->RefreshUI();
            } else if (armed && dy <= kSlideResumePx) {
                self->cancel_armed_.store(false);
                self->RefreshUI();
            }
        } else if (code == LV_EVENT_RELEASED || code == LV_EVENT_PRESS_LOST) {
            if (!self->touch_armed_.load()) return;
            self->touch_armed_.store(false);
            const bool armed = self->cancel_armed_.load();
            self->cancel_armed_.store(false);
            if (self->state_.load() != State::Rec) return;
            // StopRecording 会等待录音任务（最多 1s），必须离开 LVGL 任务上下文执行
            Application::GetInstance().Schedule([self, armed]() {
                if (!self->active_.load()) return;
                if (self->state_.load() != State::Rec) return;
                if (armed) {
                    self->CancelCurrent(true);
                } else {
                    self->StopRecording();
                }
            });
        }
    }

    // ---- 录音 ----
    // 关键状态事件（button_down/button_up）偶发被 BLE 缓冲拒绝时短重试几次，
    // 避免桌面端因为收不到松开事件一直卡在录音态。
    bool SendStateJsonRetry(const std::string& json, int attempts = 3, int delay_ms = 10) {
        for (int i = 0; i < attempts; ++i) {
            if (framework::BleVoice::get().sendStateJson(json)) {
                return true;
            }
            if (i + 1 < attempts) {
                vTaskDelay(pdMS_TO_TICKS(delay_ms));
            }
        }
        return false;
    }

    bool StartRecording() {
        if (state_.load() != State::Idle) return false;
        if (record_task_ != nullptr) {
            // 上一次取消后的收尾任务可能还没退出（正常 ≤ 几十 ms）
            for (int i = 0; i < 40 && record_task_ != nullptr; ++i) {
                vTaskDelay(pdMS_TO_TICKS(5));
            }
            if (record_task_ != nullptr) {
                ESP_LOGW(TAG, "record task still busy, ignore start");
                return false;
            }
        }
        if (!framework::BleVoice::get().isConnected()) {
            ESP_LOGW(TAG, "not connected to desktop, ignore start");
            return false;
        }

        record_stop_.store(false);
        record_cancelled_.store(false);
        seq_ = 0;
        ++session_id_;
        record_start_us_ = esp_timer_get_time();

        // 兼容 VoiceCube 原版桌面端：button_down 触发 ASR 会话
        char json[96];
        snprintf(json, sizeof(json),
                 "{\"event\":\"button_down\",\"button\":\"primary\",\"session_id\":%lu}",
                 (unsigned long)session_id_);
        if (!SendStateJsonRetry(json)) {
            ESP_LOGW(TAG, "send button_down failed");
            return false;
        }
        cancel_armed_.store(false);
        SetState(State::Rec);
        if (xTaskCreateWithCaps(RecordTaskEntry, "vc_record", 24576, this, 3, &record_task_,
                                MALLOC_CAP_SPIRAM) != pdPASS) {
            record_task_ = nullptr;
            ESP_LOGE(TAG, "record task create failed");
            framework::BleVoice::get().sendStateJson("{\"event\":\"cancel_session\"}");
            SetState(State::Idle);
            return false;
        }
        return true;
    }

    void StopRecording() {
        if (record_task_ == nullptr) return;
        record_stop_.store(true);
        for (int i = 0; i < 100 && record_task_ != nullptr; ++i) {
            vTaskDelay(pdMS_TO_TICKS(10));
        }
        if (record_task_ != nullptr) {
            // 不要 vTaskDelete 卡在 I2S/BLE 里的任务（会泄漏 codec/编码器句柄）。
            // 极端情况：标记取消并回待机，任务自行退出时会释放资源。
            ESP_LOGE(TAG, "record task did not exit in 1s");
            record_cancelled_.store(true);
            SendStateJsonRetry("{\"event\":\"cancel_session\"}");
            SetState(State::Idle);
            return;
        }
        // 兼容 VoiceCube 原版桌面端：button_up 触发流结束
        uint32_t duration_ms = (uint32_t)((esp_timer_get_time() - record_start_us_) / 1000);
        char json[128];
        snprintf(json, sizeof(json),
                 "{\"event\":\"button_up\",\"button\":\"primary\",\"duration_ms\":%lu,\"session_id\":%lu}",
                 (unsigned long)duration_ms, (unsigned long)session_id_);
        if (!SendStateJsonRetry(json)) {
            ESP_LOGW(TAG, "send button_up failed");
        }
        // 进入识别等待（桌面端 ui_state ready/error 回来再给最终反馈）
        SetState(State::Asr);
    }

    static void RecordTaskEntry(void* arg) {
        auto* self = static_cast<VoiceInputApp*>(arg);
        self->RecordLoop();
    }

    void RecordLoop() {
        auto* codec = Board::GetInstance().GetAudioCodec();

        // 重采样器 24k→16k
        esp_ae_rate_cvt_cfg_t cvt_cfg = {};
        cvt_cfg.src_rate = 24000;
        cvt_cfg.dest_rate = 16000;
        cvt_cfg.channel = 1;
        cvt_cfg.bits_per_sample = 16;
        cvt_cfg.complexity = 2;
        cvt_cfg.perf_type = ESP_AE_RATE_CVT_PERF_TYPE_SPEED;
        if (esp_ae_rate_cvt_open(&cvt_cfg, &rate_cvt_) != ESP_OK) {
            ESP_LOGE(TAG, "rate cvt open failed");
            record_task_ = nullptr;
            vTaskDelete(nullptr);
            return;
        }

        // Opus 编码器 16k/mono/60ms，DTX 关闭（ASR 会吞语音尾部）
        esp_opus_enc_config_t enc_cfg = {};
        enc_cfg.sample_rate = 16000;
        enc_cfg.channel = ESP_AUDIO_MONO;
        enc_cfg.bits_per_sample = 16;
        enc_cfg.bitrate = 28000;
        enc_cfg.frame_duration = ESP_OPUS_ENC_FRAME_DURATION_60_MS;
        enc_cfg.application_mode = ESP_OPUS_ENC_APPLICATION_AUDIO;
        enc_cfg.complexity = 3;
        enc_cfg.enable_fec = false;
        enc_cfg.enable_dtx = false;
        enc_cfg.enable_vbr = true;
        if (esp_opus_enc_open(&enc_cfg, sizeof(enc_cfg), &opus_enc_) != ESP_OK) {
            ESP_LOGE(TAG, "opus enc open failed");
            esp_ae_rate_cvt_close(rate_cvt_);
            rate_cvt_ = nullptr;
            record_task_ = nullptr;
            vTaskDelete(nullptr);
            return;
        }

        codec->EnableInput(true);
        ESP_LOGI(TAG, "recording start, session=%u", session_id_);

        int16_t frame_pcm[kFrameSamples];
        uint8_t opus_out[400];
        size_t frame_fill = 0;

        ESP_LOGI(TAG, "record loop started");
        uint32_t frame_count = 0;
        // 小块循环读（10ms/160 samples，与 AudioService 一致；大块读会阻塞在 I2S DMA）
        constexpr int kReadSamples = 160;
        std::vector<int16_t> read_buf(kReadSamples);
        std::vector<int16_t> chunk(kSrcChunkSamples);
        // 重采样输出缓冲预分配（循环里不再每 100ms 堆分配）
        uint32_t resample_max = 0;
        esp_ae_rate_cvt_get_max_out_sample_num(rate_cvt_, kSrcChunkSamples, &resample_max);
        if (resample_max == 0) resample_max = kDstChunkSamples;
        std::vector<int16_t> resampled(resample_max);
        size_t chunk_fill = 0;
        while (!record_stop_.load()) {
            if (!codec->InputData(read_buf)) {
                ESP_LOGW(TAG, "InputData failed");
                continue;
            }
            // 麦克风输入包络：驱动语音输入页的电平环。只做算术 + atomic，
            // 不调用界面接口；160 样本的乘加相对编码可忽略。
            {
                int64_t acc = 0;
                for (int16_t v : read_buf) acc += (int32_t)v * v;
                float rms = read_buf.empty()
                                ? 0.0f
                                : sqrtf((float)acc / (float)read_buf.size()) / 32768.0f;
                float env = sqrtf(rms) * 1.8f;
                if (env > 1.0f) env = 1.0f;
                stopwatch::InputEnvelope().store(env, std::memory_order_relaxed);
            }
            memcpy(&chunk[chunk_fill], read_buf.data(), kReadSamples * sizeof(int16_t));
            chunk_fill += kReadSamples;
            if (chunk_fill < kSrcChunkSamples) {
                continue;
            }
            chunk_fill = 0;

            // 重采样 → 16k
            uint32_t out_samples = resample_max;
            if (esp_ae_rate_cvt_process(rate_cvt_, chunk.data(), kSrcChunkSamples, resampled.data(),
                                        &out_samples) != ESP_OK) {
                ESP_LOGW(TAG, "rate cvt failed");
                continue;
            }

            // 攒满 960 samples（60ms）编码一帧
            size_t i = 0;
            while (i < out_samples && !record_stop_.load()) {
                size_t need = kFrameSamples - frame_fill;
                size_t take = (out_samples - i < need) ? (out_samples - i) : need;
                memcpy(&frame_pcm[frame_fill], &resampled[i], take * sizeof(int16_t));
                frame_fill += take;
                i += take;
                if (frame_fill == kFrameSamples) {
                    if (record_cancelled_.load()) {
                        frame_fill = 0;
                        continue;
                    }
                    esp_audio_enc_in_frame_t enc_in = {};
                    enc_in.buffer = reinterpret_cast<uint8_t*>(frame_pcm);
                    enc_in.len = kFrameSamples * sizeof(int16_t);
                    esp_audio_enc_out_frame_t enc_out = {};
                    enc_out.buffer = opus_out;
                    enc_out.len = sizeof(opus_out);
                    if (esp_opus_enc_process(opus_enc_, &enc_in, &enc_out) == ESP_OK && enc_out.encoded_bytes > 0) {
                        if (!record_cancelled_.load()) {
                            uint8_t flags = (seq_ == 0) ? kFlagStart : 0;
                            bool sent = framework::BleVoice::get().sendAudioFrame(
                                opus_out, enc_out.encoded_bytes, session_id_, seq_, flags);
                            if (++frame_count % 30 == 0) {
                                ESP_LOGI(TAG, "sent frame seq=%u len=%u ok=%d", seq_,
                                         (unsigned)enc_out.encoded_bytes, (int)sent);
                            }
                            ++seq_;
                        }
                    }
                    frame_fill = 0;
                }
            }
        }

        // 结束帧（取消的会话不发结束帧，避免与 cancel_session 竞态触发识别）
        if (seq_ > 0 && !record_cancelled_.load()) {
            bool end_sent = false;
            for (int attempt = 0; attempt < 3 && !end_sent; ++attempt) {
                end_sent = framework::BleVoice::get().sendAudioFrame(
                    nullptr, 0, session_id_, seq_, kFlagEnd);
                if (!end_sent && attempt + 1 < 3) {
                    vTaskDelay(pdMS_TO_TICKS(10));
                }
            }
            if (!end_sent) {
                ESP_LOGW(TAG, "send end frame failed, session=%u seq=%u", session_id_, seq_);
            }
            ESP_LOGI(TAG, "recording done, session=%u frames=%u", session_id_, seq_);
        }

        codec->EnableInput(false);
        esp_opus_enc_close(opus_enc_);
        opus_enc_ = nullptr;
        esp_ae_rate_cvt_close(rate_cvt_);
        rate_cvt_ = nullptr;
        record_task_ = nullptr;
        vTaskDelete(nullptr);
    }

    // ---- BLE 下行（NimBLE 任务上下文）----
    void OnControl(const std::string& json) {
        cJSON* root = cJSON_Parse(json.c_str());
        if (root == nullptr) return;
        const cJSON* ev = cJSON_GetObjectItem(root, "event");
        if (cJSON_IsString(ev) && ev->valuestring != nullptr) {
            std::string event = ev->valuestring;
            std::string st;
            const cJSON* state_item = cJSON_GetObjectItem(root, "state");
            if (cJSON_IsString(state_item) && state_item->valuestring != nullptr) {
                st = state_item->valuestring;
            }
            if (event == "ui_state") {
                Application::GetInstance().Schedule([this, st]() { OnUiState(st); });
            } else if (event == "cancel_session") {
                // 桌面端发起取消（桌面悬浮球「清除」）：本地回到待机，不再回发 cancel
                Application::GetInstance().Schedule([this]() {
                    if (active_.load() && state_.load() != State::Idle) {
                        CancelCurrent(false);
                    }
                });
            }
        }
        cJSON_Delete(root);
    }

    // 桌面端结果状态（主任务上下文）：只接受识别中的会话
    void OnUiState(const std::string& st) {
        if (!active_.load()) return;
        if (state_.load() != State::Asr) return;
        if (st == "ready") {
            SetState(State::Done);
        } else if (st == "error") {
            SetState(State::Error);
        } else if (st == "pending_confirmation") {
            // 成稿/复制进行中：保持 Recognizing...（已有看门狗与桌面端超时兜底）
        }
    }
};

#endif // _VOICE_INPUT_H_
