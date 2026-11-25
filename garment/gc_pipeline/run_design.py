# -*- coding: utf-8 -*-
"""设计参数 → 2D 版片 → Warp 解算，一条命令跑完。

用法：
  python run_design.py designs/lolita_v0.yaml [--body mean_all] [--no-sim]

设计文件只写需要覆盖的参数（相对 GarmentCode 默认 default.yaml）：
  design:
    meta: {upper: FittedShirt, bottom: SkirtLevels}
    sleeve: {sleeveless: false, length: 0.35}
"""
import argparse
import copy
import json
import shutil
import sys
from datetime import datetime
from pathlib import Path

import yaml

import gcenv  # noqa: F401  (切换到 GarmentCode 根目录)
from gcenv import BODIES_DIR, DEFAULT_DESIGN, DEFAULT_SIM_PROPS, OUTPUT_ROOT


def load_design(override_path):
    with open(override_path, "r", encoding="utf-8") as f:
        over = (yaml.safe_load(f) or {}).get("design", {})
    return load_design_dict(over)


def load_design_dict(*overrides):
    """GarmentCode 默认参数之上依次应用若干覆盖字典。"""
    with open(DEFAULT_DESIGN, "r", encoding="utf-8") as f:
        base = yaml.safe_load(f)["design"]
    design = copy.deepcopy(base)
    for over in overrides:
        _apply_override(design, over or {})
    return design


def _apply_override(design, over):

    def apply(node, params, path):
        for k, v in params.items():
            if k not in node:
                raise KeyError(f"未知参数: {path}{k}")
            if isinstance(node[k], dict) and "v" not in node[k]:   # 参数组（如 sleeve.cuff）
                apply(node[k], v, f"{path}{k}.")
            else:
                node[k]["v"] = v

    apply(design, over, "")
    return design


MIN_BACK_RATIO = 0.47   # 后片占胸围的最小比例（真人约 0.47）


def adapt_body_for_drafting(body):
    """制版前对“测量值”做制版层面的修正（不改测量文件本身）。

    动漫素体胸部很深（胸围截面近乎方形），按侧缝实际位置量出的后片只占胸围 ~38%，
    导致前片袖窿横向切口远大于后片（12.6 vs 3.8cm），袖山歪斜、腋下拉丝穿模。
    制版上大胸量本应收进省道而不是把侧缝往前推，所以把侧缝后移到后片 ≥ 47%。
    """
    changes = {}
    for back_key, circ_key in [("back_width", "bust"), ("waist_back_width", "waist"),
                               ("hip_back_width", "hips")]:
        lo = MIN_BACK_RATIO * body[circ_key]
        if body[back_key] < lo:
            changes[back_key] = (round(body[back_key], 2), round(lo, 2))
            body[back_key] = float(lo)
    if changes:
        print(f"[制版修正] 侧缝后移 {changes}")
    return changes


def make_pattern(name, design, body_name, out_dir):
    from assets.bodies.body_params import BodyParameters
    from assets.garment_programs.meta_garment import MetaGarment

    body = BodyParameters(str(BODIES_DIR / f"{body_name}.yaml"))
    adapt_body_for_drafting(body)
    garment = MetaGarment(name, body, design)
    pattern = garment.assembly()
    if garment.is_self_intersecting():
        print(f"[警告] {name} 版片自相交")
    folder = pattern.serialize(Path(out_dir), tag="", to_subfolder=True,
                               with_3d=False, with_text=False, view_ids=False,
                               with_printable=True)
    body.save(folder)
    with open(Path(folder) / "design_params.yaml", "w", encoding="utf-8") as f:
        yaml.safe_dump({"design": design}, f, allow_unicode=True, sort_keys=False)
    return Path(folder)


