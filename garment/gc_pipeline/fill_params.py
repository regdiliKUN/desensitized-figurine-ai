# -*- coding: utf-8 -*-
"""阶段 2：立绘多视图 → 洛丽塔模板参数 → 设计文件（可直接交给 qc_loop.py）。

做法（实测出来的）：
  - 一次问 12 道题，7B 视觉模型会“套模板”，不同立绘答案几乎一样；拆成 4 组针对性小问题后，
    7B 和 27B 都能答对（如“下摆下面是衬裙还是灯笼裤”“外裙几层荷叶”“长袖短袖”）。
  - 默认模型 qwen3.8:27b（本地 Ollama，原生多模态），不可用时退回 qwen2.5vl:7b。
  - 多视图按视图加权投票：袖型/领口/腰带主要看正面，长度/蓬度看侧面；侧/背面看不清袖子时不能把
    正面的“泡泡袖”投成“无袖”（实测发生过）。“有没有花边”平票时取“有”。
视图类型：文件名含 left/right/side → 侧面，含 back → 背面，否则第一张为正面、其余按侧面算。

用法：
  python fill_params.py 正面.png 侧面.png 背面.png --name chara01
  python fill_params.py ... --name chara01 --run --body maya_female   # 填参后直接跑闭环（立绘也传给质检比对）
"""
import argparse
import base64
import json
import subprocess
import sys
import urllib.request
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from lolita import template  # noqa: E402

OLLAMA = "http://127.0.0.1:11434"
MODELS = ["qwen3.8:27b", "qwen2.5vl:7b"]

INTRO = ("You are a costume pattern maker looking at a character illustration (one view of the character). "
         "Describe ONLY the clothing. Ignore hair, face, headwear, shoes, socks, bows and other accessories. ")
GROUPS = {
    "skirt": (["skirt_length", "skirt_volume", "outer_tiers"],
              "Look at the OUTER skirt of the dress. "
              "skirt_length: where its hem ends relative to the knee: mini (high thigh), above_knee, knee, below_knee. "
              "skirt_volume: flat (hangs straight), a_line (slight flare), bell (round dome held out by a petticoat), "
              "cupcake (very wide dome). "
              "outer_tiers: how many separate horizontal ruffle tiers the OUTER skirt itself is made of "
              "(0 = one piece, 1 = one extra ruffle tier sewn at the bottom, 2 = two tiers). "
              'Answer JSON {"skirt_length": ..., "skirt_volume": ..., "outer_tiers": 0|1|2}'),
    "under": (["underskirt", "underskirt_tiers"],
              "Look BELOW the hem of the outer skirt. Is a second, separate skirt layer (petticoat / underskirt, "
              "usually frilly and a different colour) visible there? Bloomers/shorts or bare legs do NOT count. "
              "underskirt: none, short (a narrow band of a few cm), long (a wide clearly visible band). "
              "underskirt_tiers: number of ruffle tiers visible on that underskirt (0 if none). "
              'Answer JSON {"underskirt": "none|short|long", "underskirt_tiers": 0|1|2|3}'),
    "upper": (["sleeve", "neckline", "waistband"],
              "Look at the bodice and sleeves. "
              "sleeve: sleeveless, short_puff (short and puffy/gathered), short_straight, long_straight, "
              "long_puff (long, puffy at the shoulder or wrist). "
              "neckline: round, square, v (a high collar counts as round). "
              "waistband: true if a distinct waistband or belt is visible at the waist. "
              'Answer JSON {"sleeve": ..., "neckline": ..., "waistband": true|false}'),
    "lace": (["lace_outer_hem", "lace_under_hem", "lace_sleeve", "lace_width"],
             "Look for lace or frilly trim. "
             "lace_outer_hem: trim along the outer skirt hem. lace_under_hem: trim along the underskirt hem "
             "(false if there is no underskirt). lace_sleeve: trim at the sleeve ends or wrist cuffs. "
             "lace_width: small, medium or large. "
             'Answer JSON {"lace_outer_hem": true|false, "lace_under_hem": true|false, '
             '"lace_sleeve": true|false, "lace_width": "small|medium|large"}'),
}
# 视图权重：(组 → 权重)
VIEW_W = {"front": {"skirt": 1.5, "under": 1.5, "upper": 3, "lace": 2},
          "side": {"skirt": 2, "under": 1, "upper": 0.5, "lace": 1},
          "back": {"skirt": 1, "under": 1, "upper": 0.3, "lace": 1}}


