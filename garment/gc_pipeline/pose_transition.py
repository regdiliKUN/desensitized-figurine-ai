# -*- coding: utf-8 -*-
"""姿势过渡解算：在 A-pose 解算结果的基础上，让素体按 Maya 骨骼动画过渡到目标姿势，布料持续解算。

流程（对一次 run_design 的结果目录 run_dir）：
  1. mayapy 摆姿势：FK 控制器从 A-pose 线性插值到目标姿势，导出 N 帧蒙皮顶点（tools/maya_pose_frames.py）
  2. 对齐到解算素体（lolita/pose.py）
  3. 由内到外逐层续算（GarmentCode 本地补丁 GC_WARM_START：模型仍用平铺版片构建，粒子位置换成该层 A-pose 结果）：
       碰撞体 = 素体（逐帧动画）+ 撑裙（静止）+ 已过渡的内层（A-pose → 终态线性插值）
       关掉腰/领固定约束和参考形状拖拽（它们按 A-pose 身体位置工作，身体动了会把布料拉错地方）
  4. 安装终态素体 <body>__posed，在终态服装上重新生成花边，出件 + 质检
质检不过（穿模等）时按 --amp 降低姿势幅度重跑（交接文档：超标则降低姿势幅度）。

用法：python pose_transition.py <run_dir> poses/stand_hands_front.json [--maya-file ...] [--amp 1.0] [--frames 9]
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

os.environ.setdefault("PYTHONUTF8", "1")      # 子进程读带中文注释的参数文件（见 gcenv.py）

import numpy as np
import trimesh
import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
MAYAPY = r"D:\media work\Maya2026\Maya2026\bin\mayapy.exe"
MAX_ATTEMPTS = 3
HOLD, STEP = 20, 40          # 关键帧：第 HOLD 帧开始动，每 STEP 帧推进一个姿势帧


def keyframe_times(n):
    return [0] + [HOLD + k * STEP for k in range(n)]


# ------------------------------------------------------------------ 子进程：一层的续算
def layer_job(job_path):
    import os
    job = json.loads(Path(job_path).read_text(encoding="utf-8"))
    import gcenv  # noqa: F401  (切到 GarmentCode 根目录)
    from gcenv import BODIES_DIR
    from run_design import simulate
    from lolita import petticoat as petti_mod

    pose_dir = Path(job["pose_dir"])
    body, i, lname = job["body"], job["layer_idx"], job["layer_name"]
    frames = np.load(pose_dir / "body_frames.npz")["frames"]          # [N, V, 3] 米
    times = keyframe_times(len(frames))
    base = trimesh.load(BODIES_DIR / f"{body}.obj", process=False, force="mesh")
    seg_src = BODIES_DIR / f"{body}_segmentation.json"
    seg = {k: list(v) for k, v in json.load(open(seg_src)).items()}

    keys = [frames[0]] + list(frames)                                   # 第 0 帧与 HOLD 帧都是 A-pose
    F = base.faces
    parts_keys = [keys]

    def add(part_keys, faces, cx):
        nonlocal F
        nb = sum(k.shape[0] for k in [p[0] for p in parts_keys])
        F = np.vstack([F, faces + nb])
        parts_keys.append(part_keys)
        Ve = part_keys[-1]
        pid = np.arange(nb, nb + len(Ve))
        left = Ve[:, 0] > cx
        seg["left_leg"] += pid[left].tolist()
        seg["right_leg"] += pid[~left].tolist()

    if job.get("petticoat"):
        p = petti_mod.build(body, BODIES_DIR, job["innermost_spec"], **job["petticoat"])
        add([p["V_full"]] * len(keys), p["F"], p["center"][0])          # 撑裙静止（围在髋部）
    for a_obj, p_obj in job["prev_layers"]:
        A = trimesh.load(a_obj, process=False, force="mesh")
        P = trimesh.load(p_obj, process=False, force="mesh")
        VA, VP = np.asarray(A.vertices) / 100.0, np.asarray(P.vertices) / 100.0
        ts = [0.0] + [k / (len(frames) - 1) for k in range(len(frames))]
        add([VA * (1 - t) + VP * t for t in ts], np.asarray(A.faces), 0.0)

    allkeys = np.stack([np.vstack([pk[k] for pk in parts_keys]) for k in range(len(keys))]).astype(np.float32)
    name = f"{body}__pose{i}"
    trimesh.Trimesh(allkeys[-1], F, process=False).export(BODIES_DIR / f"{name}.obj")
    shutil.copy(BODIES_DIR / f"{body}.yaml", BODIES_DIR / f"{name}.yaml")
    json.dump(seg, open(BODIES_DIR / f"{name}_segmentation.json", "w"))
    np.savez_compressed(BODIES_DIR / f"{name}_anim.npz", frames=np.array(times), verts=allkeys, every=2)

    os.environ["GC_WARM_START"] = job["warm_obj"]
    sdir, props = simulate(lname, Path(job["pattern_dir"]), name, pose_dir, job["sim_props"])
    st = props["sim"]["stats"]
    res = {"sim_mesh": str(Path(sdir) / f"{lname}_sim_sim.obj"),
           "line": f"[姿势过渡 {i + 1} {lname}] fails={st['fails']} body_collisions={st['body_collisions']} "
                   f"self_collisions={st['self_collisions']} frames={st['fin_frame']}"}
    (pose_dir / f"result_{i}_{lname}.json").write_text(json.dumps(res, ensure_ascii=False), encoding="utf-8")


def run_isolated(job, pose_dir, tag):
    jp = pose_dir / f"posejob_{tag}.json"
    jp.write_text(json.dumps(job, ensure_ascii=False, indent=1), encoding="utf-8")
    rp = pose_dir / f"result_{job['layer_idx']}_{job['layer_name']}.json"
    log = pose_dir / f"log_pose_{tag}.txt"
    for attempt in range(1, MAX_ATTEMPTS + 1):
        rp.unlink(missing_ok=True)
        shutil.rmtree(pose_dir / f"{job['layer_name']}_sim", ignore_errors=True)
        with open(log, "a", encoding="utf-8") as f:
            f.write(f"\n===== attempt {attempt} =====\n")
            f.flush()
            r = subprocess.run([sys.executable, "-X", "faulthandler", str(Path(__file__).resolve()), "--layer-job",
                                str(jp)], stdout=f, stderr=subprocess.STDOUT, cwd=HERE)
        if r.returncode == 0 and rp.exists():
            return json.loads(rp.read_text(encoding="utf-8"))
        print(f"[重试] 姿势过渡 {tag} 第 {attempt} 次失败（exit={r.returncode}），日志 {log}")
    raise RuntimeError(f"姿势过渡 {tag} 连续失败，见 {log}")


# ------------------------------------------------------------------ 主流程
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("run_dir")
    ap.add_argument("pose")
    ap.add_argument("--maya-file", default=str(HERE / "test_bodies" / "raw" / "maya_female.mb"))
    ap.add_argument("--amp", type=float, default=1.0, help="姿势幅度系数")
    ap.add_argument("--frames", type=int, default=9)
    ap.add_argument("--no-qc", action="store_true")
    ap.add_argument("--ref", nargs="+", default=[])
    ap.add_argument("--result-file", type=Path)
    ap.add_argument("--sim-only", action="store_true", help="只做逐层续算（调参对比用），不做花边/出件/质检")
    ap.add_argument("--auto-amp", action="store_true", help="质检不过时自动按 0.7、0.5 倍幅度重跑")
    a = ap.parse_args()
    amps = [a.amp, round(a.amp * 0.7, 3), round(a.amp * 0.5, 3)] if a.auto_amp else [a.amp]
    for amp in amps:
        pose_dir, passed, retry = run_once(a, amp)
        if not retry:
            break
        print(f"[姿势] 幅度 ×{amp} 有姿势相关问题（穿模），降低幅度重跑")
    if a.result_file:
        a.result_file.write_text(json.dumps({"run_dir": str(pose_dir), "passed": passed}), encoding="utf-8")
    return 0 if passed or a.no_qc or a.sim_only else 2


def run_once(a, amp):
    """跑一次给定幅度的姿势过渡；返回质检是否通过。"""
    a.amp = amp
    run_dir = Path(a.run_dir).resolve()
    pose_p = Path(a.pose) if Path(a.pose).is_absolute() else HERE / a.pose
    pose_dir = run_dir / f"pose_{pose_p.stem}_amp{a.amp:g}_{datetime.now():%H%M%S}"
    pose_dir.mkdir(parents=True)
    raw = yaml.safe_load(open(run_dir / "design_override.yaml", encoding="utf-8")) or {}
    extra = raw.get("lolita", {}) or {}
    jobs0 = sorted(run_dir.glob("job_*_*.json"), key=lambda p: int(p.stem.split("_")[1]) if p.stem.split("_")[1].isdigit() else 99)
    layer_jobs = [json.loads(p.read_text(encoding="utf-8")) for p in jobs0 if p.stem.split("_")[1].isdigit()]
    body = layer_jobs[0]["body"]
    names = [j["layer_name"] for j in layer_jobs]

    # 1-2 姿势帧
    from lolita import pose as pose_mod
    raw_npz = pose_dir / "maya_frames.npz"
    subprocess.run([MAYAPY, str(HERE / "tools" / "maya_pose_frames.py"), a.maya_file, str(pose_p), str(raw_npz),
                    str(a.frames), str(a.amp)], capture_output=True)
    if not raw_npz.exists():
        raise RuntimeError("Maya 导出姿势帧失败")
    bodies = HERE.parent / "third_party" / "GarmentCode" / "assets" / "bodies"
    frames, err = pose_mod.aligned_frames(bodies / f"{body}.obj", raw_npz)
    np.savez_compressed(pose_dir / "body_frames.npz", frames=frames.astype(np.float32))
    print(f"[姿势] {pose_p.stem} ×{a.amp}：{len(frames)} 帧，对齐误差 {err * 100:.3f}cm，"
          f"{pose_mod.frame_report(frames)}")

    # 姿势过渡用的解算参数：每层沿用它 A-pose 解算时用的参数文件（job 里记录的；找不到则用默认），
    # 再关掉固定约束和参考拖拽
    prop_files = {}

    def pose_props(src):
        if not src or not Path(src).exists():
            src = HERE / "sim_props" / "figure_default.yaml"
        src = str(Path(src).resolve())
        if src not in prop_files:
            props = yaml.safe_load(open(src, encoding="utf-8"))
            o = props["sim"]["config"]["options"]
            o["enable_attachment_constraint"] = False
            o["enable_cloth_reference_drag"] = False
            props["sim"]["config"]["zero_gravity_steps"] = 1
            sp = pose_dir / ("pose_sim_props.yaml" if not prop_files else f"pose_sim_props_{len(prop_files)}.yaml")
            yaml.safe_dump(props, open(sp, "w", encoding="utf-8"), sort_keys=False, allow_unicode=True)
            prop_files[src] = sp
        return prop_files[src]

    # 3 逐层续算
    a_meshes = {}
    for p in run_dir.glob("result_*_*.json"):
        r = json.loads(p.read_text(encoding="utf-8"))
        if "sim_mesh" in r:
            a_meshes[p.stem.split("_", 2)[2]] = r["sim_mesh"]
    prev, lines = [], []
    for i, lname in enumerate(names):
        job = {"pose_dir": str(pose_dir), "body": body, "layer_idx": i, "layer_name": lname,
               "pattern_dir": str(run_dir / lname), "warm_obj": a_meshes[lname],
               "sim_props": str(pose_props(layer_jobs[i].get("sim_props"))),
               "petticoat": extra.get("petticoat"), "prev_layers": prev,
               "innermost_spec": str(run_dir / names[0] / f"{names[0]}_specification.json")}
        res = run_isolated(job, pose_dir, f"{i}_{lname}")
        print(res["line"])
        lines.append(res["line"])
        prev = prev + [[a_meshes[lname], res["sim_mesh"]]]
    if a.sim_only:
        (pose_dir / "summary.txt").write_text("\n".join(lines), encoding="utf-8")
        print(f"[姿势] 只解算，结果目录 {pose_dir}")
        return pose_dir, False, False

    # 4 终态素体、花边、出件、质检
    posed = f"{body}__posed"
    base = trimesh.load(bodies / f"{body}.obj", process=False, force="mesh")
    trimesh.Trimesh(frames[-1], base.faces, process=False).export(bodies / f"{posed}.obj")
    for suf in (".yaml", "_segmentation.json", "_report.json"):
        if (bodies / f"{body}{suf}").exists():
            shutil.copy(bodies / f"{body}{suf}", bodies / f"{posed}{suf}")
    (pose_dir / f"job_0_{names[0]}.json").write_text(json.dumps({"body": posed}), encoding="utf-8")
    shutil.copy(run_dir / "design_override.yaml", pose_dir / "design_override.yaml")
    sim_meshes = [Path(json.loads((pose_dir / f"result_{i}_{n}.json").read_text(encoding="utf-8"))["sim_mesh"])
                  for i, n in enumerate(names)]
    env = {**__import__("os").environ, "PYTHONIOENCODING": "utf-8"}
    # 终态布料同样先后处理（缝合精确读取 → 定向 → 细分 → 保边平滑），花边和出件都用后处理网格
    import run_design
    post_meshes, post_lines = run_design.run_post(names, sim_meshes, posed, pose_dir)
    (pose_dir / "result_post.json").write_text(json.dumps(
        {"names": names, "post_meshes": [str(p) for p in post_meshes], "lines": post_lines}, ensure_ascii=False),
        encoding="utf-8")
    lines += post_lines
    sim_meshes = post_meshes
    if extra.get("lace"):
        lace_lines = []
        run_design.make_lace(extra["lace"], names, sim_meshes, posed, pose_dir, lace_lines)
        lines += lace_lines
    run_design_mod = __import__("run_design")
    run_design_mod.render_layers(pose_dir / "layers.png", bodies / f"{posed}.obj",
                                 sim_meshes + sorted(pose_dir.glob("lace_*.obj")))
    exp = extra.get("export") or {}
    args = [sys.executable, str(HERE / "export_print.py"), str(pose_dir)]
    for k, flag in [("wall_mm", "--wall-mm"), ("lace_wall_mm", "--lace-wall-mm"), ("fill_cm", "--fill-cm"),
                    ("height_mm", "--height-mm"), ("mode", "--mode")]:
        if k in exp:
            args += [flag, str(exp[k])]
    subprocess.run(args, cwd=HERE, env=env, check=True)
    exported = json.loads((pose_dir / "export_report.json").read_text(encoding="utf-8"))
    stl = Path(exported["stl"])
    run_design_mod.render_layers(pose_dir / "print.png", stl, [])
    lines.append(f"[出件] {stl}")
    if not a.no_qc:
        opts = ["--ref", *a.ref] if a.ref else ["--no-vision"]
        subprocess.run([sys.executable, str(HERE / "qc.py"), str(pose_dir), *opts], cwd=HERE, env=env, check=True)
        q = json.loads((pose_dir / "qc_report.json").read_text(encoding="utf-8"))
        lines.append(f"[质检] 得分 {q['score']}，{'通过' if q['passed'] else '不通过'}：{q['issues'] or '无'}")
    (pose_dir / "summary.txt").write_text("\n".join(lines), encoding="utf-8")
    print("\n".join(lines[-3:]))
    print(f"[姿势] 结果目录 {pose_dir}")
    # 自动降幅度只看姿势相关问题（穿模、服装穿进素体）；薄壁等与姿势无关，降幅度也解决不了
    if a.no_qc:
        return pose_dir, False, False
    pose_bad = any(("穿模" in i) or ("穿进素体" in i) for i in q["issues"])
    return pose_dir, q["passed"], pose_bad


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--layer-job":
        sys.exit(layer_job(sys.argv[2]))
    sys.exit(main())
