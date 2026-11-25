# -*- coding: utf-8 -*-
"""只重算某一层，比较几组解算参数（内层直接复用已有结果）。

用法（.venv 的 python）：
  python tools/layer_sweep.py <run_dir> <层名> 名字:键=值,键=值 [名字:...] [--parallel 3] [--every 100]
键是 sim.config 下的路径：sim_substeps=20、material.fabric_thickness=0.15、
options.enable_particle_particle_collisions=true；参数文件里没有的键前面加 +（+selfcol_best_from=1200）。
名字后不写改动（如 base:）= 原参数重跑，用来看随机波动。
--every N：解算中每 N 帧记录一次自相交计数（GarmentCode 本地补丁 GC_SELFCOL_EVERY）。

输出 output/sweep_<层>_<时间>/<名字>/，每个都是完整的 run_dir（内层复制过来），可以直接接 pose_transition.py。
结束时打印每组的穿模、自碰撞（含腰口抽褶带的数量）、用时、自碰撞随帧数的变化。
"""
import copy
import json
import os
import shutil
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
os.environ.setdefault("PYTHONUTF8", "1")


def parse_value(s):
    v = yaml.safe_load(s)
    return v


def apply_overrides(props, spec):
    cfg = props["sim"]["config"]
    for kv in [x for x in spec.split(",") if x.strip()]:
        k, v = kv.split("=", 1)
        k = k.strip()
        add = k.startswith("+")          # +键=值：新增参数文件里还没有的键（防止拼错的键被悄悄加进去）
        node = cfg
        path = k.lstrip("+").split(".")
        for p in path[:-1]:
            node = node[p]
        if path[-1] not in node and not add:
            raise KeyError(f"sim.config 下没有 {k}（新增键请写 +{k}）")
        node[path[-1]] = parse_value(v)
    return props


def layer_jobs(run_dir):
    jobs = {}
    for p in run_dir.glob("job_*_*.json"):
        idx = p.stem.split("_")[1]
        if idx.isdigit():
            jobs[int(idx)] = json.loads(p.read_text(encoding="utf-8"))
    return [jobs[k] for k in sorted(jobs)]


def prepare_variant(src, vdir, jobs, k, props):
    """vdir 成为一个完整 run_dir：内层（< k）的版片/解算结果/job/result 复制过来，第 k 层待算。"""
    vdir.mkdir(parents=True)
    shutil.copy(src / "design_override.yaml", vdir / "design_override.yaml")
    prev = []
    for j in jobs[:k]:
        n = j["layer_name"]
        shutil.copytree(src / n, vdir / n)
        shutil.copytree(src / f"{n}_sim", vdir / f"{n}_sim")
        res = json.loads((src / f"result_{j['layer_idx']}_{n}.json").read_text(encoding="utf-8"))
        res = {kk: (str(vdir / Path(vv).relative_to(src)) if kk in ("sim_mesh", "pattern_dir") else vv)
               for kk, vv in res.items()}
        jj = dict(j, run_dir=str(vdir), prev_layers=list(prev))
        (vdir / f"job_{j['layer_idx']}_{n}.json").write_text(json.dumps(jj, ensure_ascii=False, indent=1), encoding="utf-8")
        (vdir / f"result_{j['layer_idx']}_{n}.json").write_text(json.dumps(res, ensure_ascii=False), encoding="utf-8")
        prev.append(res["sim_mesh"])
    sp = vdir / "sim_props_variant.yaml"
    yaml.safe_dump(props, open(sp, "w", encoding="utf-8"), sort_keys=False, allow_unicode=True)
    job = dict(jobs[k], run_dir=str(vdir), prev_layers=prev, sim_props=str(sp))
    return job


def selfcol_series(log_path):
    out = []
    if log_path.exists():
        for ln in log_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            if ln.startswith("[selfcol]"):
                _, _, f, c = ln.split()
                out.append((int(f), int(c)))
    return out


