#!/usr/bin/env python3
"""自动成稿自检脚本 — stub 掉 bleak/PyQt5 与 LLM 的 HTTP 层，驱动真实业务代码

用法：cd desktop && python verify_auto_polish.py

设计原则：只替换**最外层**的 IO（bleak / aiohttp），让 LLMTranslationClient、
Coordinator 的真实代码路径被执行 —— 否则测的是替身而不是实现。
"""
import asyncio
import json
import os
import shutil
import sys
import tempfile
import types
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# ---- stub bleak（coordinator/ble 链路的第三方依赖）----
# bleak 是包（ble.backends.device 等子模块），需构造完整的模块树
_bleak = types.ModuleType("bleak")
_bleak.__path__ = []
_bleak.BleakClient = object
_bleak.BleakScanner = object
sys.modules.setdefault("bleak", _bleak)

for _name in ("bleak.backends", "bleak.backends.device", "bleak.exc"):
    _mod = types.ModuleType(_name)
    _mod.__path__ = []
    sys.modules.setdefault(_name, _mod)

sys.modules["bleak.backends.device"].BLEDevice = object
sys.modules["bleak.exc"].BleakError = Exception

from voicestick.coordinator import Coordinator  # noqa: E402
from voicestick import coordinator as coord_mod  # noqa: E402
from voicestick import asr_protocol as proto  # noqa: E402
from voicestick.asr_protocol import AsrSegment  # noqa: E402
from voicestick.llm_translation_client import LLMTranslationClient  # noqa: E402
from voicestick import llm_translation_client as llm_mod  # noqa: E402


# ==================== LLM HTTP 层替身 ====================

class FakeResp:
    """模拟 aiohttp 响应"""

    def __init__(self, status=200, content="成稿结果", body=""):
        self.status = status
        self._content = content
        self._body = body

    async def json(self):
        return {"choices": [{"message": {"content": self._content}}]}

    async def text(self):
        return self._body

    def release(self):
        pass


class FakeSession:
    """模拟 aiohttp.ClientSession —— 记录请求体，按脚本设定返回结果"""

    def __init__(self, responder):
        self._responder = responder
        self.closed = False

    def post(self, url, json=None, headers=None):
        CAPTURED["last_payload"] = json
        resp = self._responder(json)

        class Ctx:
            """真实 aiohttp 的 _RequestContextManager 既可 await 也可 async with"""

            def __await__(self):
                return self._run().__await__()

            async def _run(self):
                if asyncio.iscoroutine(resp):
                    return await resp
                if isinstance(resp, Exception):
                    raise resp
                return resp

            async def __aenter__(self):
                return await self._run()

            async def __aexit__(self, *a):
                return False

        return Ctx()

    async def close(self):
        self.closed = True


RESPONDER = {"fn": lambda payload: FakeResp(content="成稿结果")}
CAPTURED = {}


def patch_llm_http(responder):
    """把 LLMTranslationClient 用的 aiohttp.ClientSession 换成 FakeSession"""
    RESPONDER["fn"] = responder
    CAPTURED.clear()

    def factory(*a, **kw):
        return FakeSession(RESPONDER["fn"])

    llm_mod.aiohttp.ClientSession = factory
    return CAPTURED


# ==================== Coordinator 替身 ====================

class FakeBle:
    """记录下发顺序的假 BLE"""

    def __init__(self):
        self.device_name = "VS-TEST"
        self.is_connected = True
        self.calls = []

    async def send_ui_state(self, state: str, text: str = ""):
        self.calls.append(("ui_state", state))

    async def send_control(self, data: bytes):
        self.calls.append(("control", data.decode("utf-8", "replace")))

    async def disconnect(self):
        pass


class FakeAsr:
    def __init__(self):
        self.on_partial = None
        self.on_final = None
        self.on_segment = None
        self.on_error = None

    async def stop(self):
        pass


def make_coordinator(configured=True):
    """构造测试用 Coordinator（真实 Coordinator + 真实 LLMTranslationClient）"""
    ble = FakeBle()
    asr = FakeAsr()
    coord = Coordinator(ble, asr)
    if configured:
        coord._translator.update_config("test-key", "https://example.invalid/v1",
                                         "gpt-4o-mini", "English")
    else:
        coord._translator.update_config("", "", "gpt-4o-mini", "English")
    return coord, ble, asr


# ==================== 断言工具 ====================

PASSED = []
FAILED = []


