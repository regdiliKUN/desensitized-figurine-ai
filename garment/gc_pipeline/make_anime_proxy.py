# -*- coding: utf-8 -*-
"""把 GarmentCode 的 mean_female 变形成动漫比例的代理素体，用于在拿到真实 Meshy 素体前
验证“动漫比例超出真人范围”这一最大风险。

变形：头部放大、腿加长、收腰、四肢变细、肩略窄。参数可调，便于做压力测试。
用法：python make_anime_proxy.py --out anime_proxy.obj [--head 1.3 --leg 1.12 --waist 0.85]
"""
import argparse
import json
from pathlib import Path

import numpy as np
import trimesh
import yaml

HERE = Path(__file__).resolve().parent
BODIES = HERE.parent / "third_party" / "GarmentCode" / "assets" / "bodies"


def smoothstep(e0, e1, x):
    t = np.clip((x - e0) / (e1 - e0), 0, 1)
    return t * t * (3 - 2 * t)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", default="mean_female")
    ap.add_argument("--out", default=str(HERE / "test_bodies" / "anime_proxy.obj"))
    ap.add_argument("--head", type=float, default=1.30)
    ap.add_argument("--leg", type=float, default=1.12)
    ap.add_argument("--waist", type=float, default=0.85)
    ap.add_argument("--limb", type=float, default=0.88)
    ap.add_argument("--shoulder", type=float, default=0.93)
    a = ap.parse_args()

    m = trimesh.load(BODIES / f"{a.src}.obj", process=False)
    V = m.vertices.copy()
    meas = yaml.safe_load(open(BODIES / f"{a.src}.yaml"))["body"]
    seg = json.load(open(BODIES / "ggg_body_segmentation.json"))
    lab = np.array(["none"] * len(V), dtype=object)
    for k, ids in seg.items():
        lab[ids] = k
    H = V[:, 1].max()
    neck_y = H - meas["head_l"] / 100
    waist_y = neck_y - meas["waist_line"] / 100
    hip_y = waist_y - meas["hips_line"] / 100
    crotch_y = hip_y - meas["crotch_hip_diff"] / 100

    is_arm = np.isin(lab, ["left_arm", "right_arm"])
    is_leg = np.isin(lab, ["left_leg", "right_leg"])

    # 1) 四肢变细：绕每条肢体逐高度的中心线径向缩放
    for name in ["left_arm", "right_arm", "left_leg", "right_leg"]:
        ids = np.where(lab == name)[0]
        P = V[ids]
        if "arm" in name:
            c = P.mean(0)
            _, _, vt = np.linalg.svd(P - c, full_matrices=False)
            ax = vt[0]
            t = (P - c) @ ax
            bins = np.digitize(t, np.linspace(t.min(), t.max(), 40))
        else:
            bins = np.digitize(P[:, 1], np.linspace(P[:, 1].min(), P[:, 1].max(), 60))
        for b in np.unique(bins):
            sel = bins == b
            cen = P[sel].mean(0)
            d = P[sel] - cen
            if "arm" in name:
                d_ax = (d @ ax)[:, None] * ax
                P[sel] = cen + d_ax + (d - d_ax) * a.limb
            else:
                # 腿只缩 x/z，并在大腿根渐变回 1，避免与躯干错位
                w = 1 - smoothstep(crotch_y - 0.05, crotch_y + 0.05, cen[1])
                s = 1 + (a.limb - 1) * w
                P[sel, 0] = cen[0] + d[:, 0] * s
                P[sel, 2] = cen[2] + d[:, 2] * s
        V[ids] = P

    # 2) 收腰（只作用于躯干与大腿根）
    g = np.exp(-((V[:, 1] - waist_y) / 0.07) ** 2)
    s = 1 + (a.waist - 1) * g * (~is_arm)
    V[:, 0] *= s
    V[:, 2] *= s

    # 3) 肩宽：腋下以上按高度渐变缩 x（手臂整体随之内移）
    armpit_y = neck_y - meas["armscye_depth"] / 100 - 0.03
    w = smoothstep(armpit_y - 0.15, armpit_y, V[:, 1])
    w = np.where(is_arm, 1.0, w)
    V[:, 0] *= 1 + (a.shoulder - 1) * w

    # 4) 头部放大：以颈根中心为原点，颈部区域渐变
    w = smoothstep(neck_y - 0.02, neck_y + 0.06, V[:, 1]) * (~is_arm)
    origin = np.array([0, neck_y, V[V[:, 1] > neck_y][:, 2].mean()])
    V = np.where(w[:, None] > 0, origin + (V - origin) * (1 + (a.head - 1) * w[:, None]), V)

    # 5) 腿加长：裆部以下纵向拉伸，上身整体抬高
    low = V[:, 1] < crotch_y
    V[low, 1] *= a.leg
    V[~low, 1] += crotch_y * (a.leg - 1)

    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    trimesh.Trimesh(V, m.faces, process=False).export(out)
    H2 = V[:, 1].max()
    head = (H2 - (neck_y + crotch_y * (a.leg - 1))) * a.head
    print(f"已生成 {out}  身高 {H2*100:.1f}cm  原身高 {H*100:.1f}cm")


if __name__ == "__main__":
    main()
