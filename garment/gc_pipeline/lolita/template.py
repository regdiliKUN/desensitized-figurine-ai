# -*- coding: utf-8 -*-
"""洛丽塔窄参数模板：少量离散选项 ↔ GarmentCode 多层设计文件。

视觉模型只需在这些选项里做选择（7B 级模型直接回连续参数不可靠），
确定性规则把选项换算成 run_design.py 用的设计 dict（含 lolita.layers / petticoat / lace / export）。
"""
import copy

# 选项定义：名称 → (候选值列表, 默认值, 给视觉模型的说明)
SCHEMA = {
    "skirt_length": (["mini", "above_knee", "knee", "below_knee"], "above_knee",
                     "length of the OUTER skirt hem relative to the knee"),
    "skirt_volume": (["flat", "a_line", "bell", "cupcake"], "bell",
                     "how much the skirt puffs out: flat=hangs straight, a_line=slight flare, "
                     "bell=round dome (petticoat), cupcake=very wide dome"),
    "underskirt": (["none", "short", "long"], "short",
                   "a second, different-looking skirt layer showing BELOW the outer skirt hem: "
                   "none, short (a few cm visible), long (clearly visible band)"),
    "underskirt_tiers": ([0, 1, 2, 3], 2, "number of ruffle tiers on the underskirt (0 if no underskirt)"),
    "outer_tiers": ([0, 1, 2], 0, "number of separate ruffle tiers on the OUTER skirt itself (0 = one piece)"),
    "sleeve": (["sleeveless", "short_puff", "short_straight", "long_straight", "long_puff"], "short_puff",
               "sleeve type"),
    "neckline": (["round", "square", "v"], "round", "neckline shape of the dress"),
    "lace_outer_hem": ([True, False], True, "lace or frill trim on the outer skirt hem"),
    "lace_under_hem": ([True, False], True, "lace or frill trim on the underskirt hem"),
    "lace_sleeve": ([True, False], True, "lace or frill trim on the sleeve ends"),
    "lace_width": (["small", "medium", "large"], "medium", "width of the lace trims"),
    "waistband": ([True, False], True, "a visible waistband / belt line at the waist"),
}

# 裙长（占腿长比例）。按 maya_female 动漫素体实测标定：原 mini=0.24 渲染出来已接近膝盖，整体缩短约 1/3
_LEN = {"mini": 0.16, "above_knee": 0.22, "knee": 0.30, "below_knee": 0.40}
_VOL = {  # 外层抽褶倍数, 撑裙 fullness（None = 不加撑裙）
    "flat": (1.4, None), "a_line": (2.2, 0.55), "bell": (3.3, 0.8), "cupcake": (4.2, 0.9)}
_UNDER_EXTRA = {"short": 0.04, "long": 0.08}   # 衬裙比外裙长多少（原 0.08/0.16 露出过多）
_LACE_W = {"small": (2.2, 1.4), "medium": (3.2, 2.0), "large": (4.5, 2.6)}   # 裙摆, 袖口 width_cm
_NECK = {"round": "CircleNeckHalf", "square": "SquareNeckHalf", "v": "VNeckHalf"}


def normalize(params):
    """把视觉模型的输出约束到合法选项；无法识别的用默认值。返回 (params, 被替换的键列表)。"""
    out, fixed = {}, []
    for k, (opts, default, _) in SCHEMA.items():
        v = params.get(k, default)
        if isinstance(v, str):
            v = v.strip().lower().replace(" ", "_").replace("-", "_")
            if isinstance(opts[0], bool):
                v = v in ("true", "yes", "1")
            elif isinstance(opts[0], int):
                v = int(v) if v.isdigit() else default
        if isinstance(opts[0], int) and not isinstance(opts[0], bool) and isinstance(v, (int, float)) \
                and not isinstance(v, bool):
            v = min(max(int(round(v)), opts[0]), opts[-1])
        if v not in opts:
            fixed.append(k)
            v = default
        out[k] = v
    # 一致性：没有衬裙就没有衬裙层数/花边
    if out["underskirt"] == "none":
        out["underskirt_tiers"] = 0
        out["lace_under_hem"] = False
    if out["sleeve"] == "sleeveless":
        out["lace_sleeve"] = False
    return out, fixed


