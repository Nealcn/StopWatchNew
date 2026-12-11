# Tasks

> 全部改动限于 `desktop/voicestick/`，固件与 BLE 协议零改动。
> 参见 `specs/auto-polish/spec.md`（行为契约）与 `design.md`（技术决策）。

## 1. ASR 分句信息接入

- [x] 1.1 在 `desktop/voicestick/asr_protocol.py` 的 `make_start_connection()` 与 `make_start_session()` 中把 `show_utterances` 由 `False` 改为 `True`。验证：两处均为 `True`，且 `enable_nonstream` / `enable_ddc` 保持原值未被改动
- [x] 1.2 在 `asr_protocol.py` 新增 `parse_utterances(payload_text: str) -> list[AsrSegment]`，用 `json.loads` 解析 `result.utterances` 数组，每项取 `text` / `definite` / `start_time` / `end_time`；解析失败返回空列表且 **MUST NOT 抛异常**。验证：传入合法 JSON 返回对应分句列表；传入非 JSON 字符串返回 `[]` 且不抛异常
- [x] 1.3 在 `desktop/voicestick/asr_client.py` 扩展 `AsrSegment` 数据类，增加 `definite: bool = False`、`start_time: int = 0`、`end_time: int = 0` 三个带默认值的字段（不破坏既有构造）。验证：既有 `AsrSegment(text, is_final, segment_index)` 构造方式仍可用
- [x] 1.4 在 `asr_client.py` 的 `_handle_event()` 的 `EVENT_ASR_RESPONSE` 分支中调用 `parse_utterances()`，并在分句非空且 `on_segment` 已赋值时触发 `on_segment(segments)`；`on_final` 的触发时机与内容保持不变。验证：喂入含 `utterances` 的响应体时 `on_segment` 被调用一次并收到分句列表；`on_final` 仍收到完整文本

## 2. LLM 客户端扩展

- [x] 2.1 在 `desktop/voicestick/llm_translation_client.py` 的 `complete()` 增加可选参数 `temperature: Optional[float] = None`、`max_tokens: Optional[int] = None`；两者为 `None` 时保持现有行为（`temperature` 沿用 `0`，不传 `max_tokens` 字段）。验证：默认调用生成的请求体与改动前完全一致
- [x] 2.2 在同文件新增成稿专用入口（如 `polish_final(text, system_prompt, segments=None, temperature=0.3, max_tokens=2048)`），内部复用 `complete()`，把分句序列渲染为带序号、「定稿/未定」标记与时间区间的文本块并追加到 user 消息内容尾部。验证：传入分句时请求体的 user 消息包含渲染后的分句块；不传分句时 user 消息与原始文本一致
- [x] 2.3 确认 `complete()` 的错误表达方式保持不变（返回 `LLMTranslationResult(text="", error=...)`，不抛异常），并在成稿入口中对空内容返回错误。验证：模拟非 200 / 超时 / 连接异常时成稿入口返回带 `error` 的结果而非抛出异常

## 3. Coordinator 自动成稿与回退

- [x] 3.1 在 `desktop/voicestick/coordinator.py` 的 `__init__` 中新增字段 `_auto_polish_enabled`（默认 `True`）、`_auto_polish_prompt`（默认成稿提示词）、`_auto_polish_timeout`（默认 `8.0` 秒）、`_last_segments`（默认空列表），并新增 `set_auto_polish(enabled, prompt, timeout)` 方法供外部注入。验证：`set_auto_polish()` 调用后三个字段随之更新
- [x] 3.2 在 `Coordinator.__init__` 的 ASR 回调区注册 `self._asr.on_segment = self._on_asr_segment`，并实现 `_on_asr_segment(segments)` 把分句存入 `self._last_segments`。验证：触发 `on_segment` 后 `self._last_segments` 内容与之相等
- [x] 3.3 重写 `_on_asr_final()`：在写剪贴板之前，若 `_auto_polish_enabled` 为真且 `self._translator.is_configured` 为真，则用 `asyncio.wait_for` 以 `_auto_polish_timeout` 为上限发起成稿调用；成稿成功且内容非空则用成稿，否则用原始文本。**任何失败（错误返回值 / 超时 / 异常）一律回退原始文本，且只写 `logger.warning`。** 验证：成稿成功时剪贴板内容为成稿；失败时剪贴板内容为原始文本，且过程中不抛出异常
- [x] 3.4 在 `_on_asr_final()` 中调整执行顺序：**固件通知（`send_ui_state`）移到成稿调用之前**，文本写入剪贴板与预览仍在成稿之后，避免 8 秒上限内固件状态反馈延迟。验证：固件通知的调用时刻早于成稿调用
- [x] 3.5 在成稿成功时于状态串追加「（已润色）」，回退时不追加；状态串中既有关键词（「录音」「已粘贴」「识别」「断开」）的保留使得 `desktop/voicestick/ui/floatball.py` 的 `_status_color()` 与 `_on_status()` 的 busy 判定逻辑不受影响。验证：状态串包含「（已润色）」时，悬浮球配色与 busy 判定结果与改动前一致
- [x] 3.6 加入截断防护：若成稿结果明显短于原始文本且以未闭合标点结尾，视为可能被 `max_tokens` 截断，回退使用原始文本。验证：构造一个短且以未闭合标点结尾的成稿结果，确认回退到原始文本

