# -*- coding: utf-8 -*-
"""服装解算统一入口（手办 AI 流水线通过 `python fig.py garment ...` 调用本脚本）。

素体（.obj / .mb / 已安装素体名）+ 角色立绘多视图 → 填参 → 质检闭环 →（可选）姿势过渡 → 交付 STL

用法：
  python garment_cli.py --body D:/xx/素体.mb --art 正面.png 侧面_left.png 背面_back.png
                        [--pose stand_hands_front] [--model-height 195] [--out-dir I:/AI/最终成品] [--name 角色名]
最后一行输出 `[GARMENT_RESULT] {json}`，供控制台/流水线解析。
"""
import argparse
import json
import re
import shutil
import subprocess
import sys
import time
import uuid
from delivery import publish
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
PY = sys.executable
BODIES = HERE.parent / "third_party" / "GarmentCode" / "assets" / "bodies"
OUT = HERE.parent / "output"
MAYAPY = r"D:\media work\Maya2026\Maya2026\bin\mayapy.exe"
OLLAMA = "http://127.0.0.1:11434"


def step(msg):
    print(f"\n[服装] {msg}", flush=True)


def run(args, **kw):
    env = {**__import__("os").environ, "PYTHONIOENCODING": "utf-8"}
    p = subprocess.Popen([str(a) for a in args], cwd=HERE, env=env, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
    keep = []
    for line in p.stdout:
        line = line.rstrip()
        # 只转发有意义的行（GarmentCode/Warp 的进度条和模块加载日志太多）
        if re.match(r"^\[(填参|闭环|姿势|姿势过渡|出件|质检|花边|重试|撑裙|制版修正|版片|解算|合并|渲染)", line) \
                or "Traceback" in line or "Error" in line:
            print("   " + line, flush=True)
        keep.append(line)
    code = p.wait()
    return code, keep


def ensure_ollama():
    import urllib.request
    try:
        urllib.request.urlopen(f"{OLLAMA}/api/tags", timeout=3).read()
        return True
    except Exception:  # noqa: BLE001
        exe = Path.home() / "AppData" / "Local" / "Programs" / "Ollama" / "ollama.exe"
        if exe.exists():
            subprocess.Popen([str(exe), "serve"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            for _ in range(20):
                time.sleep(1)
                try:
                    urllib.request.urlopen(f"{OLLAMA}/api/tags", timeout=2).read()
                    return True
                except Exception:  # noqa: BLE001
                    pass
    return False


def prepare_body(body, name):
    """返回 (已安装的素体名, Maya 文件或 None)。"""
    p = Path(body)
    if not p.suffix and (BODIES / f"{body}.obj").exists():
        mb = HERE / "test_bodies" / "raw" / f"{body}.mb"
        return body, (mb if mb.exists() else None)
    if not p.exists():
        raise FileNotFoundError(f"素体不存在：{body}")
    raw = HERE / "test_bodies" / "raw"
    raw.mkdir(parents=True, exist_ok=True)
    mb = None
    if p.suffix.lower() in (".mb", ".ma"):
        mb = raw / f"{name}{p.suffix.lower()}"          # Maya 不认中文路径，复制到英文路径
        shutil.copy(p, mb)
        obj = raw / f"{name}.obj"
        obj.unlink(missing_ok=True)
        subprocess.run([MAYAPY, str(HERE / "tools" / "maya_export_obj.py"), str(mb), str(obj)], capture_output=True)
        if not obj.exists():
            raise RuntimeError("Maya 导出 OBJ 失败")
    elif p.suffix.lower() == ".obj":
        obj = p
    else:
        raise ValueError("素体只支持 .obj / .mb / .ma（MD 的 .avt、ZBrush 的 .ztl 请先导出 OBJ）")
    code, _ = run([PY, "body_measure.py", "measure", obj, "--name", name])
    if code != 0:
        raise RuntimeError("素体测量失败（需要 A-pose、双臂离开躯干、双腿分开）")
    return name, mb


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--body", required=True, help="素体 .obj/.mb，或已安装素体名（如 maya_female）")
    ap.add_argument("--art", nargs="+", required=True, help="角色立绘多视图（第一张为正面；文件名含 left/right/back 表示方位）")
    ap.add_argument("--name", default="", help="角色名（用于文件命名）")
    ap.add_argument("--pose", default="", help="poses/ 下的姿势名或 JSON 路径；不写则保持 A-pose")
    ap.add_argument("--model-height", type=float, default=0, help="成品高度 mm；0 = 恢复素体原始尺寸")
    ap.add_argument("--out-dir", default="", help="交付目录（手办流水线的最终成品目录）")
    ap.add_argument("--max-rounds", type=int, default=3)
    a = ap.parse_args()

    t0 = time.time()
    name = re.sub(r"[^\w\-]", "_", a.name or Path(a.art[0]).stem)[:40]
    tag = f"{name}_{datetime.now():%m%d%H%M}_{uuid.uuid4().hex[:10]}"
    result = {"ok": False, "name": name}
    try:
        step("1/5 准备素体")
        body, mb = prepare_body(a.body, f"body_{tag}" if Path(a.body).suffix else a.body)
        print(f"   素体：{body}", flush=True)

        step("2/5 立绘填参（本地视觉模型）")
        if not ensure_ollama():
            raise RuntimeError("Ollama 未运行且无法自动启动")
        code, _ = run([PY, "fill_params.py", *a.art, "--name", tag])
        design = HERE / "designs" / f"auto_{tag}.yaml"
        if code != 0 or not design.exists():
            raise RuntimeError("填参失败")
        import yaml
        d = yaml.safe_load(design.read_text(encoding="utf-8"))
        if a.model_height:
            d["lolita"].setdefault("export", {})["height_mm"] = a.model_height
            design.write_text(yaml.safe_dump(d, allow_unicode=True, sort_keys=False), encoding="utf-8")
        result["template_params"] = d["template_params"]
        result["low_confidence"] = d.get("template_meta", {}).get("low_confidence", [])

        step("3/5 生成 + 解算 + 出件 + 质检闭环")
        loop_dir = OUT / f"qcloop_{tag}"
        code, out = run([PY, "qc_loop.py", design, "--body", body, "--max-rounds", a.max_rounds, "--loop-dir", loop_dir,
                         "--ref", *[str(Path(x).resolve()) for x in a.art]])
        if code not in (0, 2):
            raise RuntimeError("闭环失败")
        summ = json.loads((loop_dir / "qc_loop_summary.json").read_text(encoding="utf-8"))
        best = summ["best"]
        final_dir = Path(best["run_dir"])
        result.update(score=best["score"], passed=best["passed"], issues=best["issues"])

        if a.pose:
            step("4/5 姿势过渡")
            pose = Path(a.pose)
            if not pose.exists():
                pose = HERE / "poses" / (a.pose if a.pose.endswith(".json") else a.pose + ".json")
            if not mb:
                raise RuntimeError("姿势过渡需要带骨骼绑定的 Maya 素体（.mb）")
            receipt = loop_dir / "pose_result.json"
            code, out = run([PY, "pose_transition.py", final_dir, pose, "--maya-file", mb, "--auto-amp",
                             "--result-file", receipt, "--ref", *a.art])
            if code not in (0, 2):
                raise RuntimeError("姿势过渡失败")
            final_dir = Path(json.loads(receipt.read_text(encoding="utf-8"))["run_dir"])
            q = json.loads((final_dir / "qc_report.json").read_text(encoding="utf-8"))
            result.update(score=q["score"], passed=q["passed"], issues=q["issues"], pose=pose.stem)
        else:
            step("4/5 姿势过渡（未指定，保持 A-pose）")

        step("5/5 交付")
        result["work_dir"] = str(final_dir)
        out_stl, result["parts"] = publish(final_dir, a.out_dir or final_dir, tag)
        result.update(ok=True, stl=str(out_stl), work_dir=str(final_dir), minutes=round((time.time() - t0) / 60, 1))
        print(f"\n[✓] 成品：{out_stl}\n    得分 {result['score']}，{'质检通过' if result['passed'] else '质检未完全通过：' + '；'.join(result['issues'])}"
              f"，用时 {result['minutes']} 分钟", flush=True)
    except Exception as e:  # noqa: BLE001
        result["error"] = str(e)
        print(f"\n[✗] {e}", flush=True)
    print("[GARMENT_RESULT] " + json.dumps(result, ensure_ascii=False), flush=True)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
