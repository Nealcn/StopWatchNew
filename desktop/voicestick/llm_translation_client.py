"""LLM 翻译客户端 — 调用 OpenAI 兼容 API 翻译 ASR 识别文本"""
import asyncio
import json
import logging
from typing import Optional
from dataclasses import dataclass

import aiohttp

from .config import (
    DEFAULT_TRANSLATION_STYLE,
    TRANSLATION_STYLES,
    normalize_translation_style,
)

logger = logging.getLogger(__name__)


@dataclass
class LLMTranslationResult:
    text: str
    error: Optional[str] = None


def _segment_attr(seg, name: str, default=None):
    """读分句属性，兼容 dataclass 与 dict 两种形态"""
    if isinstance(seg, dict):
        return seg.get(name, default)
    return getattr(seg, name, default)


class LLMTranslationClient:
    """使用 LLM 实时翻译 ASR 识别文本"""

    def __init__(self, api_key: str = "", base_url: str = "",
                 model: str = "gpt-4o-mini", target_language: str = "English",
                 style: str = DEFAULT_TRANSLATION_STYLE,
                 extra_requirements: str = ""):
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._model = model
        self._target_language = target_language
        self._style = normalize_translation_style(style)
        self._extra_requirements = extra_requirements or ""
        self._session: Optional[aiohttp.ClientSession] = None

    def update_config(self, api_key: str, base_url: str, model: str, target_language: str,
                      style: str = DEFAULT_TRANSLATION_STYLE,
                      extra_requirements: str = ""):
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._model = model
        self._target_language = target_language
        self._style = normalize_translation_style(style)
        self._extra_requirements = extra_requirements or ""

    @property
    def is_configured(self) -> bool:
        return bool(self._api_key and self._base_url)

    async def complete(self, system_prompt: str, text: str,
                       temperature: Optional[float] = None,
                       max_tokens: Optional[int] = None,
                       timeout: float = 10.0) -> LLMTranslationResult:
        """通用 LLM 调用：给定 system prompt + 用户文本，返回生成结果

        temperature / max_tokens 为 None 时保持既有行为（temperature=0、不传 max_tokens），
        timeout 默认 10 秒与改动前一致 —— 供自动成稿单独调参而不影响翻译/手动润色链路。
        """
        if not self._api_key:
            return LLMTranslationResult("", error="API Key 未设置")
        if not self._base_url:
            return LLMTranslationResult("", error="API 地址未设置")

        url = self._chat_completions_url()
        if not url:
            return LLMTranslationResult("", error="无效的 API 地址")

        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }

        payload = {
            "model": self._model,
            "temperature": 0 if temperature is None else temperature,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": text},
            ],
        }
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens

        try:
            # 每次调用都创建新会话，避免跨事件循环复用导致 Timeout 异常
            if self._session:
                await self._session.close()
            self._session = aiohttp.ClientSession()
            resp = await asyncio.wait_for(
                self._session.post(url, json=payload, headers=headers), timeout=timeout
            )
            if resp.status != 200:
                body = await resp.text()
                resp.release()
                logger.warning("LLM API 返回 %d: %s", resp.status, body[:200])
                return LLMTranslationResult("", error=f"API 返回 {resp.status}")
            data = await resp.json()
            resp.release()
            choices = data.get("choices", [])
            if not choices:
                return LLMTranslationResult("", error="LLM 返回空结果")
            message = choices[0].get("message", {})
            content = message.get("content", "").strip()
            return LLMTranslationResult(text=content)
        except asyncio.TimeoutError:
            return LLMTranslationResult("", error="LLM 超时")
        except Exception as e:
            logger.warning("LLM 调用失败: %s", e)
            return LLMTranslationResult("", error=f"LLM 失败: {e}")

    async def translate(self, text: str, hotwords: list[str] = None) -> LLMTranslationResult:
        """翻译文本"""
        system_prompt = self._build_system_prompt(hotwords or [])
        result = await self.complete(system_prompt, text)
        if not result.error:
            logger.info("LLM 翻译: '%s' → '%s'", text[:50], result.text[:50])
        return result

    async def polish_final(self, text: str, system_prompt: str,
                           segments: Optional[list] = None,
                           temperature: float = 0.3,
                           max_tokens: int = 2048,
                           timeout: float = 6.0) -> LLMTranslationResult:
        """成稿：把口述整理成可直接发送的成稿。

        自动成稿（Coordinator）与手动「成稿」按钮共用这一个入口 ——
        两条路径必须走同一套参数，否则手动补救得不到与自动成稿等价的结果。

        segments 为 ASR 分句序列（含是否定稿、起止时间），渲染成上下文块
        追加到 user 消息尾部 —— 模型据此识别用户中途改口，只保留最后一版。

        timeout 默认 6 秒，小于 Coordinator 侧的总超时上限，
        使「HTTP 层超时」先于「整体超时」触发，回退日志更准确。
        """
        user_text = text
        seg_hint = self._render_segments(segments)
        if seg_hint:
            user_text = text + seg_hint

        result = await self.complete(system_prompt, user_text,
                                     temperature=temperature,
                                     max_tokens=max_tokens,
                                     timeout=timeout)
        if result.error:
            return result
        if not result.text.strip():
            return LLMTranslationResult("", error="LLM 返回空内容")
        logger.info("LLM 成稿: '%s' → '%s'", text[:50], result.text[:50])
        return result

    @staticmethod
    def _render_segments(segments: Optional[list]) -> str:
        """把分句序列渲染成提示词上下文块（无分句时返回空串）"""
        if not segments:
            return ""
        lines = []
        for i, seg in enumerate(segments):
            text = _segment_attr(seg, "text")
            definite = _segment_attr(seg, "definite", False)
            start = _segment_attr(seg, "start_time", 0)
            end = _segment_attr(seg, "end_time", 0)
            mark = "定稿" if definite else "未定"
            lines.append(f"[{i + 1}]({mark} {start}-{end}ms) {text}")
        if not lines:
            return ""
        return ("\n\n以下是语音识别出的分句序列（带时间戳和是否定稿标记）：\n"
                + "\n".join(lines)
                + "\n\n用户中途改口的地方，最终只保留最后那次改口后的版本；"
                  "被放弃的旧版本必须完全丢弃，不要两者都保留。")

    def _chat_completions_url(self) -> Optional[str]:
        base = self._base_url.rstrip("/ \n\r\t")
        if not base:
            return None
        if base.endswith("/chat/completions"):
            return base
        return f"{base}/chat/completions"

    def _build_system_prompt(self, hotwords: list[str]) -> str:
        prompt = (
            "You are a real-time speech translator.\n"
            f"Translate the user's text into {self._target_language}.\n"
            "Detect the source language automatically.\n"
            "Return only the translated text, with no explanations, quotes, prefixes, alternatives, or markdown.\n"
            "The text may come from live speech recognition and may contain minor recognition errors; "
            "infer the intended meaning when it is clear."
        )
        # 语气风格：只在基础提示词后追加寄存器/措辞指令，不覆盖“只输出译文”等硬约束
        style_key = normalize_translation_style(self._style)
        instruction = TRANSLATION_STYLES[style_key]["instruction"]
        if instruction:
            prompt += (
                "\n\nTarget style: " + instruction +
                " Apply this style only to wording and tone; preserve the full meaning "
                "and do not add, omit, or explain anything."
            )
        extra = (self._extra_requirements or "").strip()
        if extra:
            prompt += (
                "\n\nAdditional user requirements (still obey the translation-only rules above):\n"
                + extra
            )
        if hotwords:
            terms = [w.strip() for w in hotwords if w.strip()]
            if terms:
                prompt += "\n\nImportant terms that may appear:\n"
                prompt += "\n".join(f"- {t}" for t in terms)
        return prompt

    async def close(self):
        if self._session:
            await self._session.close()
            self._session = None

