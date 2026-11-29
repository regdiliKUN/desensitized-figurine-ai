# -*- coding: utf-8 -*-
"""姿势捕捉：参考图 →（云端 AnimChar）Mixamo 姿势 →（本地 Blender）套到角色模型。

只有「从图片识别姿势」这一步走云端，其余全部在本机完成。

用法：
  python pose_capture.py --image 参考图.png [--mesh 角色.obj|.fbx|.glb] [--standard] [--optimize]
                         [--pose-glb 已有姿势.glb] [--order-ref 原始.obj] [--rotate-z 0] [--name 名称]

  --mesh 省略时只下载姿势（.glb，可拖进 Blender / Maya 自己用）。
  --pose-glb 给出时跳过云端，直接用已有姿势文件（不消耗积分）。
  --standard 用标准姿势捕捉（真人/写实图）；默认用通用姿势捕捉（卡通、草图也可以）。
  模型是 OBJ（如 ZBrush 转置大师导出的 TPoseMesh）时，额外输出顶点顺序不变的 *_ZBrush.obj，
  回 ZBrush 后 Transpose Master → TPose > SubT 即可把姿势套到全部高模子工具。
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import animchar_client  # noqa: E402

OUT_ROOT = os.path.join(HERE, "ComfyUI", "output", "pose")


def find_blender():
    cands = [os.environ.get("BLENDER_EXE", "")]
    for cfg_name in ("animchar_config.json", "meshy_config.json"):
        try:
            with open(os.path.join(HERE, cfg_name), encoding="utf-8") as f:
                cands.append(str(json.load(f).get("blender_exe", "")))
        except (OSError, ValueError, AttributeError):
            pass
    base = r"C:\Program Files\Blender Foundation"
    if os.path.isdir(base):
        cands += [os.path.join(base, n, "blender.exe") for n in sorted(os.listdir(base), reverse=True)]
    return next((c for c in cands if c and os.path.isfile(c)), None)


def emit(kind, slot, path):
    print("[FIG_ARTIFACT] " + json.dumps({"kind": kind, "slot": slot, "path": path}, ensure_ascii=False),
          flush=True)


def run_blender(blender, script, args, timeout):
    cmd = [blender, "--background", "--factory-startup", "--python", os.path.join(HERE, script), "--"] + args
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, cwd=HERE,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    tail = []
    deadline = time.monotonic() + timeout
    for raw in proc.stdout:
        line = raw.decode("utf-8", "replace").rstrip()
        tail = (tail + [line])[-40:]
        if line.startswith(("[*]", "[!]", "[OK]", "    ")) or "Error" in line:
            print(line, flush=True)
        if time.monotonic() > deadline:
            proc.kill()
            raise SystemExit("[!] Blender 超时")
    if proc.wait() != 0:
        print("\n".join(tail[-15:]))
        raise SystemExit(f"[!] Blender 失败（退出码 {proc.returncode}）")


def main():
    ap = argparse.ArgumentParser(description="参考图姿势捕捉并套到角色模型")
    ap.add_argument("--image", default="")
    ap.add_argument("--mesh", default="")
    ap.add_argument("--pose-glb", default="")
    ap.add_argument("--order-ref", default="")
    ap.add_argument("--standard", action="store_true", help="标准姿势捕捉（默认通用）")
    ap.add_argument("--optimize", action="store_true", help="开启姿势优化（实验）")
    ap.add_argument("--rotate-z", type=float, default=0.0)
    ap.add_argument("--no-upright", action="store_true", help="不做站姿扶正（坐、躺、跳跃等姿势）")
    ap.add_argument("--name", default="")
    a = ap.parse_args()
    if not a.image and not a.pose_glb:
        raise SystemExit("[!] 需要参考图（--image）或已有姿势文件（--pose-glb）")

    base = a.name or os.path.splitext(os.path.basename(a.mesh or a.image or a.pose_glb))[0]
    base = re.sub(r"[^\w\-]", "_", base)[:40] or "pose"
    out_dir = os.path.join(OUT_ROOT, f"{base}_{time.strftime('%Y%m%d_%H%M%S')}")
    os.makedirs(out_dir, exist_ok=True)
    print(f"[*] 输出目录：{out_dir}", flush=True)

    pose = os.path.join(out_dir, f"{base}_pose.glb")
    if a.pose_glb:
        shutil.copyfile(a.pose_glb, pose)
        print("[*] 使用已有姿势文件（不调用云端）", flush=True)
    else:
        try:
            _, used = animchar_client.capture_pose(a.image, pose, general=not a.standard, optimize=a.optimize,
                                                   log=lambda m: print(m, flush=True))
        except animchar_client.AnimCharError as exc:
            raise SystemExit(f"[!] {exc}")
        shutil.copyfile(a.image, os.path.join(out_dir, "reference" + os.path.splitext(a.image)[1].lower()))
        try:
            status = animchar_client.accounts_status()
            left = [s["credits"] for s in status if s["credits"] is not None]
            print(f"[*] AnimChar 账号 {used} 剩余 {status[used - 1]['credits']} 积分；"
                  f"全部 {len(status)} 个账号合计 {sum(left)} 积分", flush=True)
        except (animchar_client.AnimCharError, IndexError):
            pass
    print(f"[OK] 姿势：{pose}", flush=True)

    if not a.mesh:
        emit("model", "result", pose)
        return
    blender = find_blender()
    if not blender:
        raise SystemExit("[!] 找不到 Blender（安装 Blender，或设置环境变量 BLENDER_EXE）")
    result_json = os.path.join(out_dir, "result.json")
    args = ["--pose", pose, "--mesh", a.mesh, "--out-dir", out_dir, "--name", base,
            "--rotate-z", str(a.rotate_z), "--upright", "0" if a.no_upright else "1", "--json", result_json]
    if a.order_ref:
        args += ["--order-ref", a.order_ref]
    run_blender(blender, "pose_apply_blender.py", args, timeout=1800)
    with open(result_json, encoding="utf-8") as f:
        result = json.load(f)
    posed = result["posed_glb"]
    emit("model", "result", posed)
    if result.get("zbrush_obj"):
        print(f"[OK] ZBrush 用 OBJ（{result['obj_vertices']} 个顶点，顺序不变）：{result['zbrush_obj']}", flush=True)
        print("     回 ZBrush：Zplugin → Transpose Master → TPose > SubT", flush=True)
    try:
        run_blender(blender, "render_views.py", ["--glb", posed, "--out_dir", out_dir,
                                                 "--views", "front", "--size", "768"], timeout=300)
        preview = os.path.join(out_dir, "clay_front.png")
        if os.path.isfile(preview):
            emit("image", "result", preview)
    except SystemExit as exc:
        print(f"[!] 预览渲染失败（不影响结果）：{exc}", flush=True)
    print(f"[OK] 完成：{posed}", flush=True)


if __name__ == "__main__":
    main()
