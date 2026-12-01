# HUD 环形显示说明（Face / HUD 双模式）

> 对应 OpenSpec 变更：`add-hud-ring-view`（规划目录 `D:\StopWatchNew\openspec\changes\add-hud-ring-view`）
> 实现分支：当前工程 `main/boards/m5stack-stopwatch`（xiaozhi 系固件）

## 1. 使用方式

- 进入 **设置 → System → Display: Face/HUD**，点击即可切换。
- AI 对话按键：**按键 1 = 我要说了**（开始聆听，VAD 自动结束），**按键 2 = 我说完了**（聆听中提前结束）；详见 [AI对话按键说明.md](AI对话按键说明.md)。
- 菜单项显示当前**实际**呈现方式：
  - `Face`：土豆表情脸（默认）。
  - `HUD`：环形 HUD（静态刻度环 + 8 段进度弧 + 中心辉光点阵）。
- 切换后无需重启；HUD 下为纯净模式，状态栏与聊天字幕隐藏。

## 2. HUD 状态指示（无文字）

HUD 纯净模式下不显示状态文字，改用点阵与内圈导引环表达设备状态：

| 设备状态 | HUD 表现 |
|---|---|
| 待机 Idle | 内圈暗色，点阵低亮度慢呼吸 |
| 启动/连接 Connecting | 内圈暖黄脉动，点阵按角度旋转扫掠，8 段弧压到低进度 |
| 聆听 Listening | 内圈青色（随输入包络呼吸），点阵整体偏青并**随麦克风电平起伏**；进入时短震 30ms |
| 播报 Speaking | 8 段弧彩色呼吸 + 点阵/涟漪由 TTS 包络驱动 |
| 错误 Error | 内圈红色闪烁，点阵红色慢闪；致命错误长震 150ms |

- 状态来源：`DeviceStateMachine` 的状态变化监听（`M5StackStopwatchBoard`），映射为 `stopwatch_hud::HudState`。
- 麦克风输入包络：`AudioService::AudioInputTask()` 在 `ReadAudioData()` 后计算 RMS，写入 `stopwatch::InputEnvelope()`（与 TTS 包络同构）。
- 串口日志：`M5StackStopwatch: HUD state <from> -> <to> (<hud_state>)`。

## 3. 持久化

- NVS 命名空间 `display`，键 `face_mode`，值为字符串 `"face"` / `"hud"`。
- 开机在画布就绪后（`PotatoFaceDisplay::SetupUI()` 内，`avatar_.Init()` 之后）读取并恢复；与 StackChan `TryInitAvatar()` 的顺序一致。
- 仅在切换实际生效时写入；HUD 初始化失败时保持表情脸，不写 NVS。

## 4. 内存占用

| 项目 | 尺寸 | 位置 |
|---|---|---|
| 表情/HUD 共用动态画布 | 360×360×2 = 259,200 B | PSRAM（`LvglAvatar::Init`） |
| HUD 静态层 | 360×360×2 = 259,200 B | PSRAM（`HudView::Init`，仅 HUD 启用时分配） |
| 辉光贴片常量表 | 7×7 + 11×11 + 13×13 = 339 B | 内部 RAM（静态数组） |

相对改造前（320×240 画布 153,600 B），新增约 **365 KB PSRAM**。

## 5. 回滚方式

1. 设置中切回 `Face`（立即恢复表情脸，字幕与状态栏恢复）。
2. 或回退提交；表情脸渲染路径未删除，HUD 只是 `LvglAvatar::Draw()` 的分支。
3. NVS 键可保留，缺省视为 `face`。

## 6. 故障与日志

- HUD 静态层分配失败：串口 `E HudView: static layer alloc failed (...)`，界面弹出
  `HUD init failed, using face`，继续使用表情脸。
- HUD 正常初始化：`I HudView: init ok: canvas 360x360, static layer 259200 bytes`。
- 帧耗时：每 20 帧一条 `I HudView: frame N: X us (clear=… arcs=… dots=… ripple=… env=0.xx)`，用于核对 p95 < 10 ms（当前实机 p95 约 2.2ms）。

## 7. 构建注意

- 新增 `hud_view.cc` 后首次构建需重新运行一次 CMake 配置（`_idf_build_env.bat reconfigure`），
  因为 `main/CMakeLists.txt` 使用 `file(GLOB ...)` 收集板级 `.cc`，configure 之后新文件不会自动纳入。
- 日常构建：`_idf_build_env.bat build`；烧录：`_idf_build_env.bat -p <COM> flash`。
- 本机设备为 ESP32-S3（8MB PSRAM），USB-Serial/JTAG；当前连接端口为 COM3（`flash.bat` 里的 COM6 已过期）。

## 8. 与原《StopWatch 移植环形 HUD》方案的差异

- 当前固件无抚摸/摇晃交互，原方案 §3.5、§4 的风格包联动未纳入。
- 服务端 MCP `self.screen.set_face_mode` / `get_face_mode` 工具未实现，留待后续变更。
- 画布为 360×360（表情坐标按 320×240 硬编码 + (20,60) 偏移保持居中），不是原方案的 300→360。
- 未启用服务端 `ctl.py` 切换；模式只由设备本地设置控制。
