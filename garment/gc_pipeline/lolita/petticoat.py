# -*- coding: utf-8 -*-
"""隐形撑裙（衬裙）碰撞体：洛丽塔钟形蓬度不靠解算衬裙，而是给布料一个会“长大”的钟形碰撞体。

做法：
  1. 从版片 spec 读出裙子各层的布料宽度与高度区间 → 每个高度上裙子能包住的最大周长 C(y)
  2. 目标轮廓 R(y)：腰部贴身，迅速外扩成钟形（1-(1-t)^p），并限制 R ≤ fullness·C(y)/2π
  3. 每个角度上不小于“身体外轮廓 + margin”（腿、臀不会穿出撑裙）
  4. 关键帧：第 0 帧贴身 → grow 帧时撑开到目标形状（解算时由 garment.py 本地补丁插值）
  5. 产出派生素体 <body>_petti：obj（身体+撑裙终态）、yaml、分区（撑裙顶点标为左右腿，
     让裙子仍走“腿部”碰撞过滤）、_anim.npz

坐标：素体 obj 为米（body_measure 已规范到 1.65m，脚底 y=0），尺寸 yaml 为厘米。
"""
import json
import shutil
from pathlib import Path

import numpy as np
import trimesh
import yaml
from shapely.geometry import LineString, MultiPoint, Point
from shapely.ops import unary_union

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from body_measure import Slice  # noqa: E402


def skirt_capacity(spec_path):
    """返回 [(距腰顶距离起点cm, 终点cm, 周长cm)]，按从上到下的裙层。

    规则：名为 skirt_front/skirt_back(_k) 的版片按后缀分层，同层前后片宽度相加为该层周长。"""
    spec = json.load(open(spec_path, encoding="utf-8"))
    tiers = {}
    for name, p in spec["pattern"]["panels"].items():
        if not name.startswith("skirt_"):
            continue
        parts = name.split("_")
        k = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else -1
        v = np.array(p["vertices"], float)
        t = tiers.setdefault(k, {"w": 0.0, "h": 0.0})
        t["w"] += np.ptp(v[:, 0])
        t["h"] = max(t["h"], np.ptp(v[:, 1]))
    out, top = [], 0.0
    for k in sorted(tiers):
        out.append((float(top), float(top + tiers[k]["h"]), float(tiers[k]["w"])))
        top += tiers[k]["h"]
    return out


def body_radius(mesh, y, center, thetas, H):
    """y 高度处，从 center 沿各角度到身体（躯干/双腿，排除手）外轮廓的距离。"""
    s = Slice(mesh, y)
    polys = [p for p in s.polys if abs(p.centroid.x - center[0]) < 0.2 * H]
    if not polys:
        return np.zeros(len(thetas))
    hull = unary_union(polys).convex_hull
    c = Point(center)
    r = np.zeros(len(thetas))
    for i, th in enumerate(thetas):
        ray = LineString([center, (center[0] + np.cos(th), center[1] + np.sin(th))])
        inter = ray.intersection(hull.exterior)
        if inter.is_empty:
            continue
        pts = [inter] if inter.geom_type == "Point" else list(getattr(inter, "geoms", []))
        r[i] = max(c.distance(p) for p in pts) if pts else 0.0
    return r


