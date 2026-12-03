#include "wifi_board.h"
#include "backlight.h"
#include "display/lcd_display.h"
#include "esp_lcd_co5300.h"
#include "potato_face.h"
#include "launcher.h"
#include "voice_input.h"
#include "watch_face.h"
#include "setup.h"
#include "cst820.h"
#include "codecs/es8311_audio_codec.h"
#include "application.h"
#include "button.h"
#include "M5IOE1.h"
#include "M5PM1.h"
#include "config.h"
#include "settings.h"
#include "assets/lang_config.h"
#include "protocols/protocol.h"
#include <esp_log.h>
#include <esp_timer.h>
#include <driver/i2c_master.h>
#include <driver/spi_master.h>
#include <wifi_manager.h>
#include <lvgl.h>
#include <mutex>
#include <freertos/FreeRTOS.h>
#include <freertos/task.h>

#define TAG "M5StackStopwatch"
#define LCD_OPCODE_WRITE_CMD (0x02ULL)

// 组合键（A+B 同时按住）返回主页面：两键按下间隔窗口与触发后屏蔽窗口
#define COMBO_WINDOW_US    (500 * 1000)
#define COMBO_SUPPRESS_US  (1000 * 1000)

// CO5300 AMOLED: initialize at full brightness, then restore the saved setting.
static const co5300_lcd_init_cmd_t vendor_specific_init[] = {
    // {cmd, { data }, data_size, delay_ms}
    {0xFE, (uint8_t []){0x00}, 0, 0},
    {0xC4, (uint8_t []){0x80}, 1, 0},
    {0x3A, (uint8_t []){0x55}, 0, 10}, // RGB565
    {0x35, (uint8_t []){0x00}, 0, 10},
    {0x53, (uint8_t []){0x20}, 1, 10},
    {0x51, (uint8_t []){0xFF}, 1, 10},
    {0x63, (uint8_t []){0xFF}, 1, 10},
    {0x2A, (uint8_t []){0x00, 0x00, 0x01, 0xD1}, 4, 0}, // Column address: 0-465
    {0x2B, (uint8_t []){0x00, 0x00, 0x01, 0xD1}, 4, 0}, // Row address: 0-465
    {0x11, (uint8_t []){0x00}, 0, 120}, // Exit sleep
};

class StopwatchBacklight : public Backlight {
public:
    StopwatchBacklight(esp_lcd_panel_io_handle_t panel_io, Display* display)
        : panel_io_(panel_io), display_(display) {}

protected:
    void SetBrightnessImpl(uint8_t brightness) override {
        DisplayLockGuard lock(display_);
        uint8_t data[] = {static_cast<uint8_t>((255 * brightness) / 100)};
        int lcd_cmd = 0x51;
        lcd_cmd &= 0xff;
        lcd_cmd <<= 8;
        lcd_cmd |= LCD_OPCODE_WRITE_CMD << 24;

        esp_err_t err = esp_lcd_panel_io_tx_param(panel_io_, lcd_cmd, data, sizeof(data));
        if (err != ESP_OK) {
            ESP_LOGE(TAG, "Failed to set display brightness: %s", esp_err_to_name(err));
        }
    }

private:
    esp_lcd_panel_io_handle_t panel_io_;
    Display* display_;
};

