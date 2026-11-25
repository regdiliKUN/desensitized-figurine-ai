# -*- coding: utf-8 -*-
"""程序化花边：沿解算后服装的边缘（裙摆、袖口、领口）生成蕾丝带，不参与解算。

步骤：
  1. 焊接缝合点（GarmentCode 输出各版片独立，缝合处顶点重合但不共享）
  2. 提取边界环并分类：hem（居中、最低）/ neck（居中、最高）/ waist（居中、靠近腰）/ sleeve（偏离中线）
  3. 沿环按弧长重采样；每点取“布料延伸方向” d（从布内指向边缘，沿环平滑）和外扩方向 o
  4. 生成带状网格：上沿伸进布里 overlap 以便打印时融合；下沿为扇形（scallop）；
     可外扩（flare）、可做细褶（ruffle）；按扇形中心打孔（eyelet）
  5. 推离碰撞体（素体、内层服装），保证与内层至少 gap 距离
输出为单面网格（单位 cm，与解算结果同坐标），加厚在出件后处理（Blender Solidify）里做。
"""
import numpy as np
import networkx as nx
import trimesh
from scipy.spatial import cKDTree

# 尺寸均为解算尺度（素体 1.65m）下的厘米；打印 1/7 比例时 1cm ≈ 1.4mm。
# 孔眼默认关闭：褶边上的孔看起来像破洞（用户反馈）；需要时设 hole_cm≈0.45（打印约 1.3mm，更小的打印不出来）。
# 褶距 3.0cm（原 1.4）：褶顶曲率半径 = 振幅·(2π/褶距)² 的倒数，需大于加厚的单侧偏移（约 0.4cm），否则加厚后翻折自交
DEFAULTS = dict(width_cm=3.5, scallop_cm=3.5, depth=0.35, flare=0.25, ruffle_cm=0.4, pleat_cm=3.0,
                hole_cm=0.0, hole_row=0.55, small_hole_cm=0.0, overlap_cm=0.5, tuck_cm=0.15,
                ds_cm=0.12, rows=24, smooth_cm=4.0, gap_cm=0.35)


def weld(mesh, tol=0.2):
    V = mesh.vertices
    pairs = cKDTree(V).query_pairs(tol, output_type="ndarray")
    g = nx.Graph()
    g.add_nodes_from(range(len(V)))
    g.add_edges_from(pairs.tolist())
    rep = np.arange(len(V))
    for comp in nx.connected_components(g):
        c = list(comp)
        rep[c] = min(c)
    F = rep[mesh.faces]
    ok = (F[:, 0] != F[:, 1]) & (F[:, 1] != F[:, 2]) & (F[:, 0] != F[:, 2])
    w = trimesh.Trimesh(V, F[ok], process=False)
    w.remove_unreferenced_vertices()
    return w


def boundary_loops(mesh):
    """返回 [(有序顶点索引数组, 每个边界顶点的“布内”第三顶点均值)]"""
    e = mesh.edges_sorted
    u, inv, cnt = np.unique(e, axis=0, return_inverse=True, return_counts=True)
    bmask = cnt[inv] == 1
    face_of_edge = np.repeat(np.arange(len(mesh.faces)), 3)[bmask]
    bedges = e[bmask]
    inner = {}
    for (a, b), f in zip(bedges, face_of_edge):
        third = [v for v in mesh.faces[f] if v != a and v != b][0]
        inner.setdefault(a, []).append(third)
        inner.setdefault(b, []).append(third)
    g = nx.Graph()
    g.add_edges_from(bedges.tolist())
    loops = []
    for comp in nx.connected_components(g):
        sub = g.subgraph(comp)
        if len(comp) < 8 or any(d != 2 for _, d in sub.degree()):
            continue
        start = next(iter(comp))
        order = [start]
        prev, cur = None, start
        while True:
            nb = [n for n in sub.neighbors(cur) if n != prev]
            nxt = nb[0] if nb else None
            if nxt is None or nxt == start:
                break
            order.append(nxt)
            prev, cur = cur, nxt
        order = np.array(order)
        inn = np.array([mesh.vertices[inner[v]].mean(0) for v in order])
        loops.append((order, inn))
    return loops


