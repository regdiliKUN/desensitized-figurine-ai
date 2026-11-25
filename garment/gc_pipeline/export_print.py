# -*- coding: utf-8 -*-
"""阶段 5：后处理出件 —— 素体 + 各层服装 + 花边 → 单一实体 → 可打印 STL（mm，Z 向上）。

全部在体素网格上做（解算尺度 cm 坐标）：
  1. 素体：表面采样 → 体素化 → 填充内部
  2. 服装各层：表面采样 → 按距离场加厚到 wall_mm（打印尺度）
  3. 层间填实：对 素体∪服装 做形态学闭运算（半径 fill_cm）：
     填掉外层-内层、上衣-身体之间的窄缝，只保留外观可见层次；
     裙子里面围着腿的大空腔（远大于 2×半径）保持原样
  4. 花边：闭运算之后再并入（否则孔眼会被填掉），厚度 lace_wall_mm
  5. 填充封闭空腔 → 去掉碎块 → marching cubes → 平滑 → 减面 → 按打印高度缩放 → STL
打印高度默认恢复素体原始尺寸（body_measure 记录的 sim_scale）。

用法：python export_print.py <run_dir> [--height-mm 195] [--wall-mm 1.0]
"""
import argparse
import json
import sys
import time
from pathlib import Path

import numpy as np
import trimesh
sys.path.insert(0, str(Path(__file__).resolve().parent))
import yaml
from scipy import ndimage

HERE = Path(__file__).resolve().parent
BODIES = HERE.parent / "third_party" / "GarmentCode" / "assets" / "bodies"
SIM_H_CM = 165.0


def _sample(mesh, spacing):
    n = int(min(8e6, max(2000, mesh.area / (spacing ** 2))))
    pts, _ = trimesh.sample.sample_surface(mesh, n, seed=0)
    return np.vstack([pts, mesh.vertices])


def _mark(points, lo, pitch, shape):
    idx = np.floor((points - lo) / pitch).astype(int)
    ok = np.all((idx >= 0) & (idx < np.array(shape)), axis=1)
    grid = np.zeros(shape, bool)
    grid[tuple(idx[ok].T)] = True
    return grid


def _near(points, lo, pitch, shape, radius_cm):
    """与采样点距离 ≤ radius 的体素（加厚开放曲面）。"""
    occ = _mark(points, lo, pitch, shape)
    d = ndimage.distance_transform_edt(~occ) * pitch
    return d <= max(radius_cm, pitch * 0.9)


def _decimate_watertight(m, target, log):
    """减面并保持水密：减坏了就修补；修不好就放宽目标面数重试，最后退回不减面。"""
    if len(m.faces) <= target:
        return m
    for tgt in (target, target * 2, target * 4):
        if tgt >= len(m.faces):
            break
        d = m.simplify_quadric_decimation(face_count=int(tgt))
        d.process(validate=True)
        if not d.is_watertight:
            trimesh.repair.fill_holes(d)
        log(f"[出件] 减面到 {len(d.faces)} 面，水密 {d.is_watertight}")
        if d.is_watertight:
            return d
    log("[出件] 减面无法保持水密，保留原网格")
    return m


BLENDER = r"C:\Program Files\Blender Foundation\Blender 5.2\blender.exe"


def _decimate(mesh, target, stl_path, log):
    """优先用 Blender Collapse 减面（实测能保持水密）；失败再用 quadric + 修补；都不行保留原网格。"""
    import subprocess
    if len(mesh.faces) <= target:
        return mesh
    full = Path(str(stl_path)[:-4] + "_full.stl")
    tmp = Path(str(stl_path)[:-4] + "_dec.stl")
    mesh.export(full)
    script = HERE / "tools" / "blender_decimate.py"
    if Path(BLENDER).exists():
        subprocess.run([BLENDER, "--background", "--factory-startup", "--python", str(script), "--",
                        str(full), str(tmp), str(int(target))], capture_output=True)
        if tmp.exists():
            d = trimesh.load(tmp, process=True)
            tmp.unlink()
            log(f"[出件] Blender 减面 {len(mesh.faces)} → {len(d.faces)} 面，水密 {d.is_watertight}")
            if d.is_watertight:
                full.unlink(missing_ok=True)
                return d
    d = _decimate_watertight(mesh, target, log)
    if len(d.faces) < len(mesh.faces):
        full.unlink(missing_ok=True)
    else:
        log(f"[出件] 未能减面，原网格另存 {full}")
    return d


