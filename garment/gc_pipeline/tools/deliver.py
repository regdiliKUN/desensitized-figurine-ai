# -*- coding: utf-8 -*-
"""测试交付：把一次运行（A-pose 或姿势过渡目录）的分件 STL、质检报告复制到交付目录，并渲染 5 张平直着色检查图。

用法（.venv 的 python）：
  python tools/deliver.py <运行目录> <交付目录> <前缀> [--no-stl]     （--no-stl：只出检查图，版本对比用）
  例：python tools/deliver.py ..\\output\\xxx\\pose_stand_hands_front_amp1_xxx ..\\output\\deliver_test2 服装_e2e2_charaA_v8

检查图与 3D Builder 一致用平直着色，视角固定（不同版本可以直接对比）：
  全身（正/侧/背/45°，各层不同颜色）、胸部、腰线、袖口（素体 + 最外层）、裙子斜视（素体 + 各层）。
特写的高度范围按素体测量（颈根、腰线）和出件坐标变换自动算，换素体/换打印高度也对得上。
单张视图留在 <运行目录>/check_renders/ 里。
"""
import json
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import yaml

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
BODIES = ROOT / "third_party" / "GarmentCode" / "assets" / "bodies"
BLENDER = Path(r"C:\Program Files\Blender Foundation\Blender 5.2\blender.exe")
CN = {"body": "素体", "under": "衬裙", "dress": "连衣裙"}


def stl_z_range(path):
    """二进制 STL 的 z 范围（mm），不建网格，直接读三角形数组。"""
    with open(path, "rb") as f:
        f.seek(80)
        n = int(np.frombuffer(f.read(4), np.uint32)[0])
        rec = np.frombuffer(f.read(n * 50), dtype=np.dtype([("n", "<f4", 3), ("v", "<f4", (3, 3)), ("a", "<u2")]))
    z = rec["v"][:, :, 2]
    return float(z.min()), float(z.max())


def render(out_png, items, extra):
    cmd = [str(BLENDER), "--background", "--factory-startup", "--python", str(HERE / "render_layers.py"), "--",
           str(out_png)] + [str(p) for p in items] + ["flat"] + extra
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if not Path(out_png).exists():
        raise RuntimeError(f"渲染失败 {out_png}: {r.stderr[-400:]}")
    return out_png


def main():
    no_stl = "--no-stl" in sys.argv               # 只出检查图（版本对比用）
    args = [a for a in sys.argv[1:] if a != "--no-stl"]
    run_dir, out_dir, prefix = Path(args[0]).resolve(), Path(args[1]).resolve(), args[2]
    out_dir.mkdir(parents=True, exist_ok=True)
    rep = json.loads((run_dir / "export_report.json").read_text(encoding="utf-8"))
    parts = rep["parts"]                       # {body: stl, <内层>: stl, ..., <最外层>: stl}，按由内到外
    layers = [k for k in parts if k != "body"]
    tf = rep["transform"]
    s, dz = tf["scale_mm_per_cm"], tf["shift_mm"][2]       # 解算 y(cm) → 出件 z(mm)
    meas = yaml.safe_load(open(BODIES / f"{tf['body']}.yaml", encoding="utf-8"))["body"]
    neck = meas["height"] - meas["head_l"]
    waist = neck - meas["waist_line"]

    def m(y_cm):                               # 解算高度 → 渲染场景里的米（STL 按 mm 导入后缩放到米）
        return round((y_cm * s + dz) / 1000.0, 4)

    hem_mm = min(stl_z_range(parts[k])[0] for k in layers)
    figure = sorted(run_dir.glob("figure_*mm.stl"))
    tag = figure[-1].stem.split("_")[-1] if figure else f"{round(rep.get('height_mm', 0))}mm"

    # 1. 复制件和报告
    if figure and not no_stl:
        shutil.copy(figure[-1], out_dir / f"{prefix}_全部件_{tag}.stl")
    for k, p in ({} if no_stl else parts).items():
        shutil.copy(p, out_dir / f"{prefix}_{CN.get(k, k)}_{tag}.stl")
    if (run_dir / "qc_report.json").exists():
        shutil.copy(run_dir / "qc_report.json", out_dir / f"{prefix}_qc_report.json")

    # 2. 检查图
    body, outer = parts["body"], parts[layers[-1]]
    all_items = [body] + [parts[k] for k in layers]
    views = {
        "全身": (all_items, []),
        "胸部": ([body, outer], [f"zoom={m(waist - 6)},{m(neck + 3)}", "yaw=0,330,300,90"]),
        "腰线": ([body, outer], [f"zoom={m(waist - 20)},{m(waist + 8)}", "yaw=0,90,180,270"]),
        "袖口": ([body, outer], [f"zoom={m(waist - 16)},{m(waist + 16)}", "yaw=45,90,135,270"]),
        "裙子斜视": (all_items, [f"zoom={round((hem_mm - 8) / 1000, 4)},{m(waist - 2)}", "yaw=20,60,200"]),
    }
    cr = run_dir / "check_renders"
    cr.mkdir(exist_ok=True)
    jobs = {name: (cr / f"{name}.png", items, extra) for name, (items, extra) in views.items()}
    with ThreadPoolExecutor(3) as ex:
        futs = {name: ex.submit(render, *args) for name, args in jobs.items()}
        for name, f in futs.items():
            png = f.result()
            shutil.copy(png, out_dir / f"{prefix}_{name}_平直着色.png")
            print(f"[交付] {prefix}_{name}_平直着色.png")
    print(f"[交付] {out_dir}")


if __name__ == "__main__":
    main()