def check(name, condition, detail=""):
    if condition:
        PASSED.append(name)
        print(f"  [PASS] {name}")
    else:
        FAILED.append((name, detail))
        print(f"  [FAIL] {name}  {detail}")


async def run_final(coord, text):
    """跑一次 _on_asr_final，返回 (剪贴板内容, 预览内容, 状态列表, 调用顺序)"""
    clipboard = {}
    preview = {}
    statuses = []
    order = []
    coord.clipboard_callback = lambda t: clipboard.__setitem__("text", t)
    coord.on_final_text = lambda t: preview.__setitem__("text", t)
    coord.on_status = lambda s: statuses.append(s)

    orig_ui = coord._ble.send_ui_state
    orig_pf = coord._translator.polish_final

    async def spy_ui(state, t=""):
        order.append("ui_state")
        await orig_ui(state, t)

    async def spy_pf(*a, **kw):
        order.append("llm")
        return await orig_pf(*a, **kw)

    coord._ble.send_ui_state = spy_ui
    coord._translator.polish_final = spy_pf
    try:
        await coord._on_asr_final(text)
    finally:
        coord._ble.send_ui_state = orig_ui
        coord._translator.polish_final = orig_pf
    return clipboard.get("text"), preview.get("text"), statuses, order


# ==================== 用例 ====================

async def case_success():
    """成稿成功：剪贴板为成稿、状态含（已润色）、固件通知早于成稿"""
    print("\n[用例] 成稿成功路径")
    patch_llm_http(lambda payload: FakeResp(content="后天下午三点与客户开会。"))
    coord, ble, asr = make_coordinator()

    clip, prev, statuses, order = await run_final(
        coord, "呃这个那个，明天吧不对，后天")

    check("成功-剪贴板为成稿", clip == "后天下午三点与客户开会。", f"实际={clip!r}")
    check("成功-预览为成稿", prev == "后天下午三点与客户开会。", f"实际={prev!r}")
    check("成功-状态含（已润色）",
          any("（已润色）" in s for s in statuses), f"状态={statuses}")
    check("成功-成稿等待期间发出成稿中状态（思考色）",
          any(s == "成稿中…" for s in statuses), f"状态={statuses}")
    check("成功-固件通知早于成稿调用",
          order and order[0] == "ui_state" and "llm" in order, f"顺序={order}")


async def case_fallbacks():
    """全部回退路径"""
    print("\n[用例] 回退路径矩阵")

    # 1) LLM 未配置 —— 不该发出任何 HTTP 请求
    def boom(payload):
        raise AssertionError("未配置时不应发起 HTTP 请求")
    patch_llm_http(boom)
    coord, ble, asr = make_coordinator(configured=False)
    clip, prev, statuses, _ = await run_final(coord, "原始文字")
    check("回退-未配置→用原文", clip == "原始文字", f"实际={clip!r}")
    check("回退-未配置→无（已润色）", not any("（已润色）" in s for s in statuses))

    # 2) 开关关闭 —— 不该发出任何 HTTP 请求
    patch_llm_http(boom)
    coord, ble, asr = make_coordinator()
    coord.set_auto_polish(False, coord._auto_polish_prompt, coord._auto_polish_timeout)
    clip, prev, statuses, _ = await run_final(coord, "原始文字")
    check("回退-开关关闭→用原文", clip == "原始文字", f"实际={clip!r}")
    check("回退-开关关闭→无（已润色）", not any("（已润色）" in s for s in statuses))

    # 3) 各种错误响应
    for label, status, body in (("401", 401, '{"error":"invalid key"}'),
                                 ("402", 402, '{"error":"insufficient balance"}'),
                                 ("5xx", 500, "server error")):
        patch_llm_http(lambda payload, s=status, b=body: FakeResp(status=s, body=b))
        coord, ble, asr = make_coordinator()
        clip, prev, statuses, _ = await run_final(coord, "原始文字")
        check(f"回退-{label}→用原文", clip == "原始文字", f"实际={clip!r}")
        check(f"回退-{label}→无（已润色）",
              not any("（已润色）" in s for s in statuses))

    # 4) 连接失败
    def conn_error(payload):
        raise ConnectionError("Cannot connect to host example.invalid:443")
    patch_llm_http(conn_error)
    coord, ble, asr = make_coordinator()
    clip, prev, statuses, _ = await run_final(coord, "原始文字")
    check("回退-连接失败→用原文", clip == "原始文字", f"实际={clip!r}")
    check("回退-连接失败→无（已润色）",
          not any("（已润色）" in s for s in statuses))

    # 5) 返回空内容
    patch_llm_http(lambda payload: FakeResp(content="   "))
    coord, ble, asr = make_coordinator()
    clip, prev, statuses, _ = await run_final(coord, "原始文字")
    check("回退-空内容→用原文", clip == "原始文字", f"实际={clip!r}")
    check("回退-空内容→无（已润色）",
          not any("（已润色）" in s for s in statuses))

    # 6) 超时（外层 wait_for 触发）
    async def slow(payload):
        await asyncio.sleep(5)
        return FakeResp(content="成稿")
    patch_llm_http(slow)
    coord, ble, asr = make_coordinator()
    coord.set_auto_polish(True, coord._auto_polish_prompt, 0.05)
    clip, prev, statuses, _ = await run_final(coord, "原始文字")
    check("回退-超时→用原文", clip == "原始文字", f"实际={clip!r}")
    check("回退-超时→无（已润色）",
          not any("（已润色）" in s for s in statuses))

    # 7) 意料之外的异常也不能中断流程
    def kaboom(payload):
        raise RuntimeError("意外异常")
    patch_llm_http(kaboom)
    coord, ble, asr = make_coordinator()
    clip, prev, statuses, _ = await run_final(coord, "原始文字")
    check("回退-异常→用原文", clip == "原始文字", f"实际={clip!r}")
    check("回退-异常→无（已润色）",
          not any("（已润色）" in s for s in statuses))


