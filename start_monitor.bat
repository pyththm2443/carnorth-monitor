@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo === 港車北上「指定日子預約」本地只讀監察程式 (HTTP 輕量引擎 + Telegram) ===
echo 按 Ctrl+C 可隨時安全停止
echo.
".venv\Scripts\python.exe" -X utf8 -u carnorth_monitor.py --watch --engine http
pause