class M5StackStopwatchBoard : public WifiBoard {
private:
    i2c_master_bus_handle_t i2c_bus_;
    M5PM1 pmic_;
    M5IOE1 ioe_;
    Button button1_;
    Button button2_;
    PotatoFaceDisplay* display_;
    StopwatchBacklight* backlight_;
    esp_lcd_panel_io_handle_t panel_io_ = nullptr;
    esp_lcd_panel_handle_t    panel_     = nullptr;
    bool rotation_180_ = false;   // 挂绳模式：整屏 180° 反转（NVS "display"/"rot180"）
    LauncherScreen launcher_;
    VoiceInputApp voice_input_;
    WatchFaceApp watch_face_;
    SetupApp setup_;
    Cst820 touch_;
    // 触摸消抖：连续命中 N 帧才认按下（LVGL indev 约 33ms 拉一次，2 帧 ≈ 66ms，真点击无感）
    static constexpr uint8_t kTouchConfirmFrames = 2;
    uint8_t touch_streak_ = 0;   // 连续命中帧数，松手即清零
    // 组合键（A+B）检测状态
    int64_t btn1_down_us_ = 0;
    int64_t btn2_down_us_ = 0;
    int64_t last_combo_us_ = -1000000000LL;
    // ---- 震动马达（IO9 → IOE PWM 通道 0）----
    TaskHandle_t vib_task_     = nullptr;
    std::mutex   vib_mutex_;
    bool         vib_on_       = false;
    uint8_t      vib_strength_ = 0;
    TickType_t   vib_end_tick_ = 0;

    // DeviceState → HUD 状态（HUD 状态指示，不依赖文字）
    static stopwatch_hud::HudState ToHudState(DeviceState s) {
        switch (s) {
            case kDeviceStateListening:
                return stopwatch_hud::HudState::Listening;
            case kDeviceStateSpeaking:
                return stopwatch_hud::HudState::Speaking;
            case kDeviceStateConnecting:
            case kDeviceStateStarting:
            case kDeviceStateWifiConfiguring:
            case kDeviceStateUpgrading:
            case kDeviceStateActivating:
                return stopwatch_hud::HudState::Connecting;
            case kDeviceStateFatalError:
                return stopwatch_hud::HudState::Error;
            default:
                return stopwatch_hud::HudState::Idle;
        }
    }

    // LVGL 触摸输入读取回调
    static void TouchReadCb(lv_indev_t* indev, lv_indev_data_t* data) {
        auto* self = static_cast<M5StackStopwatchBoard*>(lv_indev_get_driver_data(indev));
        if (self->touch_.read() && self->touch_.getFingerNum() > 0) {
            // 单帧命中只计数、不上报：CST820 没有阈值配置，衣服/手腕擦一下也会吐 finger>0，
            // 直接上报就等于一次真实点击（会误点进启动器/误切功能）。连续 N 帧才认。
            if (self->touch_streak_ < 255) {
                self->touch_streak_++;
            }
            if (self->touch_streak_ < kTouchConfirmFrames) {
                data->state = LV_INDEV_STATE_REL;
                return;
            }
            data->state = LV_INDEV_STATE_PR;
            int x = self->touch_.getX();
            int y = self->touch_.getY();
            if (self->rotation_180_) {
                // 面板 180° 镜像后，触摸原始坐标仍是"未镜像"的，这里手动翻回来
                x = DISPLAY_WIDTH  - 1 - x;
                y = DISPLAY_HEIGHT - 1 - y;
            }
            data->point.x = x < 0 ? 0 : (x > DISPLAY_WIDTH  - 1 ? DISPLAY_WIDTH  - 1 : x);
            data->point.y = y < 0 ? 0 : (y > DISPLAY_HEIGHT - 1 ? DISPLAY_HEIGHT - 1 : y);
            // 触摸活动 → 重置空闲计时
            Application::GetInstance().ResetIdleTimer();
            // 触摸 = 下一次交互：收起看板卡片。
            // 本回调在 LVGL 任务上下文且已持显示锁，直接调 SetPreviewImage 会死锁 → 转发到主任务
            if (self->display_ != nullptr && self->display_->CardMode()) {
                Application::GetInstance().Schedule([self]() {
                    if (self->display_ != nullptr && self->display_->CardMode()) {
                        self->display_->SetPreviewImage(nullptr);
                    }
                });
            }
        } else {
            self->touch_streak_ = 0;
            data->state = LV_INDEV_STATE_REL;
        }
    }

