#!/usr/bin/env python3
"""翻译语气风格 + 补充要求 自检脚本

用法：cd desktop && python verify_translation.py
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

# ---- stub bleak（coordinator 构造时依赖）----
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

from PyQt5.QtWidgets import QApplication  # noqa: E402

app = QApplication(sys.argv)

from voicestick.config import (  # noqa: E402
    AppConfig,
    DEFAULT_TRANSLATION_STYLE,
    TRANSLATION_STYLES,
    normalize_translation_style,
)
from voicestick.llm_translation_client import (  # noqa: E402
    LLMTranslationClient,
    LLMTranslationResult,
)
from voicestick.coordinator import Coordinator  # noqa: E402
from voicestick.ui.settings import SettingsDialog  # noqa: E402

PASSED = []
FAILED = []

BASE_RULES = (
    "You are a real-time speech translator.",
    "Return only the translated text, with no explanations",
    "Detect the source language automatically.",
)


def check(name, cond, detail=""):
    if cond:
        PASSED.append(name)
        print(f"  [PASS] {name}")
    else:
        FAILED.append((name, detail))
        print(f"  [FAIL] {name}  {detail}")


def case_styles_and_config():
    print("\n[用例] 语气预设与配置默认值")
    check("提供 4 种语气风格", len(TRANSLATION_STYLES) == 4,
          f"keys={list(TRANSLATION_STYLES)}")
    check("包含跟随原文/口语自然/书面正式/商务简洁",
          set(TRANSLATION_STYLES) == {"follow", "casual", "formal", "business"})
    check("风格中文名正确",
          [meta["name"] for meta in TRANSLATION_STYLES.values()]
          == ["跟随原文", "口语自然", "书面正式", "商务简洁"])
    check("默认风格为跟随原文", DEFAULT_TRANSLATION_STYLE == "follow")
    check("未知风格回退跟随原文",
          normalize_translation_style("nope") == "follow"
          and normalize_translation_style("") == "follow"
          and normalize_translation_style(None) == "follow")
    check("跟随原文不追加风格指令",
          TRANSLATION_STYLES["follow"]["instruction"] == "")
    check("三种语气指令互不相同",
          len({TRANSLATION_STYLES[k]["instruction"]
               for k in ("casual", "formal", "business")}) == 3)

    c = AppConfig()
    check("config 默认 translation_style=follow",
          c.translation_style == "follow", f"{c.translation_style!r}")
    check("config 默认 translation_extra 为空",
          c.translation_extra == "", f"{c.translation_extra!r}")

    tmp = Path(tempfile.mkdtemp(prefix="vs_trans_cfg_"))
    old_path = AppConfig.CONFIG_PATH
    try:
        p = tmp / "config.json"
        p.write_text(json.dumps({"translation_target": "Japanese"}),
                     encoding="utf-8")
        AppConfig.CONFIG_PATH = p
        old_cfg = AppConfig.load()
        check("旧配置无新字段时默认跟随原文且补充要求为空",
              old_cfg.translation_style == "follow"
              and old_cfg.translation_extra == ""
              and old_cfg.translation_target == "Japanese")
        p.write_text(json.dumps({
            "translation_style": "formal",
            "translation_extra": "人名保留拼音",
        }), encoding="utf-8")
        new_cfg = AppConfig.load()
        check("配置可读取语气风格与补充要求",
              new_cfg.translation_style == "formal"
              and new_cfg.translation_extra == "人名保留拼音")
    finally:
        AppConfig.CONFIG_PATH = old_path
        shutil.rmtree(tmp, ignore_errors=True)


def case_prompt_building():
    print("\n[用例] 翻译提示词拼装：基础规则 + 语气 + 补充要求 + 热词")
    client = LLMTranslationClient("k", "https://example.invalid/v1",
                                  "gpt-4o-mini", "English")
    follow_prompt = client._build_system_prompt([])
    check("跟随原文仅使用基础提示词（无 Target style 段）",
          all(r in follow_prompt for r in BASE_RULES)
          and "Target style:" not in follow_prompt
          and "Additional user requirements" not in follow_prompt)
    check("基础提示词包含目标语言与识别容错说明",
          "into English." in follow_prompt
          and "minor recognition errors" in follow_prompt)

    prompts = {}
    for key in ("casual", "formal", "business"):
        client.update_config("k", "https://example.invalid/v1", "gpt-4o-mini",
                             "English", style=key)
        p = client._build_system_prompt([])
        prompts[key] = p
        check(f"{key} 追加对应风格指令",
              "Target style:" in p
              and TRANSLATION_STYLES[key]["instruction"] in p)
        check(f"{key} 仍保留全部基础硬约束",
              p.startswith("You are a real-time speech translator.")
              and all(r in p for r in BASE_RULES),
              f"p={p[:80]!r}")
        check(f"{key} 声明只改措辞语气、不增删解释",
              "Apply this style only to wording and tone" in p
              and "do not add, omit, or explain anything" in p)
    check("不同风格的提示词互不相同",
          len({prompts["casual"], prompts["formal"], prompts["business"]}) == 3)

    # 口语/书面指令语义检查
    check("口语自然指令包含 conversational",
          "conversational" in TRANSLATION_STYLES["casual"]["instruction"])
    check("书面正式指令包含 formal written",
          "formal written" in TRANSLATION_STYLES["formal"]["instruction"])
    check("商务简洁指令包含 concise",
          "concise" in TRANSLATION_STYLES["business"]["instruction"])

    # 补充要求：去首尾空白，空值不追加
    client.update_config("k", "https://example.invalid/v1", "gpt-4o-mini",
                         "English", style="business",
                         extra_requirements="  人名保留拼音；不要用缩写  ")
    p = client._build_system_prompt([])
    check("补充要求追加到提示词并去掉首尾空白",
          "Additional user requirements" in p
          and "\n人名保留拼音；不要用缩写" in p
          and "  人名保留拼音" not in p)
    check("补充要求排在风格指令之后",
          p.index("Target style:") < p.index("Additional user requirements"))

    client.update_config("k", "https://example.invalid/v1", "gpt-4o-mini",
                         "English", style="casual", extra_requirements="   ")
    p_blank = client._build_system_prompt([])
    check("补充要求为空白时不追加该段",
          "Additional user requirements" not in p_blank)

    # 热词仍在最后
    p_hot = client._build_system_prompt(["VoiceCube", " 海信 ", ""])
    check("热词段仍追加在最后并去空白",
          p_hot.index("Important terms") > p_hot.index("Target style:")
          and "- VoiceCube" in p_hot and "- 海信" in p_hot
          and "- " not in p_hot.split("Important terms")[1].replace("- VoiceCube", "")
          .replace("- 海信", ""))

    # 未知风格回退，旧 4 参 update_config 仍兼容
    client.update_config("k", "https://example.invalid/v1", "gpt-4o-mini",
                         "Japanese", style="nonsense", extra_requirements="")
    check("非法风格回退跟随原文",
          client._style == "follow"
          and "Target style:" not in client._build_system_prompt([])
          and "into Japanese." in client._build_system_prompt([]))
    client.update_config("k2", "https://example.invalid/v1", "m", "French")
    check("旧 4 参 update_config 兼容（风格默认跟随原文、补充要求清空）",
          client._style == "follow" and client._extra_requirements == ""
          and client._target_language == "French")


def case_translate_passes_prompt():
    print("\n[用例] translate() 实际把风格/补充要求送进 LLM system prompt")
    client = LLMTranslationClient("k", "https://example.invalid/v1",
                                  "gpt-4o-mini", "English",
                                  style="formal",
                                  extra_requirements="术语用 VoiceStick")
    captured = {}

    async def fake_complete(system_prompt, text, **kwargs):
        captured["system_prompt"] = system_prompt
        captured["text"] = text
        captured["kwargs"] = kwargs
        return LLMTranslationResult(text="Hello")

    client.complete = fake_complete
    result = asyncio.run(client.translate("你好", hotwords=["VoiceStick"]))
    sp = captured.get("system_prompt", "")
    check("translate 返回译文", result.text == "Hello" and not result.error)
    check("system prompt 含书面正式风格指令",
          TRANSLATION_STYLES["formal"]["instruction"] in sp)
    check("system prompt 含补充要求",
          "术语用 VoiceStick" in sp)
    check("system prompt 含热词段与目标语言",
          "Important terms" in sp and "into English." in sp)
    check("用户消息为待翻译原文", captured.get("text") == "你好")


class FakeBle:
    def __init__(self):
        self.is_connected = False
        self.on_audio_frame = None
        self.on_state_event = None
        self.on_connected = None
        self.on_disconnected = None


class FakeAsr:
    def __init__(self):
        self.on_partial = None
        self.on_final = None
        self.on_segment = None
        self.on_error = None

    async def stop(self):
        pass


def case_coordinator_wiring():
    print("\n[用例] Coordinator.configure_translation 透传语气与补充要求")
    coord = Coordinator(FakeBle(), FakeAsr())
    coord.configure_translation(
        enabled=True, api_key="k", base_url="https://example.invalid/v1",
        model="m", target_language="English",
        style="casual", extra_requirements="少用缩写")
    t = coord._translator
    check("风格与补充要求写入翻译客户端",
          t._style == "casual" and t._extra_requirements == "少用缩写"
          and t._target_language == "English" and t._api_key == "k")
    p = t._build_system_prompt([])
    check("Coordinator 配置后的提示词含口语风格与补充要求",
          TRANSLATION_STYLES["casual"]["instruction"] in p and "少用缩写" in p)

    # 缺省参数兼容旧调用
    coord.configure_translation(True, "k", "https://example.invalid/v1", "m", "English")
    check("旧调用方式默认风格跟随原文且补充要求为空",
          t._style == "follow" and t._extra_requirements == ""
          and "Target style:" not in t._build_system_prompt([]))


def case_settings_dialog():
    print("\n[用例] 设置页翻译语气与补充要求")
    tmp = Path(tempfile.mkdtemp(prefix="vs_trans_dlg_"))
    old_path = AppConfig.CONFIG_PATH
    try:
        p = tmp / "config.json"
        p.write_text("{}", encoding="utf-8")
        AppConfig.CONFIG_PATH = p
        cfg = AppConfig()
        dlg = SettingsDialog(cfg)
        check("语气下拉框有 4 个选项", dlg._trans_style.count() == 4,
              f"count={dlg._trans_style.count()}")
        check("默认选中跟随原文", dlg._trans_style.currentData() == "follow")
        check("下拉项显示中文名",
              [dlg._trans_style.itemText(i) for i in range(4)]
              == ["跟随原文", "口语自然", "书面正式", "商务简洁"])
        check("补充要求默认为空",
              dlg._trans_extra.text() == "")
        idx = dlg._trans_style.findData("business")
        dlg._trans_style.setCurrentIndex(idx)
        dlg._trans_extra.setText("  人名保留拼音  ")
        dlg._save()
        app.processEvents()
        saved = json.loads(p.read_text(encoding="utf-8"))
        check("保存写入 translation_style=business 与补充要求",
              cfg.translation_style == "business"
              and cfg.translation_extra == "人名保留拼音"
              and saved.get("translation_style") == "business"
              and saved.get("translation_extra") == "人名保留拼音",
              f"cfg=({cfg.translation_style!r},{cfg.translation_extra!r}) saved={saved}")
        dlg.close()
        dlg.deleteLater()

        # 非法风格值回退默认项；已存值回显
        cfg2 = AppConfig()
        cfg2.translation_style = "not-a-style"
        cfg2.translation_extra = "保留人名"
        dlg2 = SettingsDialog(cfg2)
        check("非法风格值在设置页回退跟随原文",
              dlg2._trans_style.currentData() == "follow")
        check("已存补充要求在设置页回显",
              dlg2._trans_extra.text() == "保留人名")
        idx2 = dlg2._trans_style.findData("formal")
        dlg2._trans_style.setCurrentIndex(idx2)
        dlg2._save()
        app.processEvents()
        check("设置页可选书面正式并保存",
              cfg2.translation_style == "formal"
              and json.loads(p.read_text(encoding="utf-8")).get("translation_style")
              == "formal")
        dlg2.close()
        dlg2.deleteLater()
    finally:
        AppConfig.CONFIG_PATH = old_path
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    case_styles_and_config()
    case_prompt_building()
    case_translate_passes_prompt()
    case_coordinator_wiring()
    case_settings_dialog()

    print(f"\n{'=' * 46}")
    print(f"通过 {len(PASSED)} 项，失败 {len(FAILED)} 项")
    if FAILED:
        print("\n失败明细：")
        for name, detail in FAILED:
            print(f"  - {name}  {detail}")
        sys.exit(1)
    print("全部通过")


if __name__ == "__main__":
    main()
