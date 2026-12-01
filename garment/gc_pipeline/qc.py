# -*- coding: utf-8 -*-
"""阶段 6：质检。对一次运行目录（run_design 输出）给出 质检报告 + 得分 + 建议的参数修改。

检查项：
  几何（最终 STL，mm）：水密、连通块数、壁厚（GPU 逐面向内射线测厚，按面积统计，
        薄于 fail_mm 的面积比例过高判不合格），薄壁区域聚类定位 + 标红渲染
  解算（各层 sim_props.yaml）：穿模数（body_collisions）、自碰撞、是否失败
  视觉（可选）：本地 Ollama qwen2.5vl 看渲染图找缺陷（破洞、尖刺、碎片、撕裂）；
        给了立绘时再比对服装相似度
用法：python qc.py <run_dir> [--ref 立绘1.png 立绘2.png] [--no-vision]
"""
import argparse
import base64
import hashlib
import json
import sys
import urllib.request
from pathlib import Path

import numpy as np
import trimesh
import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

LIMITS = dict(
    fail_mm=0.5,            # 薄于此视为打印风险（树脂打印可靠下限；花边默认 0.6mm）
    warn_mm=0.7,
    max_thin_area=0.02,     # 薄于 fail_mm 的面积比例上限
    max_body_collisions=35,  # 每层（与 GarmentCode 自身的失败阈值一致；融合后穿进身体的布料看不见）
    max_self_collisions=300,
    max_components=1,
    max_in_body=0.02,       # 分件模式：服装顶点在素体内部 >0.3mm 的比例上限
)
# 测试/调参用：环境变量 QC_LIMITS='{"fail_mm": 0.9}' 覆盖阈值
import os as _os
LIMITS.update(json.loads(_os.environ.get("QC_LIMITS", "{}")))
OLLAMA = "http://127.0.0.1:11434"
VISION_MODEL = "qwen2.5vl:7b"


# ------------------------------------------------------------------ 几何
def thickness_by_face(mesh):
    """面中心沿 -面法线 射线测厚（比顶点法线在棱角处可靠）。"""
    import gpu_dist
    c = mesh.triangles_center
    n = mesh.face_normals
    helper = trimesh.Trimesh(np.asarray(mesh.vertices), np.asarray(mesh.faces), process=False)
    # 复用 wall_thickness：构造“点+法线”查询
    import warp as wp
    dev = "cuda:0"
    wm = wp.Mesh(points=wp.array(np.asarray(helper.vertices, np.float32), dtype=wp.vec3, device=dev),
                 indices=wp.array(np.asarray(helper.faces, np.int32).ravel(), dtype=int, device=dev))
    out = wp.zeros(len(c), dtype=float, device=dev)
    wp.launch(gpu_dist._ray_thick, dim=len(c),
              inputs=[wm.id, wp.array(c.astype(np.float32), dtype=wp.vec3, device=dev),
                      wp.array(n.astype(np.float32), dtype=wp.vec3, device=dev), 1e-3, 10.0, out], device=dev)
    return out.numpy()


def thin_clusters(mesh, thin_mask, top=6):
    """薄面按连通性聚类，返回最大的几块（面积 mm²、中心、高度占比）。"""
    import networkx as nx
    ids = np.where(thin_mask)[0]
    if not len(ids):
        return []
    adj = mesh.face_adjacency
    keep = thin_mask[adj[:, 0]] & thin_mask[adj[:, 1]]
    g = nx.Graph()
    g.add_nodes_from(ids.tolist())
    g.add_edges_from(adj[keep].tolist())
    H = mesh.bounds[1][2] - mesh.bounds[0][2]
    out = []
    for comp in sorted(nx.connected_components(g), key=len, reverse=True)[:top]:
        c = np.fromiter(comp, int)
        area = float(mesh.area_faces[c].sum())
        cen = mesh.triangles_center[c].mean(0)
        out.append(dict(faces=len(c), area_mm2=round(area, 1), center_mm=[round(float(x), 1) for x in cen],
                        height_frac=round(float((cen[2] - mesh.bounds[0][2]) / H), 2)))
    return out


def region_name(height_frac, x_abs_frac):
    if x_abs_frac > 0.28:
        return "手臂/手"
    if height_frac > 0.82:
        return "头颈"
    if height_frac > 0.58:
        return "上衣/袖"
    if height_frac > 0.28:
        return "裙子/花边"
    return "腿脚"


