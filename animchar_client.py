# -*- coding: utf-8 -*-
"""AnimChar 云端姿势捕捉客户端（只用标准库）。

AnimChar（https://animchar.com）的姿势捕捉只有云端 API，没有本地模型。官方文档中的四步流程：
  1. POST https://api.animchar.com/get_task_key  {api_name, api_key} -> {worker_addr, task_key}
  2. POST {worker_addr}/add_task   multipart: file_data=<图片>, json_data={api_key, task_key, pose_optimization}
  3. POST {worker_addr}/get_progress {task_key}  流式返回单行状态：P<n> 排队 / R 运行 / C 完成 / F 失败
  4. POST {worker_addr}/download   {task_key}  -> .glb（仅含 Mixamo 标准骨架的姿势，不含人物网格）
查询积分：POST https://api.animchar.com/get_credits {api_key}

接口：pose-capture（真人/写实图效果最好）、pose-capture-general（通用：卡通、草图等）。
上传图片要求 .png / .jpg。非 Professional 计划每类任务并发 1。

多账号：animchar_config.json 的 api_keys 是按顺序使用的密钥列表（该文件不入库；环境变量
ANIMCHAR_API_KEY 可放一个或用逗号分隔多个，排在最前）。每次生成前按顺序找第一个剩余积分够一次生成的账号；
生成时云端报积分不足也会换下一个账号重试。
"""
import concurrent.futures
import json
import mimetypes
import os
import secrets
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "animchar_config.json")
API_BASE = "https://api.animchar.com"
APIS = ("pose-capture", "pose-capture-general")
IMAGE_EXTS = (".png", ".jpg", ".jpeg")
USER_AGENT = "FigureAI-AnimCharClient/1.0"


class AnimCharError(RuntimeError):
    pass


class AnimCharRejected(AnimCharError):
    """云端在任务开始处理前就明确拒绝（get_task_key / add_task 返回 message）。

    只有这种错误才可能换账号重试：任务没被受理，不会扣分。
    """


def load_config():
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        return cfg if isinstance(cfg, dict) else {}
    except (OSError, ValueError):
        return {}


def save_config(cfg):
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CONFIG_PATH)


COST_PER_IMAGE = 1  # pose-capture / pose-capture-general：每张图 1 积分


def mask(key):
    return (key[:4] + "…" + key[-4:]) if len(key) > 12 else "已配置"


def env_keys():
    return [k.strip() for k in os.environ.get("ANIMCHAR_API_KEY", "").split(",") if k.strip()]


def file_keys(cfg=None):
    """配置文件里的密钥（兼容旧版单个 api_key），去重保序。"""
    cfg = load_config() if cfg is None else cfg
    keys = [str(k).strip() for k in (cfg.get("api_keys") or []) if str(k).strip()]
    legacy = str(cfg.get("api_key", "")).strip()
    if legacy:
        keys.insert(0, legacy)
    return list(dict.fromkeys(keys))


def api_keys(cfg=None):
    return list(dict.fromkeys(env_keys() + file_keys(cfg)))


def api_key(cfg=None):
    keys = api_keys(cfg)
    return keys[0] if keys else ""


def valid_key(key):
    return 8 <= len(key) <= 200 and all(33 <= ord(c) <= 126 for c in key)


def add_keys(new_keys):
    """追加密钥（去重，保持顺序），返回 (新增数, 总数)。"""
    cfg = load_config()
    keys = file_keys(cfg)
    added = 0
    for k in new_keys:
        k = k.strip()
        if k and k not in keys:
            keys.append(k)
            added += 1
    cfg.pop("api_key", None)
    cfg["api_keys"] = keys
    save_config(cfg)
    return added, len(keys)


def remove_key(index):
    cfg = load_config()
    keys = file_keys(cfg)
    if not 0 <= index < len(keys):
        raise AnimCharError("没有这个账号")
    keys.pop(index)
    cfg.pop("api_key", None)
    cfg["api_keys"] = keys
    save_config(cfg)
    return len(keys)


