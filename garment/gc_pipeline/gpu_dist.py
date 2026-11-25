# -*- coding: utf-8 -*-
"""GPU（RTX 4090）点到网格精确距离：Warp 网格 BVH 查询。

替代“表面密采样 + CPU KD 树”：精确（不是到采样点的距离）且快得多。
  signed_distance(mesh, pts)   带符号距离（内负外正，符号由最近面法线判断，可用于非水密素体）
  unsigned_distance(mesh, pts) 无符号距离（开放布料、花边）
单位与输入一致。
"""
import numpy as np
import warp as wp

wp.config.quiet = True
wp.init()


@wp.kernel
def _q_signed(mesh: wp.uint64, pts: wp.array(dtype=wp.vec3), max_d: float, out: wp.array(dtype=float)):
    i = wp.tid()
    p = pts[i]
    q = wp.mesh_query_point_sign_normal(mesh, p, max_d, 1.0e-4)
    if q.result:
        c = wp.mesh_eval_position(mesh, q.face, q.u, q.v)
        out[i] = wp.length(p - c) * q.sign
    else:
        out[i] = max_d


@wp.kernel
def _q_unsigned(mesh: wp.uint64, pts: wp.array(dtype=wp.vec3), max_d: float, out: wp.array(dtype=float)):
    i = wp.tid()
    p = pts[i]
    q = wp.mesh_query_point_no_sign(mesh, p, max_d)
    if q.result:
        c = wp.mesh_eval_position(mesh, q.face, q.u, q.v)
        out[i] = wp.length(p - c)
    else:
        out[i] = max_d


def _run(kernel, mesh, pts, max_d, chunk=8_000_000):
    dev = "cuda:0"
    wm = wp.Mesh(points=wp.array(np.asarray(mesh.vertices, np.float32), dtype=wp.vec3, device=dev),
                 indices=wp.array(np.asarray(mesh.faces, np.int32).ravel(), dtype=int, device=dev))
    out = np.empty(len(pts), np.float32)
    for s in range(0, len(pts), chunk):
        p = wp.array(np.asarray(pts[s:s + chunk], np.float32), dtype=wp.vec3, device=dev)
        o = wp.zeros(len(p), dtype=float, device=dev)
        wp.launch(kernel, dim=len(p), inputs=[wm.id, p, float(max_d), o], device=dev)
        out[s:s + chunk] = o.numpy()
    return out