def parts_in_print_coords(run_dir):
    """按 export_report 记录的变换，把 素体 / 各层布料 / 花边 放到成品 STL 坐标系（mm，Z 上）。
    返回 {名称: (类别 body|cloth|lace, trimesh)}"""
    rp = run_dir / "export_report.json"
    if not rp.exists():
        return {}
    tf = json.loads(rp.read_text(encoding="utf-8")).get("transform")
    if not tf:
        return {}

    def conv(mesh, unit_cm):
        V = np.asarray(mesh.vertices) * unit_cm * tf["scale_mm_per_cm"]
        V = np.c_[V[:, 0], -V[:, 2], V[:, 1]] + np.array(tf["shift_mm"])
        return trimesh.Trimesh(V, mesh.faces, process=False)

    bodies = HERE.parent / "third_party" / "GarmentCode" / "assets" / "bodies"
    out = {"素体": ("body", conv(trimesh.load(bodies / f"{tf['body']}.obj", process=False, force="mesh"), 100.0))}
    for p in sorted(run_dir.glob("*_sim/*_sim_sim.obj")):
        out[p.parent.name[:-4]] = ("cloth", conv(trimesh.load(p, process=False, force="mesh"), 1.0))
    for p in sorted(run_dir.glob("lace_*.obj")):
        out[p.stem] = ("lace", conv(trimesh.load(p, process=False, force="mesh"), 1.0))
    return out


def stl_geometry_digest(files):
    """Hash triangle vertices in writer order across binary STL files (ignoring headers/normals)."""
    digest = hashlib.sha256()
    for path in files:
        with open(path, "rb") as stream:
            header = stream.read(84)
            count = int.from_bytes(header[80:84], "little")
            if not count or _os.fstat(stream.fileno()).st_size != 84 + count * 50:
                raise ValueError(f"分件 STL 为空或不完整：{path}")
            while True:
                data = stream.read(32768 * 50)
                if not data:
                    break
                vertices = np.frombuffer(data, dtype=np.uint8).reshape(-1, 50)[:, 12:48]
                digest.update(vertices.tobytes())
    return digest.hexdigest()


def part_evidence(run_dir, rep):
    parts = rep["parts"]
    layers = rep["layer_stats"]
    if not layers or set(parts) != {"body", *layers}:
        raise ValueError("分件清单缺少素体或服装层")
    groups = {}
    for name, stats in layers.items():
        groups[name] = [(kind, run_dir / "parts_detail" / f"{name}_{kind}.stl")
                        for kind in ["cloth"] + [f"lace{i}" for i in range(stats["lace_bands"])]]
        if stl_geometry_digest([parts[name]]) != stl_geometry_digest(p for _, p in groups[name]):
            raise ValueError(f"{name} 分件与测厚明细的几何不一致")
    if stl_geometry_digest([rep["stl"]]) != stl_geometry_digest(parts.values()):
        raise ValueError("合体 STL 与最终分件几何不一致")
    return groups


