# Design

## Context

见 proposal.md 的 Why。此处只记录影响实现方案的现状与约束：

**LLM 客户端现状** — 项目里没有 `llm.py`/`DeepSeekClient`。唯一的是 [desktop/voicestick/llm_translation_client.py](../../../../desktop/voicestick/llm_translation_client.py) 的 `LLMTranslationClient`：

- `complete(system_prompt, text)` 返回 `LLMTranslationResult(text, error)` —— **用返回值表达错误，不抛异常**。这与原方案假设的「抛 `LLMError`」是根本性差异，直接决定回退逻辑的写法。
- 内部 `temperature: 0`（硬编码）、**没有 `max_tokens` 字段**。
- 调用方式是 `async def`，由 `Coordinator` 在 asyncio 线程内持有（`self._translator`），手动润色则经 `asyncio.run_coroutine_threadsafe` 跨线程调用。

**ASR 协议现状** — [desktop/voicestick/asr_protocol.py](../../../../desktop/voicestick/asr_protocol.py) 的 `make_start_connection()` 和 `make_start_session()` 里 `show_utterances` 都是 `False`；`enable_nonstream=True`、`enable_ddc=True` 已开。`_json_extract()` 是正则取字段，只能取单个字符串字段，取不出 `utterances` 数组。

**分句回调现状** — [desktop/voicestick/asr_client.py](../../../../desktop/voicestick/asr_client.py) 已有 `on_segment` 回调位和 `AsrSegment` 数据类，但 `on_segment` 从未被赋值，`AsrSegment` 只有 `text` / `is_final` / `segment_index` 三个字段。

**成稿入口现状** — `Coordinator._on_asr_final()` 是 `async` 的，产出文本后直接写剪贴板 + 预览 + 通知固件。自动成稿天然落在这里：同协程内 `await` 一次 LLM 调用即可，不需要额外的线程/任务编排。

**配置现状** — `AppConfig` 已有 `enable_polish` / `polish_prompt` / `polish_position` / `llm_api_key` / `llm_base_url` / `llm_model`。注意 `enable_polish` 目前只控制**手动**润色按钮的可用性，与自动成稿是两件事，不能复用同一开关。

**测试现状** — 项目没有 Python 测试基础设施（原方案提到的 `verify_headless.py` 在本仓库不存在），只有 `tools/nec_codec_test.py` 一个 C 侧工具。

## Goals / Non-Goals

**Goals:**

- 自动成稿在 `Coordinator._on_asr_final()` 内以一次 `await` 完成，不引入新的线程或任务编排
- 回退路径与现有 `LLMTranslationResult(text, error)` 的错误表达方式对齐 —— **不引入异常式错误通道**
- 成稿提示词与现有 `polish_prompt` 并存，不覆盖用户已有的手动润色提示词
- 改动范围限于 `desktop/voicestick/`，固件与 BLE 协议零改动

**Non-Goals:**

- 不修桌面端 → 固件的下行协议错位（另开变更）
- 不引入 `DeepSeekClient` 或任何新的 LLM 供应商封装
- 不改动手动「润色」「翻译」按钮的现有行为
- 不新建 Python 测试框架（见下方 Decision 5）

## Decisions

### Decision 1：沿用 `LLMTranslationClient`，不新建 `llm.py`

原方案基于 `stopwatch-N` 分支的 `DeepSeekClient`（抛 `LLMError`、专用 DeepSeek 提示词）。本项目已分叉：只有 `LLMTranslationClient`，走 OpenAI 兼容接口，错误用返回值表达。

**选择**：复用 `LLMTranslationClient`，在其上扩展一个成稿专用入口。

**理由**：新建 `DeepSeekClient` 会引入第二套 LLM 客户端、两套 Key 配置、两套错误处理，且用户实际配置的 `llm_base_url` / `llm_model` 是通用 OpenAI 兼容形态。

**备选方案**：照搬原方案的 `llm.py` —— 否决，会与现有 `llm_translation_client.py` 功能重叠且配置割裂。