def classify(mesh, loops, waist_y_cm=None):
    out = []
    for order, inn in loops:
        P = mesh.vertices[order]
        c = P.mean(0)
        r = np.linalg.norm(P[:, [0, 2]] - c[[0, 2]], axis=1).mean()
        out.append(dict(order=order, inner=inn, centroid=c, radius=r))
    centered = [l for l in out if abs(l["centroid"][0]) < 5]
    side = [l for l in out if abs(l["centroid"][0]) >= 5]
    for l in side:
        l["kind"] = "sleeve"
    if centered:
        centered.sort(key=lambda l: l["centroid"][1])
        centered[0]["kind"] = "hem"
        for l in centered[1:]:
            if waist_y_cm is not None and abs(l["centroid"][1] - waist_y_cm) < 8:
                l["kind"] = "waist"
            else:
                l["kind"] = "neck"
    return out


def _smooth_closed(X, win):
    if win <= 1:
        return X
    k = np.ones(win) / win
    Xp = np.concatenate([X[-win:], X, X[:win]])
    return np.stack([np.convolve(Xp[:, j], k, mode="same")[win:-win] for j in range(X.shape[1])], 1)


def make_band(P, inner, cfg):
    """P: 有序闭合边缘点（cm），inner: 对应布内点。返回 (V, F, 参数信息)"""
    c = {**DEFAULTS, **cfg}
    # 弧长重采样
    seg = np.linalg.norm(np.diff(np.vstack([P, P[:1]]), axis=0), axis=1)
    s_acc = np.concatenate([[0], np.cumsum(seg)])
    total = s_acc[-1]
    n = max(16, int(round(total / c["ds_cm"])))
    s = np.linspace(0, total, n, endpoint=False)

    def interp(X):
        Xc = np.vstack([X, X[:1]])
        return np.stack([np.interp(s, s_acc, Xc[:, j]) for j in range(3)], 1)

    Pr, Ir = interp(P), interp(inner)
    win = max(1, int(c["smooth_cm"] / (total / n)))
    d = _smooth_closed(Pr - Ir, win)
    d /= np.linalg.norm(d, axis=1, keepdims=True) + 1e-9
    # 外扩方向：环平面内、背离环中心
    cen = Pr.mean(0)
    _, _, vt = np.linalg.svd(Pr - cen, full_matrices=False)
    nrm = vt[2]
    o = Pr - cen
    o -= np.outer(o @ nrm, nrm)
    o /= np.linalg.norm(o, axis=1, keepdims=True) + 1e-9
    o = _smooth_closed(o, win)
    o /= np.linalg.norm(o, axis=1, keepdims=True) + 1e-9

    # 扇形：整数个，保证首尾闭合
    nsc = max(3, int(round(total / c["scallop_cm"])))
    sc = total / nsc
    arc = np.abs(np.sin(np.pi * s / sc))
    L = c["width_cm"] * ((1 - c["depth"]) + c["depth"] * np.sqrt(arc))
    npl = max(3, int(round(total / c["pleat_cm"])))
    wave = np.sin(2 * np.pi * s * npl / total)

    rows = c["rows"]
    t = np.linspace(-c["overlap_cm"] / c["width_cm"], 1.0, rows + 1)   # 负值部分伸进布里
    V = np.zeros((rows + 1, n, 3))
    for i, ti in enumerate(t):
        tp = max(ti, 0.0)
        along = ti * (L if ti > 0 else c["width_cm"])
        V[i] = (Pr + d * along[:, None] if np.ndim(along) else Pr + d * along)
        V[i] += o * (c["flare"] * tp ** 2 * L + c["ruffle_cm"] * wave * tp)[:, None]
        if ti < 0:   # 伸进布里的部分略微往里收，藏在裙摆后面（打印时仍与布料融合）
            V[i] -= o * c["tuck_cm"]

    # 面 + 打孔（在参数平面 (s, 距边缘长度) 上判断）
    hole_c = [((k + 0.5) * sc, c["hole_row"]) for k in range(nsc)]
    small_c = [(k * sc, 0.25) for k in range(nsc)] + [((k + 0.5) * sc, 0.2) for k in range(nsc)]
    F = []
    for i in range(rows):
        for j in range(n):
            j2 = (j + 1) % n
            sm = s[j] + (total / n) / 2
            tm = (t[i] + t[i + 1]) / 2
            lm = tm * L[j]
            punched = False
            if tm > 0.05:
                for hs, hr in hole_c:
                    ds = min(abs(sm - hs), total - abs(sm - hs))
                    if ds ** 2 + (lm - hr * L[j]) ** 2 < c["hole_cm"] ** 2:
                        punched = True
                        break
                if not punched and c["small_hole_cm"] > 0:
                    for hs, hr in small_c:
                        ds = min(abs(sm - hs), total - abs(sm - hs))
                        if ds ** 2 + (lm - hr * L[j]) ** 2 < c["small_hole_cm"] ** 2:
                            punched = True
                            break
            if punched:
                continue
            a, b = i * n + j, i * n + j2
            cc, dd = a + n, b + n
            F += [[a, b, cc], [b, dd, cc]]
    V = V.reshape(-1, 3)
    info = dict(length_cm=float(total), scallops=nsc, pleats=npl, verts=len(V))
    hanging = np.repeat(t > 0, n)          # 只有边缘以下的部分才参与“推离碰撞体”
    return V, np.array(F), hanging, info


