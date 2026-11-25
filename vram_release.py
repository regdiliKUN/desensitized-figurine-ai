"""Measure GPU usage and release only the verified, idle ComfyUI instance."""
import json
import os
import subprocess
import time
import urllib.error
import urllib.request

COMFY = "http://127.0.0.1:8188"
OLLAMA = "http://127.0.0.1:11434"
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _post_json(url, payload, timeout=15):
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"),
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _get_json(url, timeout=3):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8") or "{}")


def gpu_usage():
    """{'used_mb','total_mb','processes':[{'pid','name','used_mb'}]}；无 nvidia-smi 时返回 None。"""
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.used,memory.total", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=10, creationflags=_NO_WINDOW)
        used, total = out.stdout.strip().splitlines()[0].split(",")
        info = {"used_mb": int(used.strip()), "total_mb": int(total.strip()), "processes": []}
    except Exception:  # noqa: BLE001
        return None
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-compute-apps=pid,process_name,used_memory",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=10, creationflags=_NO_WINDOW)
        for line in out.stdout.strip().splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) < 3:
                continue
            try:
                mb = int(parts[2])
            except ValueError:
                mb = None  # Windows WDDM 下常为 [N/A]
            info["processes"].append({"pid": int(parts[0]) if parts[0].isdigit() else parts[0],
                                      "name": os.path.basename(parts[1]), "used_mb": mb})
    except Exception:  # noqa: BLE001
        pass
    return info


def comfyui_running():
    try:
        urllib.request.urlopen(COMFY + "/system_stats", timeout=2).close()
        return True
    except Exception:  # noqa: BLE001
        return False


def comfyui_busy():
    """An unobservable or malformed queue is unsafe to interrupt."""
    try:
        q = _get_json(COMFY + "/queue")
        return not (isinstance(q, dict) and q.get("queue_running") == []
                    and q.get("queue_pending") == [])
    except (OSError, ValueError):
        return True


def free_comfyui():
    """让 ComfyUI 卸载所有模型并清空 PyTorch 显存缓存。返回 'ok' / 'not_running' / 错误文本。"""
    if comfyui_busy():
        raise ValueError("ComfyUI 队列忙或无法确认")
    try:
        _post_json(COMFY + "/free", {"unload_models": True, "free_memory": True})
        return "ok"
    except Exception as exc:  # noqa: BLE001
        return f"failed: {exc}"


def release(mode="soft", *, listener=None, log=print):
    """调用方提供经过归属检查的监听进程，队列状态未知时保留进程。"""
    if mode not in ("soft", "full"):
        raise ValueError("mode 只能是 soft 或 full")
    if listener is None or not listener.is_running():
        raise ValueError("当前 ComfyUI 未由本实例启动，已保留现有服务")
    before = gpu_usage()
    report = {"mode": mode, "before_mb": before and before["used_mb"]}
    if comfyui_busy():
        raise ValueError("ComfyUI 正在运行任务或暂时无法确认队列状态")
    report["ollama_unloaded"] = []
    report["llama_server_killed"] = 0
    if mode == "full":
        # psutil verifies process identity against PID reuse before terminating.
        listener.terminate()
        listener.wait(timeout=10)
        report["comfyui"] = "stopped"
        report["comfyui_stopped_pids"] = [listener.pid]
    else:
        report["comfyui"] = free_comfyui()
    # 显存归还是异步的，稍等再读数
    after = None
    for _ in range(6):
        time.sleep(0.5)
        after = gpu_usage()
        if not after or before is None or after["used_mb"] < before["used_mb"] - 100:
            break
    report["after_mb"] = after and after["used_mb"]
    report["total_mb"] = after and after["total_mb"]
    if report["before_mb"] is not None and report["after_mb"] is not None:
        report["freed_mb"] = max(0, report["before_mb"] - report["after_mb"])
    report["remaining_processes"] = (after or {}).get("processes", [])
    log(f"[*] 显存释放（{mode}）：{report.get('before_mb')} → {report.get('after_mb')} MB；"
        f"ComfyUI={report['comfyui']}，Ollama 卸载 {len(report['ollama_unloaded'])} 个，"
        f"llama-server 结束 {report['llama_server_killed']} 个", flush=True)
    return report