### Decision 2：成稿调用走 `complete()`，错误用返回值判定

`LLMTranslationClient.complete()` 内部已把 401 / 非 200 / 超时 / 连接异常全部转成 `LLMTranslationResult(text="", error=...)`，且**从不抛出**。因此回退判定就是一句 `result.error is None and result.text.strip()`。

**选择**：在 `Coordinator` 侧按返回值判定失败并回退；`Coordinator` 侧仍保留一层 `try/except Exception` 兜住意料之外的异常（如 `asyncio.CancelledError` 之外的东西），但**不依赖异常作为主要错误通道**。

**理由**：与现有代码的错误表达方式一致，避免两种错误模型并存导致的漏判 —— 原方案那种「捕获 `LLMError` / `TimeoutError` / `ClientConnectorError` 三种异常」的写法在这里会全部落空，因为这些异常已被 `complete()` 吞掉。

**备选方案**：改造 `complete()` 改为抛异常 —— 否决，会影响现有的手动润色/翻译链路。

### Decision 3：`temperature` / `max_tokens` 作为 `complete()` 的可选参数

`complete()` 现在硬编码 `temperature: 0`、无 `max_tokens`。原方案要求 `temperature` 0.3（忠实改写，非创作）、`max_tokens` 2048（长口述不截断）。

**选择**：给 `complete()` 增加可选参数 `temperature: Optional[float] = None`、`max_tokens: Optional[int] = None`，**为 `None` 时保持现有行为**（`temperature` 沿用 0，不传 `max_tokens`），由成稿入口显式传入 `temperature=0.3`、`max_tokens=2048`。

**理由**：默认行为不变 ⇒ 手动润色/翻译链路零风险；成稿可独立调参。

**备选方案**：直接改 `complete()` 的硬编码值 —— 否决，会连带改变翻译行为。

### Decision 4：分句作为提示词后缀，而非独立消息

原方案把分句序列拼成 `seg_hint` 附在 user 消息尾部。

**选择**：沿用这个做法 —— 成稿入口把分句序列渲染成带序号、定稿标记、时间区间的文本块，追加到原始文本之后，一并作为 user 消息内容提交。

**理由**：`complete()` 的签名是 `(system_prompt, text)`，不引入多消息结构就不用改客户端；且分句是「同一段话的上下文」而非独立指令，附在文本后语义最贴切。

**注意**：`LLMTranslationClient.complete()` 的 user 消息是 `{"role": "user", "content": text}`，把分句拼进 `text` 即可，无需改协议结构。

### Decision 5：验证靠可执行的自检脚本，不引入测试框架

项目没有 Python 测试基础设施。

**选择**：本次**不新建** pytest/unittest 体系。改为提供一个独立的自检脚本 `desktop/verify_auto_polish.py`，用 stub 替换 `bleak` / `PyQt5` 依赖，直接驱动 `Coordinator._on_asr_final()` 的成稿与回退分支，断言可观察结果（剪贴板内容、状态串是否含「（已润色）」）。这与原方案 `verify_headless.py` 的定位一致。

**理由**：引入测试框架意味着新增依赖 + 配置文件，超出本次范围；但**完全不留验证手段**又无法验收回退矩阵（8 种失败路径）。

**备选方案**：引入 pytest —— 否决，本次不扩大依赖面。

### Decision 6：成稿提示词独立于 `polish_prompt`

`AppConfig.polish_prompt` 是用户可在设置里编辑的手动润色提示词（默认「你是一个中文润色助手…」）。

**选择**：新增 `auto_polish_prompt` 配置项，默认值为原方案的成稿提示词（含 7 条规则），在设置页单独编辑。`polish_prompt` 保持原样，服务手动润色按钮。

**理由**：两者目标不同 —— 手动润色是「把口语改书面」，自动成稿还要「处理改口、清单编号、忠实不增删」。复用同一提示词会让用户在设置里改一处、两处行为一起变，不可控。

### Decision 7：自动成稿开关独立于 `enable_polish`

`enable_polish` 当前语义是「手动润色功能是否启用」。

