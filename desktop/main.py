#!/usr/bin/env python3
"""VoiceStick 桌面端 — 将 AtomS3R 语音速记识别的文字自动粘贴到当前窗口"""

import sys
import os
import asyncio
import logging
import traceback


def _excepthook(exc_type, exc, tb):
    """全局未捕获异常兜底：写入 crash.log 并打印，避免静默消失"""
    text = "".join(traceback.format_exception(exc_type, exc, tb))
    logging.critical("未捕获异常导致退出:\n%s", text)
    try:
        log_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "crash.log")
        with open(log_path, "a", encoding="utf-8") as f:
            f.write("=== 崩溃时间 ===\n")
            f.write(text + "\n")
    except Exception:
        pass
    sys.__excepthook__(exc_type, exc, tb)


# 兜底所有未捕获异常（PyQt5 槽内异常会直接 terminate 进程，先落盘再退出）
sys.excepthook = _excepthook

# Windows BLE (bleak) 需要 Selector 事件循环
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

# 确保能找到 voicestick 包
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from PyQt5.QtWidgets import QApplication, QLabel
from PyQt5.QtCore import Qt
from PyQt5.QtGui import QFont

from voicestick.app import VoiceStickApp
from voicestick.single_instance import SingleInstanceGuard, notify_already_running


def _warmup_text_render():
    """预热 Qt 文本渲染引擎。

    进程内第一次真正渲染文本有一次性初始化开销（约 0.6s，字体/文本布局冷启动）。
    放在启动阶段付掉，避免第一条识别结果到达时悬浮球界面卡一下。
    离屏 + 透明，用户看不到。
    """
    try:
        lbl = QLabel("预")
        lbl.setAttribute(Qt.WA_TransparentForMouseEvents)
        lbl.setWindowFlags(Qt.Tool | Qt.FramelessWindowHint)
        lbl.setAttribute(Qt.WA_TranslucentBackground)
        lbl.setStyleSheet("background: transparent; color: transparent;")
        lbl.move(-10000, -10000)
        lbl.show()
        QApplication.processEvents()
        lbl.hide()
        lbl.deleteLater()
        QApplication.processEvents()
    except Exception:
        pass


def main():
    # 日志级别可用环境变量覆盖：run_debug.bat 设 VOICESTICK_LOG_LEVEL=DEBUG
    # 打开 DEBUG 后能看到 ASR 响应的原始 payload（排查 utterances 是否返回）
    level = os.environ.get("VOICESTICK_LOG_LEVEL", "INFO").upper()
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[
            logging.StreamHandler(),
        ],
    )

    # 高 DPI 支持
    QApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)

    app = QApplication(sys.argv)
    app.setApplicationName("Voice Cube")
    app.setQuitOnLastWindowClosed(False)  # 托盘常驻

    # 单实例保护：同一台电脑只允许一个客户端运行
    # （必须在创建托盘/悬浮球/BLE 连接之前，否则第二个实例会抢蓝牙、出现两个悬浮球）
    guard = SingleInstanceGuard()
    if not guard.acquire():
        logging.info("Voice Cube 已在运行，本次启动退出")
        notify_already_running()
        return 0

    try:
        # 设置中文字体
        font = QFont("Microsoft YaHei", 9)
        app.setFont(font)

        # 启动前预热文本渲染（把一次性冷启动开销留在启动阶段）
        _warmup_text_render()

        # 启动
        vs = VoiceStickApp(app)
        vs.start()

        return app.exec_()
    finally:
        guard.release()


if __name__ == "__main__":
    sys.exit(main())