    void InitializeTouch() {
        // CST820B 触摸复位（经 IO 扩展器）
        ioe_.pinMode(IOE_PIN_TOUCH_RST, OUTPUT);
        ioe_.setDriveMode(IOE_PIN_TOUCH_RST, M5IOE1_DRIVE_PUSHPULL);
        ioe_.digitalWrite(IOE_PIN_TOUCH_RST, LOW);
        vTaskDelay(pdMS_TO_TICKS(10));
        ioe_.digitalWrite(IOE_PIN_TOUCH_RST, HIGH);
        vTaskDelay(pdMS_TO_TICKS(50));

        if (!touch_.begin(i2c_bus_, 0x15)) {
            ESP_LOGE(TAG, "CST820 touch init failed");
            return;
        }

        // 注册 LVGL 触摸输入设备（lv_init 已在 InitializeDisplay 中执行）
        lv_indev_t* indev = lv_indev_create();
        lv_indev_set_type(indev, LV_INDEV_TYPE_POINTER);
        lv_indev_set_driver_data(indev, this);
        lv_indev_set_read_cb(indev, &M5StackStopwatchBoard::TouchReadCb);
        ESP_LOGI(TAG, "Touch initialized (CST820)");
    }

    void InitializeI2c() {
        i2c_master_bus_config_t i2c_bus_cfg = {
            .i2c_port = I2C_NUM_0,
            .sda_io_num = AUDIO_CODEC_I2C_SDA_PIN,
            .scl_io_num = AUDIO_CODEC_I2C_SCL_PIN,
            .clk_source = I2C_CLK_SRC_DEFAULT,
            .glitch_ignore_cnt = 7,
            .intr_priority = 0,
            .trans_queue_depth = 0,
            .flags = {.enable_internal_pullup = 1},
        };
        ESP_ERROR_CHECK(i2c_new_master_bus(&i2c_bus_cfg, &i2c_bus_));

        if (ioe_.begin(i2c_bus_, M5IOE1_I2C_ADDR, M5IOE1_I2C_FREQ_100K, M5IOE1_INT_MODE_POLLING) != M5IOE1_OK) {
            ESP_LOGE(TAG, "M5IOE1 begin failed");
            return;
        }

        if (pmic_.begin(i2c_bus_, M5PM1_DEFAULT_ADDR, M5PM1_I2C_FREQ_100K) != M5PM1_OK) {
            ESP_LOGE(TAG, "M5PM1 begin failed");
            return;
        }

        pmic_.setChargeEnable(true);
        pmic_.setBoostEnable(true);
        pmic_.pinMode(PMIC_PIN_CHARGE_STATE, INPUT);
        pmic_.pinMode(PMIC_PIN_CHARGE_PROG, OUTPUT);
        pmic_.digitalWrite(PMIC_PIN_CHARGE_PROG, LOW); // Set charge current to 425mA

        ioe_.pinMode(IOE_PIN_LCD_POWER, OUTPUT);
        ioe_.setDriveMode(IOE_PIN_LCD_POWER, M5IOE1_DRIVE_PUSHPULL);
        ioe_.digitalWrite(IOE_PIN_LCD_POWER, HIGH);

        ioe_.pinMode(IOE_PIN_LCD_RST, OUTPUT);
        ioe_.setDriveMode(IOE_PIN_LCD_RST, M5IOE1_DRIVE_PUSHPULL);
        ioe_.digitalWrite(IOE_PIN_LCD_RST, HIGH);

        ioe_.pinMode(IOE_PIN_CODEC_POWER, OUTPUT);
        ioe_.setDriveMode(IOE_PIN_CODEC_POWER, M5IOE1_DRIVE_PUSHPULL);
        ioe_.digitalWrite(IOE_PIN_CODEC_POWER, HIGH);

        ioe_.pinMode(IOE_PIN_PA_EN, OUTPUT);
        ioe_.setDriveMode(IOE_PIN_PA_EN, M5IOE1_DRIVE_PUSHPULL);
        ioe_.digitalWrite(IOE_PIN_PA_EN, HIGH);

        ioe_.pinMode(IOE_PIN_MOTOR, OUTPUT);
        ioe_.setDriveMode(IOE_PIN_MOTOR, M5IOE1_DRIVE_PUSHPULL);
        ioe_.digitalWrite(IOE_PIN_MOTOR, LOW);

        // 马达 PWM：频率 4 个通道共用，5000Hz 避开可闻啸叫
        ioe_.setPwmFrequency(5000);
        ioe_.setPwmDuty(IOE_PIN_MOTOR_PWM_CH, 0, false, true);
        xTaskCreate(&M5StackStopwatchBoard::VibTaskEntry, "vib", 3072, this, 4, &vib_task_);

        vTaskDelay(pdMS_TO_TICKS(100));
    }