def simulate(name, pattern_dir, body_name, out_dir, sim_props_path=DEFAULT_SIM_PROPS):
    import pygarment.data_config as data_config
    from pygarment.meshgen.boxmeshgen import BoxMesh
    from pygarment.meshgen.sim_config import PathCofig
    from pygarment.meshgen.simulation import run_sim

    props = data_config.Properties(str(sim_props_path))
    props.set_section_stats("sim", fails={}, sim_time={}, spf={}, fin_frame={},
                            body_collisions={}, self_collisions={})
    props.set_section_stats("render", render_time={})

    paths = PathCofig(in_element_path=pattern_dir, out_path=str(out_dir), in_name=name,
                      out_name=name + "_sim", body_name=body_name,
                      smpl_body=body_name.endswith("smpl_average_A40") or "smpl" in body_name,
                      add_timestamp=False)
    box = BoxMesh(paths.in_g_spec, props["sim"]["config"]["resolution_scale"])
    box.load()
    box.serialize(paths, store_panels=False, uv_config=props["render"]["config"]["uv_texture"])
    props.serialize(paths.element_sim_props)
    run_sim(box.name, props, paths, save_v_norms=False, store_usd=False,
            optimize_storage=False, verbose=False)
    props.serialize(paths.element_sim_props)
    return paths.out_el, props


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("design", help="设计覆盖参数 yaml")
    ap.add_argument("--body", default="mean_all", help="assets/bodies 下的身体名（无扩展名）")
    ap.add_argument("--sim-props", default=str(DEFAULT_SIM_PROPS))
    ap.add_argument("--no-sim", action="store_true")
    ap.add_argument("--run-dir", type=Path, help="写入指定的新运行目录")
    args = ap.parse_args()

    design_path = Path(args.design)
    if not design_path.is_absolute():
        design_path = Path(__file__).resolve().parent / design_path
    if not Path(args.sim_props).is_absolute():   # gcenv 已切换工作目录，相对路径按脚本目录解析
        args.sim_props = str(Path(__file__).resolve().parent / args.sim_props)
    name = design_path.stem
    run_dir = args.run_dir or OUTPUT_ROOT / f"{name}_{args.body}_{datetime.now():%y%m%d-%H%M%S}"
    run_dir.mkdir(parents=True)
    shutil.copy(design_path, run_dir / "design_override.yaml")

    with open(design_path, "r", encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}
    extra = raw.get("lolita", {}) or {}
    base_over = raw.get("design", {}) or {}
    # 多层：lolita.layers 由内到外，每层在公共 design 之上再覆盖；无 layers 时就是单层
    layers = extra.get("layers") or [{"name": name, "design": {}}]

    names = [(layer["name"] if len(layers) > 1 else name) for layer in layers]
    sim_meshes, summary = [], []
    for i, layer in enumerate(layers):
        job = {"design_path": str(design_path), "body": args.body, "run_dir": str(run_dir),
               "layer_idx": i, "layer_name": names[i], "innermost_name": names[0],
               "prev_layers": [str(p) for p in sim_meshes], "sim_props": args.sim_props,
               "no_sim": args.no_sim}
        res = run_layer_isolated(job)
        if args.no_sim:
            continue
        sim_meshes.append(Path(res["sim_mesh"]))
        summary.append(res["line"])
        print(res["line"])
    if args.no_sim:
        return

    # 后处理：解算结果不直接用 —— 按原始顶点编号读（缝合精确）→ 定向 → 细分 → 保边平滑（lolita/finish.py）
    res = run_isolated("post", {"names": names, "sim_meshes": [str(p) for p in sim_meshes], "body": args.body,
                                "run_dir": str(run_dir)}, run_dir)
    post_meshes = [Path(p) for p in res["post_meshes"]]
    summary += res["lines"]
    print("\n".join(res["lines"]))
    if len(post_meshes) > 1:
        import trimesh
        parts = [trimesh.load(p, process=False, force="mesh") for p in post_meshes]
        trimesh.util.concatenate(parts).export(run_dir / "layers_combined.obj")
        print(f"[合并] {run_dir / 'layers_combined.obj'}")
    sim_meshes = post_meshes          # 之后的花边、渲染、出件都用后处理网格
    lace_meshes = []
    if extra.get("lace"):
        job = {"design_path": str(design_path), "names": names, "sim_meshes": [str(p) for p in sim_meshes],
               "body": args.body, "run_dir": str(run_dir)}
        res = run_isolated("lace", job, run_dir)
        lace_meshes = [Path(p) for p in res["lace_meshes"]]
        summary += res["lines"]
        print("\n".join(res["lines"]))
    (run_dir / "summary.txt").write_text("\n".join(summary), encoding="utf-8")
    render_layers(run_dir / "layers.png", BODIES_DIR / f"{args.body}.obj", sim_meshes + lace_meshes)

    # 出件：填实 + 加厚 + STL（lolita.export，可写 {} 用默认值；GPU 距离场，子进程+重试）
    if extra.get("export") is not None:
        res = run_isolated("export", {"run_dir": str(run_dir), "opts": extra.get("export") or {}}, run_dir)
        line = (f"[出件] {res['stl']}  {res['faces']} 面，水密 {res['watertight']}，"
                f"尺寸 {res['size_mm']}mm，树脂 {res['volume_cm3']}cm³"
                + (f"；分件 {', '.join(Path(p).name for p in res['parts'].values())}" if res.get("parts") else ""))
        summary.append(line)
        print(line)
        (run_dir / "summary.txt").write_text("\n".join(summary), encoding="utf-8")
        render_layers(run_dir / "print.png", Path(res["stl"]), [])