def push_out(V, dirs, collider, gap, mask=None):
    """把 V 中离 collider 太近（沿 dirs 方向的符号距离 < gap）的点沿 dirs 推出去。
    mask：只处理这些点（伸进布里的重叠区不推，否则会被推成碎片翘起来）。"""
    if collider is None or len(collider.vertices) == 0:
        return V, 0
    tree = cKDTree(collider.vertices)
    _, idx = tree.query(V)
    q = collider.vertices[idx]
    sd = np.einsum("ij,ij->i", V - q, dirs)
    need = sd < gap
    if mask is not None:
        need &= mask
    V = V.copy()
    V[need] += dirs[need] * (gap - sd[need])[:, None]
    return V, int(need.sum())


def build_lace(layer_mesh_path, specs, colliders=(), waist_y_cm=None):
    """对一层服装按 specs 生成花边。specs: [{edge: hem|sleeve|neck|waist, ...参数}]
    返回 (合并后的 trimesh, 报告)"""
    # 后处理网格已精确连通且很密（边长 ~0.17cm），不能再按距离焊接（会把相邻点焊在一起）
    m = trimesh.load(layer_mesh_path, process=False, force="mesh")
    loops = classify(m, boundary_loops(m), waist_y_cm)
    parts, report = [], []
    from .finish import Collider, smooth_field
    colls = [Collider(c, 300000) for c in colliders if c is not None]
    for spec in specs:
        edge = spec.get("edge", "hem")
        cfg = {k: v for k, v in spec.items() if k not in ("edge", "layer")}
        for l in [l for l in loops if l.get("kind") == edge]:
            P = m.vertices[l["order"]]
            V, F, hanging, info = make_band(P, l["inner"], cfg)
            # 推离碰撞体：沿碰撞体表面法线推（原来用“环中心→外”的半径方向，袖口内侧的半径方向正指向躯干，
            # 花边被一路推进躯干、拉成板状 —— 用户截图里袖子内侧的异常拉伸就是这个）；位移沿花边平滑、设上限
            band = trimesh.Trimesh(V, F, process=False)
            gap = cfg.get("gap_cm", DEFAULTS["gap_cm"])
            # 多轮：每轮推完沿花边平滑（不出折角）；平滑会摊薄位移，所以再推；最后一轮不平滑，保证不进皮肤。
            # 伸进布里的几排（非 hanging）只保证不在素体内（gap=0），不额外推开。
            # （原来单轮、上限 1cm、平滑后不再补推，袖口花边最深进胳膊 1.4cm —— 用户截图）
            D = np.zeros_like(V)
            for it in range(5):
                for c in colls:
                    _, d1 = c.push_out(V + D, gap, max_push=1.5)
                    _, d0 = c.push_out(V + D, 0.05, max_push=1.5)
                    D += np.where(hanging[:, None], d1, d0)
                if it < 4:
                    for k in range(3):
                        D[:, k] = smooth_field(band, D[:, k], 4)
            V = V + D
            moved = int((np.linalg.norm(D, axis=1) > 1e-3).sum())
            parts.append(trimesh.Trimesh(V, F, process=False))
            report.append(dict(edge=edge, centroid=[round(float(x), 1) for x in l["centroid"]],
                               pushed=moved, **info))
    if not parts:
        return None, report
    return trimesh.util.concatenate(parts), report