    void InitializeSpi() {
        spi_bus_config_t buscfg = {};
        buscfg.sclk_io_num = DISPLAY_QSPI_SCK;
        buscfg.data0_io_num = DISPLAY_QSPI_D0;
        buscfg.data1_io_num = DISPLAY_QSPI_D1;
        buscfg.data2_io_num = DISPLAY_QSPI_D2;
        buscfg.data3_io_num = DISPLAY_QSPI_D3;
        buscfg.max_transfer_sz = DISPLAY_WIDTH * DISPLAY_HEIGHT * sizeof(uint16_t);
        buscfg.flags = SPICOMMON_BUSFLAG_QUAD;
        ESP_ERROR_CHECK(spi_bus_initialize(DISPLAY_QSPI_HOST, &buscfg, SPI_DMA_CH_AUTO));
    }

    void InitializeDisplay() {
        ioe_.digitalWrite(IOE_PIN_LCD_RST, LOW);
        vTaskDelay(pdMS_TO_TICKS(10));
        ioe_.digitalWrite(IOE_PIN_LCD_RST, HIGH);
        vTaskDelay(pdMS_TO_TICKS(120));

        esp_lcd_panel_io_spi_config_t io_config = {};
        io_config.cs_gpio_num = DISPLAY_QSPI_CS;
        io_config.dc_gpio_num = GPIO_NUM_NC;
        io_config.spi_mode = 0;
        io_config.pclk_hz = 40 * 1000 * 1000;
        io_config.trans_queue_depth = 10;
        io_config.lcd_cmd_bits = 32;
        io_config.lcd_param_bits = 8;
        io_config.flags.quad_mode = true;
        ESP_ERROR_CHECK(esp_lcd_new_panel_io_spi(DISPLAY_QSPI_HOST, &io_config, &panel_io_));

        co5300_vendor_config_t vendor_config = {
            .init_cmds = &vendor_specific_init[0],
            .init_cmds_size = sizeof(vendor_specific_init) / sizeof(co5300_lcd_init_cmd_t),
            .flags = {.use_qspi_interface = 1},
        };

        esp_lcd_panel_dev_config_t panel_config = {};
        panel_config.reset_gpio_num = GPIO_NUM_NC;
        panel_config.rgb_ele_order = LCD_RGB_ELEMENT_ORDER_RGB;
        panel_config.bits_per_pixel = 16;
        panel_config.vendor_config = &vendor_config;
        ESP_ERROR_CHECK(esp_lcd_new_panel_co5300(panel_io_, &panel_config, &panel_));

        esp_lcd_panel_set_gap(panel_, 0x06, 0);
        esp_lcd_panel_reset(panel_);
        esp_lcd_panel_init(panel_);
        esp_lcd_panel_invert_color(panel_, false);
        esp_lcd_panel_mirror(panel_, DISPLAY_MIRROR_X, DISPLAY_MIRROR_Y);
        esp_lcd_panel_disp_on_off(panel_, true);

        display_ = new PotatoFaceDisplay(panel_io_, panel_, DISPLAY_WIDTH, DISPLAY_HEIGHT,
                                       DISPLAY_OFFSET_X, DISPLAY_OFFSET_Y, DISPLAY_MIRROR_X,
                                       DISPLAY_MIRROR_Y, DISPLAY_SWAP_XY);
        backlight_ = new StopwatchBacklight(panel_io_, display_);
        backlight_->RestoreBrightness();

        // 读取上次的屏幕方向并应用。必须放在 display_ 创建之后：
        // esp_lvgl_port 在 lvgl_port_add_disp()（rotation=0）里会再调一次
        // esp_lcd_panel_mirror(false,false)，放前面会被刷回正向。
        {
            Settings display_settings("display", false);
            rotation_180_ = display_settings.GetBool("rot180", false);
            if (rotation_180_) {
                ApplyRotationHardware(true, false);   // 只改硬件，界面由随后的 SetupUI 正常绘制
            }
        }
    }

