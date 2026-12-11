#ifndef _APPLICATION_H_
#define _APPLICATION_H_

#include <freertos/FreeRTOS.h>
#include <freertos/event_groups.h>
#include <freertos/task.h>
#include <esp_timer.h>

#include <string>
#include <mutex>
#include <deque>
#include <memory>
#include <functional>
#include <atomic>

#include "protocol.h"
#include "ota.h"
#include "audio_service.h"
#include "device_state.h"
#include "device_state_machine.h"

// Main event bits
#define MAIN_EVENT_SCHEDULE             (1 << 0)
#define MAIN_EVENT_SEND_AUDIO           (1 << 1)
#define MAIN_EVENT_WAKE_WORD_DETECTED   (1 << 2)
#define MAIN_EVENT_VAD_CHANGE           (1 << 3)
#define MAIN_EVENT_ERROR                (1 << 4)
#define MAIN_EVENT_ACTIVATION_DONE      (1 << 5)
#define MAIN_EVENT_CLOCK_TICK           (1 << 6)
#define MAIN_EVENT_NETWORK_CONNECTED    (1 << 7)
#define MAIN_EVENT_NETWORK_DISCONNECTED (1 << 8)
#define MAIN_EVENT_TOGGLE_CHAT          (1 << 9)
#define MAIN_EVENT_START_LISTENING      (1 << 10)
#define MAIN_EVENT_STOP_LISTENING       (1 << 11)
#define MAIN_EVENT_STATE_CHANGED        (1 << 12)


enum AecMode {
    kAecOff,
    kAecOnDeviceSide,
    kAecOnServerSide,
};

class Application {
public:
    static Application& GetInstance() {
        static Application instance;
        return instance;
    }
    // Delete copy constructor and assignment operator
    Application(const Application&) = delete;
    Application& operator=(const Application&) = delete;

    /**
     * Initialize the application
     * This sets up display, audio, network callbacks, etc.
     * Network connection starts asynchronously.
     */
    void Initialize();

    /**
     * Run the main event loop
     * This function runs in the main task and never returns.
     * It handles all events including network, state changes, and user interactions.
     */
    void Run();

    DeviceState GetDeviceState() const { return state_machine_.GetState(); }
    bool IsVoiceDetected() const { return audio_service_.IsVoiceDetected(); }

    /**
     * 状态机（供组件注册状态变化回调，例如看板卡片在用户再次开口时收起）
     */
    DeviceStateMachine& GetStateMachine() { return state_machine_; }

    // 本轮是否有用户语音（收到过 stt）。用于区分"正常对话的回答"和"主动推送"：
    // 正常对话前一定先来 stt；主动推送（/mcp/device/speak）没有。
    bool user_spoke_for_turn_ = false;
    
    /**
     * Request state transition
     * Returns true if transition was successful
     */
    bool SetDeviceState(DeviceState state);

    /**
     * Schedule a callback to be executed in the main task
     */
    void Schedule(std::function<void()>&& callback);

    /**
     * Alert with status, message, emotion and optional sound
     */
    void Alert(const char* status, const char* message, const char* emotion = "", const std::string_view& sound = "");
    void DismissAlert();

    void AbortSpeaking(AbortReason reason);

    /**
     * Toggle chat state (event-based, thread-safe)
     * Sends MAIN_EVENT_TOGGLE_CHAT to be handled in Run()
     */
    void ToggleChatState();

    /**
     * Start listening (event-based, thread-safe)
     * Sends MAIN_EVENT_START_LISTENING to be handled in Run()
     * 默认使用手动结束模式，保持既有语义。
     */
    void StartListening();

    /**
     * 以指定聆听模式开始聆听（event-based, thread-safe）。
     * kListeningModeAutoStop：服务端静音自动结束，仍可手动 StopListening()；
     * kListeningModeManualStop：仅手动结束；kListeningModeRealtime：AEC 实时模式。
     */
    void StartListening(ListeningMode mode);

    /**
     * 以默认自动结束模式开始聆听（AEC 关闭 = AutoStop，开启 = Realtime）。
     * 供“我要说了”按键使用：不按结束键时由 VAD 自动结束。
     */
    void StartListeningAuto();

    /**
     * Stop listening (event-based, thread-safe)
     * Sends MAIN_EVENT_STOP_LISTENING to be handled in Run()
     */
    void StopListening();

    void Reboot();
    void WakeWordInvoke(const std::string& wake_word);
    // 在对话中插入一条用户文本消息，不打断/不重新唤醒。Idle 状态下回退到 WakeWordInvoke
    void SendUserText(const std::string& text);
    bool UpgradeFirmware(const std::string& url, const std::string& version = "");
    bool CanEnterSleepMode();
    void SendMcpMessage(const std::string& payload);
    void RegisterMcpBroadcastCallback(std::function<void(const std::string&)> callback);
    void SetAecMode(AecMode mode);
    AecMode GetAecMode() const { return aec_mode_; }
    void PlaySound(const std::string_view& sound);
    AudioService& GetAudioService() { return audio_service_; }

