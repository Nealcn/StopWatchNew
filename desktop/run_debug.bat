@echo off
chcp 65001 >nul
cd /d %~dp0
rem 调试模式：保留控制台 + DEBUG 级日志。
rem 能看到 ASR 响应的原始 payload（排查 utterances 分句是否返回）。
rem 用法：先关掉正在运行的实例，再双击本文件；录一句后看控制台输出。
set VOICESTICK_LOG_LEVEL=DEBUG
python main.py
pause