def view_kind(path, idx):
    n = Path(path).name.lower()
    if "back" in n or "背" in n:
        return "back"
    if any(k in n for k in ("left", "right", "side", "侧")):
        return "side"
    return "front" if idx == 0 else "side"


_model = None


def _gen(prompt, image):
    global _model
    b64 = base64.b64encode(Path(image).read_bytes()).decode()
    for m in ([_model] if _model else MODELS):
        payload = {"model": m, "prompt": prompt, "stream": False, "format": "json", "images": [b64], "keep_alive": "30s",
                   "think": False, "options": {"temperature": 0}}
        try:
            req = urllib.request.Request(f"{OLLAMA}/api/generate", data=json.dumps(payload).encode("utf-8"),
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=900) as r:
                txt = json.loads(r.read().decode("utf-8"))["response"]
            _model = m
            return json.loads(txt)
        except Exception:  # noqa: BLE001
            continue
    return {}


def ask(image):
    ans = {}
    for g, (keys, q) in GROUPS.items():
        r = _gen(INTRO + q, image)
        ans.update({k: r[k] for k in keys if k in r})
    if not ans:
        raise ValueError(f"视觉模型没有返回可用的服装参数：{image}")
    return ans


def vote(answers, kinds):
    """按视图加权投票。返回 (params, 每项胜出票占比)"""
    group_of = {k: g for g, (keys, _) in GROUPS.items() for k in keys}
    params, conf = {}, {}
    norm = [template.normalize(a)[0] for a in answers]
    for k in template.SCHEMA:
        tally = {}
        for n, raw, kind in zip(norm, answers, kinds):
            if k not in raw:          # 该视图没回答这一项
                continue
            w = VIEW_W[kind][group_of[k]]
            key = json.dumps(n[k])
            tally[key] = tally.get(key, 0) + w
        if not tally:
            params[k] = template.SCHEMA[k][1]
            conf[k] = 0.0
            continue
        best = max(tally.items(), key=lambda kv: (kv[1], kv[0] == "true"))   # 平票偏向“有”
        params[k] = json.loads(best[0])
        conf[k] = round(best[1] / sum(tally.values()), 2)
    return template.normalize(params)[0], conf


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("images", nargs="+")
    ap.add_argument("--name", required=True)
    ap.add_argument("--run", action="store_true", help="填参后直接跑 qc_loop")
    ap.add_argument("--body", default="maya_female")
    a = ap.parse_args()

    kinds = [view_kind(p, i) for i, p in enumerate(a.images)]
    answers = []
    for img, kind in zip(a.images, kinds):
        ans = ask(img)
        answers.append(ans)
        print(f"[填参] {Path(img).name}（{kind}，{_model}）: {json.dumps(template.normalize(ans)[0], ensure_ascii=False)}")
    params, conf = vote(answers, kinds)
    low = [k for k, c in conf.items() if c < 0.6 and len(answers) > 1]
    print(f"[填参] 加权投票：{json.dumps(params, ensure_ascii=False)}")
    if low:
        print(f"[填参] 低置信度（各视图分歧大，建议人工看一眼）：{low}")

    d = template.to_design(params)
    d["template_meta"] = {"art_params": params, "images": [str(Path(i).resolve()) for i in a.images], "views": kinds, "model": _model,
                          "per_view": answers, "confidence": conf, "low_confidence": low}
    out = HERE / "designs" / f"auto_{a.name}.yaml"
    yaml.safe_dump(d, open(out, "w", encoding="utf-8"), allow_unicode=True, sort_keys=False)
    print(f"[填参] 设计文件 {out}")
    if a.run:
        cmd = [sys.executable, str(HERE / "qc_loop.py"), str(out), "--body", a.body, "--ref"] + \
              [str(Path(i).resolve()) for i in a.images]
        sys.exit(subprocess.call(cmd, cwd=HERE))


if __name__ == "__main__":
    sys.exit(main())