async def case_asr_response():
    """ASR 响应解析层：含 utterances 的响应触发 on_segment"""
    print("\n[用例] ASR 响应解析层")
    from voicestick import asr_protocol as proto

    payload = ('{"result":{"text":"明天不对后天","utterances":['
               '{"text":"明天","definite":false,"start_time":0,"end_time":900},'
               '{"text":"后天","definite":true,"start_time":900,"end_time":1800}]}}')
    segs = proto.parse_utterances(payload)
    check("解析-返回 2 个分句", len(segs) == 2, f"实际={len(segs)}")
    if len(segs) == 2:
        check("解析-分句文本", segs[0].text == "明天" and segs[1].text == "后天")
        check("解析-definite 标记", segs[0].definite is False and segs[1].definite is True)
        check("解析-起止时间", segs[1].start_time == 900 and segs[1].end_time == 1800)

    # 非 JSON / 无 utterances → 空列表且不抛异常
    check("解析-非 JSON 返回空", proto.parse_utterances("not json") == [])
    check("解析-空串返回空", proto.parse_utterances("") == [])
    check("解析-无 utterances 返回空",
          proto.parse_utterances('{"result":{"text":"x"}}') == [])

    # 经 AsrClient._handle_event 触发 on_segment
    from voicestick.asr_client import AsrClient
    client = AsrClient.__new__(AsrClient)
    client.on_partial = None
    client.on_final = None
    client.on_segment = None
    client.on_error = None
    got = []
    finals = []
    client.on_segment = lambda segs: got.append(segs)
    client.on_final = lambda t: finals.append(t)
    ev = proto.AsrEventResponse(event_id=proto.EVENT_ASR_RESPONSE,
                                payload_text=payload)
    client._handle_event(ev)
    check("解析-on_segment 被触发", len(got) == 1, f"实际={len(got)}")
    check("解析-on_final 仍收到完整文本",
          finals and finals[0] == "明天不对后天", f"实际={finals}")