    // 只动硬件层：MADCTL 的 MX|MY（180°）+ 上下 gap 补偿。
    // 依赖 esp_lcd_co5300 >= 2.1.0 才支持 mirror_y（本机已装 2.1.0）。
    void ApplyRotationHardware(bool on, bool refresh_lvgl) {
        esp_lcd_panel_mirror(panel_, on, on);
        // 镜像后水平边距的不对称会翻边，x_gap 要跟着改（正向 6 → 反转 8）
        esp_lcd_panel_set_gap(panel_, on ? DISPLAY_ROT180_X_GAP : 0x06,
                              on ? DISPLAY_ROT180_Y_GAP : 0);

        if (!refresh_lvgl) {
            return;   // 开机路径：界面还没建（SetupUI 尚未执行），不需要也不能碰 LVGL
        }

        // 硬件镜像不会自动触发重绘：整屏作废，让 LVGL 全量重画一遍。
        // 调用方必须已持有 DisplayLockGuard（与 LVGL 任务并发会卡死在 lv_inv_area）。
        lv_obj_invalidate(lv_screen_active());
        lv_obj_invalidate(lv_layer_top());
        lv_obj_invalidate(lv_layer_sys());
        lv_refr_now(nullptr);
    }

    // A+B 同时按住 → 返回主页面
    void MaybeTriggerCombo() {
        if (btn1_down_us_ == 0 || btn2_down_us_ == 0) return;
        if (llabs(btn1_down_us_ - btn2_down_us_) > COMBO_WINDOW_US) return;
        if (esp_timer_get_time() - last_combo_us_ < COMBO_SUPPRESS_US) return;
        last_combo_us_ = esp_timer_get_time();
        HandleGoHome();
    }

    // 收起看板卡片（锁由 SetPreviewImage 自己取；勿在已持显示锁的上下文调用）
    void DismissCard() {
        if (display_ != nullptr && display_->CardMode()) {
            display_->SetPreviewImage(nullptr);
        }
    }

    void HandleGoHome() {
        auto& app = Application::GetInstance();
        DismissCard();
        // 语音输入/表盘模式：退出
        if (voice_input_.IsActive()) {
            voice_input_.Exit();
        }
        if (watch_face_.IsActive()) {
            watch_face_.Exit();
        }
        if (setup_.IsActive()) {
            setup_.Exit();
        }
        // 结束当前对话（若有）
        auto state = app.GetDeviceState();
        if (state == kDeviceStateListening) {
            app.StopListening();
        } else if (state == kDeviceStateSpeaking) {
            app.AbortSpeaking(kAbortReasonNone);
            app.SetDeviceState(kDeviceStateIdle);
        } else if (state == kDeviceStateConnecting) {
            app.SetDeviceState(kDeviceStateIdle);
        }
        // 显示主页面
        ShowLauncher(true);
        // 主页面期间关唤醒词（Idle 时）
        if (app.GetDeviceState() == kDeviceStateIdle) {
            app.GetAudioService().EnableWakeWordDetection(false);
        }
    }

