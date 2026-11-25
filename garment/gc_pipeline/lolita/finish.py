# -*- coding: utf-8 -*-
"""服装成型：解算结果 → 后处理（焊接/定向/细分/保边平滑）→ 锐利边缘加厚成实体。

手办的衣服边缘是“方正锐利的切边”，不是真实布料的软边（软边显得塌、没有灵动感），所以：
  - 平滑时边界顶点固定，下摆/袖口轮廓不被磨圆
  - 加厚用 内外两层表面 + 边界处的平直侧壁，形成直角棱边（不用距离场/体素，体素会把边磨圆）
厚度方向按空间分配：先往里长（不超过到身体/内层的距离 − 余量），不够的部分往外长，尽量不和身体/内层互相穿插。
单位：cm（解算尺度）。
"""
import numpy as np
import scipy.sparse as sp
import trimesh
from scipy.spatial import cKDTree

from .lace import weld


# ------------------------------------------------------------------ 拓扑工具
def boundary_vertex_mask(mesh):
    e = mesh.edges_sorted
    u, cnt = np.unique(e, axis=0, return_counts=True)
    mask = np.zeros(len(mesh.vertices), bool)
    mask[u[cnt == 1].ravel()] = True
    return mask


def _adjacency(mesh):
    e = mesh.edges_unique
    n = len(mesh.vertices)
    A = sp.coo_matrix((np.ones(len(e) * 2), (np.r_[e[:, 0], e[:, 1]], np.r_[e[:, 1], e[:, 0]])), shape=(n, n)).tocsr()
    deg = np.asarray(A.sum(1)).ravel()
    deg[deg == 0] = 1
    return sp.diags(1.0 / deg) @ A


def taubin(mesh, iterations=10, lam=0.5, mu=-0.53, fixed=None):
    """Taubin 平滑（不收缩），fixed 顶点不动。"""
    W = _adjacency(mesh)
    V = mesh.vertices.copy()
    free = np.ones(len(V), bool) if fixed is None else ~fixed
    for _ in range(iterations):
        for f in (lam, mu):
            L = W @ V - V
            V[free] += f * L[free]
    mesh.vertices = V
    return mesh


def fold_smooth(mesh, iterations=60, below_y=None, ramp=4.0, power=4, fixed=None, lam=0.5, mu=-0.53):
    """沿褶走向的方向性 Taubin：只在“边方向 ≈ 重力在布面上的投影”的边上做拉普拉斯。
    垂坠裙的褶沿经线（≈切平面内的重力方向）走，这样平滑把褶棱顺直、去掉棱线上的疙瘩起伏，
    而褶的横截面（跨褶方向）基本不动。below_y：只作用于该高度以下（裙身，渐变 ramp cm）。
    用户反馈：斜着看裙子，褶皱棱线凹凸不平。"""
    import scipy.sparse as sp
    V = mesh.vertices.copy()
    e = mesh.edges_unique
    n = mesh.vertex_normals
    g = np.array([0.0, -1.0, 0.0])
    gt = g[None, :] - n * (n @ g)[:, None]
    gl = np.linalg.norm(gt, axis=1)
    gt /= gl[:, None] + 1e-12
    d = V[e[:, 1]] - V[e[:, 0]]
    d /= np.linalg.norm(d, axis=1, keepdims=True) + 1e-12
    a = 0.5 * (np.abs(np.einsum("ij,ij->i", d, gt[e[:, 0]])) + np.abs(np.einsum("ij,ij->i", d, gt[e[:, 1]])))
    w = a ** power
    nv = len(V)
    W = sp.coo_matrix((np.r_[w, w], (np.r_[e[:, 0], e[:, 1]], np.r_[e[:, 1], e[:, 0]])), shape=(nv, nv)).tocsr()
    deg = np.asarray(W.sum(1)).ravel()
    Wn = sp.diags(1.0 / np.maximum(deg, 1e-12)) @ W
    k = np.clip((gl - 0.3) / 0.4, 0, 1)                    # 接近水平的面（褶顶横向处）不做
    k[deg < 1e-3] = 0
    if below_y is not None:
        k *= np.clip((below_y - V[:, 1]) / ramp, 0, 1)
    if fixed is not None:
        k[fixed] = 0
    for _ in range(iterations):
        for f in (lam, mu):
            V += (f * k)[:, None] * (Wn @ V - V)
    mesh.vertices = V
    return mesh


