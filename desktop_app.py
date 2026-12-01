"""Figure AI 桌面程序入口（PyInstaller 打包为 Figure AI.exe）。

职责很窄：
  1. 复用已在运行的控制服务，或用 ComfyUI 的 venv 静默启动 control_server.py --no-browser；
  2. 在原生窗口（WebView2）里加载控制中心界面，不再弹出浏览器；
  3. 关闭窗口时：若有后台任务先确认，然后让控制服务退出（任务本身由 job_runner 独立进程持有，不会中断）。

本文件运行在打包 EXE 自带的 Python 里；所有生成任务仍跑在 ComfyUI/venv 里，两边互不污染。
"""
import ctypes
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import webview

import local_runtime

APP_NAME = 'Figure AI'
APP_USER_MODEL_ID = 'FigureAI.Desktop'
MUTEX_NAME = 'Local\\FigureAI.DesktopWindow'
LOCAL_HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))
MIN_CONTROLLER_VERSION = 2
MB_YESNO, MB_ICONWARNING, MB_ICONERROR, IDYES = 0x04, 0x30, 0x10, 6

SPLASH = """<!doctype html><html><head><meta charset="utf-8"><style>
html,body{height:100%;margin:0;background:#0c0e13;color:#e8eaf0;font-family:"Microsoft YaHei UI","Segoe UI",sans-serif}
.box{height:100%;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:14px}
h1{font-size:30px;margin:0;letter-spacing:1px;background:linear-gradient(90deg,#a28bff,#e85d8a);-webkit-background-clip:text;color:transparent}
p{color:#8b91a1;font-size:13px;margin:0}
.bar{width:220px;height:3px;background:#262b38;border-radius:3px;overflow:hidden}
.bar i{display:block;width:35%;height:100%;background:linear-gradient(90deg,#7c5cfc,#e85d8a);animation:m 1.3s ease-in-out infinite}
@keyframes m{0%{transform:translateX(-100%)}100%{transform:translateX(300%)}}
</style></head><body><div class="box"><h1>Figure AI</h1><p id="msg">正在启动本地服务…</p><div class="bar"><i></i></div></div></body></html>"""

ERROR_PAGE = """<!doctype html><html><head><meta charset="utf-8"><style>
html,body{{height:100%;margin:0;background:#0c0e13;color:#e8eaf0;font-family:"Microsoft YaHei UI","Segoe UI",sans-serif}}
.box{{max-width:640px;margin:14vh auto;padding:0 24px}} h1{{font-size:20px}} pre{{white-space:pre-wrap;background:#14171f;border:1px solid #262b38;border-radius:10px;padding:14px;color:#f3b0b0;font-size:12px}}
p{{color:#8b91a1;font-size:13px;line-height:1.7}}</style></head><body><div class="box">
<h1>无法启动 Figure AI 控制服务</h1><pre>{error}</pre>
<p>请确认 Figure AI.exe 与 ComfyUI 文件夹、control_server.py 在同一目录；<br>运行日志：{log}</p></div></body></html>"""


def app_root():
    base = sys.executable if getattr(sys, 'frozen', False) else __file__
    return Path(base).resolve().parent


def message_box(text, flags):
    return ctypes.windll.user32.MessageBoxW(0, text, APP_NAME, flags)


def focus_existing_window():
    """已有窗口时把它提到前台，而不是再开第二个。"""
    user32 = ctypes.windll.user32
    hwnd = user32.FindWindowW(None, APP_NAME)
    if hwnd:
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        user32.SetForegroundWindow(hwnd)
    return bool(hwnd)


