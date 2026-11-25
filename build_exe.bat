@echo off
rem 构建 Figure AI.exe（桌面窗口外壳）。需要一个装有 pywebview、pythonnet、pyinstaller 的 Python：
rem   python -m pip install pywebview pyinstaller
rem 默认用 py 启动器选 3.14，可用环境变量 FIG_BUILD_PY 指定其它解释器。
setlocal
cd /d "%~dp0"
set "PYEXE=%FIG_BUILD_PY%"
if not defined PYEXE set "PYEXE=py -3.14"
%PYEXE% -m PyInstaller --noconfirm --clean --onefile --windowed ^
  --name "Figure AI" --icon "%~dp0FigureAI.ico" ^
  --distpath "." --workpath ".fig_cache\pyi-build" --specpath ".fig_cache\pyi-build" ^
  "%~dp0desktop_app.py"
exit /b %errorlevel%