**选择**：新增 `enable_auto_polish: bool = True`（**默认开**，因为成稿是本变更的主目的），设置页给独立开关。`enable_polish` 语义不变。

**理由**：默认开才能让用户立刻感受到「不用点按钮了」的价值；同时保留关掉的能力 —— 有些用户可能只想用原样文字。

### Decision 8：超时上限放在 `Coordinator` 侧

`LLMTranslationClient.complete()` 内部 `asyncio.wait_for(..., timeout=10)` 是单次 HTTP 请求超时；而回退矩阵里要求「请求超时 → 回退」。

**选择**：在 `Coordinator` 侧对整个成稿协程加一层 `asyncio.wait_for(..., timeout=self._auto_polish_timeout)`，默认 8 秒。同时把 `complete()` 内部超时下调到略小于外层（如 6s），使「HTTP 层超时」先于「外层总超时」触发 —— 两者最终都回退，但内层超时的日志更准确。

**理由**：外层 `wait_for` 是「从识别完成到出稿」的总时长上限，直接对应用户体感的等待时间。

**备选方案**：只用客户端内部超时 —— 否决，那是单次请求超时，不覆盖「客户端卡住」的情况。

## Risks / Trade-offs

**[成稿可能「改过头」，把话说得更完整]** → 提示词显式写「不增删事实、名字、数字、日期」，`temperature` 降到 0.3；无法根除。缓解手段是保留预览环节 —— 用户在悬浮球看到成稿再决定是否粘贴。**这是本方案接受的已知代价。**

**[LLM 故障时用户无法分辨「没润色」和「润色了但没变化」]** → 状态串追加「（已润色）」标记作为唯一区分依据；回退时状态串不含该标记。

**[每次口述多一次 LLM 调用]** → 成本量级可忽略（按 gpt-4o-mini 计价，每天口述 30 分钟约每年 1~2 元）；延迟代价由 8 秒上限封顶。

**[`show_utterances=True` 使 ASR 响应体变大]** → 分句信息让每次响应多几 KB；ASR 走 WebSocket 不走 BLE，与 BLE 带宽无关，影响可忽略。

**[`enable_nonstream` 的二遍定稿与分句信息同时存在，二者语义可能重叠]** → 二遍识别给出的是整段定稿，分句给出的是「哪句是定稿」的切分。两者同时开启时，以服务端返回的 `definite` 标记为准；实现时需实测确认 `utterances` 在 `enable_nonstream=True` 下确实被填充，若服务端在二遍模式下不返回分句，则成稿自动退回「仅提交原始文本」—— 分句缺失 MUST NOT 阻断成稿。

**[自动成稿在协程内 `await`，会推迟后续的固件通知]** → 当前 `_on_asr_final()` 顺序是「预览 → 通知固件 pending_confirmation → 写剪贴板 → 通知固件 ready」。成稿插在写剪贴板之前，会让固件的 pending_confirmation 通知延后最多 8 秒。由于本次不改固件下行协议（固件本就收不到文本），实际影响仅限状态灯反馈延迟。**实现时把固件通知移到成稿之前**，让设备端状态及时反馈，文本仍走剪贴板。

**[长口述被 `max_tokens=2048` 截断]** → 截断会产生半截成稿，比原始文字更糟。缓解：成稿结果若以未闭合的标点结尾或明显短于原文，视为可疑回退到原文。此项作为实现时的检查点记录在 tasks 中。

## Migration Plan

纯桌面端 Python 变更，无数据迁移、无固件重烧。

**回滚**：`git revert` 该提交即可；配置项 `enable_auto_polish` 置 `False` 也可即时关闭成稿（不重启即时生效，因为每次识别都读当前配置）。

**上线顺序**：改动集中在 `desktop/voicestick/`，用户更新桌面端即可；桌面端与固件无协议耦合，不需要同步升级。

## Open Questions

无。范围（仓库归属、是否含预览链路）已与用户确认；原方案中依赖 `stopwatch-N` 分支结构的假设已全部替换为本仓库实际结构的对应物。
