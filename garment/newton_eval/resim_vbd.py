# -*- coding: utf-8 -*-
"""Newton 评估：把 GarmentCode 解算好的一层衣服交给 Newton SolverVBD（开布料自碰撞）续算，
看自相交能否消掉、布料能否静止、要多久。

静止形状不用 boxmesh（缝合点共用顶点、缝边被拉成几十厘米），而是：
  缝边相关三角形用 GarmentCode 保存的 <层>_sim_orig_lens.pickle 原长，其余用 boxmesh（平铺版片）边长。

用法（newton_eval\.venv 的 Python 3.12）：
  python resim_vbd.py <层>_sim 目录 --collider body.obj --collider under_sim_sim.obj --out out_dir [--frames 300]
每 --every 帧写一个 OBJ（保留原 vt/f 行，可直接喂给 gc_pipeline/tools/self_collision_map.py）。
"""
import argparse
import json
import os
import pickle
import time

import numpy as np
import warp as wp

import newton

CM = 0.01  # GarmentCode 网格单位是厘米


def read_obj(path):
    lines = open(path, encoding="utf-8", errors="ignore").read().splitlines()
    V, F = [], []
    for ln in lines:
        if ln.startswith("v "):
            V.append([float(x) for x in ln.split()[1:4]])
        elif ln.startswith("f "):
            F.append([int(t.split("/")[0]) - 1 for t in ln.split()[1:]])
    return lines, np.array(V, float), np.array(F, int)


def write_obj(path, lines, V):
    k = 0
    with open(path, "w", encoding="utf-8") as f:
        for ln in lines:
            if ln.startswith("v "):
                x = V[k]
                k += 1
                f.write(f"v {x[0]:.6f} {x[1]:.6f} {x[2]:.6f}\n")
            else:
                f.write(ln + "\n")


