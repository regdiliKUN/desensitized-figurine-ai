# -*- coding: utf-8 -*-
"""素体正/侧视点云预览（检查姿势与朝向）。用法: python preview_body.py in.obj out.png"""
import sys
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import trimesh

m = trimesh.load(sys.argv[1], process=False, force="mesh")
V = m.vertices
if len(V) > 60000:
    V = V[np.random.default_rng(0).choice(len(V), 60000, replace=False)]
fig, ax = plt.subplots(1, 3, figsize=(15, 7))
for a, (i, j, t) in zip(ax, [(0, 1, "front X-Y"), (2, 1, "side Z-Y"), (0, 2, "top X-Z")]):
    a.scatter(V[:, i], V[:, j], s=0.05, c="k")
    a.set_aspect("equal"); a.set_title(t)
lo, hi = m.bounds
fig.suptitle(f"bounds {np.round(lo, 2)} ~ {np.round(hi, 2)}  verts {len(m.vertices)}")
plt.savefig(sys.argv[2], dpi=80)
