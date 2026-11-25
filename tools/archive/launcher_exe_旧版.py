"""Windows executable entry point for the shared control center."""
import ctypes
from pathlib import Path
import subprocess
import sys


def main():
    root = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent
    try:
        subprocess.Popen([str(root / "ComfyUI/venv/Scripts/pythonw.exe"),
                          str(root / "control_server.py"), "--start-comfy"],
                         cwd=root, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except OSError as exc:
        ctypes.windll.user32.MessageBoxW(0, f"无法启动控制中心：{exc}", "手办 AI", 16)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