    /**
     * 语音输入模式（VoiceCube）：麦克风归桌面端 ASR。
     *
     * 该模式下小智链路「只收不发」——连接保持（服务端推送 / MCP 调用照常下行），
     * 但麦克风音频绝不上行、也不触发小智对话（Listening 态被禁止进入）。
     */
    void SetVoiceInputMode(bool active);
    bool IsVoiceInputMode() const { return voice_input_mode_.load(); }

    // 常在线 / 充电不降亮 开关（写 NVS "watch_net"，键名 ≤15 字符）
    bool IsAlwaysOnline() const { return net_always_online_; }
    void SetAlwaysOnline(bool on);
    bool IsAwakeOnCharge() const { return net_awake_on_chg_; }
    void SetAwakeOnCharge(bool on);

    /**
     * Reset idle timer (called on touch/button/voice activity)
     */
    void ResetIdleTimer();
    
    /**
     * Reset protocol resources (thread-safe)
     * Can be called from any task to release resources allocated after network connected
     * This includes closing audio channel, resetting protocol and ota objects
     */
    void ResetProtocol();

private:
    Application();
    ~Application();

    std::mutex mutex_;
    std::deque<std::function<void()>> main_tasks_;
    std::unique_ptr<Protocol> protocol_;
    EventGroupHandle_t event_group_ = nullptr;
    esp_timer_handle_t clock_timer_handle_ = nullptr;
    DeviceStateMachine state_machine_;
    ListeningMode listening_mode_ = kListeningModeAutoStop;
    // 下一次 MAIN_EVENT_START_LISTENING 使用的模式（按键回调写入，主任务读取）
    ListeningMode requested_listening_mode_ = kListeningModeManualStop;
    AecMode aec_mode_ = kAecOff;
    std::string last_error_message_;
    AudioService audio_service_;
    std::unique_ptr<Ota> ota_;

    std::function<void(const std::string&)> mcp_broadcast_callback_;

    bool has_server_time_ = false;
    bool aborted_ = false;
    std::atomic<bool> tts_start_pending_{false};  // tts start 与音频帧的竞态放行窗口（A2）
    std::atomic<bool> voice_input_mode_{false};  // 语音输入模式：小智链路只收不发
    uint32_t dropped_audio_packets_ = 0;  // 语音输入模式丢弃的上行音频包计数（诊断用）
    bool assets_version_checked_ = false;
    bool play_popup_on_listening_ = false;  // Flag to play popup sound after state changes to listening
    int clock_ticks_ = 0;
    int64_t listening_start_time_ = 0;  // 聆听超时计时起点(微秒), 0=未计时
    TaskHandle_t activation_task_handle_ = nullptr;

    // 空闲自动降亮度
    std::atomic<int> idle_ticks_{0};
    std::atomic<bool> dimmed_{false};

    // 常在线 / 充电不降亮（NVS 命名空间 "watch_net"）
    // 注意：NVS 键名硬上限 15 字符，别用长名字（超长写入会 ESP_ERROR_CHECK abort）
    bool net_always_online_ = true;   // always_online : 开机自动建链 + 30s 看门狗
    bool net_awake_on_chg_  = true;   // awake_on_chg  : 充电时不降亮度
    bool net_low_pwr_batt_  = true;   // low_pwr_batt  : 电池时允许 WiFi 无省电
    int  net_dim_after_s_   = 30;     // dim_after_s   : 电池下多少秒无操作降亮度
    bool last_charging_     = false;


    // Event handlers
    void HandleStateChangedEvent();
    void HandleToggleChatEvent();
    void HandleStartListeningEvent();
    void HandleStopListeningEvent();
    void HandleNetworkConnectedEvent();
    void HandleNetworkDisconnectedEvent();
    void HandleActivationDoneEvent();
    void HandleWakeWordDetectedEvent();
    void ContinueOpenAudioChannel(ListeningMode mode);
    // 常在线：只把音频通道建立起来并回到 Idle（不进入聆听），失败下次看门狗再试
    void EnsureAlwaysOnline();
    void ContinueWakeWordInvoke(const std::string& wake_word);

    // Activation task (runs in background)
    void ActivationTask();

    // Helper methods
    void CheckAssetsVersion();
    void CheckNewVersion();
    void InitializeProtocol();
    void ShowActivationCode(const std::string& code, const std::string& message);
    void SetListeningMode(ListeningMode mode);
    ListeningMode GetDefaultListeningMode() const;
    
    // State change handler called by state machine
    void OnStateChanged(DeviceState old_state, DeviceState new_state);
};


class TaskPriorityReset {
public:
    TaskPriorityReset(BaseType_t priority) {
        original_priority_ = uxTaskPriorityGet(NULL);
        vTaskPrioritySet(NULL, priority);
    }
    ~TaskPriorityReset() {
        vTaskPrioritySet(NULL, original_priority_);
    }

private:
    BaseType_t original_priority_;
};

#endif // _APPLICATION_H_
