# -*- coding: utf-8 -*-
"""质检闭环：生成 → 质检 → 按建议改参数 → 重跑（有上限）→ 输出得分最高的版本。

修改规则（qc.py 给出的 fixes）：
  export.*                 只影响出件 → 在同一次解算结果上重新出件（约 1 分钟）
  lolita.* / design_hint.* 影响解算 → 改设计文件后整体重跑
design_hint（视觉比对立绘时给出，-1/0/1）映射到版型参数：
  skirt_longer   各层 skirt.length / levels-skirt.length ±0.05
  skirt_fuller   skirt.ruffle ±0.3，撑裙 fullness ±0.05
  sleeve_puffier sleeve.end_width ±0.2、connect_ruffle ±0.2
  more_tiers     levels-skirt.num_levels ±1
用法：python qc_loop.py designs/lolita_v2.yaml --body maya_female [--ref 立绘*.png] [--max-rounds 3]
"""
import argparse
import copy
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
PY = sys.executable
OUT = HERE.parent / "output"

DEFAULTS = {"lolita.inflate_arms_cm": 1.5, "lolita.petticoat.margin_cm": 1.5,
            "export.wall_mm": 1.0, "export.lace_wall_mm": 0.8}
HINTS = {
    "skirt_longer": [("skirt", "length", 0.05), ("levels-skirt", "length", 0.05)],
    "skirt_fuller": [("skirt", "ruffle", 0.3), ("@petticoat", "fullness", 0.05)],
    "sleeve_puffier": [("sleeve", "end_width", 0.2), ("sleeve", "connect_ruffle", 0.2)],
    "more_tiers": [("levels-skirt", "num_levels", 1)],
}


def _get(d, path, default=None):
    for k in path.split("."):
        if not isinstance(d, dict) or k not in d:
            return default
        d = d[k]
    return d


def _set(d, path, val):
    ks = path.split(".")
    for k in ks[:-1]:
        if not isinstance(d.get(k), dict):
            d[k] = {}
        d = d[k]
    d[ks[-1]] = val


TEMPLATE_HINTS = {   # 提示 → (模板参数, 有序选项)
    "skirt_longer": ("skirt_length", ["mini", "above_knee", "knee", "below_knee"]),
    "skirt_fuller": ("skirt_volume", ["flat", "a_line", "bell", "cupcake"]),
    "underskirt_longer": ("underskirt", ["none", "short", "long"]),
    "more_tiers": ("outer_tiers", [0, 1, 2]),
    "more_under_tiers": ("underskirt_tiers", [0, 1, 2, 3]),
}


def apply_template_hints(raw, hints):
    """模板生成的设计：提示直接挪模板参数一档，再用模板重新生成设计；保留闭环做过的出件/解算调整。"""
    sys.path.insert(0, str(HERE))
    from lolita import template
    tp = dict(raw["template_params"])
    notes = []
    for h, v in hints.items():
        if h not in TEMPLATE_HINTS:
            continue
        key, order = TEMPLATE_HINTS[h]
        i = order.index(tp[key]) if tp[key] in order else 0
        j = min(max(i + int(v), 0), len(order) - 1)
        if j != i:
            notes.append(f"模板 {key}: {tp[key]} → {order[j]}")
            tp[key] = order[j]
    new = template.to_design(tp)
    old_l = raw.get("lolita", {})
    for k in ("export", "inflate_arms_cm"):
        if k in old_l:
            new["lolita"][k] = copy.deepcopy(old_l[k])
    if "petticoat" in new["lolita"] and "margin_cm" in (old_l.get("petticoat") or {}):
        new["lolita"]["petticoat"]["margin_cm"] = old_l["petticoat"]["margin_cm"]
    if "template_meta" in raw:
        new["template_meta"] = raw["template_meta"]
    return new, notes


def apply_fixes(raw, fixes):
    """返回 (新设计 dict, 是否需要重新解算, 变更说明列表)"""
    hints = {k.split(".", 1)[1]: v for k, v in fixes.items() if k.startswith("design_hint.")}
    if hints and raw.get("template_params"):
        raw, notes0 = apply_template_hints(raw, hints)
        fixes = {k: v for k, v in fixes.items() if not k.startswith("design_hint.")}
        new, resim, notes = apply_fixes(raw, fixes)
        return new, True, notes0 + notes
    new = copy.deepcopy(raw)
    resim, notes = False, []
    lol = new.setdefault("lolita", {})
    for key, delta in fixes.items():
        if key.startswith("export.") or key.startswith("lolita."):
            path = key if key.startswith("lolita.") else "lolita." + key
            cur = _get(new, path, DEFAULTS.get(key, 0.0))
            val = round(float(cur) + float(str(delta)), 3)
            _set(new, path, val)
            notes.append(f"{path}: {cur} → {val}")
            if not key.startswith("export."):
                resim = True
        elif key.startswith("design_hint."):
            hint = key.split(".", 1)[1]
            for sec, param, step in HINTS.get(hint, []):
                targets = []
                if sec == "@petticoat":
                    if lol.get("petticoat") is not None:
                        targets = [lol["petticoat"]]
                        sec_dict_key = None
                    for t in targets:
                        cur = t.get(param, 0.8)
                        t[param] = round(cur + step * delta, 3)
                        notes.append(f"petticoat.{param}: {cur} → {t[param]}")
                    continue
                designs = [new.setdefault("design", {})] + [l.setdefault("design", {}) for l in lol.get("layers", [])]
                for dsg in designs:
                    if sec in dsg and param in (dsg[sec] or {}):
                        cur = dsg[sec][param]
                        dsg[sec][param] = round(cur + step * delta, 3) if isinstance(cur, float) else cur + int(step * delta)
                        notes.append(f"{sec}.{param}: {cur} → {dsg[sec][param]}")
            resim = True
    return new, resim, notes