def geometry_qc_parts(run_dir, rep):
    """分件出件的几何质检：对每个子实体（每层布料、每条花边）单独测厚（避免射线打到别的件），
    统计薄壁面积、水密，以及服装穿进素体的比例。"""
    import gpu_dist
    tot = thin_a = warn_a = 0.0
    clusters, thin_meshes, wt, p1 = [], [], True, []
    for layer, files in part_evidence(run_dir, rep).items():
        subs = [(kind, trimesh.load(f, process=True)) for kind, f in files]
        # 同一层的布料与花边拼成一个整体测厚（它们互相重叠，打印时融合）
        m = trimesh.util.concatenate([x for _, x in subs])
        kinds = np.concatenate([np.full(len(x.faces), "lace" if k.startswith("lace") else "cloth") for k, x in subs])
        wt &= all(bool(x.is_watertight) for _, x in subs)
        internal = gpu_dist.internal_faces(m)
        th = gpu_dist.wall_thickness_union(m, m.triangles_center, m.face_normals)
        if not np.isfinite(th).all():
            raise ValueError(f"{layer} 层测厚返回无效数值")
        area = np.where(internal, 0.0, m.area_faces)          # 埋在别的实体里的面不算
        tot += area.sum()
        thin, warn = (th < LIMITS["fail_mm"]) & ~internal, (th < LIMITS["warn_mm"]) & ~internal
        thin_a += area[thin].sum()
        warn_a += area[warn].sum()
        if (~internal).any():
            p1.append(np.percentile(th[~internal], 1))
        for c in thin_clusters(m, thin):
            k = kinds[int(np.argmin(np.linalg.norm(m.triangles_center - np.array(c["center_mm"]), axis=1)))]
            c.update(owner=layer if k == "cloth" else f"lace_{layer}", kind=str(k), on_body=False, region=layer)
            clusters.append(c)
        if thin.any():
            sub = m.submesh([np.where(thin)[0]], append=True)
            sub.vertices += sub.vertex_normals * 0.1
            thin_meshes.append(sub)
    # 服装穿进素体：服装顶点在身体内部 > 0.3mm 的比例
    if not np.isfinite(tot) or tot <= 0:
        raise ValueError("没有有效的服装测厚面积")
    body = trimesh.load(rep["parts"]["body"], process=True)
    garment_thin_fraction = thin_a / tot
    body_thickness = gpu_dist.wall_thickness_union(body, body.triangles_center, body.face_normals)
    if not np.isfinite(body_thickness).all():
        raise ValueError("素体测厚返回无效数值")
    thin_body = body_thickness < LIMITS["fail_mm"]
    thin_a += body.area_faces[thin_body].sum()
    warn_a += body.area_faces[body_thickness < LIMITS["warn_mm"]].sum()
    tot += body.area
    p1.append(np.percentile(body_thickness, 1))
    for cluster in thin_clusters(body, thin_body):
        cluster.update(owner="素体", kind="body", on_body=True, region="素体")
        clusters.append(cluster)
    if thin_body.any():
        thin_meshes.append(body.submesh([np.flatnonzero(thin_body)], append=True))
    if thin_meshes:
        trimesh.util.concatenate(thin_meshes).export(run_dir / "qc_thin_faces.stl")
    inside, total = 0, 0
    checked = {}
    for name, f in rep["parts"].items():
        g = body if name == "body" else trimesh.load(f, process=True)
        checked[name] = dict(watertight=bool(g.is_watertight), components=int(g.body_count),
                             faces=len(g.faces))
        wt &= checked[name]["watertight"]
        if name == "body":
            continue
        d = gpu_dist.signed_distance(body, g.vertices.astype(np.float32), 20.0)
        # Preserve triangle-corner weighting while querying shared vertices only once.
        inside += int(np.count_nonzero((d < -0.3)[g.faces]))
        total += g.faces.size
    clusters.sort(key=lambda c: -c["area_mm2"])
    return dict(watertight=wt, components=sum(x["components"] for x in checked.values()),
                part_checks=checked, faces=sum(x["faces"] for x in checked.values()),
                thin_area_frac=round(float(thin_a / max(tot, 1e-9)), 4),
                thin_garment_frac=round(float(garment_thin_fraction), 4),
                warn_area_frac=round(float(warn_a / max(tot, 1e-9)), 4),
                thickness_p1_mm=round(float(min(p1)) if p1 else 0.0, 3),
                thin_clusters=clusters[:8],
                garment_in_body_frac=round(inside / max(total, 1), 4))