def main():
    argv = sys.argv[1:]
    opts = {"--parallel": 3, "--every": 0, "--stagger": 30}
    for o in list(opts):
        if o in argv:
            i = argv.index(o)
            opts[o] = int(argv[i + 1])
            del argv[i:i + 2]
    run_dir, layer, specs = Path(argv[0]).resolve(), argv[1], argv[2:]
    jobs = layer_jobs(run_dir)
    k = [j["layer_name"] for j in jobs].index(layer)
    base_props = yaml.safe_load(open(jobs[k]["sim_props"], encoding="utf-8"))
    root = run_dir.parent / f"sweep_{layer}_{datetime.now():%y%m%d-%H%M%S}"
    root.mkdir()
    if opts["--every"]:
        os.environ["GC_SELFCOL_EVERY"] = str(opts["--every"])

    import run_design  # noqa: E402  （会切换工作目录到 GarmentCode 根目录，下面全用绝对路径）
    from self_collision_map import analyze

    variants = []
    for s in specs:
        name, _, spec = s.partition(":")
        props = apply_overrides(copy.deepcopy(base_props), spec)
        job = prepare_variant(run_dir, root / name, jobs, k, props)
        variants.append((name, spec, job))
    print(f"[扫参] {len(variants)} 组，输出 {root}")

    lock = threading.Lock()
    start_slots = []

    def run(v):
        name, spec, job = v
        with lock:                      # 错开启动：各组写同一个派生碰撞体文件（内容相同），避免读写冲突
            if start_slots:
                wait = start_slots[-1] + opts["--stagger"] - time.time()
                if wait > 0:
                    time.sleep(wait)
            start_slots.append(time.time())
        t0 = time.time()
        try:
            res = run_design.run_layer_isolated(job)
        except Exception as e:  # noqa: BLE001
            return name, spec, {"error": str(e)}, time.time() - t0
        return name, spec, res, time.time() - t0

    with ThreadPoolExecutor(opts["--parallel"]) as ex:
        results = list(ex.map(run, variants))

    rows = []
    for name, spec, res, dt in results:
        vdir = root / name
        if "error" in res:
            rows.append(f"{name:12s} 失败：{res['error']}")
            continue
        st = yaml.safe_load(open(vdir / f"{layer}_sim" / "sim_props.yaml", encoding="utf-8"))["sim"]["stats"]
        r = analyze(res["sim_mesh"])
        waist = 0
        if r["count"]:
            meas_y = r["mid"][:, 1]
            waist = int(((meas_y > 100) & (meas_y < 112)).sum())
        log_p = vdir / f"log_{k}_{layer}.txt"
        ser = selfcol_series(log_p)
        late = [c for f, c in ser if f >= 1000]          # 后半段：碰撞体动画早已结束，只剩抖动
        late_s = f"后半段均值 {sum(late) / len(late):5.1f} 最大 {max(late):4d}  " if late else ""
        best_ln = [ln.strip() for ln in log_p.read_text(encoding="utf-8", errors="ignore").splitlines()
                   if ln.startswith("[selfcol-best]")] if log_p.exists() else []
        ser_s = " ".join(f"{f}:{c}" for f, c in ser[:: max(1, len(ser) // 12)]) if ser else ""
        rows.append(f"{name:12s} 自碰撞 {st['self_collisions'][layer]:4d}（腰口带 {waist:4d}） {late_s}"
                    f"穿模 {st['body_collisions'][layer]:3d}  帧 {st['fin_frame'][layer]}  "
                    f"解算 {st['sim_time'][layer]:.0f}s  [{spec or '原参数'}]"
                    + (f"\n             {best_ln[-1]}" if best_ln else "")
                    + (f"\n             {ser_s}" if ser_s else ""))
        (vdir / "sweep_result.json").write_text(json.dumps(
            {"spec": spec, "stats": st, "waist_band": waist, "series": ser}, ensure_ascii=False, default=str),
            encoding="utf-8")
    text = "\n".join(rows)
    (root / "sweep_summary.txt").write_text(text, encoding="utf-8")
    print(text)
    print(f"[扫参] 结果 {root}")


if __name__ == "__main__":
    main()