def make_lace(specs, names, sim_meshes, body_name, run_dir, summary):
    """按 lolita.lace 生成花边（每项含 layer: 层名，edge: hem|sleeve|neck|waist，其余为花边参数）。
    碰撞体 = 素体 + 该层以内的所有层，花边与它们保持 gap。输出 lace_<层>.obj（cm）。"""
    if not specs:
        return []
    import trimesh
    from lolita.lace import build_lace
    body = trimesh.load(BODIES_DIR / f"{body_name}.obj", process=False, force="mesh")
    body.apply_scale(100)
    meas = yaml.safe_load(open(BODIES_DIR / f"{body_name}.yaml"))["body"]
    waist_cm = meas["height"] - meas["head_l"] - meas["waist_line"]
    out = []
    for k, lname in enumerate(names):
        mine = [s for s in specs if s.get("layer", names[-1]) == lname]
        if not mine:
            continue
        inner = [trimesh.load(p, process=False, force="mesh") for p in sim_meshes[:k]]
        mesh, rep = build_lace(sim_meshes[k], mine, colliders=[body] + inner, waist_y_cm=waist_cm)
        for r in rep:
            line = (f"[花边 {lname}/{r['edge']}] 长 {r['length_cm']:.0f}cm，{r['scallops']} 个扇形，"
                    f"{r['verts']} 顶点，推离 {r['pushed']}")
            summary.append(line)
        if mesh is not None:
            p = run_dir / f"lace_{lname}.obj"
            mesh.export(p)
            out.append(p)
    return out


MAX_ATTEMPTS = 3


def run_layer_isolated(job):
    """每层（版片 + 碰撞体 + 解算）在独立子进程里跑，崩溃或没产出就清理后重试。

    原因：长时间满负荷解算时偶发原生层崩溃（python39.dll 访问冲突 / "unknown opcode"，
    出现在版片、解算等不同阶段，单独复现不了），无人值守流水线不能因此整体失败。"""
    import subprocess
    run_dir = Path(job["run_dir"])
    i, lname = job["layer_idx"], job["layer_name"]
    job_path = run_dir / f"job_{i}_{lname}.json"
    res_path = run_dir / f"result_{i}_{lname}.json"
    job_path.write_text(json.dumps(job, ensure_ascii=False, indent=1), encoding="utf-8")
    log_path = run_dir / f"log_{i}_{lname}.txt"
    for attempt in range(1, MAX_ATTEMPTS + 1):
        for d in [run_dir / lname, run_dir / f"{lname}_sim"]:
            shutil.rmtree(d, ignore_errors=True)
        res_path.unlink(missing_ok=True)
        with open(log_path, "a", encoding="utf-8") as log:
            log.write(f"\n===== attempt {attempt} =====\n")
            log.flush()
            r = subprocess.run([sys.executable, "-X", "faulthandler", str(Path(__file__).resolve()),
                                "--layer-job", str(job_path)], stdout=log, stderr=subprocess.STDOUT)
        if r.returncode == 0 and res_path.exists():
            res = json.loads(res_path.read_text(encoding="utf-8"))
            if attempt > 1:
                res["line"] += f"（第 {attempt} 次尝试成功）"
            return res
        print(f"[重试] 第 {i + 1} 层 {lname} 第 {attempt} 次失败（exit={r.returncode}），日志 {log_path}")
    raise RuntimeError(f"第 {i + 1} 层 {lname} 连续 {MAX_ATTEMPTS} 次失败，见 {log_path}")


