import concurrent.futures
import atexit, base64, http.server, io, json, os, re, secrets, subprocess, threading, time, urllib.error, urllib.parse, urllib.request, webbrowser
import heapq
import stat
from pathlib import Path
import sys

import local_runtime
import job_runner

from paths_config import FINAL_DIR, find_python_with_trimesh
import vram_release

ROOT = Path(__file__).resolve().parent
PY = ROOT / 'ComfyUI' / 'venv' / 'Scripts' / 'python.exe'
TOKEN = secrets.token_urlsafe(32)
PREFIX = '/' + TOKEN
CACHE = ROOT / '.fig_cache'
lock = threading.RLock()
# 全局锁只用来登记/检查状态，不在持锁时做耗时等待（否则 /api/status 轮询会一起卡住）。
# 释放显存、启动任务这类较慢的独占操作，持锁登记到 _exclusive 后在锁外执行。
_exclusive = None
pages = {}
owned_comfy = None
COMFY_IDLE_SECONDS = 180
PAGE_CLOSE_GRACE_SECONDS = 20
APP_ICON = ROOT / 'FigureAI.ico'
CONTROLLER_VERSION = 2  # Figure AI.exe 据此判断已运行的服务是否为旧版
# 本机服务（ComfyUI / Ollama）直连，不受系统代理影响；云端请求仍走默认 urllib 设置。
LOCAL_HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_probe_cache = {}


def cached(key, ttl, compute):
    """界面每 3 秒轮询一次状态；多个窗口/页面时，探测结果在 ttl 内共享，避免重复阻塞请求。"""
    now = time.monotonic()
    hit = _probe_cache.get(key)
    if hit and now - hit[0] < ttl:
        return hit[1]
    value = compute()
    _probe_cache[key] = (now, value)
    return value


def _probe_comfy():
    try:
        with LOCAL_HTTP.open('http://127.0.0.1:8188/system_stats', timeout=2) as r:
            return json.load(r)
    except Exception:  # noqa: BLE001
        return None


def _probe_ollama():
    try:
        with LOCAL_HTTP.open('http://127.0.0.1:11434/api/tags', timeout=2):
            return True
    except Exception:  # noqa: BLE001
        return False


QWEN_FILES = (
    (ROOT/'ComfyUI'/'models'/'diffusion_models'/'qwen_image_edit_2509_fp8_e4m3fn.safetensors', 20430698424),
    (ROOT/'ComfyUI'/'models'/'text_encoders'/'qwen_2.5_vl_7b_fp8_scaled.safetensors', 9384670680),
    (ROOT/'ComfyUI'/'models'/'vae'/'qwen_image_vae.safetensors', 253806246),
)


def _file_size(path):
    for candidate in (path, Path(str(path) + '.part')):
        try:
            return candidate.stat().st_size
        except OSError:
            continue
    return 0


def qwen_weights():
    sizes = [(_file_size(path), size, path.is_file()) for path, size in QWEN_FILES]
    return {'ready': all(is_file and got == size for got, size, is_file in sizes),
            'downloaded': sum(min(size, got) for got, size, _ in sizes),
            'total': sum(size for _, size, _ in sizes)}


def _job_running():
    return bool(job_runner.snapshot(CACHE, with_output=False).get('running'))


def _claim_exclusive(name, busy_message):
    """持锁登记一个独占操作；调用方必须在 finally 里 _end_exclusive()。"""
    global _exclusive
    with lock:
        if _exclusive is not None:
            raise ValueError(busy_message)
        _exclusive = name


def _end_exclusive():
    global _exclusive
    with lock:
        _exclusive = None


def release_vram(mode='soft', reason='manual'):
    _claim_exclusive('release', '正在释放显存或启动任务，请稍候再试')
    try:
        with lock:
            if _job_running():
                raise ValueError('有任务正在运行，等任务结束后再释放显存')
            listener = local_runtime.owned_comfy_listener(owned_comfy)
        # 终止进程、等待显存回落都可能要十几秒，在锁外进行
        return vram_release.release(mode, listener=listener)
    finally:
        _end_exclusive()


keep_comfy_on_exit = False


def on_exit():
    if owned_comfy is not None and not keep_comfy_on_exit:
        try:
            release_vram('full', 'exit')
        except Exception as exc:
            print(f'保留 ComfyUI：{exc}', flush=True)


def page_event(tab, auto, closed=False):
    if not isinstance(tab, str) or len(tab) > 96:
        raise ValueError('无效的页面编号')
    now = time.monotonic()
    with lock:
        for name, (seen, ended, _) in list(pages.items()):
            grace = PAGE_CLOSE_GRACE_SECONDS if ended else COMFY_IDLE_SECONDS
            if now - seen >= grace:
                del pages[name]
        pages[tab] = (now, closed, auto)


def check_idle():
    now = time.monotonic()
    with lock:
        if not pages or any(now - seen < (PAGE_CLOSE_GRACE_SECONDS if closed else COMFY_IDLE_SECONDS)
                            for seen, closed, _ in pages.values()):
            return
        if not max(pages.values(), key=lambda page: page[0])[2] or owned_comfy is None:
            pages.clear()
            return
        if _job_running():
            return
    # 查询队列和释放都会阻塞，放到锁外；release_vram 内部会再次确认没有任务
    if vram_release.comfyui_busy():
        return
    release_vram('full', 'UI closed')
    with lock:
        pages.clear()


def comfyui_idle_watchdog():
    while True:
        time.sleep(5)
        try:
            check_idle()
        except (OSError, RuntimeError, ValueError):
            continue


def start_comfyui():
    global owned_comfy
    with lock:
        if _exclusive == 'release':
            raise ValueError('正在释放显存，请稍候再启动 ComfyUI')
    # ensure_comfy 最多等 120 秒，且已用 comfy.lock 文件锁跨进程串行化，不需要持全局锁
    proc = local_runtime.ensure_comfy(ROOT, PY, vram_release.comfyui_running)
    if proc is not None:
        with lock:
            owned_comfy = proc
    return proc is not None


# Tkinter 只能在创建它的线程里用；HTTP 请求跑在各自的工作线程上，
# 所以所有文件对话框统一交给这一个线程，同时来的选择请求依次排队。
_FILE_DIALOG = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix='file-dialog')
_PICK_TYPES = {
    'image': [('图片', '*.png *.jpg *.jpeg *.webp'), ('所有文件', '*.*')],
    'body': [('素体（Maya/OBJ）', '*.mb *.ma *.obj'), ('所有文件', '*.*')],
    'character': [('角色模型', '*.obj *.fbx *.glb *.gltf *.stl'), ('所有文件', '*.*')],
    'pose': [('姿势文件', '*.glb'), ('所有文件', '*.*')],
}
_PICK_DEFAULT_TYPES = [('3D 模型', '*.glb *.gltf *.obj *.stl *.ply *.3mf'), ('所有文件', '*.*')]