def rest_lengths(F, Vbox, orig):
    """每个面三条边 (0-1,1-2,2-0) 的静止长度（厘米）。"""
    L = np.zeros((len(F), 3))
    hit = 0
    for fi, (a, b, c) in enumerate(F):
        for j, (p, q) in enumerate(((a, b), (b, c), (c, a))):
            v = orig.get((p, q))
            if v is None:
                v = orig.get((q, p))
            if v is None:
                v = np.linalg.norm(Vbox[p] - Vbox[q])
            else:
                hit += 1
            L[fi, j] = v
    return L, hit


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("layer_dir")
    ap.add_argument("--collider", action="append", default=[])
    ap.add_argument("--out", required=True)
    ap.add_argument("--frames", type=int, default=300)
    ap.add_argument("--every", type=int, default=50)
    ap.add_argument("--substeps", type=int, default=10)
    ap.add_argument("--iters", type=int, default=10)
    ap.add_argument("--tri-ke", type=float, default=1.0e4)
    ap.add_argument("--edge-ke", type=float, default=5.0e-3)
    ap.add_argument("--density", type=float, default=0.15)
    ap.add_argument("--self-contact", type=int, default=1)
    ap.add_argument("--margin", type=float, default=0.003)
    ap.add_argument("--gap", type=float, default=0.0015)
    ap.add_argument("--init", choices=["sim", "box"], default="sim",
                    help="sim=从 GarmentCode 结果续算；box=从平铺版片（boxmesh）开始完整披挂")
    ap.add_argument("--zero-g", type=int, default=0, help="前 N 帧无重力（box 起步时让缝线先拉拢）")
    args = ap.parse_args()
    os.makedirs(args.out, exist_ok=True)

    name = os.path.basename(os.path.normpath(args.layer_dir))
    lines, Vs, F = read_obj(os.path.join(args.layer_dir, f"{name}_sim.obj"))
    _, Vb, Fb = read_obj(os.path.join(args.layer_dir, f"{name}_boxmesh.obj"))
    assert (F == Fb).all(), "boxmesh 与解算网格拓扑不一致"
    orig = pickle.load(open(os.path.join(args.layer_dir, f"{name}_orig_lens.pickle"), "rb"))
    orig = {(int(a), int(b)): float(v) for (a, b), v in orig.items()}
    L, hit = rest_lengths(F, Vb, orig)
    print(f"[rest] {len(F)} 面，{hit} 条边用缝边原长，静止边长中位 {np.median(L):.3f}cm")

    wp.config.quiet = True
    builder = newton.ModelBuilder(up_axis=newton.Axis.Y, gravity=(0.0, -9.81, 0.0))
    builder.add_cloth_mesh(
        pos=wp.vec3(0.0, 0.0, 0.0),
        rot=wp.quat_identity(),
        scale=1.0,
        vel=wp.vec3(0.0, 0.0, 0.0),
        vertices=[wp.vec3(*(v * CM)) for v in (Vb if args.init == "box" else Vs)],
        indices=F.reshape(-1).tolist(),
        density=args.density,
        tri_ke=args.tri_ke,
        tri_ka=args.tri_ke,
        tri_kd=2.0e-5,
        edge_ke=args.edge_ke,
        edge_kd=1.0e-4,
        particle_radius=0.002,
    )
    n_tri_builder = len(builder.tri_indices)
    for cpath in args.collider:
        _, Vc, Fc = read_obj(cpath)
        h = np.ptp(Vc[:, 1])
        unit = 1.0 if h < 5.0 else CM  # GarmentCode 素体 OBJ 是米，解算结果是厘米
        print(f"[collider] {os.path.basename(cpath)} {len(Vc)} 顶点，高 {h:.2f} → 单位 {'m' if unit == 1.0 else 'cm'}")
        cfg = newton.ModelBuilder.ShapeConfig(mu=0.5)
        builder.add_shape_mesh(body=-1, mesh=newton.Mesh(Vc * unit, Fc.reshape(-1)), cfg=cfg)
    builder.color()
    model = builder.finalize()

    # ---- 用真实版片静止形状覆盖 tri_poses / tri_areas / 弯曲静止角与边长 ----
    tri = model.tri_indices.numpy()
    assert len(tri) == len(F) == n_tri_builder, f"三角形数 {len(tri)} vs {len(F)}（有退化面被丢掉？）"
    assert (tri == F).all()
    l01, l12, l20 = L[:, 0] * CM, L[:, 1] * CM, L[:, 2] * CM
    x2 = (l01**2 + l20**2 - l12**2) / (2 * l01)
    y2 = np.sqrt(np.maximum(l20**2 - x2**2, 1e-14))
    D = np.zeros((len(F), 2, 2))
    D[:, 0, 0] = l01
    D[:, 0, 1] = x2
    D[:, 1, 1] = y2
    model.tri_poses = wp.array(np.linalg.inv(D).astype(np.float32), dtype=wp.mat22)
    model.tri_areas = wp.array((0.5 * l01 * y2).astype(np.float32), dtype=wp.float32)
    edge_len = {}
    for fi, (a, b, c) in enumerate(F):
        for j, (p, q) in enumerate(((a, b), (b, c), (c, a))):
            edge_len[(min(p, q), max(p, q))] = L[fi, j] * CM
    ei = model.edge_indices.numpy()
    model.edge_rest_angle = wp.zeros(len(ei), dtype=wp.float32)
    model.edge_rest_length = wp.array(
        np.array([edge_len[(min(k, l), max(k, l))] for _, _, k, l in ei], np.float32), dtype=wp.float32
    )

    model.soft_contact_ke = 1.0e3
    model.soft_contact_kd = 1.0e-2
    model.soft_contact_mu = 0.5

    solver = newton.solvers.SolverVBD(
        model,
        iterations=args.iters,
        particle_enable_self_contact=bool(args.self_contact),
        particle_self_contact_margin=args.margin,
        particle_self_contact_gap=args.gap,
        particle_vertex_contact_buffer_size=64,
        particle_edge_contact_buffer_size=128,
    )
    s0, s1 = model.state(), model.state()
    control = model.control()
    pipeline = newton.CollisionPipeline(model, soft_contact_gap=0.005)
    contacts = pipeline.contacts()
    dt = 1.0 / 60.0 / args.substeps

    def frame():
        nonlocal s0, s1
        pipeline.collide(s0, contacts)
        if args.self_contact:
            solver.rebuild_bvh(s0)
        for _ in range(args.substeps):
            s0.clear_forces()
            solver.step(s0, s1, control, contacts, dt)
            s0, s1 = s1, s0

    log = []
    write_obj(os.path.join(args.out, "f0000.obj"), lines, s0.particle_q.numpy() / CM)
    t0 = time.time()
    if args.zero_g:
        model.set_gravity((0.0, 0.0, 0.0))
    for f in range(1, args.frames + 1):
        if args.zero_g and f == args.zero_g + 1:
            model.set_gravity((0.0, -9.81, 0.0))
        frame()
        if f % args.every == 0 or f == args.frames:
            wp.synchronize()
            q = s0.particle_q.numpy()
            v = np.linalg.norm(s0.particle_qd.numpy(), axis=1)
            if not np.isfinite(q).all():
                print(f"[frame {f}] 发散（NaN）")
                log.append({"frame": f, "nan": True})
                break
            rec = {
                "frame": f,
                "t": round(time.time() - t0, 2),
                "v_mean_cm_s": float(v.mean() / CM),
                "v_p99_cm_s": float(np.percentile(v, 99) / CM),
                "static_pct": float((v / CM < 0.5).mean() * 100),  # <0.5cm/s 算静止
                "disp_cm_max": float(np.linalg.norm(q / CM - Vs, axis=1).max()),
            }
            log.append(rec)
            print(json.dumps(rec, ensure_ascii=False))
            write_obj(os.path.join(args.out, f"f{f:04d}.obj"), lines, q / CM)
    json.dump({"args": vars(args), "log": log}, open(os.path.join(args.out, "log.json"), "w"), indent=1)


if __name__ == "__main__":
    main()