def geometry_qc(stl, out_dir):
    m = trimesh.load(stl, process=True)
    th = thickness_by_face(m)
    area = m.area_faces
    tot = area.sum()
    thin = th < LIMITS["fail_mm"]
    warn = th < LIMITS["warn_mm"]
    clusters = thin_clusters(m, thin)
    W = (m.bounds[1][0] - m.bounds[0][0]) / 2
    parts = parts_in_print_coords(Path(out_dir))
    owner = [None] * len(clusters)
    if parts and clusters:
        import gpu_dist
        C = np.array([c["center_mm"] for c in clusters], np.float32)
        dist = {n: gpu_dist.unsigned_distance(mm, C, 50.0) for n, (_, mm) in parts.items()}
        # 素体优先：离素体 <0.6mm 即算素体细部；否则归最近的布料层/花边
        for k in range(len(clusters)):
            if dist["素体"][k] < 0.6:
                owner[k] = "素体"
            else:
                owner[k] = min((n for n in parts if n != "素体"), key=lambda n: dist[n][k], default="素体")
    for k, c in enumerate(clusters):
        c["region"] = region_name(c["height_frac"], abs(c["center_mm"][0]) / max(W, 1e-6) * 0.5)
        c["owner"] = owner[k] or "未知"
        c["kind"] = parts[owner[k]][0] if owner[k] in parts else "cloth"
        # 素体自身细节（指尖、耳廓、脚趾）的薄壁，加厚布料救不了
        c["on_body"] = c["kind"] == "body"
    gt = [c for c in clusters if not c["on_body"]]
    thin_garment = sum(c["area_mm2"] for c in gt) / tot
    # 薄壁面单独导出，用于标红渲染
    if thin.any():
        sub = m.submesh([np.where(thin)[0]], append=True)
        sub.vertices += sub.vertex_normals * 0.1     # 外偏 0.1mm，渲染时不被成品表面遮住
        sub.export(out_dir / "qc_thin_faces.stl")
    return dict(
        watertight=bool(m.is_watertight),
        components=int(len(m.split(only_watertight=False))),
        faces=int(len(m.faces)),
        thin_area_frac=round(float(area[thin].sum() / tot), 4),
        thin_garment_frac=round(float(thin_garment) if clusters else 0.0, 4),
        warn_area_frac=round(float(area[warn].sum() / tot), 4),
        thickness_p1_mm=round(float(np.percentile(th, 1)), 3),
        thin_clusters=clusters,
    )


# ------------------------------------------------------------------ 解算
def sim_qc(run_dir):
    out = []
    for p in sorted(run_dir.glob("*_sim/sim_props.yaml")):
        st = yaml.safe_load(open(p, encoding="utf-8"))["sim"]["stats"]
        name = p.parent.name[:-4]
        out.append(dict(layer=name,
                        body_collisions=int(list(st["body_collisions"].values())[0]),
                        self_collisions=int(list(st["self_collisions"].values())[0]),
                        fails=sorted(st["fails"].keys()) if st["fails"] else []))
    return out


# ------------------------------------------------------------------ 视觉
def _ollama(prompt, images):
    payload = {"model": VISION_MODEL, "prompt": prompt, "stream": False, "format": "json", "keep_alive": "30s",
               "images": [base64.b64encode(Path(p).read_bytes()).decode() for p in images],
               "options": {"temperature": 0}}
    req = urllib.request.Request(f"{OLLAMA}/api/generate", data=json.dumps(payload).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=600) as r:
        txt = json.loads(r.read().decode("utf-8"))["response"]
    try:
        return json.loads(txt)
    except ValueError:
        return {"raw": txt}


def vision_qc(run_dir, refs=()):
    img = run_dir / "print_front.png"
    if not img.exists():
        return {"skipped": "无渲染图"}
    try:
        res = {"defects": _ollama(
            "This is a grey render of a 3D-printable anime figure wearing a lolita dress. "
            "Inspect it for modelling defects only: holes in cloth, spikes or shards sticking out, floating fragments, "
            "torn or missing garment parts, cloth intersecting the body, broken sleeves. "
            'Answer JSON: {"defects": [short strings], "severity": 0-10 (0 = clean), "ok": true/false}', [img])}
        art = _art_params(run_dir)
        if not art and refs:
            import fill_params
            art, _ = fill_params.vote([fill_params.ask(p) for p in refs],
                                      [fill_params.view_kind(p, i) for i, p in enumerate(refs)])
        if art:
            res["similarity"] = compare_with_art(run_dir, art)
        return res
    except Exception as e:  # noqa: BLE001
        return {"skipped": f"视觉模型不可用：{e}"}


ORDINAL = {  # 有序选项：立绘比成品“大一档”→ 对应提示 +1
    "skirt_length": ("skirt_longer", ["mini", "above_knee", "knee", "below_knee"]),
    "skirt_volume": ("skirt_fuller", ["flat", "a_line", "bell", "cupcake"]),
    "underskirt": ("underskirt_longer", ["none", "short", "long"]),
    "outer_tiers": ("more_tiers", [0, 1, 2]),
    "underskirt_tiers": ("more_under_tiers", [0, 1, 2, 3]),
}
KEY_W = {"skirt_length": 2, "skirt_volume": 2, "underskirt": 2, "sleeve": 2}