def _pick_files(kind, multiple):
    import tkinter as tk
    from tkinter import filedialog
    types = _PICK_TYPES.get(kind, _PICK_DEFAULT_TYPES) if isinstance(kind, str) else _PICK_DEFAULT_TYPES
    initialdir = str(ROOT / 'ComfyUI' / 'output')
    root = tk.Tk(); root.withdraw(); root.attributes('-topmost', True)
    try:
        if multiple:
            return list(filedialog.askopenfilenames(parent=root, title='选择图片（可多选）',
                                                    filetypes=types, initialdir=initialdir))
        path = filedialog.askopenfilename(parent=root, title='选择图片' if kind == 'image' else '选择3D模型',
                                          filetypes=types, initialdir=initialdir)
        return [path] if path else []
    finally:
        root.destroy()


CAPTION_FIELDS = ("subject", "pose", "hair_and_face", "clothing", "accessories", "style_and_composition")
CAPTION_SCHEMA = {
    "type": "object",
    "properties": {key: {"type": "array", "items": {"type": "string"}} for key in CAPTION_FIELDS},
    "required": list(CAPTION_FIELDS),
}

EDIT_MASK_METHODS = frozenset(("auto", "local", "remove"))
_INTERNAL_QWEN_EDIT_ARTIFACT = re.compile(r"^fig_edit_[0-9a-f]+_\d+_\.(?:png|jpg|jpeg|webp)$", re.IGNORECASE)

# R30：与 fig.PRINT_FLAG_DEFAULTS 使用同一套键名（回归测试防止两端漂移）。
# 控制中心把前端的布尔项翻译成 fig.py 的 CLI 开关，避免出现
# 「convert_3d 有能力、fig.py 有开关、但控制中心用不上」的断层。
PRINT_FLAG_ARGS = {
    'strict_watertight': '--strict-watertight',
    'drop_floating_parts': '--drop-floating-parts',
    'strict_single_body': '--strict-single-body',
}


def print_quality_flags(body):
    """把质量门禁布尔项翻译成 fig.py 的 CLI 开关；非法类型显式报错而非静默忽略。"""
    if not isinstance(body, dict):
        raise ValueError('参数必须是对象')
    flags = []
    for key, flag in PRINT_FLAG_ARGS.items():
        value = body.get(key, False)
        if not isinstance(value, (bool, int, str, type(None))):
            raise ValueError('%s 必须是布尔值' % key)
        if isinstance(value, str):
            value = value.strip().lower()
        if value in (True, 1, '1', 'true'):
            flags.append(flag)
        elif value not in (False, 0, None, '', '0', 'false'):
            raise ValueError('%s 必须是布尔值' % key)
    return flags


def edit_requires_mask(method):
    """Only local edit variants consume a drawn mask; whole-frame edit never does."""
    return method in EDIT_MASK_METHODS


def is_internal_qwen_edit_artifact(path):
    """Hide Qwen's raw crop/frame from the user-facing recent-output gallery."""
    return bool(_INTERNAL_QWEN_EDIT_ARTIFACT.fullmatch(Path(path).name))


def recent_outputs(directory):
    def images(entries):
        for entry in entries:
            if Path(entry.name).suffix.lower() not in ('.png', '.jpg', '.jpeg', '.webp'):
                continue
            if is_internal_qwen_edit_artifact(entry.name):
                continue
            try:
                info = entry.stat()
            except OSError:
                continue  # A generator may rename or remove a file during the scan.
            if stat.S_ISREG(info.st_mode):
                yield info.st_mtime_ns, entry.name, entry.path, info.st_size

    try:
        with os.scandir(directory) as entries:
            latest = heapq.nlargest(24, images(entries))
    except OSError:
        return []
    return [{'path': path, 'name': name, 'mtime': ns // 1_000_000_000,
             'version': f'{ns}-{size}'} for ns, name, path, size in latest]


class FigError(ValueError):
    """带稳定错误码与可执行提示的业务错误（移植自 AI3D errors.mjs 的 E_* 契约）。

    继承 ValueError：所有既有 ``except ValueError`` 分支不用改，旧前端只读 ``error`` 字段也照常工作；
    新前端按 ``code`` 显示 ``hint``。错误码一旦发布就不再改含义——前端和文档都靠它。
    """
    def __init__(self, message, code='E_BAD_REQUEST', hint=''):
        super().__init__(message)
        self.code, self.hint = code, hint


# 稳定错误码 → 默认提示（调用方可用更具体的 hint 覆盖）。
ERROR_CODES = {
    'E_JOB_BUSY':          '等当前任务结束，或到控制中心顶部查看正在运行的任务',
    'E_REQUEST_TOO_LARGE': '请求体超过 8MB；缩小图片或减少参考图数量',
    'E_FILE_MISSING':      '重新选择文件；含中文/空格的路径请用「选择」按钮而不是手输',
    'E_API_KEY_MISSING':   '在对应卡片的「填写 / 更换 API Key」里粘贴；也可用环境变量',
    'E_VLM_BAD_RESPONSE':  '7B 视觉模型偶尔返回不完整的 JSON；重试一次通常即可，仍失败请手动填写描述',
    'E_VLM_EMPTY':         '换一张主体更清晰的图，或直接手写描述',
    'E_OLLAMA_DOWN':       '启动 Ollama（ollama serve），确认 ollama list 里有所需模型',
    'E_OLLAMA_ERROR':      'Ollama 在运行但调用失败；看日志里的 HTTP 状态码，必要时 ollama pull 对应模型',
    'E_PROMPT_EMPTY':      '写一句中文描述或英文 tags',
    'E_INVALID_PARAM':     '按页面下拉框/说明选择合法取值',
    'E_BAD_REQUEST':       '请求参数有误，请检查后重试',
}


def _error_payload(exc):
    code = getattr(exc, 'code', '') or 'E_BAD_REQUEST'
    return {'error': str(exc), 'code': code,
            'hint': getattr(exc, 'hint', '') or ERROR_CODES.get(code, '')}


def _parse_caption_json(text):
    """把视觉模型的自由文本解析成 CAPTION_FIELDS 结构（移植自 AI3D multimodal.parseCaption）。

    Ollama 带 ``format`` 时通常直接返回 JSON，但 7B 级模型仍会：
    ① 把对象裹进 ```json 围栏；② 先说一句引导语再给围栏；③ 把字段名写成中文。
    旧实现只做 ``json.loads``，这三种情况全部报"不完整的描述"。
    这里按 宽松度递增 的顺序尝试：直接解析 → 去围栏 → 抓第一个 {...} → 中文键名映射。
    全部失败才返回 None，由调用方给出可操作的错误。
    """
    raw = str(text or '').strip()
    if not raw:
        return None
    candidates = [raw, re.sub(r'^```(?:json)?\s*|\s*```$', '', raw).strip()]
    fenced = re.search(r'```(?:json)?\s*([\s\S]*?)\s*```', raw)
    if fenced:
        candidates.append(fenced.group(1).strip())
    brace = re.search(r'\{[\s\S]*\}', raw)
    if brace:
        candidates.append(brace.group(0))
    data = None
    for candidate in candidates:
        if not candidate.startswith('{'):
            continue
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            data = parsed
            break
    if data is None:
        return None
    # 中文字段名 → 英文（模型偶尔会按提示语言改写键名）
    aliases = {'主体': 'subject', '姿势': 'pose', '姿态': 'pose', '头发与面部': 'hair_and_face',
               '头发': 'hair_and_face', '面部': 'hair_and_face', '服装': 'clothing', '衣服': 'clothing',
               '配饰': 'accessories', '饰品': 'accessories', '风格与构图': 'style_and_composition',
               '风格': 'style_and_composition', '构图': 'style_and_composition'}
    out = {}
    for key, value in data.items():
        name = aliases.get(str(key).strip().casefold(), None) or aliases.get(str(key).strip())
        name = name or (str(key).strip().casefold() if str(key).strip().casefold() in CAPTION_FIELDS else None)
        if not name:
            continue
        # 单个字符串也接受——clean_caption 要求 list，这里包一层
        if isinstance(value, str):
            value = [value] if value.strip() else []
        if isinstance(value, list):
            merged = out.get(name, [])
            merged.extend(v for v in value if isinstance(v, str))
            out[name] = merged
    return out or None