async def case_segments():
    """分句路径：on_segment 触发、_last_segments 填充、user 消息含分句块"""
    print("\n[用例] 分句路径")
    captured = patch_llm_http(lambda payload: FakeResp(content="后天下午三点与客户开会。"))
    coord, ble, asr = make_coordinator()

    segs = [AsrSegment(text="明天", definite=False, start_time=0, end_time=900),
            AsrSegment(text="后天", definite=True, start_time=900, end_time=1800)]
    coord._on_asr_segment(segs)
    check("分句-_last_segments 已填充", coord._last_segments == segs)

    await run_final(coord, "原始文字")

    payload = captured.get("last_payload")
    check("分句-已捕获请求体", payload is not None)
    if payload:
        user_msg = payload["messages"][1]["content"]
        check("分句-user 消息含分句块", "分句序列" in user_msg, f"msg={user_msg!r}")
        check("分句-分句文本在消息里", "后天" in user_msg)
        check("分句-定稿标记存在", "定稿" in user_msg)
        check("分句-temperature=0.3", payload.get("temperature") == 0.3,
              f"实际={payload.get('temperature')}")
        check("分句-max_tokens=2048", payload.get("max_tokens") == 2048,
              f"实际={payload.get('max_tokens')}")

    # 无分句时成稿不中断，且 user 消息等于原文
    captured2 = patch_llm_http(lambda payload: FakeResp(content="成稿"))
    coord2, ble2, asr2 = make_coordinator()
    clip, prev, statuses, _ = await run_final(coord2, "原始文字")
    check("分句-缺失时成稿不中断", clip == "成稿", f"实际={clip!r}")
    payload2 = captured2.get("last_payload")
    if payload2:
        check("分句-缺失时 user 消息等于原文",
              payload2["messages"][1]["content"] == "原始文字",
              f"msg={payload2['messages'][1]['content']!r}")


async def case_truncation():
    """截断防护：成稿明显短于原文且标点未闭合 → 回退"""
    print("\n[用例] 截断防护")
    patch_llm_http(lambda payload: FakeResp(content="后天下午三点与客户"))
    coord, ble, asr = make_coordinator()
    long_text = ("这是一段相当长的原始识别文字，包含很多内容用来触发截断检测逻辑，"
                 "让长度明显超过成稿的两倍，" * 2)
    clip, prev, statuses, _ = await run_final(coord, long_text)
    check("截断-短且未闭合→回退原文", clip == long_text, f"实际={clip!r}")
    check("截断-无（已润色）", not any("（已润色）" in s for s in statuses))

    # 成稿虽短但标点闭合 → 不应回退
    patch_llm_http(lambda payload: FakeResp(content="短句。"))
    coord2, ble2, asr2 = make_coordinator()
    long_text2 = ("这是一段相当长的原始识别文字，包含很多内容用来触发截断检测逻辑，"
                  "让长度明显超过成稿的两倍，" * 2)
    clip2, prev2, statuses2, _ = await run_final(coord2, long_text2)
    check("截断-短但标点闭合→采用成稿", clip2 == "短句。", f"实际={clip2!r}")


async def case_llm_defaults():
    """LLM 客户端默认行为不变：temperature=0、不带 max_tokens"""
    print("\n[用例] LLM 客户端默认行为")
    captured = patch_llm_http(lambda payload: FakeResp(content="x"))
    client = LLMTranslationClient("k", "https://example.invalid/v1")
    await client.complete("sys", "hello")
    payload = captured.get("last_payload")
    check("默认-temperature=0", payload.get("temperature") == 0,
          f"实际={payload.get('temperature')}")
    check("默认-不带 max_tokens", "max_tokens" not in payload)


async def case_status_marker():
    """状态标记不影响悬浮球的配色与 busy 判定"""
    print("\n[用例] 状态标记与悬浮球逻辑")
    # floatball 依赖 PyQt5，此处直接验证其 busy 判定所依据的关键词集合
    import re
    src_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "voicestick", "ui", "floatball.py")
    with open(src_path, encoding="utf-8") as f:
        src = f.read()
    check("floatball-已排除（已润色）标记",
          'replace("（已润色）", "")' in src)
    check("app-已复制判定改用 startswith",
          'status.startswith("已复制")' in open(
              os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "voicestick", "app.py"), encoding="utf-8").read())