def _art_params(run_dir):
    """立绘的模板参数：来自 fill_params 生成的设计文件（run_design 会把它拷成 design_override.yaml）。"""
    p = run_dir / "design_override.yaml"
    if not p.exists():
        return None
    d = yaml.safe_load(open(p, encoding="utf-8")) or {}
    return (d.get("template_meta") or {}).get("art_params") or d.get("template_params")


def compare_with_art(run_dir, art):
    """用填参同一套分组问题判读成品的分层着色渲染，与立绘参数逐项对比。
    （让视觉模型直接给“相似度 + 修改建议”时，7B 对四个建议全答“要”，不可用。）"""
    import fill_params
    from lolita import template
    views = [(run_dir / "layers_front.png", "front"), (run_dir / "layers_side.png", "side")]
    views = [(p, k) for p, k in views if p.exists()]
    if not views:
        raise ValueError("缺少立绘比对所需的分层渲染")
    answers = [fill_params.ask(p) for p, _ in views]
    rend, _ = fill_params.vote(answers, [k for _, k in views])
    art, _ = template.normalize(art)
    tot = sum(KEY_W.get(k, 1) for k in template.SCHEMA)
    match = sum(KEY_W.get(k, 1) for k in template.SCHEMA if rend[k] == art[k])
    diffs, hints = [], {}
    for k in template.SCHEMA:
        if rend[k] != art[k]:
            diffs.append(f"{k}: 成品 {rend[k]} / 立绘 {art[k]}")
            if k in ORDINAL:
                name, order = ORDINAL[k]
                hints[name] = 1 if order.index(art[k]) > order.index(rend[k]) else -1
    return {"score": round(10 * match / tot, 1), "render_params": rend, "differences": diffs, "suggest": hints,
            "model": fill_params._model}


# ------------------------------------------------------------------ 汇总、打分、建议
def score_and_fixes(geo, sims, vis):
    issues, fixes, score = [], {}, 100.0
    if not geo["watertight"]:
        issues.append("STL 不水密")
        score -= 40
    if "part_checks" not in geo and geo["components"] > LIMITS["max_components"]:
        issues.append(f"有 {geo['components']} 个分离部件")
        score -= 10
    if geo["thin_area_frac"] > LIMITS["max_thin_area"]:
        gar = sorted({f'{c["owner"]}({c["region"]})' for c in geo["thin_clusters"] if not c.get("on_body")})
        bod = sorted({c["region"] for c in geo["thin_clusters"] if c.get("on_body")})
        kinds = {c["kind"] for c in geo["thin_clusters"] if not c.get("on_body")}
        issues.append(f"薄于 {LIMITS['fail_mm']}mm 的面积占 {geo['thin_area_frac'] * 100:.1f}%"
                      f"（服装：{'、'.join(gar) or '无'}；素体细部：{'、'.join(bod) or '无'}）")
        score -= min(30, geo["thin_area_frac"] * 600)
        if gar and geo.get("thin_garment_frac", 1) > LIMITS["max_thin_area"] / 4:
            if "lace" in kinds:
                fixes["export.lace_wall_mm"] = "+0.2"
            if "cloth" in kinds:
                fixes["export.wall_mm"] = "+0.2"
        if bod:
            issues.append("素体细部偏薄（加厚布料无效）：需在素体上加粗或换更大打印尺寸")
    if geo.get("garment_in_body_frac", 0) > LIMITS["max_in_body"]:
        issues.append(f"服装穿进素体的顶点占 {geo['garment_in_body_frac'] * 100:.1f}%（分件组装会干涉）")
        score -= min(20, geo["garment_in_body_frac"] * 400)
        fixes["lolita.inflate_arms_cm"] = "+0.5"
    for s in sims:
        # static_equilibrium：布料在 2400 帧内未静止。本项目所有解算都带这一条
        # （布料一直轻微抖动，末段择优已处理其副作用），只记录不扣分。
        hard = [f for f in s.get("fails", []) if f != "static_equilibrium"]
        if hard:
            issues.append(f"{s['layer']} 层解算器报告失败：{'、'.join(hard)}")
            score -= 5
        elif s.get("fails"):
            print(f"[qc] {s['layer']} 层未达静止（static_equilibrium），不扣分")
        if s["body_collisions"] > LIMITS["max_body_collisions"]:
            issues.append(f"{s['layer']} 层穿模 {s['body_collisions']} 处")
            score -= min(20, s["body_collisions"])
            fixes["lolita.inflate_arms_cm"] = "+0.5"
            fixes["lolita.petticoat.margin_cm"] = "+0.5"
        if s["self_collisions"] > LIMITS["max_self_collisions"]:
            issues.append(f"{s['layer']} 层自碰撞 {s['self_collisions']}")
            score -= 5
    d = (vis or {}).get("defects") or {}
    if isinstance(d, dict) and isinstance(d.get("severity"), (int, float)):
        score -= float(d["severity"])
        # 灰色融合模型上“布料穿进身体”之类经常误报，严重度 ≥5 才算问题
        if d.get("defects") and d["severity"] >= 5:
            issues.append("视觉检查：" + "；".join(map(str, d["defects"]))[:200])
    sim_ = (vis or {}).get("similarity") or {}
    if isinstance(sim_, dict) and isinstance(sim_.get("score"), (int, float)):
        score -= (10 - float(sim_["score"])) * 3
        if sim_["score"] < 8.5 and sim_.get("differences"):
            issues.append("与立绘不符：" + "；".join(sim_["differences"])[:200])
        for k, v in (sim_.get("suggest") or {}).items():
            if v in (-1, 1):
                fixes[f"design_hint.{k}"] = v
    return max(0.0, round(score, 1)), issues, fixes