def run_isolated(kind, job, run_dir):
    """通用版：子进程跑 --job <kind> <json>，崩溃/无结果则重试。"""
    import subprocess
    job_path = run_dir / f"job_{kind}.json"
    res_path = run_dir / f"result_{kind}.json"
    log_path = run_dir / f"log_{kind}.txt"
    job["result_path"] = str(res_path)
    job_path.write_text(json.dumps(job, ensure_ascii=False, indent=1), encoding="utf-8")
    for attempt in range(1, MAX_ATTEMPTS + 1):
        res_path.unlink(missing_ok=True)
        with open(log_path, "a", encoding="utf-8") as log:
            log.write(f"\n===== attempt {attempt} =====\n")
            log.flush()
            r = subprocess.run([sys.executable, "-X", "faulthandler", str(Path(__file__).resolve()),
                                "--job", kind, str(job_path)], stdout=log, stderr=subprocess.STDOUT)
        if r.returncode == 0 and res_path.exists():
            return json.loads(res_path.read_text(encoding="utf-8"))
        print(f"[重试] {kind} 第 {attempt} 次失败（exit={r.returncode}），日志 {log_path}")
    raise RuntimeError(f"{kind} 连续 {MAX_ATTEMPTS} 次失败，见 {log_path}")


def post_job(job_path):
    """子进程：每层解算结果后处理，写 <层>_post.obj 和 result_post.json。"""
    import trimesh
    from lolita import finish
    job = json.loads(Path(job_path).read_text(encoding="utf-8"))
    run_dir = Path(job["run_dir"])
    post_meshes, lines = run_post(job["names"], [Path(p) for p in job["sim_meshes"]], job["body"], run_dir)
    out = {"names": job["names"], "post_meshes": [str(p) for p in post_meshes], "lines": lines}
    (run_dir / "result_post.json").write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    Path(job["result_path"]).write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")


def run_post(names, sim_meshes, body_name, out_dir):
    import numpy as np
    import trimesh
    from lolita import finish
    body = trimesh.load(BODIES_DIR / f"{body_name}.obj", process=False, force="mesh")
    body = finish.smooth_body(body, BODIES_DIR / f"{body_name}__smooth.obj")      # 米
    body.apply_scale(100.0)
    bpts = trimesh.sample.sample_surface(body, 400000, seed=0)[0]
    post_meshes, lines = [], []
    colliders = [finish.Collider(body)]
    meas = yaml.safe_load(open(BODIES_DIR / f"{body_name}.yaml"))["body"]
    waist_cm = meas["height"] - meas["head_l"] - meas["waist_line"]     # 腰线以下按褶走向顺直棱线
    # 胸点：直接在（摆好姿势的）素体上找腰线以上、正前方最突出的点；胸前张紧膜区域：腰线到胸点上方
    BV = body.vertices
    sel = (BV[:, 1] > waist_cm + 5) & (BV[:, 1] < waist_cm + 30) & (np.abs(BV[:, 0]) > 2) & (np.abs(BV[:, 0]) < 15)
    tip = BV[sel][np.argmax(BV[sel][:, 2])] if sel.any() else None
    chest = None if tip is None else dict(waist_y=waist_cm + 0.5, bust_y=float(tip[1]), xmax=abs(float(tip[0])) + 9.0)
    for name, p in zip(names, sim_meshes):
        raw = finish.load_obj_raw(p)
        seg = Path(p).with_name(Path(p).stem + "_segmentation.txt")      # GarmentCode 每顶点版片标签
        ch = None if chest is None else {**chest, "labels": seg.read_text(encoding="utf-8").split()
                                         if seg.exists() else None}
        m = finish.post_process(raw, bpts, colliders=colliders, fold_below_y=waist_cm - 1.0, chest=ch)
        colliders.append(finish.Collider(m))
        q = Path(out_dir) / f"{name}_post.obj"
        m.export(q)
        post_meshes.append(q)
        lines.append(f"[后处理] {name}: {len(raw.faces)} → {len(m.faces)} 面（平滑去抖动 + 细分两次 + 推离素体/内层）")
    return post_meshes, lines