async def case_merged_polish():
    """合并后：手动成稿与自动成稿走同一套参数和提示词"""
    print("\n[用例] 手动成稿与自动成稿一致性")
    from voicestick.config import DEFAULT_AUTO_POLISH_PROMPT

    # 1) 提示词契约：不得回答用户提出的问题，且最小必要整理、不润色改写
    p = DEFAULT_AUTO_POLISH_PROMPT
    check("提示词-声明不是对话助手", "不是「对话助手」" in p or "不是对话助手" in p)
    check("提示词-要求不回答问题", "不要回答它" in p and "不要执行它" in p)
    check("提示词-问句保持问句", "疑问句仍然是疑问句" in p)
    check("提示词-不得补全想要的回复", "不要补全它想得到的回复" in p)
    check("提示词-最小必要整理、不润色扩写总结",
          "最小必要的整理" in p and "不要润色、扩写、总结或改写原意" in p,
          f"prompt={p[:80]!r}")
    check("提示词-尽量保留原话措辞语序",
          "尽量沿用原文的措辞、语序和语气" in p
          and "不要调整句子结构" in p and "不要压缩或概括" in p)
    check("提示词-只去明显无意义语气词，拿不准保留原文",
          "只去掉明显无意义的语气词" in p and "拿不准时保留原文" in p)
    check("提示词-列表仅在明确口述清单时整理且沿用原话",
          "只有用户明确在口述清单或步骤时" in p
          and "不要为了排版重写句子" in p)
    check("提示词-总原则宁可少改不可改变原意",
          "宁可少改，不可改变原意" in p and "不确定是否该改时，保留原样" in p)

    # 2) 手动成稿入口复用 polish_final，且带上当前分句
    captured = patch_llm_http(lambda payload: FakeResp(content="后天提醒我。"))
    coord, ble, asr = make_coordinator()
    segs = [AsrSegment(text="明天", definite=False, start_time=0, end_time=900),
            AsrSegment(text="后天", definite=True, start_time=900, end_time=1800)]
    coord._on_asr_segment(segs)

    result = await coord.polish_text("明天不对，后天提醒我。")
    payload = captured.get("last_payload")
    check("手动成稿-返回成功", result.error is None and result.text == "后天提醒我。",
          f"实际={result}")
    if payload:
        user_msg = payload["messages"][1]["content"]
        check("手动成稿-带分句", "分句序列" in user_msg and "后天" in user_msg,
              f"msg={user_msg[:80]!r}")
        check("手动成稿-temperature=0.3", payload.get("temperature") == 0.3)
        check("手动成稿-max_tokens=2048", payload.get("max_tokens") == 2048)

    # 3) 自动与手动使用同一份 system prompt
    captured2 = patch_llm_http(lambda payload: FakeResp(content="成稿"))
    coord2, ble2, asr2 = make_coordinator()
    coord2._on_asr_segment(segs)
    await coord2.polish_text("文本")
    manual_sys = captured2.get("last_payload", {}).get("messages", [{}])[0].get("content")

    captured3 = patch_llm_http(lambda payload: FakeResp(content="成稿"))
    coord3, ble3, asr3 = make_coordinator()
    coord3._on_asr_segment(segs)
    await coord3._on_asr_final("文本")
    auto_sys = captured3.get("last_payload", {}).get("messages", [{}])[0].get("content")

    check("自动与手动使用同一 system prompt", manual_sys == auto_sys and bool(manual_sys))


async def case_segments_isolation():
    """分句跨轮不残留"""
    print("\n[用例] 分句跨轮隔离")
    patch_llm_http(lambda payload: FakeResp(content="成稿"))
    coord, ble, asr = make_coordinator()

    # 第一轮有分句
    coord._on_asr_segment([AsrSegment(text="明天", definite=False),
                           AsrSegment(text="后天", definite=True)])
    await coord._on_asr_final("第一轮")
    check("分句-第一轮后被清空", coord._last_segments == [],
          f"实际={coord._last_segments}")

    # 第二轮没有分句
    captured = patch_llm_http(lambda payload: FakeResp(content="成稿"))
    await coord._on_asr_final("第二轮")
    user_msg = captured.get("last_payload", {}).get("messages", [{}, {"content": ""}])[1]["content"]
    check("分句-第二轮不含第一轮分句", "分句序列" not in user_msg and "明天" not in user_msg,
          f"msg={user_msg[:80]!r}")
    check("分句-第二轮 user 消息就是原文", user_msg == "第二轮", f"msg={user_msg!r}")


async def case_generic_response_segments():
    """通用响应格式（MESSAGE_RESPONSE）也要解析分句"""
    print("\n[用例] 通用响应格式解析分句")
    from voicestick import asr_protocol as proto
    from voicestick.asr_client import AsrClient

    client = AsrClient.__new__(AsrClient)
    client.on_partial = None
    client.on_final = None
    client.on_segment = None
    client.on_error = None
    got, finals = [], []
    client.on_segment = lambda segs: got.append(segs)
    client.on_final = lambda t: finals.append(t)

    raw = ('{"result":{"text":"后天提醒我","utterances":['
           '{"text":"明天","definite":false,"start_time":0,"end_time":900},'
           '{"text":"后天","definite":true,"start_time":900,"end_time":1800}]}}')
    resp = proto.AsrResponse(is_error=False, is_final=True,
                             text="后天提醒我", raw=raw)
    client._handle_asr_response(resp)
    check("通用格式-on_segment 被触发", len(got) == 1, f"实际={len(got)}")
    check("通用格式-分句数量", got and len(got[0]) == 2)
    check("通用格式-on_final 收到文本", finals == ["后天提醒我"], f"实际={finals}")


