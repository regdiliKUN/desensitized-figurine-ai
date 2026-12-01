# -*- coding: utf-8 -*-
"""定位布料自碰撞：在解算结果 OBJ 上复现 GarmentCode 的自相交计数，并按版片/高度汇总。

GarmentCode 的计数（warp count_self_intersections）：每条弹簧边（=网格边）如果穿过布料上
任意一个不相邻的三角形，计 1。这里用同一个 mesh_query_edge 在 4090 上逐边检测，
再用 <名>_sim_segmentation.txt 的逐顶点版片标签归类。

用法：
  python self_collision_map.py <xxx_sim_sim.obj> [更多 obj ...] [--png out.png]
输出每个文件的总数（应与解算日志的 self_collisions 接近）、按版片的分布、按高度的分布。
"""
import os
import sys
from collections import Counter

import numpy as np
import warp as wp

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from lolita.finish import load_obj_raw  # noqa: E402

wp.config.quiet = True
wp.init()


@wp.kernel
def _edge_hits(mesh: wp.uint64, edges: wp.array(dtype=int), out: wp.array(dtype=int)):
    tid = wp.tid()
    e0 = edges[tid * 2 + 0]
    e1 = edges[tid * 2 + 1]
    t = float(0.0)
    u = float(0.0)
    v = float(0.0)
    sign = float(0.0)
    n = wp.vec3()
    f = int(0)
    if wp.mesh_query_edge(mesh, e0, e1, t, u, v, sign, n, f):
        out[tid] = f + 1  # 0 = 不相交；否则 = 被穿过的面编号 + 1


def unique_edges(F):
    E = np.concatenate([F[:, [0, 1]], F[:, [1, 2]], F[:, [2, 0]]])
    E.sort(axis=1)
    return np.unique(E, axis=0)


def vertex_labels(obj_path, n):
    seg = obj_path.replace("_sim_sim.obj", "_sim_sim_segmentation.txt")
    if not os.path.exists(seg):
        return None
    with open(seg, encoding="utf-8") as f:
        lab = [ln.strip() for ln in f]
    if len(lab) != n:
        return None
    # 缝合点标签是 stitch_k；取其中的版片名需要邻居，这里直接标为 "缝线"
    return np.array(["缝线" if s.startswith("stitch") else s for s in lab], dtype=object)


def analyze(obj_path):
    m = load_obj_raw(obj_path)
    V = np.asarray(m.vertices, np.float32)
    F = np.asarray(m.faces, np.int32)
    E = unique_edges(F).astype(np.int32)
    dev = "cuda:0"
    wm = wp.Mesh(points=wp.array(V, dtype=wp.vec3, device=dev),
                 indices=wp.array(F.ravel(), dtype=int, device=dev))
    out = wp.zeros(len(E), dtype=int, device=dev)
    wp.launch(_edge_hits, dim=len(E), inputs=[wm.id, wp.array(E.ravel(), dtype=int, device=dev), out], device=dev)
    hit = out.numpy()
    idx = np.nonzero(hit)[0]
    res = {"path": obj_path, "edges": len(E), "count": int(len(idx)), "V": V, "F": F,
           "hit_edges": E[idx], "hit_faces": hit[idx] - 1}
    lab = vertex_labels(obj_path, len(V))
    if lab is not None and len(idx):
        # 边的版片：两个端点里非“缝线”的那个；被穿的面：三个顶点的多数
        def edge_lab(e):
            a, b = lab[e[0]], lab[e[1]]
            return a if a != "缝线" else b

        def face_lab(fi):
            c = Counter(lab[F[fi]])
            c.pop("缝线", None)
            return c.most_common(1)[0][0] if c else "缝线"
        pairs = Counter()
        for e, fi in zip(E[idx], hit[idx] - 1):
            a, b = sorted([edge_lab(e), face_lab(fi)])
            pairs[f"{a} × {b}"] += 1
        res["pairs"] = pairs
    if len(idx):
        mid = V[E[idx]].mean(axis=1)
        res["mid"] = mid
    return res


def report(res):
    print(f"\n== {res['path']}")
    print(f"   网格边 {res['edges']}，自相交边 {res['count']}")
    if not res["count"]:
        return
    if "pairs" in res:
        print("   按版片（穿出的边 × 被穿的面）：")
        for k, c in res["pairs"].most_common(15):
            print(f"     {c:5d}  {k}")
    mid = res["mid"]
    V = res["V"]
    y0, y1 = V[:, 1].min(), V[:, 1].max()
    print(f"   高度分布（布料 y {y0:.0f}–{y1:.0f}cm，每 5cm）：")
    h = np.floor(mid[:, 1] / 5) * 5
    for k, c in sorted(Counter(h.tolist()).items(), reverse=True):
        print(f"     y {k:6.0f}–{k + 5:<4.0f} {c:5d}  " + "#" * min(60, c // 2 + 1))
    # 简单聚类（2cm 网格）
    cell = np.floor(mid / 2.0).astype(int)
    cc = Counter(map(tuple, cell))
    print("   最密的 2cm 格（x, y, z cm）：")
    for k, c in cc.most_common(8):
        print(f"     {c:4d}  ({k[0] * 2 + 1:6.0f}, {k[1] * 2 + 1:6.0f}, {k[2] * 2 + 1:6.0f})")


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    png = None
    if "--png" in sys.argv:
        png = sys.argv[sys.argv.index("--png") + 1]
        args = [a for a in args if a != png]
    allres = []
    for p in args:
        r = analyze(p)
        report(r)
        allres.append(r)
    if png and allres:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        fig, axes = plt.subplots(len(allres), 2, figsize=(10, 6 * len(allres)), squeeze=False)
        for row, r in zip(axes, allres):
            V = r["V"]
            for ax, (a, b, name) in zip(row, [(0, 1, "正面 x-y"), (2, 1, "侧面 z-y")]):
                ax.scatter(V[::7, a], V[::7, b], s=0.2, c="#bbbbbb")
                if r["count"]:
                    ax.scatter(r["mid"][:, a], r["mid"][:, b], s=6, c="red")
                ax.set_aspect("equal")
                ax.set_title(f"{os.path.basename(os.path.dirname(os.path.dirname(r['path'])))}  {r['count']}")
        plt.tight_layout()
        plt.savefig(png, dpi=110)
        print("图:", png)


if __name__ == "__main__":
    main()
