@echo off
setlocal
if exist "%~dp0.venv\Scripts\pythonw.exe" (
    start "" "%~dp0.venv\Scripts\pythonw.exe" "%~dp0start_agent.pyw" --browser
    exit /b 0
)
chcp 65001 >nul
echo 启动失败：找不到项目的 .venv Python。请先安装 requirements.txt。
pause
exit /b 1