## 4. 配置与设置界面

- [x] 4.1 在 `desktop/voicestick/config.py` 的 `AppConfig` 新增 `enable_auto_polish: bool = True`、`auto_polish_prompt: str = <成稿提示词默认值>`、`auto_polish_timeout: float = 8.0` 三项。验证：`AppConfig.load()` 能读回这三项，未在配置文件中出现时使用默认值
- [x] 4.2 在 `desktop/voicestick/app.py` 的 `VoiceStickApp.__init__` 中把三项配置注入 `self._coordinator.set_auto_polish(...)`。验证：协调器三个字段与配置一致
- [x] 4.3 在 `app.py` 的 `_show_settings()` 保存后的同步路径中同样调用 `set_auto_polish(...)`，保证设置改动即时生效。验证：修改设置并保存后，协调器字段随之更新且无需重启
- [x] 4.4 在 `desktop/voicestick/ui/settings.py` 增加「自动成稿」区段：一个启用勾选框（绑定 `enable_auto_polish`）、一个提示词编辑框（绑定 `auto_polish_prompt`）、一个超时输入框（绑定 `auto_polish_timeout`）。验证：勾选框与编辑框的初值正确反映当前配置，保存后写回配置对象
- [x] 4.5 确认手动「润色」「翻译」按钮的行为与改动前完全一致（走 `floatball.py` 的 `_on_btn()` → `app.py` 的 `_polish_text()` / `_translate_text()`，使用 `polish_prompt` 与既有配置）。验证：手动润色仍使用 `polish_prompt` 而非 `auto_polish_prompt`

## 5. 验证

- [x] 5.1 新建 `desktop/verify_auto_polish.py`：stub 掉 `bleak` 与 `PyQt5` 依赖，直接驱动 `Coordinator._on_asr_final()`，断言可观察结果（写入剪贴板的内容、状态串是否含「（已润色）」）。验证：脚本可独立运行并全部断言通过
- [x] 5.2 在 5.1 的脚本中覆盖全部回退路径：LLM 未配置、连接失败、超时、401、402、5xx、返回空字符串、未启用开关 —— 每种情况下断言剪贴板内容为原始文本、状态串不含「（已润色）」、且不抛出异常。验证：8 条回退用例全部通过
- [x] 5.3 在 5.1 的脚本中覆盖成功路径：断言剪贴板内容为成稿而非原始文本、状态串含「（已润色）」、且固件通知早于成稿调用发生。验证：成功用例通过
- [x] 5.4 在 5.1 的脚本中覆盖分句路径：喂入含 `utterances` 的 ASR 响应，断言 `on_segment` 被触发、`_last_segments` 被填充、成稿请求体的 user 消息含分句块；喂入不含分句的响应，断言成稿流程不中断。验证：分句用例全部通过
- [x] 5.5 运行 `python -m py_compile voicestick/*.py voicestick/ui/*.py` 确认无语法错误，并运行 `python verify_auto_polish.py` 确认全部断言通过。验证：两条命令均成功退出

## 6. 文档

- [x] 6.1 在 `docs/` 下新增自动成稿的说明文档，写明：开关位置（设置 → 自动成稿）、成稿与原文的区别（状态串「（已润色）」标记）、失败时静默回退的行为、以及成稿可能「改过头」的已知取舍。验证：文档中每一项行为都能在代码中找到对应实现
- [x] 6.2 更新 `desktop/voicestick/config.py` 中 `AppConfig` 的配置项注释，说明新增三项的默认值与含义。验证：注释与实现一致
