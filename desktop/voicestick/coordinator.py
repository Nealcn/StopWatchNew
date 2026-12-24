"""语音速记协调器 — 状态机"""
import asyncio
import logging
from typing import Optional

from .protocol import StateEvent, AudioFrame, ui_state_payload
from .ble import BleClient
from .asr_client import AsrClient

from .llm_translation_client import LLMTranslationClient, LLMTranslationResult
from .config import DEFAULT_AUTO_POLISH_PROMPT

logger = logging.getLogger(__name__)

# 松手后等待 ASR 最终结果的最长时间（秒）；超时仍未收到 final 就回到就绪，避免卡在思考色
ASR_FINAL_TIMEOUT = 8.0


class Coordinator:
    """BLE + ASR + 输入注入协调器"""

    def __init__(self, ble: BleClient, asr_client: AsrClient):
        self._ble = ble
        self._asr = asr_client
        self._session_id: Optional[int] = None
        self._recording = False
        self._audio_queue: asyncio.Queue = None  # 流式音频队列

        # UI 回调
        self.on_status: Optional[callable] = None
        self.on_partial_text: Optional[callable] = None
        self.on_final_text: Optional[callable] = None
        self.on_device_connected: Optional[callable] = None
        self.on_device_disconnected: Optional[callable] = None
        self.on_session_cancelled: Optional[callable] = None

        # LLM 客户端（翻译 + 成稿共用）
        self._translator = LLMTranslationClient()
        self._stream_finished = False
        self._session_ready = asyncio.Event()
        # 会话代际：新录音 / 取消 / 断线时自增；异步任务在启动时捕获代际，
        # 完成时若代际已变则丢弃 —— 防止「清除后」在途的 ASR final / 自动成稿结果又冒出来。
        self._session_gen = 0
        self._session_queue = None

        # 成稿：识别完成后自动整理，失败静默回退原文
        self._auto_polish_enabled = True
        self._auto_polish_prompt = DEFAULT_AUTO_POLISH_PROMPT
        self._auto_polish_timeout = 8.0
        self._last_segments = []
        # 等待 ASR final 的看门狗（防丢失 final 导致状态卡在“识别中…”思考色）
        self._awaiting_final = False
        self._final_watchdog = None

        # 配置
        self.paste_on_final = True
        self.clipboard_callback = None  # 由 app.py 注入，用于在主线程设剪贴板
        self.asr_server_url = "ws://localhost:8080"

        # BLE 心跳保活：每 20 秒发一个空控制包防止空闲断连
        self._keepalive_task = None

        # 注册 BLE 回调
        self._ble.on_audio_frame = self._on_audio_frame
        self._ble.on_state_event = self._on_state_event
        self._ble.on_connected = self._on_ble_connected
        self._ble.on_disconnected = self._on_ble_disconnected

        # 注册 ASR 回调（在回调触发当下捕获会话代际，供异步任务校验是否过期）
        self._asr.on_partial = lambda t: self._on_asr_partial(t, self._session_gen)
        self._asr.on_final = lambda t: asyncio.create_task(self._on_asr_final(t, self._session_gen))
        self._asr.on_segment = lambda seg: self._on_asr_segment(seg, self._session_gen)
        self._asr.on_error = lambda msg: self._on_asr_error(msg, self._session_gen)

    async def start(self):
        """启动协调器"""
        self._set_status("就绪")
        # 流式模式下 ASR 会话在按键时创建，无需提前连接

    def _start_keepalive(self):
        self._stop_keepalive()
        async def _ping():
            while self._ble.is_connected:
                await asyncio.sleep(20)
                if self._ble.is_connected:
                    try:
                        await self._ble.send_control(b'{"event":"ping"}')
                    except Exception as e:
                        logger.warning("保活 ping 失败: %s", e)
        self._keepalive_task = asyncio.create_task(_ping())

    def _stop_keepalive(self):
        if self._keepalive_task:
            self._keepalive_task.cancel()
            self._keepalive_task = None

    def configure_translation(self, enabled: bool, api_key: str, base_url: str,
                               model: str, target_language: str,
                               style: str = "follow", extra_requirements: str = ""):
        """配置 LLM 翻译（含语气风格与可选补充要求）"""
        self._translation_enabled = enabled
        self._translator.update_config(
            api_key, base_url, model, target_language,
            style=style, extra_requirements=extra_requirements,
        )

    def set_auto_polish(self, enabled: bool, prompt: str, timeout: float):
        """配置成稿（app.py 在设置变更时也会调用，实现热生效）"""
        self._auto_polish_enabled = enabled
        self._auto_polish_prompt = prompt
        self._auto_polish_timeout = timeout

    async def shutdown(self):
        await self._asr.stop()
        await self._translator.close()
        await self._ble.disconnect()

    def _set_status(self, status: str):
        logger.debug("状态: %s", status)
        if self.on_status:
            self.on_status(status)

    # ---- BLE 回调 ----

    def _on_ble_connected(self):
        self._recording = False  # 重连后清除录音标记
        self._session_gen += 1   # 作废旧连接上的在途识别/成稿任务
        self._set_status("已连接")
        if self.on_device_connected:
            self.on_device_connected(self._ble.device_name)
        self._start_keepalive()
        # 立即发一次 ping 确认双向链路(不等 20s 保活),同时让设备端日志可观测
        try:
            asyncio.create_task(self._ble.send_control(b'{"event":"ping"}'))
        except Exception:
            pass

    def _on_ble_disconnected(self):
        self._recording = False
        self._session_gen += 1
        # 清理旧会话残留，防止下次录音的 _stream_finish 引用过期队列
        self._stream_finished = False
        self._clear_final_watchdog()
        self._drop_pending_audio()
        self._session_ready = asyncio.Event()
        self._set_status("已断开")
        if self.on_device_disconnected:
            self.on_device_disconnected()
        self._stop_keepalive()

    def _drop_pending_audio(self):
        """唤醒旧的音频发送协程退出并清空队列引用（不会影响新会话的队列）"""
        q = self._session_queue or self._audio_queue
        if q is not None:
            try:
                q.put_nowait(None)
            except Exception:
                pass
        self._session_queue = None
        self._audio_queue = None

    def _on_state_event(self, event: StateEvent):
        logger.debug("状态事件: %s", event)
        if event.event == "button_down":
            self._handle_button_down(event)
        elif event.event == "button_up":
            self._handle_button_up(event)
        elif event.event == "cancel_session":
            self._handle_cancel_session()

    def _handle_button_down(self, event: StateEvent):
        """按下：开始录音 + 启动 ASR 流式会话"""
        if event.button != "primary":
            return
        if self._recording:
            same_session = (
                event.session_id is not None
                and self._session_id is not None
                and event.session_id == self._session_id
            )
            if same_session or event.session_id is None or self._session_id is None:
                logger.warning("⚠️ button_down 忽略: _recording=%s", self._recording)
                return
            # 固件每次按键都会递增 session_id；收到新号的 button_down 说明
            # 上一轮的 button_up/结束帧/取消通知丢失，桌面端还卡在 recording。
            # 强制作废旧会话并开始新会话，避免后续按键全部被忽略。
            logger.warning(
                "⚠️ 收到新 session_id=%s，强制重置仍处于录音态的旧会话 %s",
                event.session_id, self._session_id,
            )
            self._session_gen += 1
            self._recording = False
            self._stream_finished = True
            self._clear_final_watchdog()
            self._drop_pending_audio()
            self._session_ready = asyncio.Event()
            asyncio.create_task(self._asr.stop())

        self._session_gen += 1
        gen = self._session_gen
        self._clear_final_watchdog()
        self._recording = True
        self._stream_finished = False
        self._rec_start = asyncio.get_event_loop().time()
        self._session_id = event.session_id
        self._set_status("录音中…")
        q = asyncio.Queue()
        self._audio_queue = q
        self._session_queue = q
        ready_ev = asyncio.Event()
        self._session_ready = ready_ev
        asyncio.create_task(self._stream_start(gen, q, ready_ev))

    async def _stream_start(self, gen: int, q: asyncio.Queue, ready_ev: asyncio.Event):
        """启动 ASR 会话（流式模式下在录音开始时即创建）"""
        try:
            ok = await self._asr.start_session()
            if gen != self._session_gen:
                logger.debug("ASR 会话启动完成但会话已取消/更换 (gen=%d)，丢弃", gen)
                return
            if not ok:
                self._set_status("ASR 会话失败")
                self._recording = False
                self._audio_queue = None
                self._session_queue = None
                self._notify_watch_ui_state("error")
                return
            ready_ev.set()
            asyncio.create_task(self._stream_send_loop(q, gen))
        except Exception as e:
            logger.error("stream_start 异常: %s", e)
            if gen == self._session_gen:
                self._recording = False
                self._audio_queue = None
                self._session_queue = None
                self._set_status("ASR 会话失败")
                self._notify_watch_ui_state("error")
        finally:
            if gen == self._session_gen and not ready_ev.is_set():
                self._recording = False
                self._audio_queue = None
                self._session_queue = None

    def _handle_button_up(self, event: StateEvent):
        # button_up = 用户松开按钮，流式录音结束
        if (event.session_id is not None and self._session_id is not None
                and event.session_id != self._session_id):
            logger.warning(
                "忽略过期 button_up: session_id=%s != 当前 %s",
                event.session_id, self._session_id,
            )
            return
        if self._recording:
            self._recording = False
            logger.debug("收到 button_up，触发流结束")
            asyncio.create_task(self._stream_finish())

    def _handle_cancel_session(self):
        """取消当前录音/ASR 会话（手表右键清除）：清空文字、终止 ASR、回到就绪"""
        logger.debug("收到 cancel_session，取消本轮会话")
        self._session_gen += 1   # 作废在途的 ASR final / 自动成稿 / 流结束任务
        self._recording = False
        self._stream_finished = True
        self._clear_final_watchdog()
        self._drop_pending_audio()
        self._session_ready = asyncio.Event()
        # 终止 ASR 连接（不等待结果）
        asyncio.create_task(self._asr.stop())
        # 通知 UI 清空文字
        if self.on_session_cancelled:
            self.on_session_cancelled()
        self._set_status("就绪")

    def cancel_active(self):
        """桌面端「清除」按钮（在 asyncio 事件循环线程调用）：
        作废当前会话（含在途 ASR/成稿），清空文字，并通知手表回到待机"""
        self._handle_cancel_session()
        try:
            asyncio.create_task(self._ble.send_control(b'{"event":"cancel_session"}'))
        except Exception:
            logger.warning("通知设备取消失败", exc_info=True)

    def _on_audio_frame(self, frame: AudioFrame):
        # Accept frame if session matches, or if no session set yet
        if self._session_id is not None and frame.session_id != self._session_id:
            return
        if self._session_id is None:
            self._session_id = frame.session_id
            logger.debug("从音频帧设置 session_id=%d", self._session_id)

        if frame.is_end():
            logger.debug("收到结束帧")
            self._recording = False
            asyncio.create_task(self._stream_finish())
        elif not self._stream_finished:
            # 入队等待顺序发送（流已结束时丢弃，防止发给 ASR 报 duplicate end）
            if self._audio_queue is not None:
                self._audio_queue.put_nowait(frame.payload)

    async def _stream_send_loop(self, q: asyncio.Queue, gen: int):
        """队列消费者：按序逐帧发送音频到 ASR，直到收到 None 哨兵"""
        if q is None:
            return
        while True:
            chunk = await q.get()
            if chunk is None:
                break  # 哨兵：队列结束
            if gen != self._session_gen:
                continue  # 过期会话的残留帧不再发往 ASR
            await self._asr.send_audio(chunk, is_last=False)

    async def _stream_finish(self):
        """发送结束帧 + 等待 ASR 最终结果（可被 END 帧或 button_up 触发，防重复）"""
        if self._stream_finished:
            return
        self._stream_finished = True
        gen = self._session_gen
        q = self._session_queue
        ready_ev = self._session_ready
        # 录音结束、等待识别结果：切到“思考中”状态（紫色慢呼吸）
        self._set_status("识别中…")
        # 启动看门狗：若 final 丢失/为空/异常，超时后自动回到就绪，避免卡在紫色
        self._clear_final_watchdog()
        self._awaiting_final = True
        self._final_watchdog = asyncio.create_task(self._watch_final_timeout(gen))
        # 等 ASR 会话就绪（防短按时 _stream_start 尚未完成）
        try:
            await asyncio.wait_for(ready_ev.wait(), timeout=3.0)
        except asyncio.TimeoutError:
            if gen != self._session_gen:
                return  # 等待期间已取消/被新会话取代：保持取消方的状态
            logger.warning("ASR 会话未就绪（超时3s），跳过流结束")
            self._recording = False
            self._clear_final_watchdog()
            self._set_status("错误: ASR 会话超时")
            self._notify_watch_ui_state("error")
            return
        if gen != self._session_gen:
            return  # 已取消/被新会话取代：不要覆盖状态或动新会话的队列
        # 发哨兵等队列消费者结束（仅当前会话队列）
        if q is not None:
            q.put_nowait(None)
            if self._audio_queue is q:
                self._audio_queue = None
            if self._session_queue is q:
                self._session_queue = None
        try:
            if self._asr._ws and not self._asr._ws.closed:
                await self._asr.send_audio(b"", is_last=True)
                await self._asr.stop_session()
        except Exception as e:
            logger.warning("发送流结束失败: %s", e)

    def _clear_final_watchdog(self):
        self._awaiting_final = False
        wd = self._final_watchdog
        self._final_watchdog = None
        if wd is not None and not wd.done():
            wd.cancel()

    async def _watch_final_timeout(self, gen: int):
        """ASR final 看门狗：超时仍未收到识别结果时把状态复位到就绪"""
        try:
            await asyncio.sleep(ASR_FINAL_TIMEOUT)
        except asyncio.CancelledError:
            return
        if gen != self._session_gen:
            return
        if self._awaiting_final:
            self._awaiting_final = False
            logger.warning("等待识别结果超时（%.1fs），状态复位到就绪", ASR_FINAL_TIMEOUT)
            self._set_status("就绪")
            self._notify_watch_ui_state("error")

    def _notify_watch_ui_state(self, state: str):
        """通知手表 ui_state（失败不影响本机状态）"""
        try:
            asyncio.create_task(self._ble.send_ui_state(state))
        except Exception:
            logger.warning("通知设备 ui_state=%s 失败", state, exc_info=True)

    # _process_audio 已移除 — 改用流式发送 (_stream_start / _stream_finish)

    # ---- ASR 回调 ----

    def _on_asr_partial(self, text: str, gen: int = None):
        if gen is not None and gen != self._session_gen:
            return  # 过期会话的中间结果
        if self.on_partial_text:
            self.on_partial_text(text)

    def _on_asr_segment(self, segments, gen: int = None):
        """ASR 分句序列 — 供成稿提示词识别用户中途改口"""
        if gen is not None and gen != self._session_gen:
            return
        self._last_segments = segments or []

    async def polish_text(self, text: str) -> LLMTranslationResult:
        """手动「成稿」按钮入口 —— 与自动成稿走同一套参数和提示词。

        这样手动补救得到的结果才和自动成稿等价（含分句、温度、截断防护）。
        """
        return await self._translator.polish_final(
            text, self._auto_polish_prompt, self._last_segments)

    async def _auto_polish_text(self, text: str, segments: list):
        """自动成稿：成功返回 (成稿, True)，任何失败都返回 (原文, False)。

        失败一律静默：只写 logger.warning，不弹窗、不打断识别流程 ——
        语音输入是高频操作，任何打扰都会变成噪音。

        segments 由调用方传入（而不是直接读 self._last_segments）：
        _on_asr_final 会先把分句取走并清空，避免 8 秒成稿窗口内用户再次录音
        时新分句覆盖旧分句，导致旧请求用错上下文。
        """
        if not self._auto_polish_enabled:
            return text, False
        if not self._translator.is_configured:
            logger.debug("自动成稿跳过：LLM 未配置")
            return text, False

        # 正在等 LLM 成稿：保持“思考中”状态（与识别阶段同色，不闪烁）
        self._set_status("成稿中…")

        # 内层 HTTP 超时始终略小于外层总超时，让「HTTP 超时」先触发，
        # 否则用户把超时设成 >6s 时，内层硬编码的 6s 会静默封顶配置值
        http_timeout = max(1.0, self._auto_polish_timeout - 2.0)
        try:
            result = await asyncio.wait_for(
                self._translator.polish_final(
                    text, self._auto_polish_prompt, segments,
                    timeout=http_timeout),
                timeout=self._auto_polish_timeout,
            )
        except asyncio.TimeoutError:
            logger.warning("自动成稿超时（%.1fs），回退到原始文字",
                           self._auto_polish_timeout)
            return text, False
        except Exception as e:
            logger.warning("自动成稿异常，回退到原始文字: %s", e)
            return text, False

        if result.error:
            logger.warning("自动成稿失败，回退到原始文字: %s", result.error)
            return text, False
        polished = (result.text or "").strip()
        if not polished:
            logger.warning("自动成稿返回空内容，回退到原始文字")
            return text, False
        if self._looks_truncated(polished, text):
            logger.warning("自动成稿疑似被截断，回退到原始文字")
            return text, False
        return polished, True

    @staticmethod
    def _looks_truncated(polished: str, original: str) -> bool:
        """成稿是否疑似被 max_tokens 截断。

        截断产生的半截成稿比原文更糟。两个信号同时出现才判定：
        明显短于原文（不到一半），且结尾没有句末标点。
        """
        if not original:
            return False
        if len(polished) * 2 >= len(original):
            return False
        return polished[-1] not in "。！？!?"

    async def _on_asr_final(self, text: str, gen: int = None):
        """最终 ASR 结果（协程）；gen 为回调触发时的会话代际，过期结果一律丢弃"""
        if gen is None:
            gen = self._session_gen
        if gen != self._session_gen:
            logger.debug("忽略过期 ASR 最终结果 (gen=%d != %d)", gen, self._session_gen)
            return
        self._clear_final_watchdog()
        try:
            # 跳过无实际文本的结果（录音过短或噪音）—— 同样要复位状态，避免卡在思考色
            if text.startswith("{") and '"text"' not in text:
                logger.debug("ASR 返回空文本(录音过短), 跳过")
                self._set_status("就绪")
                self._notify_watch_ui_state("error")
                return

            logger.debug("ASR 最终结果: %s", text)

            if not text.strip():
                self._set_status("就绪")
                self._notify_watch_ui_state("error")
                return

            # 取走本轮分句并立即清空 —— 否则下一轮录音若服务端没返回分句，
            # 上一轮的分句会残留在 _last_segments 里污染本轮成稿
            segments = self._last_segments
            self._last_segments = []

            # 通知固件：识别完成、进入成稿（保持「识别中」状态）
            # 放在成稿之前 —— 成稿最长可能等 8 秒，先让设备端反馈状态
            try:
                await self._ble.send_ui_state("pending_confirmation")
            except Exception:
                logger.warning("通知设备 pending_confirmation 失败", exc_info=True)
            if gen != self._session_gen:
                logger.debug("会话已取消，丢弃识别结果")
                return

            # 自动成稿：成功用成稿，失败静默回退原文
            content, polished = await self._auto_polish_text(text, segments)
            if gen != self._session_gen:
                logger.debug("会话在成稿期间被取消，丢弃成稿结果")
                return

            # UI 预览（成稿或原文）
            if self.on_final_text:
                self.on_final_text(content)

            # 自动复制到剪贴板（用户手动 Ctrl+V 粘贴）
            if self.paste_on_final:
                if self.clipboard_callback:
                    self.clipboard_callback(content)
                    self._set_status("已复制（已润色）" if polished else "已复制")
                else:
                    self._set_status("复制失败")
            else:
                self._set_status("就绪")
        except Exception as e:
            if gen == self._session_gen:
                logger.exception("处理最终识别结果异常: %s", e)
                self._set_status(f"错误: {e}")
                self._notify_watch_ui_state("error")
            return

        if gen != self._session_gen:
            return
        # 通知固件：完成（手表显示绿色 Copied 后自动回待机）
        try:
            await self._ble.send_ui_state("ready")
        except Exception:
            logger.warning("通知设备 ready 失败", exc_info=True)

    def _on_asr_error(self, message: str, gen: int = None):
        if gen is not None and gen != self._session_gen:
            logger.debug("忽略过期 ASR 错误: %s", message)
            return
        logger.error("ASR 错误: %s", message)
        self._recording = False  # 防止录音状态卡死导致保活暂停
        self._clear_final_watchdog()
        self._set_status(f"错误: {message}")
        # 通知固件出错：手表显示 Failed 后自动回待机
        self._notify_watch_ui_state("error")