def _sleeve(kind):
    base = {"sleeveless": False, "armhole_shape": "ArmholeCurve", "connecting_width": 0.3, "sleeve_angle": 10}
    if kind == "sleeveless":
        return {"sleeveless": True}
    if kind == "short_puff":
        return {**base, "length": 0.28, "end_width": 1.8, "connect_ruffle": 1.6,
                "cuff": {"type": "CuffBand", "cuff_len": 0.06, "top_ruffle": 1.8}}
    if kind == "short_straight":
        return {**base, "length": 0.28, "end_width": 1.1, "connect_ruffle": 1.0, "cuff": {"type": None}}
    if kind == "long_straight":
        return {**base, "length": 0.95, "end_width": 1.0, "connect_ruffle": 1.0, "cuff": {"type": None}}
    return {**base, "length": 0.95, "end_width": 1.6, "connect_ruffle": 1.5,                      # long_puff
            "cuff": {"type": "CuffBand", "cuff_len": 0.08, "top_ruffle": 1.6}}


def _skirt_block(length, ruffle, tiers):
    """单层裙：tiers=0 用 Skirt2（整片抽褶），否则 SkirtLevels。"""
    if tiers <= 0:
        return {"meta": {"bottom": "Skirt2"}, "skirt": {"ruffle": ruffle, "length": length}}
    return {"meta": {"bottom": "SkirtLevels"},
            "skirt": {"ruffle": ruffle, "length": length},
            "levels-skirt": {"base": "Skirt2", "level": "Skirt2", "num_levels": int(tiers), "level_ruffle": 1.5,
                             "length": length, "rise": 1, "base_length_frac": 0.55 if tiers == 1 else 0.5}}


def to_design(params):
    """窄参数 → run_design.py 的设计 dict。"""
    p, _ = normalize(params)
    L = _LEN[p["skirt_length"]]
    ruffle, fullness = _VOL[p["skirt_volume"]]
    neck = _NECK[p["neckline"]]
    design = {
        "meta": {"upper": "FittedShirt", "wb": "FittedWB" if p["waistband"] else None},
        "shirt": {"length": 1.0, "bust_ease": 3.0},     # 胸围放量 3cm：布料在胸点处撑开（零放量像紧身衣）；>3cm 时前片侧缝上方挤出 ~1cm 短边，网格缝合失败（实测）
        "collar": {"f_collar": neck, "b_collar": "CircleNeckHalf", "width": 0.1, "fc_depth": 0.5},
        "sleeve": _sleeve(p["sleeve"]),
        "waistband": {"waist": 1.0, "width": 0.25},
    }
    lol = {"export": {"mode": "parts", "wall_mm": 1.0, "lace_wall_mm": 0.6}}   # 分件、锐利边加厚、不减面；花边 0.6mm 求轻盈
    if fullness:
        lol["petticoat"] = {"fullness": fullness, "bell_power": 2.2}
    hem_w, sl_w = _LACE_W[p["lace_width"]]
    lace = []
    dress = _skirt_block(L, ruffle, p["outer_tiers"])
    if p["underskirt"] != "none":
        UL = round(L + _UNDER_EXTRA[p["underskirt"]], 3)
        under = _skirt_block(UL, max(1.4, round(ruffle * 0.87, 2)), p["underskirt_tiers"])
        under["meta"] = {**under["meta"], "upper": None, "wb": "FittedWB"}   # 内层必须有腰带，否则会掉
        # 外层布要多于内层，盖得住内层钟形
        dress["skirt"]["ruffle"] = round(max(ruffle, under["skirt"]["ruffle"] * 1.15), 2)
        lol["layers"] = [{"name": "under", "design": under}, {"name": "dress", "design": dress}]
        if p["lace_under_hem"]:
            lace.append({"layer": "under", "edge": "hem", "width_cm": hem_w + 0.8, "scallop_cm": 3.5})
        outer_name = "dress"
    else:
        design = _merge(design, dress)
        outer_name = None          # 单层：lace 的 layer 缺省即外层
    if p["lace_outer_hem"]:
        lace.append({**({"layer": outer_name} if outer_name else {}), "edge": "hem", "width_cm": hem_w,
                     "scallop_cm": 3.0})
    if p["lace_sleeve"]:
        lace.append({**({"layer": outer_name} if outer_name else {}), "edge": "sleeve", "width_cm": sl_w,
                     "scallop_cm": 2.0, "flare": 0.4})
    if lace:
        lol["lace"] = lace
    return {"design": design, "lolita": lol, "template_params": p}


def _merge(a, b):
    out = copy.deepcopy(a)
    for k, v in b.items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else copy.deepcopy(v)
    return out


def schema_prompt():
    lines = []
    for k, (opts, _, desc) in SCHEMA.items():
        lines.append(f'  "{k}": one of {opts}  // {desc}')
    return "{\n" + ",\n".join(lines) + "\n}"
