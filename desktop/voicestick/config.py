"""VoiceStick 配置管理（JSON）"""
import json
from pathlib import Path
from dataclasses import dataclass, field, asdict


# 自动成稿的默认提示词 — 面向「口述成稿」，与手动润色提示词用途不同，故分开。
# coordinator.py 与本模块共用这一份，避免两处默认值漂移。
DEFAULT_AUTO_POLISH_PROMPT = (
    "你是语音转写的成稿助手。把用户口述的内容整理成可以直接发送的成稿。\n"
    "规则：\n"
    "1. 只保留用户最终想表达的内容，不要增删任何事实、名字、数字、日期。\n"
    "2. 用户中途改口（说了又改）时，只保留最后一次改口后的版本，丢弃被放弃的版本。\n"
    "3. 去掉口语填充词（呃、嗯、那个、就是说、然后呢）和无意义的重复。\n"
    "4. 口述的清单、步骤、要点，整理成带编号或项目符号的列表。\n"
    "5. 补全标点，理顺语序，但不改变原意，不添加原文没有的内容。\n"
    "6. 只输出成稿正文，不要任何解释、前缀、引号或 markdown 代码块。\n"
    "7. 专有名词、产品名、英文缩写按用户实际发音对应的写法保留，不要随意翻译或改写。"
)


@dataclass
class AppConfig:
    paired_device_ids: list[str] = field(default_factory=list)
    last_connected_address: str = ""
    last_connected_name: str = ""
    asr_server_url: str = "wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_async"
    asr_api_key: str = ""
    language: str = "zh-CN"
    paste_on_final: bool = True
    press_enter_after_paste: bool = False
    output_mode: str = "clipboard"  # "clipboard" | "direct"
    interaction_mode: str = "hold_to_talk"
    overlay_theme: str = "auto"
    subtitle_enabled: bool = True
    subtitle_position: str = "bottom"
    brightness: int = 50
    debug_audio: bool = False
    debug_audio_dir: str = ""
    # LLM 翻译
    enable_translation: bool = False
    translation_target: str = "English"
    llm_api_key: str = ""
    llm_base_url: str = "https://api.deepseek.com/v1"
    # 自动成稿建议 deepseek-chat：deepseek-flash 会走思考模式，更慢且有返回空内容的风险
    llm_model: str = "deepseek-chat"
    # LLM 润色
    enable_polish: bool = False
    polish_prompt: str = (
        "你是一个中文润色助手。"
        "将用户输入的口语化文本整理为书面表达，修正语病、冗余和不自然之处，"
        "使表达更清晰流畅。保留原意和风格。"
        "只返回润色后的文本，不要解释。"
    )
    polish_position: str = "before_translate"  # before_translate | after_translate
    # 自动成稿：识别完成后自动调 LLM 生成成稿，失败静默回退原文
    enable_auto_polish: bool = True       # 默认开 —— 这是自动成稿的主目的
    auto_polish_prompt: str = DEFAULT_AUTO_POLISH_PROMPT
    auto_polish_timeout: float = 8.0      # 成稿总时长上限（秒），超时回退原文
    # 悬浮球位置
    floatball_x: int = -1
    floatball_y: int = -1

    CONFIG_PATH = Path.home() / ".voicestick" / "config.json"

    @classmethod
    def load(cls) -> "AppConfig":
        path = cls.CONFIG_PATH
        if not path.exists():
            return cls()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})
        except Exception:
            return cls()

    def save(self):
        path = self.CONFIG_PATH
        path.parent.mkdir(parents=True, exist_ok=True)
        data = {k: v for k, v in asdict(self).items() if k != "CONFIG_PATH"}
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