def run(cmd, log):
    with open(log, "a", encoding="utf-8") as f:
        r = subprocess.run(cmd, stdout=f, stderr=subprocess.STDOUT, cwd=HERE,
                           env={**__import__("os").environ, "PYTHONIOENCODING": "utf-8"})
    return r.returncode


def prepare_reexport(previous, target, design):
    """Reuse read-only simulation inputs in a new directory. Each round owns every export."""
    def link_or_copy(src, dst):
        try:
            os.link(src, dst)
        except OSError:
            shutil.copy2(src, dst)

    shutil.copytree(previous, target, copy_function=link_or_copy,
                    ignore=shutil.ignore_patterns("*.stl", "parts_detail", "export_report.json",
                                                  "print*.png", "qc_*", "pose_*", "design_override.yaml"))
    shutil.copyfile(design, target / "design_override.yaml")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("design")
    ap.add_argument("--body", required=True)
    ap.add_argument("--ref", nargs="*", default=[])
    ap.add_argument("--max-rounds", type=int, default=3)
    ap.add_argument("--no-vision", action="store_true")
    ap.add_argument("--loop-dir", type=Path, help="写入指定的新闭环目录")
    a = ap.parse_args()

    design_path = Path(a.design)
    if not design_path.is_absolute():
        design_path = HERE / design_path
    raw = yaml.safe_load(design_path.read_text(encoding="utf-8"))
    raw.setdefault("lolita", {}).setdefault("export", {})
    loop_dir = a.loop_dir.resolve() if a.loop_dir else OUT / f"qcloop_{design_path.stem}_{a.body}_{__import__('datetime').datetime.now():%y%m%d-%H%M%S%f}"
    loop_dir.mkdir(parents=True)
    log = loop_dir / "loop_log.txt"
    history, run_dir, need_sim = [], None, True

    for rnd in range(1, a.max_rounds + 1):
        dfile = loop_dir / f"round{rnd}_{design_path.stem}.yaml"
        dfile.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8")
        previous_dir = run_dir
        run_dir = loop_dir / f"round{rnd}"
        if need_sim:
            print(f"[闭环] 第 {rnd} 轮：生成 + 解算 + 出件 …", flush=True)
            if run([PY, "run_design.py", str(dfile), "--body", a.body, "--run-dir", str(run_dir)], log) != 0:
                print(f"[闭环] 第 {rnd} 轮生成失败，见 {log}")
                return 1
        else:
            print(f"[闭环] 第 {rnd} 轮：仅重新出件 …", flush=True)
            prepare_reexport(previous_dir, run_dir, dfile)
            exp = raw["lolita"].get("export") or {}
            args = [PY, "export_print.py", str(run_dir)]
            for k, flag in [("wall_mm", "--wall-mm"), ("lace_wall_mm", "--lace-wall-mm"), ("fill_cm", "--fill-cm"),
                            ("height_mm", "--height-mm"), ("mode", "--mode")]:
                if k in exp:
                    args += [flag, str(exp[k])]
            if run(args, log) != 0:
                print(f"[闭环] 第 {rnd} 轮出件失败，见 {log}")
                return 1
        qargs = [PY, "qc.py", str(run_dir)] + (["--ref"] + a.ref if a.ref else []) + (["--no-vision"] if a.no_vision else [])
        if run(qargs, log) != 0:
            print(f"[闭环] 第 {rnd} 轮质检执行失败，见 {log}")
            return 1
        rep = json.loads((run_dir / "qc_report.json").read_text(encoding="utf-8"))
        exported = json.loads((run_dir / "export_report.json").read_text(encoding="utf-8"))
        stl = Path(exported["stl"])
        history.append(dict(round=rnd, run_dir=str(run_dir), stl=str(stl), score=rep["score"],
                            passed=rep["passed"], issues=rep["issues"], fixes=rep["fixes"]))
        print(f"[闭环] 第 {rnd} 轮得分 {rep['score']}，{'通过' if rep['passed'] else '不通过'}：{rep['issues'] or '无问题'}")
        if rep["passed"] or not rep["fixes"]:
            break
        if len(history) >= 2 and rep["score"] <= history[-2]["score"]:
            print("[闭环] 上一轮修改没有提高得分，停止（问题可能不在可自动调整的参数上）")
            break
        raw, need_sim, notes = apply_fixes(raw, rep["fixes"])
        history[-1]["changes"] = notes
        if not notes:
            print("[闭环] 建议的修改已到参数边界，没有可改的了，停止")
            break
        print(f"[闭环] 修改：{'；'.join(notes)}（{'重新解算' if need_sim else '仅重新出件'}）")

    if history:
        best = max(history, key=lambda h: (h["passed"], h["score"]))
        final = loop_dir / f"BEST_{Path(best['stl']).name}"
        shutil.copy(best["stl"], final)
        (loop_dir / "qc_loop_summary.json").write_text(json.dumps(dict(best=best, history=history),
                                                                 ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"[闭环] 最优：第 {best['round']} 轮，得分 {best['score']} → {final}")
        return 0 if best["passed"] else 2
    return 1


if __name__ == "__main__":
    sys.exit(main())