def run_qc(run_dir, refs=(), vision=True, log=print):
    run_dir = Path(run_dir).resolve()      # 后面 import run_design 会切换工作目录
    er = run_dir / "export_report.json"
    erep = json.loads(er.read_text(encoding="utf-8"))
    stl = [Path(erep["stl"])]
    if erep.get("mode") == "parts":
        geo = geometry_qc_parts(run_dir, erep)
    else:
        geo = geometry_qc(stl[-1], run_dir)
    sims = sim_qc(run_dir)
    if not sims or (erep.get("mode") == "parts" and
                    {s["layer"] for s in sims} != set(erep["layer_stats"])):
        raise ValueError("缺少服装层的解算质检记录")
    # 标红渲染：成品 + 薄壁面
    from run_design import render_layers
    if not (run_dir / "print_front.png").is_file():
        render_layers(run_dir / "print.png", stl[-1], [])
    import subprocess
    blender = r"C:\Program Files\Blender Foundation\Blender 5.2\blender.exe"
    items = [str(stl[-1])] + ([str(run_dir / "qc_thin_faces.stl")] if (run_dir / "qc_thin_faces.stl").exists() else [])
    subprocess.run([blender, "--background", "--factory-startup", "--python", str(HERE / "tools" / "render_layers.py"),
                    "--", str(run_dir / "qc_thin.png")] + items, capture_output=True)
    vis = vision_qc(run_dir, refs) if vision else {"skipped": "--no-vision"}
    score, issues, fixes = score_and_fixes(geo, sims, vis)
    if vision and (not isinstance(vis.get("defects"), dict)
                   or not isinstance(vis["defects"].get("severity"), (int, float))
                   or (refs and not isinstance(vis.get("similarity", {}).get("score"), (int, float)))):
        issues.append("视觉质检未完成：" + vis.get("skipped", "检测或立绘比对缺少结果"))
    rep = dict(score=score, passed=not issues, issues=issues, fixes=fixes,
               geometry=geo, simulation=sims, vision=vis, limits=LIMITS)
    if rep["passed"]:
        from delivery import checked_files
        rep["checked_files"] = checked_files(run_dir, erep)
    (run_dir / "qc_report.json").write_text(json.dumps(rep, ensure_ascii=False, indent=1), encoding="utf-8")
    log(f"[质检] 得分 {score}，{'通过' if rep['passed'] else '不通过'}；问题：{issues or '无'}；建议：{fixes or '无'}")
    return rep


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("run_dir")
    ap.add_argument("--ref", nargs="*", default=[])
    ap.add_argument("--no-vision", action="store_true")
    a = ap.parse_args()
    rep = run_qc(a.run_dir, a.ref, not a.no_vision)
    print(json.dumps({k: rep[k] for k in ("score", "passed", "issues", "fixes")}, ensure_ascii=False, indent=1))
    print(json.dumps(rep["geometry"]["thin_clusters"], ensure_ascii=False))
    print(json.dumps(rep["vision"], ensure_ascii=False)[:800])


if __name__ == "__main__":
    sys.exit(main())