def clean_caption(data):
    if not isinstance(data, dict):
        raise FigError('识图结果格式不正确，请重试或手动输入', 'E_VLM_BAD_RESPONSE')
    seen, result = set(), []
    for field in CAPTION_FIELDS:
        items = data.get(field, [])
        if not isinstance(items, list):
            raise FigError('识图结果格式不正确，请重试或手动输入', 'E_VLM_BAD_RESPONSE')
        for item in items:
            if not isinstance(item, str):
                continue
            for tag in re.split(r'[,;\n]+', item):
                tag = re.sub(r'\s+', ' ', tag).strip(' .:-*')
                key = re.sub(r'[^\w]+', ' ', tag.casefold()).strip()
                if not key or key in seen or re.match(r'^(no|not visible|unknown|unclear|none|n a)\b', key):
                    continue
                seen.add(key)
                result.append(tag)
    prompt = ', '.join(result)
    if not prompt:
        raise FigError('视觉模型没有返回可用的可见细节，请重试或手动输入', 'E_VLM_EMPTY')
    return prompt

def _garment_poses():
    """服装解算可用的姿势名（garment/gc_pipeline/poses/*.json）。"""
    d = ROOT / 'garment' / 'gc_pipeline' / 'poses'
    return sorted(p.stem for p in d.glob('*.json')) if d.is_dir() else []