def _dir_adjacency(V, edges, dirs, power=4):
    """只保留走向与每顶点方向场 dirs 一致的边（权重 |cos|^power），行归一化。"""
    import scipy.sparse as sp
    e = edges
    d = V[e[:, 1]] - V[e[:, 0]]
    d /= np.linalg.norm(d, axis=1, keepdims=True) + 1e-12
    a = 0.5 * (np.abs(np.einsum("ij,ij->i", d, dirs[e[:, 0]])) + np.abs(np.einsum("ij,ij->i", d, dirs[e[:, 1]])))
    w = a ** power
    nv = len(V)
    W = sp.coo_matrix((np.r_[w, w], (np.r_[e[:, 0], e[:, 1]], np.r_[e[:, 1], e[:, 0]])), shape=(nv, nv)).tocsr()
    deg = np.asarray(W.sum(1)).ravel()
    return sp.diags(1.0 / np.maximum(deg, 1e-12)) @ W, deg


def taut_membrane(mesh, region_w, iterations=400, step=0.5, fixed=None):
    """“张紧膜”：分别沿竖向、横向做只向外的拉普拉斯（哪个方向凹就往外填，凸处不动）。
    胸下方是马鞍面（竖向凹、躯干横向凸），各向同性的平均曲率≈0，普通“只向外平滑”不会动（实测）；
    真实布料是胸点→腰的竖向张力把它撑成直面，胸点之间是横向张力。region_w：每顶点权重 0..1。"""
    V = mesh.vertices.copy()
    k = region_w.copy()
    if fixed is not None:
        k[fixed] = 0
    tm = trimesh.Trimesh(V, mesh.faces, process=False)
    e = tm.edges_unique
    up = np.array([0.0, 1.0, 0.0])
    for it in range(iterations):
        if it % 25 == 0:
            tm.vertices = V
            n = tm.vertex_normals.copy()
            dv = up[None, :] - n * (n @ up)[:, None]
            dv /= np.linalg.norm(dv, axis=1, keepdims=True) + 1e-12
            dh = np.cross(n, dv)
            Wv, _ = _dir_adjacency(V, e, dv)
            Wh, _ = _dir_adjacency(V, e, dh)
        ov = np.einsum("ij,ij->i", Wv @ V - V, n)
        oh = np.einsum("ij,ij->i", Wh @ V - V, n)
        out = np.maximum(np.maximum(ov, oh), 0)
        V += (step * k * out)[:, None] * n
    mesh.vertices = V
    return mesh

def front_panel_weight(mesh, labels, panels=("ftorso",), fade=2):
    """张紧膜只作用于上衣前片：按 GarmentCode 分区标签（每顶点一个，缝线顶点为 stitch_N）。
    缝线顶点只在邻点全是前片/缝线时算进来（前中缝要跟着撑起；袖窿缝不算）。边界处渐变 fade 次。
    原来只按 |x|、朝前圈区域，把袖子/腋下也算进去，前片被推进袖子，腋下新增约 118 处自相交（实测）。"""
    lab = np.asarray(labels).astype(str)
    is_front = np.array([any(l.endswith(p) for p in panels) for l in lab])
    is_stitch = np.char.startswith(lab, "stitch")
    nbr = mesh.vertex_neighbors
    mask = is_front.copy()
    for v in np.nonzero(is_stitch)[0]:
        nb = nbr[v]
        if nb and all(is_front[u] or is_stitch[u] for u in nb) and any(is_front[u] for u in nb):
            mask[v] = True
    w = mask.astype(float)
    return np.minimum(w, smooth_field(mesh, w, fade))


def smooth_field(mesh, x, iterations=8):
    W = _adjacency(mesh)
    for _ in range(iterations):
        x = 0.5 * x + 0.5 * (W @ x)
    return x


