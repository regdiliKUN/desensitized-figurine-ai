@echo off
rem 优先打开桌面程序；没有 Figure AI.exe 时退回浏览器模式
if exist "%~dp0Figure AI.exe" (
  start "" "%~dp0Figure AI.exe"
) else (
  start "" "%~dp0ComfyUI\venv\Scripts\pythonw.exe" "%~dp0control_server.py" --start-comfy
)
exit /b 0