    // ---------------- 震动马达 ----------------
    static uint8_t DutyFromStrength(uint8_t strength) {
        if (strength == 0) return 0;
        if (strength > 100) strength = 100;
        return 25 + (static_cast<uint32_t>(strength) * 75) / 100;  // 25%~100%，太低起转不了
    }

    static void VibTaskEntry(void* arg) {
        static_cast<M5StackStopwatchBoard*>(arg)->VibTask();
    }

    // 独立任务里操作 IOE：避免在 LVGL / Application 主任务上下文里做 I2C 阻塞
    void VibTask() {
        uint8_t current = 0;
        ioe_.setPwmDuty(IOE_PIN_MOTOR_PWM_CH, 0, false, true);
        while (true) {
            TickType_t now  = xTaskGetTickCount();
            TickType_t wait = portMAX_DELAY;
            bool on         = false;
            uint8_t target  = 0;
            {
                std::lock_guard<std::mutex> lock(vib_mutex_);
                if (vib_on_) {
                    if (now < vib_end_tick_) {
                        wait   = vib_end_tick_ - now;
                        on     = true;
                        target = vib_strength_;
                    } else {
                        vib_on_ = false;
                    }
                }
            }
            if (on) {
                if (current != target) {
                    ioe_.setPwmDuty(IOE_PIN_MOTOR_PWM_CH, DutyFromStrength(target), false, true);
                    current = target;
                }
            } else if (current != 0) {
                ioe_.setPwmDuty(IOE_PIN_MOTOR_PWM_CH, 0, false, true);
                current = 0;
                wait    = portMAX_DELAY;
            }
            ulTaskNotifyTake(pdTRUE, wait);
        }
    }