def _checked_ref_paths(body):
    """校验并返回参考图路径列表（多参考图槽位用）。"""
    refs = body.get('refs') or []
    if not isinstance(refs, list) or len(refs) > 30:
        raise ValueError('参考图数量过多')
    refs = [str(p).strip() for p in refs if str(p).strip()]
    for ref_path in refs:
        if not os.path.isfile(ref_path):
            raise ValueError('参考图不存在: ' + ref_path)
    return refs


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args): pass
    def send_json(self, data, status=200):
        body = json.dumps(data, ensure_ascii=False).encode('utf-8')
        self.send_response(status); self.send_header('Content-Type', 'application/json; charset=utf-8'); self.send_header('Cache-Control', 'no-store'); self.end_headers(); self.wfile.write(body)
    def allowed(self):
        origin = self.headers.get('Origin')
        return self.headers.get('Host') == f'127.0.0.1:{self.server.server_port}' and (not origin or origin == f'http://127.0.0.1:{self.server.server_port}') and self.path.startswith(PREFIX + '/')
    def do_GET(self):
        if not self.allowed(): self.send_error(403); return
        route = urllib.parse.urlsplit(self.path).path[len(PREFIX):]
        if urllib.parse.unquote(route) in ('/FigureAI.ico', '/手办AI启动器.ico'):
            try:
                data = APP_ICON.read_bytes()
            except FileNotFoundError:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header('Content-Type', 'image/x-icon')
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-cache')
            self.end_headers()
            self.wfile.write(data)
            return
        if route == '/api/instance':
            self.send_json({'pid': os.getpid(), 'version': CONTROLLER_VERSION}); return
        if route == '/completion':
            self.send_response(302)
            self.send_header('Location', PREFIX + '/#/edit')
            self.end_headers(); return
        if route == '/completion.js':
            data = (ROOT / 'completion.js').read_bytes()
            self.send_response(200)
            self.send_header('Content-Type', 'text/javascript; charset=utf-8')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.end_headers(); self.wfile.write(data); return
        if route == '/api/completion_capabilities':
            import completion
            self.send_json(completion.capabilities()); return
        if route == '/api/completion_image':
            try:
                query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                path = Path(query.get('path', [''])[0]).resolve()
                output_root = (ROOT / 'ComfyUI' / 'output').resolve()
                if not path.is_relative_to(output_root) or path.suffix.lower() != '.png' or not path.is_file():
                    raise ValueError('仅可读取输出目录中的 PNG 图片')
                data = path.read_bytes()
                self.send_response(200); self.send_header('Content-Type', 'image/png')
                self.send_header('Cache-Control', 'no-store'); self.send_header('Referrer-Policy', 'no-referrer')
                if query.get('download') == ['1']:
                    self.send_header('Content-Disposition', 'attachment; filename="' + path.name.encode('ascii', 'replace').decode('ascii') + '"')
                self.end_headers(); self.wfile.write(data); return
            except (ValueError, OSError) as exc:
                self.send_json(_error_payload(exc), 400); return
        if route == '/':
            data = (ROOT / '启动器.html').read_text(encoding='utf-8').replace(
                '<!-- COMPLETION_INLINE -->', (ROOT / 'completion-panel.html').read_text(encoding='utf-8')).encode('utf-8')
            self.send_response(200); self.send_header('Content-Type','text/html; charset=utf-8'); self.send_header('Cache-Control','no-store'); self.send_header('Referrer-Policy','no-referrer'); self.end_headers(); self.wfile.write(data); return
        if route == '/api/meshy_config':
            cfg_path = ROOT / 'meshy_config.json'
            cfg = {}
            try:
                cfg = json.loads(cfg_path.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                cfg = {}
            key = os.environ.get('MESHY_API_KEY', '') or str(cfg.get('api_key', ''))
            masked = (key[:6] + '…' + key[-4:]) if len(key) > 12 else ('已配置' if key else '')
            self.send_json({'ok': True, 'has_key': bool(key), 'masked': masked,
                            'ai_model': cfg.get('ai_model') or 'meshy-7.1',
                            'source': 'env' if os.environ.get('MESHY_API_KEY') else 'file'}); return
        if route == '/api/animchar_config':
            import animchar_client
            keys = animchar_client.api_keys()
            self.send_json({'ok': True, 'has_key': bool(keys), 'count': len(keys),
                            'masked': (animchar_client.mask(keys[0]) + (f' 等 {len(keys)} 个账号' if len(keys) > 1 else '')) if keys else ''}); return
        if route == '/api/animchar_accounts':
            # 实时查询每个账号的积分（并发，约 1~3 秒）
            import animchar_client
            accounts = animchar_client.accounts_status()
            self.send_json({'ok': True, 'accounts': accounts, 'cost': animchar_client.COST_PER_IMAGE,
                            'total': sum(a['credits'] or 0 for a in accounts)}); return
        if route == '/api/meshy_balance':
            try:
                import sys as _sys
                _sys.path.insert(0, str(ROOT))
                import meshy_client as _meshy
                self.send_json({'ok': True, 'balance': _meshy.balance()}); return
            except Exception as exc:  # noqa: BLE001
                self.send_json({'ok': False, 'error': str(exc)}); return
        if route == '/api/outputs':
            self.send_json({'files': recent_outputs(ROOT / 'ComfyUI' / 'output')}); return
        if route == '/api/heartbeat':
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            page_event(q.get('tab', ['legacy'])[0], q.get('auto', ['1'])[0] != '0')
            self.send_json({'ok': True}); return
        if route == '/api/gpu':
            self.send_json({'gpu': vram_release.gpu_usage(),
                            'comfy_running': vram_release.comfyui_running()}); return
        if route == '/api/status':
            with lock: data = job_runner.snapshot(CACHE)
            data['qwen_weights'] = cached('qwen', 5, qwen_weights)
            data['comfy'] = cached('comfy', 1.5, _probe_comfy)
            data['ollama'] = cached('ollama', 3, _probe_ollama)
            self.send_json(data); return
        self.send_error(404)
    def do_POST(self):
        if not self.allowed() or self.headers.get('Origin') != f'http://127.0.0.1:{self.server.server_port}' or self.headers.get('Content-Type') != 'application/json': self.send_error(403); return
        try:
            size = int(self.headers.get('Content-Length', 0))
            if size > 8 * 1024 * 1024: raise FigError('请求过大', 'E_REQUEST_TOO_LARGE')
            body = json.loads(self.rfile.read(size))
            route = urllib.parse.urlsplit(self.path).path[len(PREFIX):]
            if route == '/api/page_closed':
                # 页面关闭（pagehide + keepalive fetch）。auto=false 表示用户关掉了自动释放。
                page_event(body.get('tab', 'legacy'), bool(body.get('auto', True)), closed=True)
                self.send_json({'ok': True}); return
            if route == '/api/release_vram':
                mode = str(body.get('mode', 'soft'))
                if mode not in ('soft', 'full'): raise ValueError('未知释放模式')
                self.send_json({'ok': True, 'report': release_vram(mode, 'manual')}); return
            if route == '/api/start_comfyui':
                self.send_json({'ok': True, 'started': start_comfyui()}); return
            if route == '/api/completion_validate':
                import completion
                project, image = completion.validate_project(body.get('project'))
                self.send_json({'project': project}); return
            if route == '/api/completion_preview':
                import completion
                import hashlib
                source_path = str(body.get('path', ''))
                image = completion.load_source(source_path)
                digest = hashlib.sha256(Path(source_path).read_bytes()).hexdigest()
                if body.get('source_sha256') and body['source_sha256'] != digest:
                    raise ValueError('原图内容已改变，请重新载入图片并检查标注')
                original_size = list(image.size)
                image.thumbnail((1600, 1600))
                buf = io.BytesIO(); image.save(buf, format='PNG')
                self.send_json({'source_size': original_size, 'source_sha256': digest,
                    'image': 'data:image/png;base64,' + base64.b64encode(buf.getvalue()).decode('ascii')}); return
            if route == '/api/completion_save':
                import completion
                path, project, original, layers = completion.prepare(body.get('project'))
                self.send_json({'path': str(path), 'project': project,
                    'expanded_path': str(path.parent / 'expanded.png'),
                    'mask_path': str(path.parent / 'mask.png'), 'guide_path': str(path.parent / 'guide.png')}); return
            if route == '/api/open':
                folder = body.get('folder')
                if folder == 'comfyui':
                    # 桌面窗口里 window.open 不可靠，交给系统默认浏览器打开 ComfyUI 网页
                    webbrowser.open('http://127.0.0.1:8188/'); self.send_json({'ok': True}); return
                dirs = {'output': ROOT/'ComfyUI'/'output', 'print':Path(FINAL_DIR), 'project':ROOT, 'pose': ROOT/'ComfyUI'/'output'/'pose'}
                if folder not in dirs: raise ValueError('未知目录')
                target = dirs[folder]; target.mkdir(parents=True,exist_ok=True); os.startfile(str(target)); self.send_json({'ok':True}); return
            if route == '/api/reveal':
                target = Path(str(body.get('path', ''))).resolve()
                if not target.is_file(): raise ValueError('文件不存在')
                subprocess.Popen(['explorer.exe', '/select,', str(target)])
                self.send_json({'ok': True}); return
            if route == '/api/shutdown':
                # 桌面窗口关闭时调用：停止 HTTP 服务（atexit 会释放本实例启动的空闲 ComfyUI）。
                # 后台任务由独立的 job_runner 进程持有，不受影响，下次打开窗口可继续查看进度。
                global keep_comfy_on_exit
                with lock:
                    latest = max(pages.values(), key=lambda page: page[0], default=None)
                # 尊重页面上的「关闭窗口后自动释放显存」开关（随心跳上报）
                keep_comfy_on_exit = not bool(body.get('auto', latest[2] if latest else True))
                self.send_json({'ok': True, 'job_running': _job_running()})
                threading.Thread(target=self.server.shutdown, daemon=True).start(); return
            if route == '/api/command':
                subprocess.Popen(['cmd.exe', '/K', 'cd /d "' + str(ROOT) + '"'], cwd=str(ROOT), creationflags=subprocess.CREATE_NEW_CONSOLE)
                self.send_json({'ok': True}); return
            if route == '/api/meshy_config':
                action = str(body.get('action', 'test'))
                cfg_path = ROOT / 'meshy_config.json'
                try:
                    cfg = json.loads(cfg_path.read_text(encoding='utf-8'))
                except (OSError, ValueError):
                    cfg = {}
                import sys as _sys
                _sys.path.insert(0, str(ROOT))
                import meshy_client as _meshy
                if action == 'save':
                    key = str(body.get('api_key', '')).strip()
                    if not key:
                        raise FigError('请填写 API key', 'E_API_KEY_MISSING')
                    if len(key) < 20 or len(key) > 200 or not all(33 <= ord(c) <= 126 for c in key):
                        raise ValueError('API key 格式不对（应为 Meshy 控制台生成的密钥）')
                    cfg['api_key'] = key
                    cfg.setdefault('ai_model', 'meshy-7.1')
                    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding='utf-8')
                    balance = None
                    try:
                        _meshy.CONFIG = cfg
                        balance = _meshy.balance()
                    except Exception:  # noqa: BLE001
                        balance = None
                    self.send_json({'ok': True, 'has_key': True, 'masked': key[:6] + '…' + key[-4:],
                                    'balance': balance, 'message': '已保存并生效'}); return
                if action == 'clear':
                    cfg.pop('api_key', None)
                    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding='utf-8')
                    self.send_json({'ok': True, 'has_key': False, 'message': '已清除 API key'}); return
                # test
                try:
                    _meshy.CONFIG = cfg
                    balance = _meshy.balance()
                    self.send_json({'ok': True, 'balance': balance}); return
                except Exception as exc:  # noqa: BLE001
                    self.send_json({'ok': False, 'error': str(exc)}); return
            if route == '/api/animchar_config':
                import animchar_client
                action = str(body.get('action', 'test'))
                if action in ('save', 'add'):
                    # 可一次粘贴多个密钥（换行 / 逗号 / 空格分隔），追加到账号列表末尾
                    raw = str(body.get('api_key', '') or body.get('keys', ''))
                    keys = [k for k in re.split(r'[\s,;，；]+', raw) if k]
                    if not keys:
                        raise FigError('请填写 API key', 'E_API_KEY_MISSING')
                    bad = [k for k in keys if not animchar_client.valid_key(k)]
                    if bad:
                        raise ValueError(f'有 {len(bad)} 个 key 格式不对（应为 AnimChar 账号设置里的密钥）')
                    added, total = animchar_client.add_keys(keys)
                    self.send_json({'ok': True, 'added': added, 'skipped': len(keys) - added, 'count': total}); return
                if action == 'remove':
                    try: index = int(body.get('index'))
                    except (TypeError, ValueError): raise ValueError('无效的账号')
                    self.send_json({'ok': True, 'count': animchar_client.remove_key(index)}); return
                if action == 'clear':
                    cfg = animchar_client.load_config()
                    cfg.pop('api_key', None); cfg.pop('api_keys', None)
                    animchar_client.save_config(cfg)
                    self.send_json({'ok': True, 'count': 0}); return
                try:
                    self.send_json({'ok': True, 'credits': animchar_client.credits()[0]}); return
                except animchar_client.AnimCharError as exc:
                    self.send_json({'ok': False, 'error': str(exc)}); return
            if route == '/api/mesh_info':
                path = str(body.get('path', ''))
                if not os.path.isfile(path):
                    raise ValueError('模型文件不存在')
                code = (
                    "import sys,json,trimesh\n"
                    "m=trimesh.load(sys.argv[1], force='mesh', process=True)\n"
                    "print(json.dumps({'faces':int(len(m.faces)),'vertices':int(len(m.vertices)),"
                    "'watertight':bool(m.is_watertight),'extents':[round(float(x),4) for x in m.extents]}))\n")
                try:
                    import sys as _sys
                    trimesh_py = find_python_with_trimesh()
                    runner = trimesh_py if trimesh_py != _sys.executable else str(PY)
                    out = subprocess.check_output([runner, '-c', code, path], text=True, timeout=300)
                    info = json.loads(out.strip().splitlines()[-1])
                except Exception as exc:  # noqa: BLE001
                    raise ValueError('读取模型失败: ' + str(exc))
                info['size_mb'] = round(os.path.getsize(path) / 1e6, 2)
                info['path'] = path
                self.send_json({'ok': True, 'info': info}); return
            if route == '/api/pick':
                chosen = _FILE_DIALOG.submit(_pick_files, body.get('kind'), bool(body.get('multiple'))).result()
                self.send_json({'path': chosen[0] if chosen else '', 'paths': chosen}); return
            if route == '/api/caption':
                path = str(body.get('path', ''))
                if not os.path.isfile(path): raise FigError('请选择存在的图片', 'E_FILE_MISSING')
                from PIL import Image, ImageOps
                try:
                    with Image.open(path) as original:
                        original = ImageOps.exif_transpose(original)
                        original.thumbnail((1536, 1536))
                        if original.mode in ('RGBA', 'LA') or 'transparency' in original.info:
                            rgba = original.convert('RGBA')
                            image = Image.new('RGB', rgba.size, 'white')
                            image.paste(rgba, mask=rgba.getchannel('A'))
                        else:
                            image = original.convert('RGB')
                        buf = io.BytesIO()
                        image.save(buf, format='JPEG', quality=90)
                except (OSError, ValueError) as exc:
                    raise ValueError('无法读取图片，请选择有效的 PNG、JPG 或 WebP 文件') from exc
                instruction = (
                    'Describe the visible content of the reference image for a faithful image editing task. '
                    'Return the requested JSON object. For each field, use a short list of distinct English '
                    'phrases. Identify subject count, viewpoint, body pose and relative limb positions, '
                    'hair color and shape, visible face, clothing pieces and their colors, distinctive '
                    'accessories and their positions, and artistic style and composition. Distinguish the '
                    'depicted artwork from the photographed object and its surroundings. '
                    'Mention only clearly visible details; leave a field empty when uncertain. '
                    'Do not infer hidden anatomy, identity or invisible details. Never repeat a phrase.'
                )
                payload = json.dumps({
                    'model': 'qwen2.5vl:7b', 'prompt': instruction,
                    'images': [base64.b64encode(buf.getvalue()).decode('ascii')],
                    'format': CAPTION_SCHEMA, 'stream': False, 'keep_alive': 0,
                    'options': {'temperature': 0.1, 'num_predict': 700, 'repeat_penalty': 1.2}
                }).encode('utf-8')
                req = urllib.request.Request('http://127.0.0.1:11434/api/generate', data=payload,
                                             headers={'Content-Type': 'application/json'})
                try:
                    with LOCAL_HTTP.open(req, timeout=300) as response:
                        result = json.load(response)
                except urllib.error.HTTPError as exc:
                    raise FigError(f'本地视觉模型出错（HTTP {exc.code}）；请确认 qwen2.5vl:7b 可用', 'E_OLLAMA_ERROR') from exc
                except (urllib.error.URLError, TimeoutError) as exc:
                    raise FigError('无法连接本地视觉模型或识别超时，请检查 Ollama 是否运行', 'E_OLLAMA_DOWN') from exc
                details = _parse_caption_json(result.get('response', ''))
                if details is None:
                    raise FigError('识图返回了不完整的描述，请重试或手动输入', 'E_VLM_BAD_RESPONSE')
                prompt = clean_caption(details)
                self.send_json({'prompt': prompt}); return
            if route == '/api/edit_preview':
                path = str(body.get('path', ''))
                if not os.path.isfile(path): raise FigError('请选择存在的图片', 'E_FILE_MISSING')
                from PIL import Image, ImageOps
                thumbnail = body.get('thumbnail') is True
                buf = io.BytesIO()
                with Image.open(path) as f:
                    if thumbnail:
                        f.thumbnail((256, 256))
                        ImageOps.exif_transpose(f).convert('RGB').save(buf, format='JPEG', quality=82)
                    else:
                        image = ImageOps.exif_transpose(f).convert('RGB')
                        image.thumbnail((1024, 1024))
                        image.save(buf, format='PNG')
                mime = 'image/jpeg' if thumbnail else 'image/png'
                self.send_json({'image': f'data:{mime};base64,' + base64.b64encode(buf.getvalue()).decode('ascii')}); return
            if route == '/api/optimize_edit':
                request = str(body.get('request', '')).strip()
                if not request or len(request) > 2000: raise ValueError('请输入不超过2000字的修改要求')
                payload = json.dumps({'model':'qwen3:8b', 'stream':False, 'think':False,
                    'system': ('You rewrite image-edit requests. Preserve exactly the requested changes and restrictions. '
                               'Do not add new design details. Output only a short editing instruction in Chinese. '
                               'Do not mention steps, image generation parameters, or provide commentary.'),
                    'prompt':request, 'keep_alive':0,
                    'options':{'temperature':0.1,'num_predict':300,'repeat_penalty':1.15}}).encode('utf-8')
                req=urllib.request.Request('http://127.0.0.1:11434/api/generate',data=payload,headers={'Content-Type':'application/json'})
                try:
                    with LOCAL_HTTP.open(req,timeout=300) as response: result=json.load(response)
                except (urllib.error.URLError, TimeoutError) as exc:
                    raise FigError('本地提示词优化不可用，请检查 Ollama 和 qwen3:8b', 'E_OLLAMA_DOWN') from exc
                optimized=re.sub(r'<think>.*?</think>', '', str(result.get('response','')), flags=re.DOTALL).strip()
                if not optimized: raise ValueError('优化结果为空，请重试或直接使用原要求')
                self.send_json({'instruction':optimized}); return
            if route == '/api/garment_poses':
                self.send_json({'poses': _garment_poses()}); return
            if route == '/api/run':
                mode=body['mode']
                if mode not in ('auto','img','i2i','model','print','doctor','desensitize','restore','image_print','edit_image','multiview','mv3d_build','mv3d_render','mv3d_repaint','model_edit','complete_image','garment','pose'): raise ValueError('不支持的操作')
                args=[str(PY),'-u',str(ROOT/'fig.py'),mode]
                if mode == 'pose':
                    # 姿势捕捉：参考图 →（云端 AnimChar）姿势 →（本地 Blender）套到角色模型
                    args = [str(PY), '-u', str(ROOT/'pose_capture.py')]
                    image = str(body.get('image', '') or '')
                    pose_glb = str(body.get('pose_glb', '') or '')
                    if pose_glb:
                        if not os.path.isfile(pose_glb) or not pose_glb.lower().endswith('.glb'):
                            raise ValueError('请选择存在的姿势文件（.glb）')
                        args += ['--pose-glb', pose_glb]
                    else:
                        if not os.path.isfile(image) or os.path.splitext(image)[1].lower() not in ('.png', '.jpg', '.jpeg'):
                            raise ValueError('请选择参考图（AnimChar 只接受 .png / .jpg）')
                        import animchar_client
                        if not animchar_client.api_keys():
                            raise ValueError('请先在「系统与设置」填写 AnimChar API Key')
                        args += ['--image', image]
                        if body.get('standard'): args.append('--standard')
                        if body.get('optimize'): args.append('--optimize')
                    mesh = str(body.get('mesh', '') or '')
                    if mesh:
                        if not os.path.isfile(mesh) or os.path.splitext(mesh)[1].lower() not in ('.obj', '.fbx', '.glb', '.gltf', '.stl'):
                            raise ValueError('角色模型须为 .obj / .fbx / .glb / .stl')
                        args += ['--mesh', mesh]
                    order_ref = str(body.get('order_ref', '') or '')
                    if order_ref:
                        if not os.path.isfile(order_ref) or not order_ref.lower().endswith('.obj'):
                            raise ValueError('顶点顺序参考须为 .obj')
                        args += ['--order-ref', order_ref]
                    try: rot = float(body.get('rotate_z', 0) or 0)
                    except (TypeError, ValueError): raise ValueError('无效的旋转角度')
                    if rot not in (0, 90, 180, 270): raise ValueError('旋转角度只能是 0/90/180/270')
                    if rot: args += ['--rotate-z', str(rot)]
                    if body.get('upright') is False: args.append('--no-upright')
                    name = re.sub(r'[^\w\-]', '_', str(body.get('name', '') or ''))[:40]
                    if name: args += ['--name', name]
                if mode == 'garment':
                    # 服装解算：素体 + 立绘多视图 →（可选姿势过渡）→ STL，交付到最终成品目录
                    bpath=str(body.get('path',''))
                    if not os.path.isfile(bpath) or os.path.splitext(bpath)[1].lower() not in ('.mb','.ma','.obj'):
                        raise ValueError('请选择素体文件（.mb / .ma / .obj）')
                    art=_checked_ref_paths({'refs': body.get('art') or []})
                    if not art: raise ValueError('请至少选择一张角色立绘（第一张为正面）')
                    args += [bpath, '--art'] + art + ['--out-dir', FINAL_DIR]
                    pose=str(body.get('pose','') or '')
                    if pose:
                        if pose not in _garment_poses(): raise ValueError('无效的姿势')
                        if os.path.splitext(bpath)[1].lower() == '.obj': raise ValueError('姿势过渡需要带骨骼的 Maya 素体（.mb）')
                        args += ['--pose', pose]
                    name=re.sub(r'[^\w\-]', '_', str(body.get('name','') or ''))[:40]
                    if name: args += ['--name', name]
                    try: height=float(body.get('height', 0) or 0)
                    except (TypeError, ValueError): raise ValueError('无效的成品高度')
                    if height and not 50 <= height <= 500: raise ValueError('成品高度应在 50~500mm（0 = 原始尺寸）')
                    if height: args += ['--model-height', str(height)]
                if mode == 'complete_image':
                    import completion
                    with lock:
                        if _job_running(): raise FigError('已有任务正在运行', 'E_JOB_BUSY')
                    data = body.get('project')
                    if not isinstance(data, dict) or not str(data.get('instruction', '')).strip():
                        raise FigError('请填写补全要求', 'E_PROMPT_EMPTY')
                    project_path, project, original, layers = completion.prepare(data)
                    args = [str(PY), '-u', str(ROOT/'completion.py'), str(project_path)]
                # mv3d_build / mv3d_render 都归到 mv3d 子命令，用 --stage 区分
                if mode.startswith('mv3d_'):
                    args[3] = 'mv3d'
                if mode in ('auto','img','i2i'):
                    prompt=str(body.get('prompt','')).strip()
                    if not prompt: raise FigError('请输入描述或提示词', 'E_PROMPT_EMPTY')
                if mode in ('i2i','model','print','desensitize','restore','image_print','edit_image','multiview','mv3d_build','mv3d_repaint','model_edit'):
                    path=str(body.get('path',''))
                    if not os.path.isfile(path): raise ValueError('请选择存在的输入文件')
                    args.append(path)
                if mode in ('auto','img','i2i'): args.append(prompt)
                if mode == 'edit_image':
                    instruction = str(body.get('instruction', '')).strip()
                    if not instruction or len(instruction) > 8000: raise ValueError('请输入不超过8000字的修改要求')
                    args.append(instruction)
                    method = body.get('method', 'auto')
                    if method == 'fast':
                        raise ValueError('“快速背景插值”已停用（会留下模糊色块），请改用“局部重绘”')
                    if method not in ('auto', 'local', 'remove', 'whole', 'ai'):
                        raise ValueError('无效的图片编辑方式')
                    if edit_requires_mask(method) and not body.get('mask'):
                        raise ValueError('请先涂抹需要修改的区域')
                    args += ['--method', method]
                    # Older pages may still submit a visible mask with `whole`.
                    # Ignore it at the boundary so it cannot revive the crop path.
                    mask_data = body.get('mask') if edit_requires_mask(method) else None
                    if mask_data:
                        if not isinstance(mask_data, str) or not mask_data.startswith('data:image/png;base64,'):
                            raise ValueError('修改区域格式错误')
                        try: raw = base64.b64decode(mask_data.split(',',1)[1], validate=True)
                        except (ValueError, TypeError) as exc: raise ValueError('修改区域数据损坏') from exc
                        from PIL import Image
                        mask = Image.open(io.BytesIO(raw)).convert('L')
                        if mask.width > 2048 or mask.height > 2048 or not mask.getbbox():
                            raise ValueError('修改区域为空或尺寸过大')
                        mask_path = ROOT/'ComfyUI'/'temp'/('edit_mask_' + secrets.token_hex(8) + '.png')
                        mask_path.parent.mkdir(parents=True, exist_ok=True)
                        mask.save(mask_path)
                        args += ['--mask', str(mask_path)]
                    try: steps = int(body.get('steps', 16) or 16)
                    except (TypeError, ValueError): raise ValueError('无效的 Qwen 采样步数')
                    if not 8 <= steps <= 30: raise ValueError('Qwen 采样步数只能是 8~30')
                    args += ['--steps', str(steps)]
                    refs = _checked_ref_paths(body)
                    if refs: args += ['--refs'] + refs
                    try: candidates = int(body.get('candidates', 1) or 1)
                    except (TypeError, ValueError): raise ValueError('无效的方案数量')
                    if not 1 <= candidates <= 3: raise ValueError('方案数量只能是 1~3')
                    if candidates > 1: args += ['--candidates', str(candidates)]
                if mode == 'multiview':
                    allowed_views = ('front','back','left','right','front_left','front_right','back_left','back_right')
                    views = body.get('views') or []
                    if not isinstance(views, list) or not views:
                        raise ValueError('请至少选择一个方位')
                    views = [str(v) for v in views]
                    bad = [v for v in views if v not in allowed_views]
                    if bad:
                        raise FigError('无效的方位: ' + ','.join(bad) + '（可用: ' + ','.join(allowed_views) + '）')
                    args += ['--views'] + views
                    mv_prompt = str(body.get('prompt', '')).strip()
                    if len(mv_prompt) > 2000:
                        raise ValueError('多视图要求过长（≤2000字）')
                    if mv_prompt:
                        args += ['--prompt', mv_prompt]
                    mv_extra = str(body.get('extra', '')).strip()
                    if mv_extra:
                        if len(mv_extra) > 800:
                            raise ValueError('单张要求过长（≤800字）')
                        args += ['--extra', mv_extra]
                    refs = _checked_ref_paths(body)
                    if refs:
                        args += ['--refs'] + refs
                if mode in ('mv3d_build', 'mv3d_render', 'mv3d_repaint'):
                    allowed_views = ('front','back','left','right','front_left','front_right','back_left','back_right')
                    if mode == 'mv3d_build':
                        views = body.get('views') or list(allowed_views)
                        if not isinstance(views, list) or not views:
                            raise ValueError('请至少选择一个方位')
                        views = [str(v) for v in views]
                        bad = [v for v in views if v not in allowed_views]
                        if bad: raise FigError('无效的方位: ' + ','.join(bad))
                        args += ['--stage', 'build', '--views'] + views
                        build_engine = str(body.get('build_engine', 'hunyuan') or 'hunyuan')
                        if build_engine not in ('hunyuan', 'meshy'): raise ValueError('无效的 3D 来源')
                        args += ['--engine', build_engine]
                        if body.get('meshy_desensitize'): args += ['--meshy-desensitize']
                        try: octree = int(body.get('octree', 512))
                        except (TypeError, ValueError): raise ValueError('无效的 3D 精度')
                        if octree not in (256, 384, 512): raise ValueError('无效的 3D 精度')
                        args += ['--octree-res', str(octree)]
                    elif mode == 'mv3d_render':
                        glb = str(body.get('glb', ''))
                        if not os.path.isfile(glb): raise ValueError('找不到 3D 模型：请先生成粗模')
                        views = body.get('views') or []
                        if not isinstance(views, list) or not views: raise ValueError('请至少选择一个方位')
                        views = [str(v) for v in views]
                        bad = [v for v in views if v not in allowed_views]
                        if bad: raise FigError('无效的方位: ' + ','.join(bad))
                        args.append(glb)  # 子命令要求 image 位置参数；render 阶段不用它，用 glb 占位
                        args += ['--stage', 'render', '--glb', glb, '--views'] + views
                        try: size = int(body.get('size', 1024) or 1024)
                        except (TypeError, ValueError): raise ValueError('无效的渲染尺寸')
                        if not 256 <= size <= 2048: raise ValueError('无效的渲染尺寸')
                        args += ['--size', str(size)]
                    else:
                        clay = body.get('clay') or []
                        if not isinstance(clay, list) or not clay:
                            raise ValueError('缺少 3D 定格灰模，请先生成定格')
                        specs = []
                        for item in clay:
                            if isinstance(item, (list, tuple)) and len(item) == 2:
                                view, clay_path = str(item[0]), str(item[1])
                            elif isinstance(item, str) and ':' in item:
                                view, clay_path = item.split(':', 1)
                            else:
                                raise ValueError('灰模参数格式错误')
                            view = view.strip()
                            if view not in allowed_views: raise FigError('无效的方位: ' + view)
                            if not os.path.isfile(clay_path): raise ValueError('灰模文件不存在: ' + clay_path)
                            specs.append(view + ':' + clay_path)
                        args += ['--stage', 'repaint', '--clay'] + specs
                        mv_prompt = str(body.get('prompt', '')).strip()
                        if len(mv_prompt) > 2000: raise ValueError('多视图要求过长（≤2000字）')
                        if mv_prompt: args += ['--prompt', mv_prompt]
                if mode == 'model_edit':
                    instruction = str(body.get('instruction', '')).strip()
                    if not instruction or len(instruction) > 2000:
                        raise ValueError('请输入不超过2000字的修改要求')
                    edit_mode = str(body.get('edit_mode', 'texture'))
                    if edit_mode not in ('texture', 'rebuild'):
                        raise ValueError('无效的修改方式')
                    args += ['--instruction', instruction, '--edit-mode', edit_mode]
                    if body.get('meshy_desensitize'):
                        args += ['--meshy-desensitize']
                if mode == 'desensitize':
                    strength = str(body.get('strength', 'auto'))
                    if strength not in ('auto', 'full', 'minimal'): raise ValueError('无效的遮挡强度')
                    output = ROOT/'ComfyUI'/'output'/('desensitized_' + secrets.token_hex(8) + '.png')
                    output.parent.mkdir(parents=True, exist_ok=True)
                    args += ['--strength', strength, '--output', str(output)]
                if mode == 'restore':
                    original = str(body.get('original', ''))
                    if not os.path.isfile(original): raise ValueError('请选择存在的参考图片')
                    output = ROOT/'ComfyUI'/'output'/('projected_' + secrets.token_hex(8) + '.glb')
                    output.parent.mkdir(parents=True, exist_ok=True)
                    args += ['--original', original, '--output', str(output)]
                if mode in ('img','i2i'): args += ['--retry','1','--no-check-bg']
                if mode == 'i2i':
                    strength = float(body.get('strength', 0.3))
                    if not 0.05 <= strength <= 1.0: raise ValueError('重绘强度必须在 0.05 到 1.0 之间')
                    args += ['--strength', str(strength)]
                    style = str(body.get('style', 'original'))
                    if style not in ('original', 'figure_render', 'figure_photo'): raise ValueError('无效的目标风格')
                    args += ['--style', style]
                    engine = str(body.get('engine', 'pony'))
                    if engine not in ('pony', 'qwen'):
                        raise ValueError(f'无效的编辑引擎: {engine}（图生图引擎只能是 pony / qwen）')
                    args += ['--engine', engine]
                    refs = _checked_ref_paths(body)
                    if refs:
                        if engine != 'qwen': raise ValueError('多参考图仅 Qwen 编辑流程支持（Pony 没有参考图入参）')
                        args += ['--refs'] + refs
                    structure = str(body.get('structure', 'none'))
                    if structure not in ('none', 'canny'): raise ValueError('无效的轮廓控制选项')
                    args += ['--structure', structure]
                if mode in ('model','auto','image_print'):
                    # 3D 引擎用独立字段 engine3d（兼容老页面用 engine 传 3D 引擎的情况）
                    engine = str(body.get('engine3d') or body.get('engine') or 'hunyuan')
                    if engine not in ('hunyuan','meshy','meshy-mv','auto'):
                        raise ValueError(f'无效的 3D 引擎: {engine}（只能是 hunyuan / meshy / meshy-mv / auto）')
                    if engine == 'meshy-mv' and body.get('meshy_desensitize'):
                        raise ValueError('Meshy 多视图暂不支持“脱敏后贴图还原”；请改用 Meshy 单图模式')
                    args += ['--engine', engine]
                    octree = body.get('octree', 512)
                    try: octree = int(octree)
                    except (TypeError, ValueError): raise ValueError('无效的 3D 精度')
                    if octree not in (256, 384, 512): raise ValueError('无效的 3D 精度')
                    args += ['--octree-res', str(octree)]
                    # Hunyuan 多视图条件：left/back/right=path；front 缺省用主图。
                    mv_specs=[]
                    raw_mv=body.get('mv_refs') or []
                    if not isinstance(raw_mv,(list,tuple)): raise ValueError('mv_refs 必须是数组')
                    for item in raw_mv:
                        if isinstance(item,dict):
                            view=str(item.get('view','')).strip().lower(); path=str(item.get('path','')).strip()
                        else:
                            text=str(item).strip()
                            if '=' not in text: raise ValueError('mv_refs 格式应为 view=path')
                            view,path=text.split('=',1); view=view.strip().lower(); path=path.strip()
                        if view not in ('front','left','back','right'): raise ValueError('无效的多视图方位: '+view)
                        if not path or not os.path.isfile(path): raise ValueError('多视图参考图不存在: '+path)
                        mv_specs.append(view+'='+os.path.abspath(path))
                    if mv_specs: args += ['--mv-refs'] + mv_specs
                    if engine in ('meshy','meshy-mv','auto'):
                        geometry = str(body.get('meshy_geometry', 'standard') or 'standard')
                        if geometry not in ('standard','2k','4k'): raise ValueError('无效的 Meshy 几何精度')
                        if engine == 'meshy-mv' and geometry == '4k':
                            raise ValueError('Meshy 多视图最高支持 2K')
                        args += ['--meshy-geometry', geometry]
                        args += ['--meshy-desensitize'] if body.get('meshy_desensitize') else ['--no-meshy-desensitize']
                        if body.get('meshy_poly'):
                            try: poly = int(body['meshy_poly'])
                            except (TypeError, ValueError): raise ValueError('无效的 Meshy 面数')
                            if not 0 <= poly <= 2000000: raise ValueError('无效的 Meshy 面数')
                            if poly: args += ['--meshy-poly', str(poly)]
                if mode in ('auto','print','image_print'):
                    height=float(body.get('height',150)); base=float(body.get('base',3)); hollow=float(body.get('hollow',0))
                    if not 10 <= height <= 500 or not 0 <= base <= 15 or not 0 <= hollow <= 10: raise ValueError('尺寸参数超出范围')
                    args += ['--model-height',str(height),'--out-dir',FINAL_DIR,'--base',str(base/100),'--hollow',str(hollow/100)]
                    if mode == 'image_print': args += ['--formats', 'stl']
                    # 单独转已有模型时，允许带上对应的参考原图做轮廓保真校验
                    if mode == 'print':
                        ref=str(body.get('reference','')).strip()
                        if ref:
                            if not os.path.isfile(ref): raise ValueError('参考图不存在')
                            args += ['--ref-image', ref]
                    # R30：可选导出质量门禁，默认全部关闭（与 fig.py 默认值一致）
                    args += print_quality_flags(body)
                with lock:
                    if _job_running() or _exclusive == 'launch':
                        raise FigError('已有任务正在运行', 'E_JOB_BUSY')
                    if _exclusive == 'release':
                        raise FigError('正在释放显存，请稍候再启动任务', 'E_JOB_BUSY')
                    _claim_exclusive('launch', '已有任务正在运行')
                try:
                    # Keep the worker and its log alive if the HTTP controller restarts.
                    job_id = secrets.token_hex(8)
                    env = dict(os.environ, PYTHONIOENCODING='utf-8', PYTHONUTF8='1')
                    worker = subprocess.Popen(
                        [str(PY), '-u', str(ROOT/'job_runner.py'), str(CACHE), job_id, mode, *args],
                        env=env, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
                    # 等待工作进程回执（最多 15 秒）不持锁；_exclusive 已挡住并发启动和释放显存
                    deadline = time.monotonic() + 15
                    while job_runner.snapshot(CACHE, with_output=False).get('job_id') != job_id:
                        if worker.poll() is not None:
                            raise ValueError('任务未能取得运行锁或工作进程启动失败')
                        if time.monotonic() >= deadline:
                            raise ValueError(f'启动回执超时，请先查看任务状态再重试（{job_id}）')
                        time.sleep(0.05)
                finally:
                    _end_exclusive()
                self.send_json({'ok': True, 'job_id': job_id}); return
            raise ValueError('未知操作')
        except Exception as e: self.send_json(_error_payload(e),400)

def main():
    page = '/#/edit' if '--completion' in sys.argv else '/'
    start = '--start-comfy' in sys.argv
    # --no-browser：由 Figure AI.exe 桌面窗口加载页面，不再弹出浏览器
    show = (lambda url: None) if '--no-browser' in sys.argv else webbrowser.open
    state_file = CACHE / 'controller.json'
    # A new process may arrive while the owner is creating its server.
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        with local_runtime.lease(CACHE / 'controller.lock') as owner:
            if owner:
                with http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
                    local_runtime.write_state(state_file, {'pid': os.getpid(), 'token': TOKEN,
                                                           'port': server.server_port})
                    url = f'http://127.0.0.1:{server.server_port}{PREFIX}'
                    atexit.register(on_exit)
                    threading.Thread(target=comfyui_idle_watchdog, daemon=True).start()
                    if start:
                        threading.Thread(target=start_comfyui, daemon=True).start()
                    show(url + page)
                    server.serve_forever()
                return
            url = local_runtime.active_controller(state_file)
            if url:
                show(url + page)
                if start:
                    origin = url.rsplit('/', 1)[0]
                    req = urllib.request.Request(url + '/api/start_comfyui', data=b'{}',
                                                 headers={'Origin': origin, 'Content-Type': 'application/json'})
                    with LOCAL_HTTP.open(req, timeout=130) as reply:
                        reply.read()
                return
        time.sleep(0.15)
    raise RuntimeError('控制中心实例正在启动或无响应，请检查运行日志。')


if __name__ == '__main__':
    main()