async def case_thinking_statuses():
    """状态流转：录音结束进入识别中（思考色），成稿中同色不闪"""
    print("\n[用例] 识别/成稿阶段状态文案")
    coord, ble, asr = make_coordinator()
    asr._ws = types.SimpleNamespace(closed=True)
    coord._session_ready.set()
    statuses = []
    coord.on_status = statuses.append
    await coord._stream_finish()
    check("流结束发出「识别中…」", statuses == ["识别中…"], f"状态={statuses}")

    coord2, ble2, asr2 = make_coordinator()
    coord2._session_ready.clear()
    statuses2 = []
    coord2.on_status = statuses2.append
    orig_wait = asyncio.wait_for

    async def short_wait(aw, timeout):
        return await orig_wait(aw, timeout=0.02)

    asyncio.wait_for = short_wait
    try:
        await coord2._stream_finish()
    finally:
        asyncio.wait_for = orig_wait
    check("会话未就绪超时→识别中后转为错误状态",
          statuses2 and statuses2[0] == "识别中…"
          and statuses2[-1].startswith("错误"),
          f"状态={statuses2}")

    # 空/异常格式 final：必须复位到就绪，不能卡在紫色思考态
    coord3, _, _ = make_coordinator()
    statuses3 = []
    coord3.on_status = statuses3.append
    await coord3._on_asr_final('{"foo": 1}')
    check("无 text 的 JSON final 也会复位到就绪",
          statuses3 == ["就绪"], f"状态={statuses3}")
    coord4, _, _ = make_coordinator()
    statuses4 = []
    coord4.on_status = statuses4.append
    await coord4._on_asr_final("   ")
    check("空白 final 复位到就绪", statuses4 == ["就绪"], f"状态={statuses4}")

    # ASR 客户端：final 文本为空也要触发 on_final("")
    from voicestick.asr_client import AsrClient
    client = AsrClient.__new__(AsrClient)
    client.on_partial = None
    client.on_segment = None
    client.on_error = None
    finals = []
    client.on_final = lambda t: finals.append(t)
    client._handle_event(proto.AsrEventResponse(
        event_id=proto.EVENT_ASR_RESPONSE, payload_text=""))
    check("事件格式空 final 触发 on_final('')", finals == [""], f"实际={finals}")
    finals.clear()
    client._handle_asr_response(proto.AsrResponse(
        is_error=False, is_final=True, text="", raw=""))
    check("通用格式空 final 触发 on_final('')", finals == [""], f"实际={finals}")

    # final 丢失看门狗：超时自动回到就绪（缩短超时常量测试）
    old_timeout = coord_mod.ASR_FINAL_TIMEOUT
    coord_mod.ASR_FINAL_TIMEOUT = 0.05
    try:
        coord5, _, asr5 = make_coordinator()
        asr5._ws = types.SimpleNamespace(closed=True)
        coord5._session_ready.set()
        statuses5 = []
        coord5.on_status = statuses5.append
        await coord5._stream_finish()
        check("看门狗：流结束先进入识别中",
              statuses5 == ["识别中…"], f"状态={statuses5}")
        await asyncio.sleep(0.15)
        check("看门狗：final 丢失超时后自动复位到就绪",
              statuses5 == ["识别中…", "就绪"], f"状态={statuses5}")

        coord6, _, asr6 = make_coordinator()
        asr6._ws = types.SimpleNamespace(closed=True)
        coord6._session_ready.set()
        statuses6 = []
        coord6.on_status = statuses6.append
        await coord6._stream_finish()
        await coord6._on_asr_final("")
        await asyncio.sleep(0.15)
        check("看门狗：收到 final 后取消，不会重复复位",
              statuses6 == ["识别中…", "就绪"], f"状态={statuses6}")
    finally:
        coord_mod.ASR_FINAL_TIMEOUT = old_timeout