    void InitializeButtons() {
        // 主页面图标点击（触摸）→ 进入对应 app
        // 回调在 LVGL 任务上下文触发，经 Schedule 转发到主任务执行
        launcher_.SetOnAppClicked([this](int app_id) {
            Application::GetInstance().Schedule([this, app_id]() {
                auto& app = Application::GetInstance();
                if (app_id == LauncherScreen::kAppVoiceInput) {
                    // 语音输入模式
                    ShowLauncher(false);
                    voice_input_.Enter();
                    return;
                }
                if (app_id == LauncherScreen::kAppWatchFace) {
                    // 表盘模式
                    ShowLauncher(false);
                    watch_face_.Enter();
                    return;
                }
                if (app_id == LauncherScreen::kAppSetup) {
                    // 设置模式
                    ShowLauncher(false);
                    setup_.Enter();
                    return;
                }
                // AI 对话
                ShowLauncher(false);
                if (app.GetDeviceState() == kDeviceStateIdle) {
                    app.GetAudioService().EnableWakeWordDetection(true);
                }
                app.ToggleChatState();
            });
        });

        // 组合键检测：记录两键按下时刻，双键同时按下触发返回主页面
        button1_.OnPressDown([this]() {
            // 按键活动 → 重置空闲计时
            Application::GetInstance().ResetIdleTimer();
            DismissCard();
            // 先记录时间戳并检测 A+B 组合键（语音模式下也可返回主页面）
            btn1_down_us_ = esp_timer_get_time();
            MaybeTriggerCombo();
            if (watch_face_.IsActive()) {
                // 表盘模式：A 键 = 上一个表盘
                watch_face_.PrevTheme();
                return;
            }
            if (voice_input_.IsActive()) {
                // 语音输入模式：按住说话（组合键触发返回后 active 已为 false，此处安全返回）
                voice_input_.OnRecordButtonDown();
            }
        });
        button2_.OnPressDown([this]() {
            btn2_down_us_ = esp_timer_get_time();
            // 按键活动 → 重置空闲计时
            Application::GetInstance().ResetIdleTimer();
            DismissCard();
            MaybeTriggerCombo();
        });
        button1_.OnPressUp([this]() {
            btn1_down_us_ = 0;
            if (voice_input_.IsActive()) {
                voice_input_.OnRecordButtonUp();
            }
        });
        button2_.OnPressUp([this]() { btn2_down_us_ = 0; });

        // Button1: 语音/表盘模式屏蔽单击；主页面时进入对话；否则 wake / toggle conversation
        button1_.OnClick([this]() {
            if (voice_input_.IsActive() || watch_face_.IsActive() || setup_.IsActive()) return; // 语音输入/表盘/设置模式
            if (esp_timer_get_time() - last_combo_us_ < COMBO_SUPPRESS_US) return; // 组合键释放屏蔽
            if (esp_timer_get_time() - last_combo_us_ < COMBO_SUPPRESS_US) return; // 组合键释放屏蔽
            auto& app = Application::GetInstance();
            if (launcher_.IsVisible()) {
                // 主页面：按键 1 = 上一个功能（触摸点击进入）
                launcher_.Prev();
                return;
            }
            if (app.GetDeviceState() == kDeviceStateStarting && !WifiManager::GetInstance().IsConnected()) {
                EnterWifiConfigMode();
                return;
            }
            // 我要说了：以自动结束（VAD）模式开始聆听；播报中会先打断
            app.StartListeningAuto();
        });

        // Button2: 表盘模式切换主题；否则 volume 0 -> 10 -> ... -> 100 -> 0
        button2_.OnClick([this]() {
            if (esp_timer_get_time() - last_combo_us_ < COMBO_SUPPRESS_US) return; // 组合键释放屏蔽
            if (launcher_.IsVisible()) {
                // 主页面：按键 2 = 下一个功能
                launcher_.Next();
                return;
            }
            if (voice_input_.IsActive()) {
                // 语音输入模式：B 键 = 清除当前录音
                voice_input_.ClearRecording();
                return;
            }
            if (watch_face_.IsActive()) {
                watch_face_.NextTheme();
                return;
            }
            if (setup_.IsActive()) {
                return; // 设置模式按键 2 无操作（菜单用触摸）
            }
            // 我说完了：仅在聆听中发送 listen stop 并回到待机；
            // 音量改由设置菜单的 Volume 项调节
            auto& app = Application::GetInstance();
            if (app.GetDeviceState() == kDeviceStateListening) {
                app.StopListening();
            }
        });
    }

public:
    M5StackStopwatchBoard()
        : i2c_bus_(nullptr),
          button1_(BUTTON1_GPIO),
          button2_(BUTTON2_GPIO),
          display_(nullptr),
          backlight_(nullptr) {
        InitializeI2c();
        InitializeSpi();
        InitializeDisplay();
        InitializeTouch();
        InitializeButtons();
        // 用户**发起新一轮**（唤醒词/按键：connecting → listening）→ 收起看板卡片。
        // 注意：不能"见到 Listening 就收" —— 助手说完话也会自动回到 Listening，
        // 那会在回复刚结束时把卡片误收掉（实测踩过）。
        Application::GetInstance().GetStateMachine().AddStateChangeListener(
            [this](DeviceState from, DeviceState to) {
                if (to == kDeviceStateListening && from == kDeviceStateConnecting) {
                    DismissCard();
                }
                // HUD 状态指示：映射到点阵/内圈动效
                if (display_ != nullptr) {
                    auto hud_state = ToHudState(to);
                    display_->SetHudState(hud_state);
                    ESP_LOGI(TAG, "HUD state %s -> %s (%d)",
                             DeviceStateMachine::GetStateName(from),
                             DeviceStateMachine::GetStateName(to),
                             (int)hud_state);
                }
                // 触觉提示（仅 HUD 模式）：进入聆听短震；致命错误长震
                if (display_ != nullptr && display_->HudMode()) {
                    if (to == kDeviceStateListening) {
                        Vibrate(30, 50);
                    } else if (to == kDeviceStateFatalError) {
                        Vibrate(150, 80);
                    }
                }
            });
        display_->SetHudState(ToHudState(Application::GetInstance().GetDeviceState()));
    }

