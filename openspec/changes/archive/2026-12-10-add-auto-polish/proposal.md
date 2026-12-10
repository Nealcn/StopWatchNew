# Proposal

## Why

当前桌面端的语音输入链路是「识别 → 原始文字 → 用户手点悬浮球「润色」→ 粘贴」，每次口述都要多一次点击和一次等待，而 LLM 润色失败时用户还要自己判断要不要重试。

改成「识别 → 自动成稿 → 粘贴」可以消掉这次点击：识别完成后自动调 LLM 把口语整理成可直接发送的成稿（处理改口、去口癖、清单编号）。同时必须保证**LLM 不可用时绝不阻断语音输入** —— 网络不通、Key 无效、余额不足、超时，一律静默降级为原始文字照常粘贴。

这是 Typeless 的核心体验，而本项目的固件侧已有二遍识别（`enable_nonstream=True`）和语义顺滑（`enable_ddc=True`）作为地基，桌面端只需补上「自动成稿 + 静默回退」这一层。

## What Changes

- **自动成稿**：ASR 最终结果产出后，若启用自动成稿且 LLM 已配置，自动调用一次 LLM 生成成稿，作为最终文本落剪贴板、显示在悬浮球预览
- **静默回退**：LLM 未配置 / 网络不通 / 请求超时 / Key 无效（401）/ 余额不足（402）/ 服务端 5xx / 返回空 —— **全部回退到原始文字**，只写 `logger.warning`，不弹窗、不打断识别流程
- **分句信息接入**：打开火山的 `show_utterances`，解析 `utterances` 数组得到分句序列（含是否定稿、起止时间），作为提示词上下文交给 LLM —— 这是「改口只保留最后版」的前提
- **成稿提示词**：新增一份面向「口述成稿」的提示词（显式要求处理改口、去口癖、清单编号、忠实不增删），与现有通用的 `polish_prompt` 并存
- **状态标记**：成稿成功时状态串追加「（已润色）」，用户可据此区分是否走了成稿

### 不在本次范围（明确排除）

- **固件零改动**，手表预览链路本次不碰
- **桌面端 → 固件的下行协议错位另开变更**：当前桌面端发 `{"event":"ui_state","state":...}`，而固件 `voice_input.h:529` 认的是 `{"event":"asr","text":...}` —— 这条预览链路本来就是断的，与润色无关，本次不修
- **手动「润色」按钮保持原样**，作为自动成稿失败后的第二道保险
- 不引入新的 LLM 供应商锁定：沿用现有的 `LLMTranslationClient`（OpenAI 兼容接口），不新建 `DeepSeekClient`

## Capabilities

### New Capabilities

- `auto-polish`: 语音识别完成后自动生成成稿，并在 LLM 不可用时静默回退到原始文字。覆盖自动成稿的触发条件、成稿提示词契约、分句上下文接入、以及各类失败的回退行为。

### Modified Capabilities

无。当前 `openspec/specs/` 为空，本次不修改任何既有能力的规格。

## Impact

**代码（全部在 `desktop/voicestick/`，固件零改动）**

| 文件 | 改动 |
|---|---|
| `asr_protocol.py` | `make_start_connection()` / `make_start_session()` 的 `show_utterances` 置 `True`；新增 `parse_utterances()` |
| `asr_client.py` | `EVENT_ASR_RESPONSE` 分支解析 `utterances` 并触发 `on_segment`；`AsrSegment` 扩展 `definite` / `start_time` / `end_time` 字段 |
| `coordinator.py` | `_on_asr_final()` 增加自动成稿 + 静默回退；新增 `_auto_polish` / `_auto_polish_prompt` / `_last_segments` / `set_auto_polish()` |
| `llm_translation_client.py` | 新增面向成稿的调用入口（复用 `complete()`，让 `temperature` / `max_tokens` 可配） |
| `config.py` | 新增 `enable_auto_polish` 等配置项 |
| `app.py` | 把配置注入协调器；`_show_settings()` 中同步热生效 |
| `ui/settings.py` | 设置页增加「自动成稿」开关与成稿提示词编辑框 |
| `ui/floatball.py` | `_status_color` / `busy` 判定确认新状态串仍含既有关键词，颜色逻辑不受影响 |

**行为影响**

- 每次口述多一次 LLM 调用（`gpt-4o-mini` 量级下延迟约 0.7~2 秒），最坏情况受超时上限约束
- LLM 不可用时用户看到的是原始文字，状态串**没有**「（已润色）」——这是区分依据

**依赖**：无新增第三方依赖，沿用现有 `aiohttp`。

**已知取舍**：成稿有概率「改过头」（把话说得更完整）。提示词强调「不增删事实」+ 低温度降低风险，但无法根除；用户看预览再确认粘贴的环节保留，作为最后一道关。