# ------------------------------------------------------------------ 后处理
def load_obj_raw(path):
    """按 OBJ 原始顶点编号读取（忽略 vt/vn）。
    GarmentCode 输出里缝合点本来共用同一个顶点编号，但各版片 UV 不同，trimesh 默认会按 UV 把它们
    拆成多份，版片就“看起来”各自独立了；用原始编号读，缝合关系是精确的。"""
    V, F = [], []
    with open(path, "r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            if line.startswith("v "):
                V.append([float(x) for x in line.split()[1:4]])
            elif line.startswith("f "):
                idx = [int(t.split("/")[0]) for t in line.split()[1:]]
                idx = [i - 1 if i > 0 else len(V) + i for i in idx]
                for k in range(1, len(idx) - 1):
                    F.append([idx[0], idx[k], idx[k + 1]])
    return trimesh.Trimesh(np.array(V), np.array(F), process=False)


def weld_seams(raw, tol_same=0.2, tol_seam=0.8):
    """GarmentCode 输出里每块版片是独立连通块，缝合处只是位置靠近（解算后可能差零点几厘米）。
    - 任意顶点 tol_same 内合并（重合点）
    - 不同版片的边界顶点 tol_seam 内合并（缝合线），位置取平均
    同一版片内不跨距离合并，避免网格加密后把下摆上的相邻点焊在一起。"""
    import networkx as nx
    V = np.asarray(raw.vertices, float)
    F = np.asarray(raw.faces)
    panel = trimesh.graph.connected_component_labels(trimesh.Trimesh(V, F, process=False).face_adjacency,
                                                     node_count=len(F))
    vpanel = np.full(len(V), -1)
    vpanel[F.ravel()] = np.repeat(panel, 3)
    e = np.sort(np.vstack([F[:, [0, 1]], F[:, [1, 2]], F[:, [2, 0]]]), axis=1)
    u, cnt = np.unique(e, axis=0, return_counts=True)
    bnd = np.zeros(len(V), bool)
    bnd[u[cnt == 1].ravel()] = True
    g = nx.Graph()
    g.add_nodes_from(range(len(V)))
    g.add_edges_from(cKDTree(V).query_pairs(tol_same, output_type="ndarray").tolist())
    bi = np.where(bnd)[0]
    pairs = cKDTree(V[bi]).query_pairs(tol_seam, output_type="ndarray")
    pairs = bi[pairs]
    pairs = pairs[vpanel[pairs[:, 0]] != vpanel[pairs[:, 1]]]
    g.add_edges_from(pairs.tolist())
    rep = np.arange(len(V))
    V2 = V.copy()
    for comp in nx.connected_components(g):
        if len(comp) > 1:
            c = np.fromiter(comp, int)
            rep[c] = c.min()
            V2[c.min()] = V[c].mean(0)
    F2 = rep[F]
    ok = (F2[:, 0] != F2[:, 1]) & (F2[:, 1] != F2[:, 2]) & (F2[:, 0] != F2[:, 2])
    m = trimesh.Trimesh(V2, F2[ok], process=False)
    m.remove_unreferenced_vertices()
    return m


def orient_outward(mesh, body_pts):
    """统一绕序，并让法线背离身体（按连通块投票整体翻转）。"""
    trimesh.repair.fix_winding(mesh)
    _, idx = cKDTree(body_pts).query(mesh.triangles_center)
    away = mesh.triangles_center - body_pts[idx]
    vote = np.einsum("ij,ij->i", mesh.face_normals, away) * mesh.area_faces
    labels = trimesh.graph.connected_component_labels(mesh.face_adjacency, node_count=len(mesh.faces))
    F = mesh.faces.copy()
    for lab in np.unique(labels):
        sel = labels == lab
        if vote[sel].sum() < 0:
            F[sel] = F[sel][:, ::-1]
    mesh.faces = F
    return mesh


def smooth_body(body, cache_path=None, subdiv=2, iters=8):
    """素体平滑版：细分 + Taubin（相当于 Maya 的平滑网格预览）。
    素体网格较粗（2.4 万顶点），贴身的上衣被推离时会“拓印”出素体的棱角（平直着色下胸口方格纹）；
    分件导出的素体 STL 也同样是一块块面片。所以碰撞体和导出的素体都用平滑版。"""
    import os
    import hashlib
    import tempfile
    from pathlib import Path
    if cache_path:
        key = hashlib.sha256(f"smooth-v1/{subdiv}/{iters}".encode("ascii"))
        for array in (body.vertices, body.faces):
            array = np.ascontiguousarray(array)
            key.update(str((array.shape, array.dtype.str)).encode("ascii"))
            key.update(memoryview(array).cast("B"))
        path = Path(cache_path)
        cache_path = path.with_name(f"{path.stem}_{key.hexdigest()}{path.suffix}")
    if cache_path and Path(cache_path).exists() and Path(cache_path).stat().st_size > 0:
        c = trimesh.load(str(cache_path), process=False, force="mesh")
        if len(c.vertices):
            return c
    m = trimesh.Trimesh(np.asarray(body.vertices).copy(), np.asarray(body.faces).copy(), process=False)
    for _ in range(subdiv):
        V, F = trimesh.remesh.subdivide(m.vertices, m.faces)
        m = trimesh.Trimesh(V, F, process=False)
        taubin(m, iters, fixed=boundary_vertex_mask(m))
    if cache_path:                                   # 原子写入：先写临时文件再改名，避免留下空缓存
        with tempfile.NamedTemporaryFile(dir=cache_path.parent, suffix=".obj", delete=False) as f:
            tmp = Path(f.name)
        try:
            m.export(str(tmp))
            os.replace(tmp, cache_path)
        finally:
            tmp.unlink(missing_ok=True)
    return m


class Collider:
    """碰撞体表面（素体或已处理的内层布料）：密采样点 + 外法线，用于把布料推到表面外侧。"""

    def __init__(self, mesh, n=400000):
        pts, fi = trimesh.sample.sample_surface(mesh, n, seed=0)
        self.pts = pts
        self.nrm = mesh.face_normals[fi]
        self.tree = cKDTree(pts)

    def push_out(self, V, gap, max_push=3.0, max_tangent=0.6):
        """V 中在表面外侧不足 gap（沿该处表面法线量）的点，沿表面法线推到 gap 处。返回 (新 V, 位移向量)。
        只推“基本在表面正上方”的点（到最近点的切向偏移 < max_tangent）：碰撞体有开口边缘
        （素体头部网格的颈部下沿、衬裙腰带上沿），边缘外侧的点最近点落在边缘上，按边缘法线推会推歪 ——
        实测领口正中的皱团、背面腰线的翘边就是这样来的（原始解算网格这两处是干净的）。"""
        _, j = self.tree.query(V, workers=-1)
        q, n = self.pts[j], self.nrm[j]
        off = V - q
        sd = np.einsum("ij,ij->i", off, n)
        tang = np.linalg.norm(off - n * sd[:, None], axis=1)
        need = np.clip(gap - sd, 0, max_push)
        need[tang > max_tangent] = 0
        return V + n * need[:, None], n * need[:, None]


def resolve_collisions(mesh, colliders, gap, iters=3, smooth=4):
    """把布料推离碰撞体（沿碰撞体表面法线），位移场沿网格平滑，避免局部被推成尖块或板状。"""
    if not colliders:
        return mesh
    fixed = boundary_vertex_mask(mesh)
    for _ in range(iters):
        D = np.zeros_like(mesh.vertices)
        for c in colliders:
            _, d = c.push_out(mesh.vertices + D, gap)
            D += d
        if not np.abs(D).max() > 1e-6:
            break
        for k in range(3):
            D[:, k] = smooth_field(mesh, D[:, k], smooth)
        D[fixed] *= 0.5
        mesh.vertices = mesh.vertices + D
    return mesh


def post_process(cloth, body_pts, colliders=(), gap=0.15, pre_smooth=30, subdiv=2, sub_smooth=4, weld_tol=0.0,
                 fold_below_y=None, fold_iters=150, chest=None):
    """解算布料 → 定向 → 解算分辨率上充分平滑（去掉解算抖动）→ 细分 subdiv 次（每次后轻度平滑）
    → 推离素体/内层（被平滑压进去的部分）。边界顶点在平滑中固定（下摆轮廓不被磨圆）。
    - 用户反馈：只在细分后平滑 12 次，解算网格 ~1-2cm 的抖动仍在，平直着色下胸口呈“地膜”网格纹、裙面疙瘩；
      所以先在原分辨率上平滑 pre_smooth 次（作用尺度约 2cm，3-8cm 的大褶保留），再细分两次（面数 ×16）。
    weld_tol 默认 0：按距离合并会把腰部等处本来不同的点焊在一起，产生非流形边（实测）。"""
    m = weld(cloth, weld_tol) if weld_tol > 0 else trimesh.Trimesh(cloth.vertices, cloth.faces, process=False)
    labels = None
    if chest is not None and chest.get("labels") is not None and weld_tol <= 0:
        labels = np.asarray(chest["labels"])[np.unique(m.faces)]      # remove_unreferenced 保持原顺序
    m.remove_unreferenced_vertices()
    m = orient_outward(m, body_pts)
    taubin(m, pre_smooth, fixed=boundary_vertex_mask(m))
    if fold_iters and fold_below_y is not None:          # 裙身：沿褶走向顺直棱线
        fold_smooth(m, fold_iters, below_y=fold_below_y, fixed=boundary_vertex_mask(m))
    if chest is not None:                                 # 胸前：张紧膜（胸点撑起布料）
        V, nrm = m.vertices, m.vertex_normals
        y0, y1, xmax = chest["waist_y"], chest["bust_y"] + chest.get("above", 6.0), chest.get("xmax", 13.0)
        w = (np.clip((V[:, 1] - y0) / 2.0, 0, 1) * np.clip((y1 - V[:, 1]) / 3.0, 0, 1)
             * np.clip((xmax - np.abs(V[:, 0])) / 3.0, 0, 1) * np.clip((nrm[:, 2] + 0.1) / 0.3, 0, 1))   # 朝前即可（胸下沿法线朝下，不能卡太严）
        if labels is not None and len(labels) == len(V):
            w *= front_panel_weight(m, labels)
        if w.max() > 0:
            taut_membrane(m, w, fixed=boundary_vertex_mask(m))
    # 中点细分（裙层接缝等处一条边连 3 个以上面，Loop 细分不支持），每次细分后轻度 Taubin
    for _ in range(subdiv):
        V, F = trimesh.remesh.subdivide(m.vertices, m.faces)
        m = trimesh.Trimesh(V, F, process=False)
        taubin(m, sub_smooth, fixed=boundary_vertex_mask(m))
    resolve_collisions(m, list(colliders), gap)
    return m


# ------------------------------------------------------------------ 锐利加厚
def _unflip(mesh, n, t, sign, cos_min=0.2, shrink=0.7, iters=40):
    """偏移面 V + sign·n·t 中法线与原面相差过大（翻折）的三角形，其顶点（含一圈邻点）偏移量逐步缩小。"""
    F, V = mesh.faces, mesh.vertices
    ref = mesh.face_normals
    t = t.copy()
    nbr = mesh.vertex_neighbors
    fixed = np.zeros(len(V), bool)
    for _ in range(iters):
        P = V + sign * n * t[:, None]
        a, b, c = P[F[:, 0]], P[F[:, 1]], P[F[:, 2]]
        fn = np.cross(b - a, c - a)
        ln = np.linalg.norm(fn, axis=1)
        cos = np.einsum("ij,ij->i", fn, ref) / (ln + 1e-12)
        bad = (cos < cos_min) & (t[F].max(1) > 1e-4)
        if not bad.any():
            break
        vs = np.unique(F[bad])
        ring = set(vs.tolist())
        for v in vs:
            ring.update(nbr[v])
        vs = np.fromiter(ring, int)
        t[vs] *= shrink
        fixed[vs] = True
    return t, int(fixed.sum())


def _fix_inner_poke(mesh, n, t_in, iters=12, rings=1, shrink=0.6):
    """内表面（V - n·t_in）在尖褶处会翻折、从布料外侧穿出成小碎块（实测腰线下方抽褶）。
    用 GPU 求内表面各点到布料中面的带符号距离：本应在布料内侧（负），落到外侧的点及其邻域
    收回向内厚度（外表面不动）。"""
    import gpu_dist
    t = t_in.copy()
    nbr = mesh.vertex_neighbors
    hit = np.zeros(len(t), bool)
    for _ in range(iters):
        P = (mesh.vertices - n * t[:, None]).astype(np.float32)
        sd = gpu_dist.signed_distance(mesh, P, 10.0)
        bad = (t > 1e-3) & (sd > -0.3 * t)
        if not bad.any():
            break
        idx = set(np.nonzero(bad)[0].tolist())
        for _r in range(rings):
            idx |= {w for v in list(idx) for w in nbr[v]}
        idx = np.fromiter(idx, int)
        t[idx] *= shrink                                   # 逐步收缩到刚好不穿出（直接清零会太薄）
        hit[idx] = True
        t = np.minimum(t, smooth_field(mesh, t, 3))      # 过渡平缓
    return t, int(hit.sum())


def solidify(mesh, thickness, inner_space=None, margin=0.05, centered=False, normal_smooth=40):
    """mesh：已定向（法线朝外）的开放曲面。thickness：总厚度（cm）。
    inner_space：每顶点到身体/内层的距离（cm）；None 表示全部往外长。
    返回 (闭合实体 trimesh, 统计)"""
    # 偏移方向用平滑过的法线场：抽褶褶顶很尖（曲率半径 < 加厚量）时，沿各点原始法线偏移会让相邻点的偏移线交叉，
    # 内层表面翻折穿出（实测背面腰线的小翘边）；平滑后尖褶处偏移方向大致平行，平缓处基本不变
    n = mesh.vertex_normals.copy()
    for k in range(3):
        n[:, k] = smooth_field(mesh, n[:, k], normal_smooth)
    n /= np.linalg.norm(n, axis=1, keepdims=True) + 1e-12
    V = mesh.vertices
    if centered:                      # 两侧各一半（花边：单侧偏移超过褶顶曲率半径会翻折穿插）
        t_in = np.full(len(V), thickness / 2)
    elif inner_space is None:
        t_in = np.zeros(len(V))
    else:
        # 外加厚量 = 内侧放不下的部分。它在“贴身 ↔ 离开素体”交界处会从 ~厚度 突降到 0，
        # 外表面沿素体轮廓出现一道棱（实测：胸点贴身外长 0.55cm、胸下离开素体外长 0，胸型轮廓被“印”出来）。
        # 所以外加厚量先扩散再平滑成缓变场（只会更厚，不会更薄），内侧取剩余。
        req = thickness - np.clip(inner_space - margin, 0, thickness)
        e = req.copy()
        for _ in range(4):
            e = np.maximum(e, smooth_field(mesh, e, 10))
        e = smooth_field(mesh, np.maximum(e, req), 10)
        t_out = np.clip(np.maximum(e, req), 0, thickness)
        t_in = thickness - t_out
    if centered or inner_space is None:
        t_out = thickness - t_in
    # 收紧的抽褶谷底曲率半径小于偏移量时，偏移面会自身翻折，翘出成小方块（腰线下方）。
    # 逐步缩小翻折面所在顶点的偏移量直到不再翻折（只动出问题的局部）。
    # （试过“按净空限制加厚量”：褶面出现麻绳状扭曲，已撤回）
    fo = fi = 0
    if t_in.max() > 0 and not centered:
        t_in, fi = _fix_inner_poke(mesh, n, t_in)
        # 紧贴素体的尖褶处原本全部向内加厚（外侧 ≈0），内表面收回后总厚度不足：缺口补到外侧，
        # 但先扩散成平缓鼓包（直接补会在外表面出台阶）。保底总厚度 30%。
        need = np.clip(0.3 * thickness - (t_in + t_out), 0, None)
        if need.max() > 0:
            e = need.copy()
            for _ in range(4):
                e = np.maximum(e, smooth_field(mesh, e, 6))
            e = smooth_field(mesh, np.maximum(e, need), 3)
            t_out = t_out + np.maximum(e, need * 0.9)
            fo = int((e > 1e-4).sum())
    Vo = V + n * t_out[:, None]
    Vi = V - n * t_in[:, None]
    nv = len(V)
    F = mesh.faces
    faces = [F, F[:, ::-1] + nv]
    # 边界：只属于一个面的有向边 → 侧壁（平直，形成直角棱边）
    e_dir = np.vstack([F[:, [0, 1]], F[:, [1, 2]], F[:, [2, 0]]])
    key = np.sort(e_dir, axis=1)
    u, inv, cnt = np.unique(key, axis=0, return_inverse=True, return_counts=True)
    b = e_dir[cnt[inv] == 1]
    a_, c_ = b[:, 0], b[:, 1]
    faces.append(np.c_[c_, a_, a_ + nv])
    faces.append(np.c_[c_, a_ + nv, c_ + nv])
    solid = trimesh.Trimesh(np.vstack([Vo, Vi]), np.vstack(faces), process=False)
    if solid.is_watertight and solid.volume < 0:
        solid.invert()
    stats = {"verts": int(len(solid.vertices)), "faces": int(len(solid.faces)),
             "watertight": bool(solid.is_watertight), "rim_edges": int(len(b)),
             "inward_frac": round(float((t_in > 1e-4).mean()), 3),
             "outward_max_cm": round(float(t_out.max()), 3), "unflip_verts": [fo, fi]}
    return solid, stats