    // 触觉反馈：只写状态 + 通知任务，不在调用方上下文里做 I2C
    void Vibrate(uint16_t duration_ms, uint8_t strength) override {
        {
            std::lock_guard<std::mutex> lock(vib_mutex_);
            vib_on_       = true;
            vib_strength_ = strength;
            vib_end_tick_ = xTaskGetTickCount() + pdMS_TO_TICKS(duration_ms);
        }
        if (vib_task_) xTaskNotifyGive(vib_task_);
    }

    AudioCodec* GetAudioCodec() override {
        static Es8311AudioCodec audio_codec(
            i2c_bus_,
            I2C_NUM_0,
            AUDIO_INPUT_SAMPLE_RATE,
            AUDIO_OUTPUT_SAMPLE_RATE,
            AUDIO_I2S_GPIO_MCLK,
            AUDIO_I2S_GPIO_BCLK,
            AUDIO_I2S_GPIO_WS,
            AUDIO_I2S_GPIO_DOUT,
            AUDIO_I2S_GPIO_DIN,
            AUDIO_CODEC_GPIO_PA,
            AUDIO_CODEC_ES8311_ADDR,
            false);
        return &audio_codec;
    }

    Display* GetDisplay() override {
        return display_;
    }

    Backlight* GetBacklight() override {
        return backlight_;
    }

    // Launcher（主页面）接口
    bool IsLauncherVisible() const override {
        return launcher_.IsVisible();
    }

    void ShowLauncher(bool show) override {
        launcher_.SetVisible(show);
    }

    // 屏幕方向（挂绳模式）：180° 反转
    bool IsScreenRotated180() override { return rotation_180_; }

    void SetScreenRotated180(bool on) override {
        if (rotation_180_ == on) {
            return;
        }
        rotation_180_ = on;

        Settings display_settings("display", true);
        display_settings.SetBool("rot180", on);

        DisplayLockGuard lock(display_);   // LVGL port 是递归锁，安全
        ApplyRotationHardware(on, true);

        ESP_LOGI(TAG, "screen rotation 180 = %d", on);
    }

    // 呈现方式（表情脸 / 环形 HUD）
    bool IsHudMode() override {
        return display_ != nullptr && display_->HudMode();
    }

    bool SetHudMode(bool on) override {
        if (display_ == nullptr) {
            return false;
        }
        bool ok = display_->SetHudMode(on);
        if (ok) {
            // 只在切换实际生效时持久化，保证 NVS 与实际呈现一致
            Settings display_settings("display", true);
            display_settings.SetString("face_mode", on ? "hud" : "face");
        }
        ESP_LOGI(TAG, "hud mode %d -> %d", on ? 1 : 0, ok ? 1 : 0);
        return ok;
    }

    bool GetBatteryLevel(int& level, bool& charging, bool& discharging) override {
        uint16_t voltage_mv = 0;
        if (pmic_.readVbat(&voltage_mv) != M5PM1_OK) {
            return false;
        }

        int charge_state_level = pmic_.digitalRead(PMIC_PIN_CHARGE_STATE);
        if (charge_state_level < 0) {
            // Charge status read failed; leave charging/discharging unknown
            charging = false;
            discharging = false;
        } else {
            // M5PM1 charge status is active low: 0 means charging, 1 means not charging
            charging = (charge_state_level == 0);
            discharging = !charging;
        }

        const int BATTERY_MIN_VOLTAGE = 3400;
        const int BATTERY_MAX_VOLTAGE = 4200;
        if (voltage_mv < BATTERY_MIN_VOLTAGE) {
            level = 0;
        } else if (voltage_mv > BATTERY_MAX_VOLTAGE) {
            level = 100;
        } else {
            level = ((voltage_mv - BATTERY_MIN_VOLTAGE) * 100) / (BATTERY_MAX_VOLTAGE - BATTERY_MIN_VOLTAGE);
        }
        return true;
    }
};

DECLARE_BOARD(M5StackStopwatchBoard);
