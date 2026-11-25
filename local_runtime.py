"""OS-held leases and local instance discovery for the controller and CLI."""
import errno
import json
import os
import subprocess
import time
import urllib.request
from contextlib import contextmanager
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent


def relocated_path(path):
    """项目文件夹整体改名/搬家后，把旧根目录下的绝对路径映射到当前项目。

    历史交付证据按 SHA256 登记，不能改写其中的旧路径；因此只在原路径已不存在、
    且去掉旧根目录后的部分（以项目顶层目录开头）在当前项目里存在时才映射。
    调用方仍对映射后的文件做同样的哈希校验，被替换的文件不会因此被放过。
    """
    if not isinstance(path, str) or not path or os.path.exists(path):
        return path
    parts = [p for p in os.path.splitdrive(path)[1].replace("\\", "/").split("/") if p]
    for i in range(1, len(parts)):
        if (PROJECT_ROOT / parts[i]).exists():
            candidate = PROJECT_ROOT.joinpath(*parts[i:])
            if candidate.exists():
                return str(candidate)
    return path


@contextmanager
def lease(path):
    """Nonblocking process lock. A crash closes the handle and releases the lock."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        # The sharing restriction belongs to the open handle. A child receiving
        # a duplicate keeps it even if its supervisor is killed.
        import ctypes
        import msvcrt
        from ctypes import wintypes
        create = ctypes.WinDLL("kernel32", use_last_error=True).CreateFileW
        create.restype = wintypes.HANDLE
        create.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                           wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
        handle = create(str(path), 0x40000000, 1, None, 4, 0x80, None)  # write, share read, OPEN_ALWAYS
        if handle == wintypes.HANDLE(-1).value:
            error = ctypes.get_last_error()
            if error != 32:  # ERROR_SHARING_VIOLATION
                raise ctypes.WinError(error)
            yield None
            return
        with os.fdopen(msvcrt.open_osfhandle(handle, os.O_WRONLY), "wb") as file:
            yield file
    else:
        with path.open("a+b") as file:
            try:
                import fcntl
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno not in (errno.EAGAIN, errno.EACCES):
                    raise
                yield None
            else:
                yield file


def inherit_lease(file):
    """Share this single lease handle with the workload, never the HTTP listener."""
    if os.name != "nt":
        return {"pass_fds": (file.fileno(),)}
    import msvcrt
    handle = msvcrt.get_osfhandle(file.fileno())
    os.set_handle_inheritable(handle, True)
    startup = subprocess.STARTUPINFO()
    startup.lpAttributeList = {"handle_list": [handle]}
    return {"startupinfo": startup, "close_fds": True}


def write_state(path, state):
    temp = path.with_suffix(f".{os.getpid()}.tmp")
    temp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    for attempt in range(10):
        try:
            os.replace(temp, path)
            return
        except PermissionError:
            # Windows denies replacement while another process briefly reads the file.
            if attempt == 9:
                raise
            time.sleep(0.02)


def active_controller(state_path):
    """A stale port, credential or PID never resolves to a live instance."""
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
        port = int(state["port"])
        token = state["token"]
        if not isinstance(token, str) or not token.replace("-", "").replace("_", "").isalnum():
            return None
        url = f"http://127.0.0.1:{port}/{token}"
        # Never send the local instance token to a configured HTTP proxy.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(url + "/api/instance", timeout=1) as response:
            if json.load(response).get("pid") == state["pid"]:
                return url
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return None


def ensure_comfy(root, python, ready, timeout=120):
    """Serialize startup across the UI and CLI. Only the creator receives a handle."""
    if ready():
        return None
    root = Path(root)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with lease(root / ".fig_cache" / "comfy.lock") as acquired:
            if ready():
                return None
            if acquired:
                log_path = root / "ComfyUI" / "comfyui_auto.log"
                with log_path.open("ab") as log:
                    proc = subprocess.Popen([str(python), "main.py", "--port", "8188"],
                                            cwd=root / "ComfyUI", stdout=log, stderr=subprocess.STDOUT,
                                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                while time.monotonic() < deadline:
                    if ready():
                        return proc if proc.poll() is None else None
                    if proc.poll() is not None:
                        raise RuntimeError(f"ComfyUI 启动失败（{proc.returncode}），详见 {log_path}")
                    time.sleep(0.5)
                # No proof that the queue is idle. Keep the child for diagnostics.
                raise RuntimeError(f"ComfyUI 尚未就绪（PID {proc.pid}），详见 {log_path}")
        time.sleep(0.5)
    raise RuntimeError("等待另一个进程启动 ComfyUI 超时")


def owned_comfy_listener(proc):
    """Identify the actual listener; Windows venv launchers can have a child PID."""
    if proc is None or proc.poll() is not None:
        return None
    try:
        import psutil
    except ImportError:
        return None
    try:
        root = psutil.Process(proc.pid)
        children = {p.pid: p for p in [root, *root.children(recursive=True)]}
        for conn in psutil.net_connections(kind="tcp4"):
            if (conn.status == psutil.CONN_LISTEN and conn.laddr.port == 8188
                    and conn.laddr.ip in ("127.0.0.1", "0.0.0.0") and conn.pid in children):
                return children[conn.pid]
    except (OSError, psutil.Error):
        pass
    return None