def accounts_status(timeout=15):
    """并发查询所有账号积分：[{index, masked, source, credits, expires, error}]。"""
    env = set(env_keys())
    keys = api_keys()
    file_list = file_keys()

    def one(key):
        try:
            total, items = credits(key, timeout=timeout)
            exp = sorted((c.get("expired_at"), int(c.get("remaining_credit") or 0)) for c in items
                         if isinstance(c, dict) and c.get("expired_at") and int(c.get("remaining_credit") or 0) > 0)
            return {"credits": total, "expires": [{"at": a, "credits": n} for a, n in exp], "error": ""}
        except AnimCharError as exc:
            return {"credits": None, "expires": [], "error": str(exc)}

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, max(1, len(keys)))) as pool:
        results = list(pool.map(one, keys))
    out = []
    for i, (key, r) in enumerate(zip(keys, results)):
        out.append(dict(r, order=i + 1, masked=mask(key), source="env" if key in env else "file",
                        index=file_list.index(key) if key in file_list else -1))
    return out


def _request(url, *, data=None, headers=None, timeout=60):
    req = urllib.request.Request(url, data=data, method="POST",
                                 headers=dict({"User-Agent": USER_AGENT}, **(headers or {})))
    try:
        return urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as exc:
        body = exc.read()[:500].decode("utf-8", "replace")
        raise AnimCharError(f"AnimChar 返回 HTTP {exc.code}：{body or exc.reason}") from None
    except urllib.error.URLError as exc:
        raise AnimCharError(f"无法连接 AnimChar：{exc.reason}") from None


def _post_json(url, payload, timeout=60):
    data = json.dumps(payload).encode("utf-8")
    with _request(url, data=data, headers={"Content-Type": "application/json"}, timeout=timeout) as r:
        raw = r.read()
    try:
        reply = json.loads(raw.decode("utf-8"))
    except ValueError:
        raise AnimCharError("AnimChar 返回的不是 JSON：" + raw[:200].decode("utf-8", "replace")) from None
    # 文档：成功时不含 message；失败时 message 说明原因（积分不足、密钥非法等）
    if isinstance(reply, dict) and reply.get("message"):
        raise AnimCharError("AnimChar：" + str(reply["message"]))
    return reply


def credits(key=None, timeout=30):
    """返回剩余积分总数与明细。"""
    key = key or api_key()
    if not key:
        raise AnimCharError("未配置 AnimChar API key")
    reply = _post_json(API_BASE + "/get_credits", {"api_key": key}, timeout=timeout)
    items = reply.get("credits") or []
    total = sum(int(c.get("remaining_credit") or 0) for c in items if isinstance(c, dict))
    return total, items


def _multipart(fields, file_field, file_path):
    boundary = "----FigureAI" + secrets.token_hex(12)
    parts = []
    for name, value in fields.items():
        parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'
                      ).encode("utf-8") + value.encode("utf-8") + b"\r\n")
    filename = os.path.basename(file_path)
    ascii_name = filename.encode("ascii", "ignore").decode() or "input" + os.path.splitext(file_path)[1]
    ctype = mimetypes.guess_type(file_path)[0] or "application/octet-stream"
    with open(file_path, "rb") as f:
        content = f.read()
    parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="{file_field}"; '
                  f'filename="{ascii_name}"\r\nContent-Type: {ctype}\r\n\r\n').encode("utf-8")
                 + content + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def _out_of_credits(exc):
    # 只认任务受理前的明确拒绝；上传之后的失败一律不换账号，避免同一张图重复扣积分
    if not isinstance(exc, AnimCharRejected):
        return False
    text = str(exc).lower()
    return any(w in text for w in ("积分", "credit", "insufficient", "balance"))


def capture_pose(image_path, out_glb, *, general=True, optimize=False, key=None,
                 timeout=600, log=print):
    """上传一张参考图，等待云端完成，把姿势 .glb 存到 out_glb。返回 (out_glb, 使用的账号序号)。

    未指定 key 时按账号顺序轮换：剩余积分不够一次生成的账号直接跳过；生成时报积分不足也换下一个。
    """
    if key:
        return _capture_one(image_path, out_glb, general, optimize, key, timeout, log), 1
    keys = api_keys()
    if not keys:
        raise AnimCharError("未配置 AnimChar API key（系统与设置 → AnimChar，或环境变量 ANIMCHAR_API_KEY）")
    for order, k in enumerate(keys, 1):
        try:
            left = credits(k, timeout=20)[0]
        except AnimCharError as exc:
            log(f"[!] 账号 {order}（{mask(k)}）查询积分失败，跳过：{exc}")
            continue
        if left < COST_PER_IMAGE:
            log(f"    账号 {order}（{mask(k)}）剩余 {left} 积分，不够一次生成，换下一个")
            continue
        log(f"[*] 使用账号 {order}/{len(keys)}（{mask(k)}，剩余 {left} 积分）")
        try:
            return _capture_one(image_path, out_glb, general, optimize, k, timeout, log), order
        except AnimCharError as exc:
            if not _out_of_credits(exc):
                raise
            log(f"    账号 {order} 积分不足（{exc}），换下一个")
    raise AnimCharError(f"全部 {len(keys)} 个账号的积分都不够一次生成（每张 {COST_PER_IMAGE} 积分）")