@wp.func
def _center(lo: wp.vec3, pitch: float, ny: int, nz: int, t: int):
    iz = t % nz
    iy = (t // nz) % ny
    ix = t // (ny * nz)
    h = pitch * 0.5
    return wp.vec3(lo[0] + float(ix) * pitch + h, lo[1] + float(iy) * pitch + h, lo[2] + float(iz) * pitch + h)


@wp.kernel
def _grid_s(mesh: wp.uint64, lo: wp.vec3, pitch: float, ny: int, nz: int, max_d: float,
            out: wp.array(dtype=float)):
    t = wp.tid()
    p = _center(lo, pitch, ny, nz, t)
    q = wp.mesh_query_point_sign_normal(mesh, p, max_d, 1.0e-4)
    d = max_d
    if q.result:
        d = wp.length(p - wp.mesh_eval_position(mesh, q.face, q.u, q.v)) * q.sign
    out[t] = d


@wp.kernel
def _grid_u(mesh: wp.uint64, lo: wp.vec3, pitch: float, ny: int, nz: int, max_d: float,
            out: wp.array(dtype=float)):
    t = wp.tid()
    p = _center(lo, pitch, ny, nz, t)
    q = wp.mesh_query_point_no_sign(mesh, p, max_d)
    d = max_d
    if q.result:
        d = wp.length(p - wp.mesh_eval_position(mesh, q.face, q.u, q.v))
    out[t] = d


def grid_distance(mesh, lo, pitch, shape, signed, max_d):
    """整个体素网格（体素中心）到网格的距离，直接在 GPU 上生成坐标，返回 float32[shape]。"""
    dev = "cuda:0"
    wm = wp.Mesh(points=wp.array(np.asarray(mesh.vertices, np.float32), dtype=wp.vec3, device=dev),
                 indices=wp.array(np.asarray(mesh.faces, np.int32).ravel(), dtype=int, device=dev))
    out = wp.zeros(int(np.prod(shape)), dtype=float, device=dev)
    wp.launch(_grid_s if signed else _grid_u, dim=int(np.prod(shape)),
              inputs=[wm.id, wp.vec3(*[float(x) for x in lo]), float(pitch), int(shape[1]), int(shape[2]),
                      float(max_d), out], device=dev)
    return out.numpy().reshape(shape)


@wp.kernel
def _ray_thick(mesh: wp.uint64, pts: wp.array(dtype=wp.vec3), nrm: wp.array(dtype=wp.vec3), eps: float,
               max_t: float, out: wp.array(dtype=float)):
    i = wp.tid()
    d = -nrm[i]
    o = pts[i] + d * eps
    t = float(0.0)
    u = float(0.0)
    v = float(0.0)
    sign = float(0.0)
    n = wp.vec3()
    f = int(0)
    res = max_t
    if wp.mesh_query_ray(mesh, o, d, max_t, t, u, v, sign, n, f):   # 本 Warp 版本为输出参数式接口
        res = t + eps
    out[i] = res


@wp.kernel
def _ray_thick_union(mesh: wp.uint64, pts: wp.array(dtype=wp.vec3), nrm: wp.array(dtype=wp.vec3), eps: float,
                     max_t: float, max_hits: int, out: wp.array(dtype=float)):
    """“并集”壁厚：从表面沿 -法线射入，进入其它重叠实体 depth+1、离开 depth-1，depth 归零处才是真正穿出。
    （抽褶处加厚后的褶子互相重叠，普通测厚会把“打到相邻褶子”误算成很薄；打印时重叠处是融合的、更厚。）"""
    i = wp.tid()
    d = -nrm[i]
    o = pts[i] + d * eps
    depth = int(1)
    total = float(0.0)
    hits = int(0)
    done = int(0)
    while done == 0:
        t = float(0.0)
        u = float(0.0)
        v = float(0.0)
        sign = float(0.0)
        n = wp.vec3()
        f = int(0)
        if wp.mesh_query_ray(mesh, o, d, max_t, t, u, v, sign, n, f):
            total = total + t + eps
            if wp.dot(n, d) > 0.0:
                depth = depth - 1
            else:
                depth = depth + 1
            o = o + d * (t + eps)
            hits = hits + 1
            if depth <= 0 or hits >= max_hits or total >= max_t:
                done = 1
        else:
            total = max_t
            done = 1
    out[i] = wp.min(total, max_t)


@wp.kernel
def _inside_depth(mesh: wp.uint64, pts: wp.array(dtype=wp.vec3), dirs: wp.array(dtype=wp.vec3), eps: float,
                  max_hits: int, out: wp.array(dtype=int)):
    """从点沿 dir 射到无穷远，按进出计数反推起点处于几层实体内部（>0 即在别的实体里）。"""
    i = wp.tid()
    d = dirs[i]
    o = pts[i] + d * eps
    s = int(0)
    hits = int(0)
    done = int(0)
    while done == 0:
        t = float(0.0)
        u = float(0.0)
        v = float(0.0)
        sign = float(0.0)
        n = wp.vec3()
        f = int(0)
        if wp.mesh_query_ray(mesh, o, d, 1.0e6, t, u, v, sign, n, f):
            if wp.dot(n, d) > 0.0:
                s = s - 1
            else:
                s = s + 1
            o = o + d * (t + eps)
            hits = hits + 1
            if hits >= max_hits:
                done = 1
        else:
            done = 1
    out[i] = -s


def internal_faces(mesh, eps=1e-3, max_hits=64):
    """多个重叠闭合实体拼成的网格中，埋在其它实体内部的面（打印并集里不存在）。"""
    dev = "cuda:0"
    wm = wp.Mesh(points=wp.array(np.asarray(mesh.vertices, np.float32), dtype=wp.vec3, device=dev),
                 indices=wp.array(np.asarray(mesh.faces, np.int32).ravel(), dtype=int, device=dev))
    out = wp.zeros(len(mesh.faces), dtype=int, device=dev)
    wp.launch(_inside_depth, dim=len(mesh.faces),
              inputs=[wm.id, wp.array(mesh.triangles_center.astype(np.float32), dtype=wp.vec3, device=dev),
                      wp.array(mesh.face_normals.astype(np.float32), dtype=wp.vec3, device=dev),
                      float(eps), int(max_hits), out], device=dev)
    return out.numpy() > 0


def ray_distance(mesh, pts, dirs, max_t=10.0, eps=1e-3):
    """从各点沿 dirs 到 mesh 的第一次命中距离（未命中返回 max_t）。"""
    dev = "cuda:0"
    wm = wp.Mesh(points=wp.array(np.asarray(mesh.vertices, np.float32), dtype=wp.vec3, device=dev),
                 indices=wp.array(np.asarray(mesh.faces, np.int32).ravel(), dtype=int, device=dev))
    out = wp.zeros(len(pts), dtype=float, device=dev)
    # _ray_thick 沿 -nrm 射线，这里传 -dirs
    wp.launch(_ray_thick, dim=len(pts),
              inputs=[wm.id, wp.array(np.asarray(pts, np.float32), dtype=wp.vec3, device=dev),
                      wp.array(-np.asarray(dirs, np.float32), dtype=wp.vec3, device=dev),
                      float(eps), float(max_t), out], device=dev)
    return out.numpy()


def wall_thickness_union(mesh, pts, nrm, max_t=10.0, eps=1e-3, max_hits=24):
    """mesh 可以是多个互相重叠的闭合实体拼在一起；返回各查询点处并集意义下的壁厚。"""
    dev = "cuda:0"
    wm = wp.Mesh(points=wp.array(np.asarray(mesh.vertices, np.float32), dtype=wp.vec3, device=dev),
                 indices=wp.array(np.asarray(mesh.faces, np.int32).ravel(), dtype=int, device=dev))
    out = wp.zeros(len(pts), dtype=float, device=dev)
    wp.launch(_ray_thick_union, dim=len(pts),
              inputs=[wm.id, wp.array(np.asarray(pts, np.float32), dtype=wp.vec3, device=dev),
                      wp.array(np.asarray(nrm, np.float32), dtype=wp.vec3, device=dev),
                      float(eps), float(max_t), int(max_hits), out], device=dev)
    return out.numpy()


def wall_thickness(mesh, max_t=10.0, eps=1e-3):
    """每个顶点沿 -法线 射线到对面表面的距离（壁厚，单位同网格）。需水密、法线朝外。"""
    dev = "cuda:0"
    wm = wp.Mesh(points=wp.array(np.asarray(mesh.vertices, np.float32), dtype=wp.vec3, device=dev),
                 indices=wp.array(np.asarray(mesh.faces, np.int32).ravel(), dtype=int, device=dev))
    pts = wp.array(np.asarray(mesh.vertices, np.float32), dtype=wp.vec3, device=dev)
    nrm = wp.array(np.asarray(mesh.vertex_normals, np.float32), dtype=wp.vec3, device=dev)
    out = wp.zeros(len(mesh.vertices), dtype=float, device=dev)
    wp.launch(_ray_thick, dim=len(mesh.vertices), inputs=[wm.id, pts, nrm, float(eps), float(max_t), out],
              device=dev)
    return out.numpy()


def signed_distance(mesh, pts, max_d=1e6):
    return _run(_q_signed, mesh, pts, max_d)


def unsigned_distance(mesh, pts, max_d=1e6):
    return _run(_q_unsigned, mesh, pts, max_d)