def case_prompt_migration():
    """旧版默认成稿提示词自动升级，自定义提示词保留。"""
    from voicestick.config import (
        AppConfig, DEFAULT_AUTO_POLISH_PROMPT, LEGACY_AUTO_POLISH_PROMPTS,
    )
    tmp = Path(tempfile.mkdtemp(prefix="vs_polish_migrate_"))
    old_path = AppConfig.CONFIG_PATH
    try:
        p = tmp / "config.json"
        AppConfig.CONFIG_PATH = p
        check("覆盖两版历史默认提示词", len(LEGACY_AUTO_POLISH_PROMPTS) == 2,
              f"n={len(LEGACY_AUTO_POLISH_PROMPTS)}")
        check("当前默认不在历史列表中",
              DEFAULT_AUTO_POLISH_PROMPT.strip() not in LEGACY_AUTO_POLISH_PROMPTS)
        for idx, legacy in enumerate(LEGACY_AUTO_POLISH_PROMPTS):
            p.write_text(json.dumps({
                "auto_polish_prompt": legacy,
            }, ensure_ascii=False), encoding="utf-8")
            cfg = AppConfig.load()
            check(f"历史默认提示词 #{idx + 1} 加载时自动升级为当前默认",
                  cfg.auto_polish_prompt == DEFAULT_AUTO_POLISH_PROMPT,
                  f"prompt={cfg.auto_polish_prompt[:40]!r}")
        p.write_text(json.dumps({
            "auto_polish_prompt": "我的自定义成稿提示词",
        }, ensure_ascii=False), encoding="utf-8")
        cfg2 = AppConfig.load()
        check("自定义成稿提示词不会被迁移覆盖",
              cfg2.auto_polish_prompt == "我的自定义成稿提示词",
              f"prompt={cfg2.auto_polish_prompt!r}")
        p.write_text(json.dumps({
            "auto_polish_prompt": DEFAULT_AUTO_POLISH_PROMPT,
        }, ensure_ascii=False), encoding="utf-8")
        cfg3 = AppConfig.load()
        check("当前默认提示词加载后保持不变",
              cfg3.auto_polish_prompt == DEFAULT_AUTO_POLISH_PROMPT)
        check("当前默认提示词包含不回答问题/疑问句保持规则",
              "不是「对话助手」" in DEFAULT_AUTO_POLISH_PROMPT
              and "不要回答它" in DEFAULT_AUTO_POLISH_PROMPT
              and "疑问句仍然是疑问句" in DEFAULT_AUTO_POLISH_PROMPT)
        # 旧配置缺 show_polish_button 字段时默认显示成稿按钮
        p.write_text(json.dumps({
            "enable_auto_polish": False,
            "auto_polish_prompt": "自定义",
        }, ensure_ascii=False), encoding="utf-8")
        cfg4 = AppConfig.load()
        check("旧配置缺 show_polish_button 时默认显示成稿按钮",
              cfg4.show_polish_button is True and cfg4.enable_auto_polish is False,
              f"show={cfg4.show_polish_button} auto={cfg4.enable_auto_polish}")
        c = AppConfig()
        check("新增 show_polish_button 默认 True、与 enable_auto_polish 独立",
              c.show_polish_button is True and c.enable_auto_polish is True)
        app_src = open(os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "voicestick", "app.py"),
            encoding="utf-8").read()
        check("app 用独立 show_polish_button 控制成稿按钮显隐",
              app_src.count("set_polish_enabled(self._config.show_polish_button)") == 2,
              f"count={app_src.count('set_polish_enabled(self._config.show_polish_button)')}")
        check("自动成稿仍由 enable_auto_polish 独立控制",
              app_src.count("enabled=self._config.enable_auto_polish") >= 2)
    finally:
        AppConfig.CONFIG_PATH = old_path
        shutil.rmtree(tmp, ignore_errors=True)


async def main():
    await case_success()
    await case_fallbacks()
    await case_asr_response()
    await case_segments()
    await case_truncation()
    await case_llm_defaults()
    await case_status_marker()
    await case_merged_polish()
    await case_segments_isolation()
    await case_generic_response_segments()
    await case_thinking_statuses()
    case_prompt_migration()

    print(f"\n{'=' * 46}")
    print(f"通过 {len(PASSED)} 项，失败 {len(FAILED)} 项")
    if FAILED:
        print("\n失败明细：")
        for name, detail in FAILED:
            print(f"  - {name}  {detail}")
        sys.exit(1)
    print("全部通过 ✓")


if __name__ == "__main__":
    asyncio.run(main())