def _layers(run_dir):
    """(层名, 网格路径) 列表，由内到外；有后处理结果时用后处理网格。"""
    post = run_dir / "result_post.json"
    if post.exists():
        d = json.loads(post.read_text(encoding="utf-8"))
        return list(zip(d["names"], [Path(p) for p in d["post_meshes"]]))
    out = []
    for p in sorted(run_dir.glob("result_*_*.json"), key=lambda q: q.stem.split("_")[1]):
        r = json.loads(p.read_text(encoding="utf-8"))
        if "sim_mesh" in r:
            out.append((p.stem.split("_", 2)[2], Path(r["sim_mesh"])))
    return out


def _body_name(run_dir):
    return json.loads(sorted(run_dir.glob("job_0_*.json"))[0].read_text(encoding="utf-8"))["body"]


def resolve_height(body_name, height_mm=None):
    if height_mm:
        return float(height_mm)
    report_p = BODIES / f"{body_name}_report.json"
    if report_p.exists():
        # 原始素体高度（原文件单位未知）= 1.65 / sim_scale；按 cm、mm、m 依次猜，取落在 80–400mm 的
        raw = 1.65 / json.loads(report_p.read_text(encoding="utf-8"))["sim_scale"]
        for unit_mm in (10.0, 1.0, 1000.0):
            if 80 <= raw * unit_mm <= 400:
                return raw * unit_mm
    return SIM_H_CM * 10 / 7.0         # 兜底：1/7 比例


def export(run_dir, mode="parts", **kw):
    """出件入口。mode：parts（默认，素体/各层服装分件，锐利边加厚）| fused（体素融合单一实体）| both"""
    rep = {}
    if mode in ("parts", "both"):
        rep = export_parts(run_dir, **{k: v for k, v in kw.items() if k in ("height_mm", "wall_mm", "lace_wall_mm", "log")})
    if mode in ("fused", "both"):
        rf = export_fused(run_dir, **kw)
        rep = rf if not rep else {**rep, "fused": rf}
        if mode == "both":
            (Path(run_dir) / "export_report.json").write_text(json.dumps(rep, ensure_ascii=False, indent=1), encoding="utf-8")
    return rep