def _capture_one(image_path, out_glb, general, optimize, key, timeout, log):
    if not os.path.isfile(image_path):
        raise AnimCharError(f"参考图不存在：{image_path}")
    if os.path.splitext(image_path)[1].lower() not in IMAGE_EXTS:
        raise AnimCharError("AnimChar 只接受 .png / .jpg 图片")
    api_name = "pose-capture-general" if general else "pose-capture"

    log(f"[*] AnimChar：初始化任务（{api_name}）")
    try:
        init = _post_json(API_BASE + "/get_task_key", {"api_name": api_name, "api_key": key})
    except AnimCharError as exc:
        if type(exc) is AnimCharError and str(exc).startswith("AnimChar："):
            raise AnimCharRejected(str(exc)) from None
        raise
    worker, task_key = str(init.get("worker_addr") or "").rstrip("/"), init.get("task_key")
    # 参考图和 API key 都会发到这个地址，只接受 https
    if not worker.startswith("https://") or not task_key:
        raise AnimCharError("AnimChar 没有返回任务地址：" + json.dumps(init, ensure_ascii=False)[:200])

    log("[*] AnimChar：上传参考图")
    body, ctype = _multipart({"json_data": json.dumps({"api_key": key, "task_key": task_key,
                                                       "pose_optimization": bool(optimize)})},
                             "file_data", image_path)
    with _request(worker + "/add_task", data=body, headers={"Content-Type": ctype}, timeout=120) as r:
        raw = r.read()
    try:
        reply = json.loads(raw.decode("utf-8")) if raw.strip() else {}
    except ValueError:
        reply = {}
    if isinstance(reply, dict) and reply.get("message"):
        raise AnimCharRejected("AnimChar：" + str(reply["message"]))

    log("[*] AnimChar：等待云端处理")
    deadline = time.monotonic() + timeout
    last = None
    data = json.dumps({"task_key": task_key}).encode("utf-8")
    with _request(worker + "/get_progress", data=data,
                  headers={"Content-Type": "application/json"}, timeout=timeout) as r:
        for line in r:
            status = line.decode("utf-8", "replace").strip()
            if not status:
                continue
            if status != last:
                label = {"R": "运行中", "C": "完成", "F": "失败"}.get(status) or (
                    f"排队第 {status[1:]} 位" if status.startswith("P") else status)
                log(f"    状态：{label}")
                last = status
            if status == "C":
                break
            if status == "F":
                raise AnimCharError("AnimChar 任务失败（常见原因：图中没有可识别的人物）")
            if time.monotonic() > deadline:
                raise AnimCharError("AnimChar 处理超时")
    if last != "C":
        raise AnimCharError("AnimChar 连接中断，任务未完成")

    log("[*] AnimChar：下载姿势")
    with _request(worker + "/download", data=data,
                  headers={"Content-Type": "application/json"}, timeout=120) as r:
        glb = r.read()
    if glb[:4] != b"glTF":
        raise AnimCharError("AnimChar 返回的不是 GLB 文件")
    os.makedirs(os.path.dirname(os.path.abspath(out_glb)), exist_ok=True)
    with open(out_glb, "wb") as f:
        f.write(glb)
    return out_glb


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "credits":
        total, _ = credits()
        print(total)
    elif len(sys.argv) >= 3:
        print(capture_pose(sys.argv[1], sys.argv[2]))
    else:
        raise SystemExit("用法: python animchar_client.py credits | <图片> <输出.glb>")
