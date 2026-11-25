# -*- coding: utf-8 -*-
"""解算用碰撞体 = 素体 + （可选）撑裙 + （可选）已解算的内层服装，并带关键帧动画。
产出派生素体 <body>__sim（或 <body>__sim<k>，k 为层号）。

关键帧（由 GarmentCode garment.py 本地补丁线性插值）：
  帧 0 ~ hold     ：手臂沿法线加粗 inflate_arms_cm、撑裙贴身、内层服装压到贴身
  hold ~ settle   ：手臂恢复真实粗细、撑裙撑开到钟形、内层服装恢复解算后的真实形状
为什么加粗手臂：开始几帧缝合力把前后袖片快速拉拢，动漫素体上臂很细（半径 ~2.7cm，真人 ~4.5cm），
布料会直接穿过手臂，袖子掉到手臂下方并扯坏上衣。先加粗、等袖子成形后再收回即可避免。
为什么压缩内层：外层裙片初始是摆在身体前后的平面（z≈+25/-20），内层钟形裙半径 ~20cm，
不压缩的话外层后片一开始就在内层裙里面。
"""
import json
import shutil
from pathlib import Path

import numpy as np
import trimesh
import yaml

from . import petticoat as petti_mod


def _smoothstep(e0, e1, x):
    t = np.clip((x - e0) / (e1 - e0), 0, 1)
    return t * t * (3 - 2 * t)


def inflated_arms(mesh, seg, meas, cm):
    """手臂顶点沿顶点法线外推 cm 厘米；在肩关节附近渐变，避免肩部出现台阶。"""
    V = mesh.vertices.copy()
    if cm <= 0:
        return V
    ids = np.array(list(seg.get("left_arm", [])) + list(seg.get("right_arm", [])), dtype=int)
    if not len(ids):
        return V
    N = mesh.vertex_normals[ids]
    sx = meas["shoulder_w"] / 200.0                    # 肩宽一半（米）
    w = _smoothstep(sx, sx + 0.04, np.abs(V[ids, 0]))   # 肩外 4cm 内渐变到满额
    V[ids] += N * (cm / 100.0) * w[:, None]
    return V


def build(body_name, bodies_dir, spec_path=None, petticoat=None, inflate_arms_cm=1.5,
          hold=120, settle=420, prev_layers=(), layer_idx=0, petti_spec_path=None):
    """prev_layers: 已解算内层服装网格路径（GarmentCode *_sim.obj，单位 cm），由内到外。
    petti_spec_path: 撑裙按哪一层的版片计算（多层时用最内层），默认 spec_path。"""
    bodies_dir = Path(bodies_dir)
    mesh = trimesh.load(bodies_dir / f"{body_name}.obj", process=False, force="mesh")
    meas = yaml.safe_load(open(bodies_dir / f"{body_name}.yaml"))["body"]
    seg_src = bodies_dir / f"{body_name}_segmentation.json"
    seg = json.load(open(seg_src if seg_src.exists() else bodies_dir / "ggg_body_segmentation.json"))
    seg = {k: list(v) for k, v in seg.items()}

    V_real = mesh.vertices.copy()
    start = inflated_arms(mesh, seg, meas, inflate_arms_cm)
    end = V_real
    F = mesh.faces
    info = {"inflate_arms_cm": inflate_arms_cm, "frames": [0, hold, settle]}

    def append(Vs, Ve, Fx, center_x):
        nonlocal start, end, F
        nb = len(end)
        F = np.vstack([F, Fx + nb])
        start = np.vstack([start, Vs])
        end = np.vstack([end, Ve])
        pid = np.arange(nb, nb + len(Ve))
        left = Ve[:, 0] > center_x
        # 撑裙/内层裙顶点归到左右腿：外层裙子顶点仍按“腿部”过滤手臂碰撞
        seg["left_leg"] += pid[left].tolist()
        seg["right_leg"] += pid[~left].tolist()

    p = None
    if petticoat is not None:
        p = petti_mod.build(body_name, bodies_dir, petti_spec_path or spec_path, **petticoat)
        append(p["V_tight"], p["V_full"], p["F"], p["center"][0])
        info["petticoat"] = p["info"]

    for k, path in enumerate(prev_layers):
        lm = trimesh.load(path, process=False, force="mesh")
        Ve = np.asarray(lm.vertices) / 100.0        # cm → m
        waist_y = (meas["height"] - meas["head_l"] - meas["waist_line"]) / 100.0
        if Ve[:, 1].max() < waist_y - 0.05 or Ve[:, 1].min() < 0:
            raise RuntimeError(f"内层 {path} 解算失败：布料没挂在腰上（y 范围 {Ve[:, 1].min():.2f}~"
                               f"{Ve[:, 1].max():.2f}m，腰 {waist_y:.2f}m），不能作为外层碰撞体")
        if p is not None:
            Vs = petti_mod.compress_to_tight(Ve, p, extra_cm=0.6 * (k + 1))
        else:
            Vs = Ve
        append(Vs, Ve, np.asarray(lm.faces), p["center"][0] if p else 0.0)
        info.setdefault("prev_layers", []).append(str(path))

    out = f"{body_name}__sim{layer_idx if layer_idx else ''}"
    trimesh.Trimesh(end, F, process=False).export(bodies_dir / f"{out}.obj")
    shutil.copy(bodies_dir / f"{body_name}.yaml", bodies_dir / f"{out}.yaml")
    json.dump(seg, open(bodies_dir / f"{out}_segmentation.json", "w"))
    keys = np.stack([start, start, end]).astype(np.float32)
    np.savez_compressed(bodies_dir / f"{out}_anim.npz", frames=np.array([0, hold, settle]),
                        verts=keys, every=4)
    return out, info