def export_parts(run_dir, height_mm=None, wall_mm=1.0, lace_wall_mm=0.6, log=print):
    """分件出件：素体、每层服装（含该层花边）各一个 STL；服装用锐利边缘加厚（lolita/finish.py），不减面。
    所有件用同一个坐标变换，导入切片软件后叠在一起即原位。"""
    import gpu_dist
    from lolita import finish
    t0 = time.time()
    run_dir = Path(run_dir)
    body_name = _body_name(run_dir)
    height_mm = resolve_height(body_name, height_mm)
    cm_mm = SIM_H_CM / height_mm
    wall_cm, lace_cm = wall_mm * cm_mm, lace_wall_mm * cm_mm
    log(f"[出件] 分件；打印高度 {height_mm:.1f}mm；布料壁厚 {wall_mm}mm、花边 {lace_wall_mm}mm"
        f"（解算 {wall_cm:.2f}/{lace_cm:.2f}cm）")
    body = trimesh.load(BODIES / f"{body_name}.obj", process=False, force="mesh")
    body = finish.smooth_body(body, BODIES / f"{body_name}__smooth.obj")         # 平滑版素体（导出也用它）
    body.apply_scale(100.0)
    bpts = trimesh.sample.sample_surface(body, 400000, seed=0)[0]
    parts, details, stats, inner = [], [], {}, [body]
    for name, path in _layers(run_dir):
        cloth = trimesh.load(path, process=False, force="mesh")
        gap = gpu_dist.unsigned_distance(trimesh.util.concatenate(inner), cloth.vertices.astype(np.float32), 30.0)
        solid, st = finish.solidify(cloth, wall_cm, inner_space=gap)
        subs = [("cloth", solid)]
        lp = run_dir / f"lace_{name}.obj"
        if lp.exists():
            lace = trimesh.load(lp, process=False, force="mesh")
            for k, band in enumerate(lace.split(only_watertight=False)):
                band = finish.orient_outward(band, bpts)
                ls, _ = finish.solidify(band, lace_cm, centered=True)
                subs.append((f"lace{k}", ls))
        parts.append((name, trimesh.util.concatenate([m for _, m in subs])))
        details += [(f"{name}_{k}", m) for k, m in subs]
        stats[name] = {**st, "lace_bands": len(subs) - 1}
        inner.append(cloth)
        log(f"[出件] {name}: 加厚 {st['faces']} 面，水密 {st['watertight']}，向内 {st['inward_frac'] * 100:.0f}%，"
            f"花边 {len(subs) - 1} 条")

    # 统一变换：cm(Y 上, 脸朝 +Z) → 打印 mm(Z 上, 脸朝 -Y)，以素体脚底 z=0、整体 xy 居中
    s = 1.0 / cm_mm
    allv = np.vstack([body.vertices] + [m.vertices for _, m in parts]) * s
    allv = np.c_[allv[:, 0], -allv[:, 2], allv[:, 1]]
    bv = body.vertices * s
    shift = np.array([-(allv[:, 0].min() + allv[:, 0].max()) / 2, -(allv[:, 1].min() + allv[:, 1].max()) / 2,
                      -bv[:, 1].min()])

    def to_print(m):
        V = m.vertices * s
        return trimesh.Trimesh(np.c_[V[:, 0], -V[:, 2], V[:, 1]] + shift, m.faces, process=False)

    tag = f"{height_mm:.0f}mm"
    files = {}
    pb = to_print(body)
    pb.export(run_dir / f"part_body_{tag}.stl")
    files["body"] = str(run_dir / f"part_body_{tag}.stl")
    vol = 0.0
    for name, m in parts:
        pm = to_print(m)
        pm.export(run_dir / f"part_{name}_{tag}.stl")
        files[name] = str(run_dir / f"part_{name}_{tag}.stl")
        vol += sum(abs(x.volume) for x in pm.split(only_watertight=False) if x.is_watertight)
    ddir = run_dir / "parts_detail"
    ddir.mkdir(exist_ok=True)
    for name, m in details:
        to_print(m).export(ddir / f"{name}.stl")
    combo = trimesh.util.concatenate([pb] + [to_print(m) for _, m in parts])
    stl = run_dir / f"figure_{tag}.stl"          # 全部件叠在一起（预览/兼容用；各件是独立实体）
    combo.export(stl)
    ext = combo.bounds[1] - combo.bounds[0]
    rep = dict(mode="parts", stl=str(stl), parts=files, height_mm=round(float(height_mm), 1), wall_mm=wall_mm,
               lace_wall_mm=lace_wall_mm, layer_stats=stats, faces=int(len(combo.faces)),
               watertight=all(v["watertight"] for v in stats.values()),
               size_mm=[round(float(x), 1) for x in ext], volume_cm3=round(vol / 1000, 2),
               transform={"scale_mm_per_cm": float(s), "axes": "x,-z,y", "shift_mm": [float(x) for x in shift],
                          "body": body_name},
               seconds=round(time.time() - t0, 1))
    (run_dir / "export_report.json").write_text(json.dumps(rep, ensure_ascii=False, indent=1), encoding="utf-8")
    log(f"[出件] 分件完成：{', '.join(Path(f).name for f in files.values())}；服装树脂 {rep['volume_cm3']}cm³，"
        f"用时 {rep['seconds']}s")
    return rep