def build(body_name, bodies_dir, spec_path, fullness=0.8, bell_power=2.2, top_gap_cm=4.0,
          top_margin_cm=0.4, margin_cm=1.5, bell_frac=0.8, hem_up_cm=3.0, aspect=1.12,
          n_theta=96, n_rings=36):
    """bell_frac：钟形扩张在第一层裙长的多少比例内完成；其余高度保持最大半径（直筒）。"""
    bodies_dir = Path(bodies_dir)
    mesh = trimesh.load(bodies_dir / f"{body_name}.obj", process=False, force="mesh")
    meas = yaml.safe_load(open(bodies_dir / f"{body_name}.yaml"))["body"]
    H = mesh.vertices[:, 1].max()
    waist_y = (meas["height"] - meas["head_l"] - meas["waist_line"]) / 100.0

    tiers = skirt_capacity(spec_path)
    if not tiers:
        raise ValueError("版片里没有 skirt_* 裙片，无法生成撑裙")
    skirt_len = tiers[-1][1] / 100.0
    y_top = waist_y - top_gap_cm / 100.0
    y_hem = waist_y - skirt_len + hem_up_cm / 100.0

    # 中心：腰-臀之间躯干截面质心
    c_poly = Slice(mesh, waist_y - 0.05).central()
    center = (c_poly.centroid.x, c_poly.centroid.y)

    thetas = np.linspace(0, 2 * np.pi, n_theta, endpoint=False)
    ell = 1.0 / np.sqrt((np.cos(thetas) / aspect) ** 2 + (np.sin(thetas)) ** 2)   # x 方向略宽的椭圆
    ell /= ell.mean()

    def capacity(depth_cm):
        for a, b, w in tiers:
            if a <= depth_cm <= b:
                return w
        return tiers[-1][2]

    ys = np.linspace(y_top, y_hem, n_rings)
    body_r = np.array([body_radius(mesh, y, center, thetas, H) for y in ys])
    # 顶部紧贴身体（像身体的一部分，避免布料挂在撑裙上沿），往下逐渐留出 margin
    depth = (y_top - ys) / (y_top - y_hem)
    marg = (top_margin_cm + (margin_cm - top_margin_cm) * np.clip(depth / 0.3, 0, 1)) / 100.0
    tight = body_r + marg[:, None]

    r_top = tight[0].mean()
    # 钟形最大半径由第一层（裙身）的布宽决定：钟形主体在第一层内完成，
    # 下面各层布更多，自然在撑裙外散开，不再给撑裙加台阶
    first_len = tiers[0][1] / 100.0
    r_max = fullness * tiers[0][2] / 100.0 / (2 * np.pi)
    y_bell_end = y_top - bell_frac * (first_len - (waist_y - y_top))
    full = np.zeros_like(tight)
    for i, y in enumerate(ys):
        t = np.clip((y_top - y) / (y_top - y_bell_end), 0, 1)
        R = r_top + (r_max - r_top) * (1 - (1 - t) ** bell_power)
        full[i] = np.maximum(R * ell, tight[i])
    full = np.maximum.accumulate(full, axis=0)
    r_hem_cap = r_max

    def ring_mesh(R):
        V = np.zeros((n_rings * n_theta, 3))
        for i, y in enumerate(ys):
            V[i * n_theta:(i + 1) * n_theta, 0] = center[0] + R[i] * np.cos(thetas)
            V[i * n_theta:(i + 1) * n_theta, 1] = y
            V[i * n_theta:(i + 1) * n_theta, 2] = center[1] + R[i] * np.sin(thetas)
        F = []
        for i in range(n_rings - 1):
            for j in range(n_theta):
                a = i * n_theta + j
                b = i * n_theta + (j + 1) % n_theta
                c = a + n_theta
                d = b + n_theta
                # 法线朝外（x-z 平面逆时针 + y 向下）
                F += [[a, c, b], [b, c, d]]
        return V, np.array(F)

    Vt, F = ring_mesh(tight)
    Vf, _ = ring_mesh(full)
    # 法线检查：面法线应与径向一致
    tm = trimesh.Trimesh(Vf, F, process=False)
    radial = tm.triangles_center[:, [0, 2]] - np.array(center)
    if (np.einsum("ij,ij->i", tm.face_normals[:, [0, 2]], radial) < 0).mean() > 0.5:
        F = F[:, ::-1]

    info = {"waist_y": float(waist_y), "y_top": float(y_top), "y_hem": float(y_hem),
            "r_top_cm": float(r_top * 100), "r_hem_cm": float(full[-1].mean() * 100),
            "r_hem_cap_cm": float(r_hem_cap * 100), "tiers": tiers}
    # 由 sim_body.build 负责合并进碰撞体并写文件
    return dict(V_tight=Vt, V_full=Vf, F=F, center=center, info=info,
                ys=ys, thetas=thetas, tight_r=tight)


def compress_to_tight(V, p, extra_cm=0.0):
    """把外层碰撞体（已解算的内层裙）的顶点沿径向压到“贴身半径 + extra_cm”以内。
    只影响撑裙高度范围内（及其下方，按最低一圈查表）的顶点；腰以上不动。"""
    V = np.array(V, dtype=np.float64)
    ys, th, R = p["ys"], p["thetas"], p["tight_r"]
    cx, cz = p["center"]
    y_top = ys[0]
    sel = V[:, 1] <= y_top
    d = V[sel][:, [0, 2]] - np.array([cx, cz])
    r = np.linalg.norm(d, axis=1)
    ang = np.mod(np.arctan2(d[:, 1], d[:, 0]), 2 * np.pi)
    # ys 递减；按高度找最近圈，按角度找最近扇区
    yi = np.clip(np.searchsorted(-ys, -V[sel, 1]), 0, len(ys) - 1)
    ti = np.round(ang / (2 * np.pi) * len(th)).astype(int) % len(th)
    lim = R[yi, ti] + extra_cm / 100.0
    s = np.where(r > lim, lim / np.maximum(r, 1e-9), 1.0)
    V2 = V.copy()
    V2[np.where(sel)[0], 0] = cx + d[:, 0] * s
    V2[np.where(sel)[0], 2] = cz + d[:, 1] * s
    return V2