def export_job(job_path):
    import export_print
    job = json.loads(Path(job_path).read_text(encoding="utf-8"))
    rep = export_print.export(job["run_dir"], **job["opts"])
    Path(job["result_path"]).write_text(json.dumps(rep, ensure_ascii=False), encoding="utf-8")


def lace_job(job_path):
    job = json.loads(Path(job_path).read_text(encoding="utf-8"))
    with open(job["design_path"], "r", encoding="utf-8") as f:
        extra = (yaml.safe_load(f) or {}).get("lolita", {}) or {}
    lines = []
    meshes = make_lace(extra.get("lace") or [], job["names"], [Path(p) for p in job["sim_meshes"]],
                       job["body"], Path(job["run_dir"]), lines)
    Path(job["result_path"]).write_text(json.dumps({"lace_meshes": [str(p) for p in meshes], "lines": lines},
                                                   ensure_ascii=False), encoding="utf-8")


def layer_job(job_path):
    """子进程入口：生成本层版片，构建碰撞体，解算，写结果 json。"""
    job = json.loads(Path(job_path).read_text(encoding="utf-8"))
    run_dir = Path(job["run_dir"])
    i, lname, body = job["layer_idx"], job["layer_name"], job["body"]
    with open(job["design_path"], "r", encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}
    extra = raw.get("lolita", {}) or {}
    layers = extra.get("layers") or [{"design": {}}]
    design = load_design_dict(raw.get("design", {}) or {}, layers[i].get("design", {}))
    pdir = make_pattern(lname, design, body, run_dir)
    print(f"[版片] {pdir}")
    res = {"pattern_dir": str(pdir)}
    if not job["no_sim"]:
        from lolita import sim_body as sb
        inner = job["innermost_name"]
        sim_body, info = sb.build(body, BODIES_DIR, pdir / f"{lname}_specification.json",
                                  petticoat=extra.get("petticoat") or None,
                                  inflate_arms_cm=extra.get("inflate_arms_cm", 1.5),
                                  prev_layers=[Path(p) for p in job["prev_layers"]], layer_idx=i,
                                  petti_spec_path=run_dir / inner / f"{inner}_specification.json")
        with open(run_dir / f"sim_body_{i}_{lname}.yaml", "w", encoding="utf-8") as f:
            yaml.safe_dump(info, f, allow_unicode=True)
        sdir, props = simulate(lname, pdir, sim_body, run_dir, job["sim_props"])
        stats = props["sim"]["stats"]
        n = len(layers)
        res["sim_mesh"] = str(Path(sdir) / f"{lname}_sim_sim.obj")
        res["line"] = (f"[解算 {i + 1}/{n} {lname}] fails={stats['fails']} "
                       f"body_collisions={stats['body_collisions']} self_collisions={stats['self_collisions']} "
                       f"frames={stats['fin_frame']}")
    (run_dir / f"result_{i}_{lname}.json").write_text(json.dumps(res, ensure_ascii=False), encoding="utf-8")


BLENDER = Path(r"C:\Program Files\Blender Foundation\Blender 5.2\blender.exe")


def render_layers(out_png, body_obj, layer_objs):
    """Blender 分层着色四视图（素体灰、各层不同颜色）。失败不影响解算结果。"""
    import subprocess
    if not BLENDER.exists():
        print("[渲染] 未找到 Blender，跳过")
        return
    script = Path(__file__).resolve().parent / "tools" / "render_layers.py"
    cmd = [str(BLENDER), "--background", "--factory-startup", "--python", str(script), "--",
           str(out_png), f"{body_obj}:m"] + [str(p) for p in layer_objs]
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    print(f"[渲染] {out_png}" if Path(out_png).exists() else f"[渲染] 失败：{r.stderr[-300:]}")


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--layer-job":
        sys.exit(layer_job(sys.argv[2]))
    if len(sys.argv) == 4 and sys.argv[1] == "--job":
        sys.exit({"lace": lace_job, "export": export_job, "post": post_job}[sys.argv[2]](sys.argv[3]))
    sys.exit(main())