def export_fused(run_dir, height_mm=None, wall_mm=1.0, lace_wall_mm=0.8, fill_cm=1.2, pitch_cm=0.25,
                 target_faces=0, smooth_iters=3, log=print):
    """体素融合出件（素体+各层+花边 → 单一实体）。target_faces=0 不减面。"""
    t0 = time.time()
    run_dir = Path(run_dir)
    layers = [p for _, p in _layers(run_dir)]
    laces = sorted(run_dir.glob("lace_*.obj"))
    body_name = _body_name(run_dir)
    height_mm = resolve_height(body_name, height_mm)
    cm_per_print_mm = SIM_H_CM / height_mm      # 打印 1mm 对应解算尺度多少 cm
    wall_cm = wall_mm * cm_per_print_mm
    lace_cm = lace_wall_mm * cm_per_print_mm
    log(f"[出件] 打印高度 {height_mm:.1f}mm；壁厚 {wall_mm}mm = 解算 {wall_cm:.2f}cm；"
        f"体素 {pitch_cm}cm = 打印 {pitch_cm / cm_per_print_mm:.2f}mm")

    body = trimesh.load(BODIES / f"{body_name}.obj", process=False, force="mesh")
    body.apply_scale(100.0)
    cloth = [trimesh.load(p, process=False, force="mesh") for p in layers]
    lace = [trimesh.load(p, process=False, force="mesh") for p in laces]
    allv = np.vstack([body.vertices] + [m.vertices for m in cloth + lace])
    margin = fill_cm * 2 + wall_cm + 2
    lo = allv.min(0) - margin
    hi = allv.max(0) + margin
    shape = tuple(np.ceil((hi - lo) / pitch_cm).astype(int))
    log(f"[出件] 体素网格 {shape}（{np.prod(shape) / 1e6:.0f}M）")

    # 全部用精确距离场（4090 上 Warp 网格 BVH 查询整个体素网格），只在“层间填实”处用体素
    import gpu_dist
    from skimage import measure
    p = pitch_cm
    far = 30.0
    tg = time.time()
    # 素体：距离取 GPU 精确值；符号——贴近表面（<1.5 体素）用最近面法线（精确），
    # 远处用“表面壳体素 + 填洞”的内外判断（法线符号在远处、凹处不可靠）
    F = gpu_dist.grid_distance(body, lo, p, shape, signed=True, max_d=far)
    vox_in = ndimage.binary_fill_holes(np.abs(F) <= 0.9 * p)
    far_pts = np.abs(F) >= 1.5 * p
    F[far_pts] = np.abs(F[far_pts]) * np.where(vox_in[far_pts], -1.0, 1.0)
    del vox_in, far_pts
    if cloth:
        Fc = gpu_dist.grid_distance(trimesh.util.concatenate(cloth), lo, p, shape, False, far) - wall_cm / 2
        np.minimum(F, Fc, out=F)
        del Fc
    log(f"[出件] GPU 距离场 {time.time() - tg:.1f}s；素体体积 {(F <= 0).sum() * p ** 3:.0f}cm³（网格 "
        f"{abs(body.volume):.0f}cm³）")

    # 层间填实：对 素体∪服装 做闭运算（距离场实现），新增部分作为“填料”
    U = F <= 0
    dil = U | (ndimage.distance_transform_edt(~U) * p <= fill_cm)
    closed = (ndimage.distance_transform_edt(dil) * p > fill_cm) | U
    fill_vol = (closed & ~U).sum() * p ** 3
    del dil
    # 把“闭运算后的整体”只从外表面往里收 1.5 体素，再与精确场取并：
    #  - 光滑表面上体素级台阶缺口被收掉 → 不会鼓包（精确场决定外表面）
    #  - 布料与身体之间的缝：内部仍满（收缩只从暴露的外表面算起），只有缝口边缘回缩
    #  （之前对“填料本身”收缩，填料与身体/布料接触面也被收掉，留下 0.45mm 的内部窄缝，成了薄壳）
    F_closed = ((ndimage.distance_transform_edt(~closed) - ndimage.distance_transform_edt(closed)) * p
                + 1.5 * p).astype(np.float32)
    log(f"[出件] 层间填实 {fill_vol:.0f}cm³")
    np.minimum(F, F_closed, out=F)
    del F_closed, closed, U

    if lace:   # 花边在填实之后并入，孔眼不会被填掉
        Fl = gpu_dist.grid_distance(trimesh.util.concatenate(lace), lo, p, shape, False, far) - lace_cm / 2
        np.minimum(F, Fl, out=F)
        del Fl

    # 封闭空腔填满
    inside = F <= 0
    cav = ndimage.binary_fill_holes(inside) & ~inside
    F[cav] = -p
    del inside, cav

    verts, faces, _, _ = measure.marching_cubes(F, 0.0)
    del F
    verts = lo + (verts + 0.5) * p                     # cm，Y 向上
    m = trimesh.Trimesh(verts, faces, process=True)
    parts = m.split(only_watertight=False)
    dropped = len(parts) - 1
    big = max(parts, key=lambda x: len(x.faces))
    dropped_vol = float(sum(abs(x.volume) for x in parts if x is not big)) if dropped else 0.0
    m = big
    log(f"[出件] 等值面 {len(m.faces)} 面，{len(parts)} 块（丢弃 {dropped} 块 {dropped_vol:.1f}cm³），"
        f"水密 {m.is_watertight}")
    trimesh.smoothing.filter_taubin(m, iterations=smooth_iters)
    if m.is_watertight and m.volume < 0:     # marching cubes 法线朝内
        m.invert()
    # 坐标：cm(Y 向上, 脸朝 +Z) → 打印 mm(Z 向上, 脸朝 -Y)，脚底 z=0、xy 居中
    s = 1.0 / cm_per_print_mm
    V = m.vertices * s
    V = np.c_[V[:, 0], -V[:, 2], V[:, 1]]
    shift = np.zeros(3)
    shift[2] = -V[:, 2].min()
    shift[:2] = -(V[:, :2].min(0) + V[:, :2].max(0)) / 2
    V += shift
    # 记录 解算 cm(Y 上) → 打印 mm(Z 上) 的变换，质检要把素体放到成品坐标系里比较
    transform = {"scale_mm_per_cm": float(s), "axes": "x,-z,y", "shift_mm": [float(x) for x in shift],
                 "body": body_name}
    out = trimesh.Trimesh(V, m.faces, process=True)
    if not out.is_winding_consistent:
        trimesh.repair.fix_winding(out)
    trimesh.repair.fix_normals(out)

    stl = run_dir / f"figure_{height_mm:.0f}mm_fused.stl"
    if target_faces:
        out = _decimate(out, target_faces, stl, log)
    out.export(stl)
    ext = out.bounds[1] - out.bounds[0]
    rep = dict(stl=str(stl), height_mm=round(float(height_mm), 1), wall_mm=wall_mm, lace_wall_mm=lace_wall_mm,
               fill_cm=fill_cm, pitch_print_mm=round(pitch_cm / cm_per_print_mm, 3),
               faces=int(len(out.faces)), watertight=bool(out.is_watertight),
               volume_cm3=round(float(out.volume) / 1000, 2), size_mm=[round(float(x), 1) for x in ext],
               dropped_parts=dropped, dropped_cm3_sim=round(dropped_vol, 2), transform=transform,
               seconds=round(time.time() - t0, 1))
    (run_dir / "export_report.json").write_text(json.dumps(rep, ensure_ascii=False, indent=1), encoding="utf-8")
    log(f"[出件] {stl}  {rep['faces']} 面，水密 {rep['watertight']}，尺寸 {rep['size_mm']}mm，"
        f"树脂体积 {rep['volume_cm3']}cm³，用时 {rep['seconds']}s")
    return rep


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("run_dir")
    ap.add_argument("--height-mm", type=float, default=None)
    ap.add_argument("--wall-mm", type=float, default=1.0)
    ap.add_argument("--lace-wall-mm", type=float, default=0.8)
    ap.add_argument("--fill-cm", type=float, default=1.2)
    ap.add_argument("--pitch-cm", type=float, default=0.25)
    ap.add_argument("--mode", default="parts", choices=["parts", "fused", "both"])
    a = ap.parse_args()
    export(a.run_dir, a.mode, height_mm=a.height_mm, wall_mm=a.wall_mm, lace_wall_mm=a.lace_wall_mm,
           fill_cm=a.fill_cm, pitch_cm=a.pitch_cm)


if __name__ == "__main__":
    sys.exit(main())
