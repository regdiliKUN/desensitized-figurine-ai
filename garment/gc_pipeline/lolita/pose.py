# -*- coding: utf-8 -*-
"""姿势过渡：把 Maya 导出的逐帧蒙皮顶点对齐到解算素体（顶点顺序、尺度、位置），生成碰撞体关键帧。

- 解算素体是 body_measure 规范化过的 OBJ（trimesh 导入时按法线/UV 拆过顶点，数量与 Maya 不同），
  用第 0 帧（A-pose）按同样规则规范化后按最近点建立顶点对应。
- 规范化变换只由第 0 帧决定，之后各帧用同一变换（身体整体会随姿势移动，不能每帧重新居中）。
"""
from pathlib import Path

import numpy as np
import trimesh
from scipy.spatial import cKDTree

SIM_H = 1.65


def normalize_params(V):
    h = V[:, 1].max() - V[:, 1].min()
    s = SIM_H / h
    W = V * s
    lo, hi = W.min(0), W.max(0)
    off = np.array([-(lo[0] + hi[0]) / 2, -lo[1], -(lo[2] + hi[2]) / 2])
    return s, off


def aligned_frames(body_obj, npz_path):
    """返回 (frames [N, V_body, 3] 米，与 body_obj 顶点顺序一致；对齐误差 m)"""
    body = trimesh.load(body_obj, process=False, force="mesh")
    d = np.load(npz_path)
    F = d["frames"].astype(np.float64)
    s, off = normalize_params(F[0])
    Fn = F * s + off
    dist, idx = cKDTree(Fn[0]).query(body.vertices)
    return Fn[:, idx, :], float(dist.max())


def frame_report(frames):
    disp = np.linalg.norm(frames - frames[0], axis=2)
    return {"max_move_cm": round(float(disp.max() * 100), 1),
            "per_frame_max_cm": [round(float(x * 100), 1) for x in disp.max(1)]}