class Controller:
    def __init__(self, root):
        self.root = root
        self.cache = root / '.fig_cache'
        self.state_file = self.cache / 'controller.json'
        self.log_file = self.cache / 'desktop_controller.log'
        self.url = None

    def _get(self, url, path, timeout=3):
        with LOCAL_HTTP.open(url + path, timeout=timeout) as reply:
            return json.load(reply)

    def _reuse_or_retire(self, url):
        """已有服务：版本够新就复用；旧版且空闲则结束它（旧版没有桌面窗口需要的接口），有任务在跑则照常复用。"""
        try:
            if self._get(url, '/api/instance').get('version', 1) >= MIN_CONTROLLER_VERSION:
                return url
            if self._get(url, '/api/status').get('running'):
                return url
            pid = int(json.loads(self.state_file.read_text(encoding='utf-8'))['pid'])
        except (OSError, ValueError, KeyError, TypeError):
            return url
        subprocess.run(['taskkill', '/PID', str(pid), '/T', '/F'], capture_output=True,
                       creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and local_runtime.active_controller(self.state_file):
            time.sleep(0.2)
        return None

    def start(self, timeout=45):
        override = os.environ.get('FIG_CONTROLLER_URL', '').strip().rstrip('/')
        if override:  # 开发调试：直接连接指定的控制服务
            self.url = override
            return override
        url = local_runtime.active_controller(self.state_file)
        if url:
            url = self._reuse_or_retire(url)
        if url:
            self.url = url
            return url
        pythonw = self.root / 'ComfyUI' / 'venv' / 'Scripts' / 'pythonw.exe'
        server = self.root / 'control_server.py'
        for path in (pythonw, server):
            if not path.is_file():
                raise RuntimeError(f'缺少文件：{path}')
        self.cache.mkdir(parents=True, exist_ok=True)
        with self.log_file.open('ab') as log:
            proc = subprocess.Popen([str(pythonw), str(server), '--start-comfy', '--no-browser'],
                                    cwd=self.root, stdout=log, stderr=subprocess.STDOUT,
                                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            url = local_runtime.active_controller(self.state_file)
            if url:
                self.url = url
                return url
            if proc.poll() is not None:
                raise RuntimeError(f'控制服务已退出（退出码 {proc.returncode}）')
            time.sleep(0.2)
        raise RuntimeError('控制服务启动超时')

    def _origin(self):
        return self.url.rsplit('/', 1)[0]

    def status(self):
        with LOCAL_HTTP.open(self.url + '/api/status', timeout=3) as reply:
            return json.load(reply)

    def shutdown(self):
        req = urllib.request.Request(self.url + '/api/shutdown', data=b'{}', method='POST',
                                     headers={'Origin': self._origin(), 'Content-Type': 'application/json'})
        with LOCAL_HTTP.open(req, timeout=5) as reply:
            reply.read()


def set_app_user_model_id():
    """给进程一个独立的任务栏身份。

    不设置时，Windows 按 EXE 路径匹配任意指向它的快捷方式来取任务栏图标；
    桌面上若有别的快捷方式（如图标为 ComfyUI 的启动器）也指向 Figure AI.exe，任务栏就会显示那个图标。
    显式 ID 必须在创建任何窗口之前设置。
    """
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_USER_MODEL_ID)
    except (AttributeError, OSError):
        pass


def main():
    set_app_user_model_id()
    root = app_root()
    mutex = ctypes.windll.kernel32.CreateMutexW(None, False, MUTEX_NAME)
    if ctypes.windll.kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        focus_existing_window()
        return 0

    controller = Controller(root)
    webview.settings['OPEN_EXTERNAL_LINKS_IN_BROWSER'] = True
    webview.settings['ALLOW_DOWNLOADS'] = True
    window = webview.create_window(APP_NAME, html=SPLASH, width=1480, height=940,
                                   min_size=(1100, 700), background_color='#0c0e13',
                                   text_select=True)

    def boot():
        try:
            url = controller.start()
        except Exception as exc:  # noqa: BLE001
            window.load_html(ERROR_PAGE.format(error=exc, log=controller.log_file))
            return
        window.load_url(url + '/')

    def on_closing():
        if not controller.url:
            return True
        try:
            state = controller.status()
        except Exception:  # noqa: BLE001
            return True
        if state.get('running'):
            answer = message_box('还有任务在后台运行。\n\n关闭窗口不会中断任务，下次打开 Figure AI 可继续查看进度和结果。\n\n确定要关闭窗口吗？',
                                 MB_YESNO | MB_ICONWARNING)
            if answer != IDYES:
                return False
        return True

    def on_closed():
        if controller.url:
            try:
                controller.shutdown()
            except Exception:  # noqa: BLE001
                pass  # 服务已不在：没有需要清理的东西

    window.events.closing += on_closing
    window.events.closed += on_closed
    storage = root / '.fig_cache' / 'webview'
    storage.mkdir(parents=True, exist_ok=True)
    webview.start(boot, private_mode=False, storage_path=str(storage), gui='edgechromium')
    ctypes.windll.kernel32.CloseHandle(mutex)
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001
        message_box(f'Figure AI 启动失败：{exc}', MB_ICONERROR)
        sys.exit(1)
