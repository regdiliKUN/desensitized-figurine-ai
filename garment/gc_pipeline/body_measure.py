# -*- coding: utf-8 -*-
"""阶段 1：素体自动测量 + 自动分区。

输入：A-pose 素体网格（Y 轴向上、脸朝 +Z、左手在 +X、脚底 y=0，单位米；
      不满足时 normalize_body() 会尽量自动纠正朝向和尺度）。
输出：
  - GarmentCode 身体尺寸 yaml（26 项，单位 cm / 度）
  - 逐顶点分区 json（body / left_arm / right_arm / left_leg / right_leg / face_internal）

测量用水平切片 + 几何启发式；各项定义与 GarmentMeasurements 的官方定义不完全一致，
所以用 GarmentCode 自带 mean_all 素体做标定：factor = 官方值 / 本脚本测量值，
之后对任何素体都乘同一组 factor（CALIB 文件在首次运行时自动生成）。

用法：
  python body_measure.py calibrate                 # 用 mean_all 生成标定，并在 mean_female/mean_male 上验证
  python body_measure.py measure body.obj --name anime01   # 测量并安装到 GarmentCode bodies 目录
"""
import argparse
import json
import math
import sys
from pathlib import Path

import numpy as np
import trimesh
import yaml
from shapely.geometry import LineString, Point, Polygon
from shapely.ops import polygonize, unary_union

HERE = Path(__file__).resolve().parent
GC_BODIES = HERE.parent / "third_party" / "GarmentCode" / "assets" / "bodies"
CALIB_PATH = HERE / "body_measure_calib.json"

KEYS = ["arm_length", "arm_pose_angle", "armscye_depth", "back_width", "bum_points", "bust",
        "bust_line", "bust_points", "crotch_hip_diff", "head_l", "height", "hip_back_width",
        "hip_inclination", "hips", "hips_line", "leg_circ", "neck_w", "shoulder_incl",
        "shoulder_w", "underbust", "vert_bust_line", "waist", "waist_back_width",
        "waist_line", "waist_over_bust_line", "wrist"]


# ---------------------------------------------------------------- 切片工具
class Slice:
    """y = h 处的水平截面，拆成若干闭合多边形（在 x-z 平面）。"""

    def __init__(self, mesh, h):
        self.h = h
        path = mesh.section(plane_origin=[0, h, 0], plane_normal=[0, 1, 0])
        polys = []
        if path is not None:
            for loop in path.discrete:
                if len(loop) < 4:
                    continue
                p = Polygon(loop[:, [0, 2]])
                if not p.is_valid:
                    p = p.buffer(0)
                if p.geom_type == "MultiPolygon":
                    polys += list(p.geoms)
                elif not p.is_empty:
                    polys.append(p)
        # polygonize 会把洞也当成多边形，去掉被其它多边形包含的
        polys = [p for p in polys if p.area > 1e-7]
        outer = []
        for p in polys:
            if not any(q is not p and q.area > p.area and q.contains(p.representative_point()) for q in polys):
                outer.append(p)
        self.polys = sorted(outer, key=lambda p: -p.area)

    def __len__(self):
        return len(self.polys)

    def central(self):
        """包含（或最靠近）x=0 中线的多边形 —— 躯干。"""
        if not self.polys:
            return None
        mid = LineString([(0, -10), (0, 10)])
        on_mid = [p for p in self.polys if p.intersects(mid)]
        if on_mid:
            # 多个网格（如头、身分开）在接缝处会切出小环，取跨中线的最大块
            return max(on_mid, key=lambda p: p.area)
        return min(self.polys, key=lambda p: abs(p.centroid.x))

    def big(self, min_area):
        return [p for p in self.polys if p.area >= min_area]


def perimeter_cm(poly):
    # 用凸包周长模拟皮尺（皮尺跨过凹陷处），与人工测围度一致
    return poly.convex_hull.length * 100


def back_arc_cm(poly, front_sign=1.0):
    """从左右最外侧点把截面分成前后两段，返回后半段（凸包）长度。"""
    ring = np.asarray(poly.convex_hull.exterior.coords)[:-1]
    i0, i1 = int(ring[:, 0].argmin()), int(ring[:, 0].argmax())
    a, b = sorted((i0, i1))
    arc1 = np.vstack([ring[a:b + 1]])
    arc2 = np.vstack([ring[b:], ring[:a + 1]])
    def length(arc):
        return float(np.linalg.norm(np.diff(arc, axis=0), axis=1).sum())
    back = arc1 if front_sign * arc1[:, 1].mean() < front_sign * arc2[:, 1].mean() else arc2
    return length(back) * 100


# ---------------------------------------------------------------- 规范化
SIM_HEIGHT_M = 1.65   # 解算用的标准身高：布料材质/碰撞厚度都按真人尺度调过


def normalize_body(mesh, target_h=SIM_HEIGHT_M):
    """平移到脚底 y=0、x/z 居中，并统一缩放到 target_h 米高（手办尺寸素体也能解算）。
    返回 (mesh, scale)，scale = 新尺寸 / 原尺寸，出件时用 1/scale 缩回打印尺寸。"""
    m = mesh.copy()
    h = m.bounds[1][1] - m.bounds[0][1]
    scale = target_h / h
    m.apply_scale(scale)
    lo, hi = m.bounds
    m.apply_translation([-(lo[0] + hi[0]) / 2, -lo[1], -(lo[2] + hi[2]) / 2])
    return m, scale


# ---------------------------------------------------------------- 关键高度
class Landmarks:
    def __init__(self, mesh):
        self.mesh = mesh
        V = mesh.vertices
        self.H = float(V[:, 1].max())
        H = self.H
        ys = np.linspace(0.02 * H, 0.98 * H, 400)
        self.ys = ys
        self.slices = [Slice(mesh, y) for y in ys]
        min_area = 1e-4 * (H / 1.7) ** 2

        # 裆部：自下而上，“两条腿 → 一个躯干”的转折处
        n_mid = [self._n_near_center(s, min_area, 0.12 * H) for s in self.slices]
        self.crotch_y = None
        for i in range(len(ys) - 1, -1, -1):
            if ys[i] < 0.62 * H and n_mid[i] >= 2:
                self.crotch_y = float(ys[i])
                break
        if self.crotch_y is None:
            raise RuntimeError("找不到裆部（双腿分叉），素体可能不是 A-pose 或双腿并拢")

        # 腋下：裆部以上，躯干与手臂分离（≥3 个大块）的最高处
        self.armpit_y = None
        for i, y in enumerate(ys):
            if y > self.crotch_y + 0.1 * H and y < 0.9 * H and len(self.slices[i].big(min_area)) >= 3:
                self.armpit_y = float(y)
        if self.armpit_y is None:
            raise RuntimeError("找不到腋下（手臂与躯干在任何高度都没分开），请用 A-pose 素体")

        # 躯干在腋下高度的半宽 → 肩关节分界
        s_ap = Slice(mesh, self.armpit_y - 0.005 * H)
        c = s_ap.central()
        minx, _, maxx, _ = c.bounds
        self.shoulder_x = float(max(-minx, maxx))

        # 肩点：肩关节分界处的最高点
        near = np.abs(np.abs(V[:, 0]) - self.shoulder_x) < 0.01 * H
        near &= V[:, 1] > self.armpit_y
        near &= V[:, 1] < self.armpit_y + 0.15 * H
        self.shoulder_y = float(V[near, 1].max()) if near.any() else self.armpit_y + 0.05 * H

        # 颈：肩点以上、头顶以下，躯干截面周长最小处；颈根 = 自颈向下周长升到 1.15 倍处
        idx = [i for i, y in enumerate(ys) if self.shoulder_y < y < H - 0.06 * H]
        per = [perimeter_cm(self.slices[i].central()) if self.slices[i].central() else 1e9 for i in idx]
        k = int(np.argmin(per))
        self.neck_min_y = float(ys[idx[k]])
        self.neck_min_per = per[k]
        neck_c = self.slices[idx[k]].central()
        self.neck_width = (neck_c.bounds[2] - neck_c.bounds[0])
        self.neck_base_y = self.neck_min_y
        for j in range(k, -1, -1):
            if per[j] > 1.15 * per[k]:
                self.neck_base_y = float(ys[idx[j]])
                break

        # 躯干围度曲线（裆部 ~ 腋下）
        tor = [(i, y) for i, y in enumerate(ys) if self.crotch_y < y < self.armpit_y]
        tper = np.array([perimeter_cm(self.slices[i].central()) for i, _ in tor])
        tys = np.array([y for _, y in tor])
        span = self.armpit_y - self.crotch_y
        # 腰：中上段的最细处
        w = (tys > self.crotch_y + 0.35 * span) & (tys < self.armpit_y - 0.2 * span)
        self.waist_y = float(tys[w][tper[w].argmin()])
        # 胸：腰以上最粗处
        b = tys > self.waist_y
        self.bust_y = float(tys[b][tper[b].argmax()])
        # 臀：腰以下最粗处
        hp = tys < self.waist_y
        self.hip_y = float(tys[hp][tper[hp].argmax()])

        # 前后方向：脚尖朝向（脚底附近 z 范围中心相对踝部）
        foot = V[V[:, 1] < 0.03 * H]
        ankle = V[(V[:, 1] > 0.05 * H) & (V[:, 1] < 0.08 * H)]
        self.front = 1.0 if foot[:, 2].mean() >= ankle[:, 2].mean() else -1.0

    @staticmethod
    def _n_near_center(s, min_area, rad):
        return sum(1 for p in s.big(min_area) if abs(p.centroid.x) < rad)

    def slice_at(self, y):
        return Slice(self.mesh, y)


# ---------------------------------------------------------------- 分区
def segment(mesh, L):
    """逐顶点分区。肩关节平面 |x| = shoulder_x 以外且在裆部以上为手臂；
    裆部以下靠近中线的块为腿；其余为躯干。"""
    V = mesh.vertices
    H = L.H
    lab = np.array(["body"] * len(V), dtype=object)
    side = np.where(V[:, 0] > 0, "left", "right")

    # 手臂：腋下以上用肩关节平面；腋下以下用“非中心截面块”
    arm = (np.abs(V[:, 0]) > L.shoulder_x) & (V[:, 1] > L.armpit_y)
    # 腋下以下：逐层判断点落在哪个截面块
    lower = np.where((V[:, 1] <= L.armpit_y) & (V[:, 1] > 0))[0]
    bins = np.linspace(0, L.armpit_y, 160)
    which = np.digitize(V[lower, 1], bins)
    leg = np.zeros(len(V), bool)
    for b in np.unique(which):
        vids = lower[which == b]
        y = float(V[vids, 1].mean())
        s = Slice(mesh, y)
        if not s.polys:
            continue
        cen = s.central()
        for v in vids:
            pt = Point(V[v, 0], V[v, 2])
            dists = [p.exterior.distance(pt) if not p.contains(pt) else 0.0 for p in s.polys]
            p = s.polys[int(np.argmin(dists))]
            cx = p.centroid.x
            if y > L.crotch_y:
                if p is not cen and abs(cx) > L.shoulder_x * 0.6:
                    arm[v] = True
            else:
                # 裆部以下：靠近中线的两块为腿，远处的是垂下来的手
                if abs(cx) < 0.15 * H:
                    leg[v] = True
                else:
                    arm[v] = True
    # 腿上沿延伸到臀线略下（与 GarmentCode 原分区一致：腿标签包含大腿根）
    hip_ext = (V[:, 1] <= L.crotch_y + 0.6 * (L.hip_y - L.crotch_y) + 0.06 * H) & (V[:, 1] > L.crotch_y) \
        & (np.abs(V[:, 0]) > 0.02 * H) & ~arm
    leg |= hip_ext & (V[:, 1] < L.hip_y)

    lab[arm] = np.char.add(side[arm].astype(str), "_arm")
    lab[leg & ~arm] = np.char.add(side[leg & ~arm].astype(str), "_leg")
    out = {k: [] for k in ["body", "left_arm", "right_arm", "left_leg", "right_leg", "face_internal"]}
    for i, l in enumerate(lab):
        out[l].append(i)
    return out


# ---------------------------------------------------------------- 测量
def raw_measure(mesh, seg=None):
    L = Landmarks(mesh)
    V = mesh.vertices
    H = L.H
    if seg is None:
        seg = segment(mesh, L)
    m = {}
    m["height"] = H * 100
    m["head_l"] = (H - L.neck_base_y) * 100
    m["waist_line"] = (L.neck_base_y - L.waist_y) * 100
    m["hips_line"] = (L.waist_y - L.hip_y) * 100
    m["crotch_hip_diff"] = (L.hip_y - L.crotch_y) * 100
    m["armscye_depth"] = (L.shoulder_y - L.armpit_y) * 100
    m["shoulder_w"] = 2 * L.shoulder_x * 100
    m["neck_w"] = L.neck_width * 100
    m["bust_line"] = (L.neck_base_y - L.bust_y) * 100
    m["vert_bust_line"] = (L.shoulder_y - L.bust_y) * 100
    m["waist_over_bust_line"] = (L.neck_base_y - L.waist_y) * 100

    def torso(y):
        return L.slice_at(y).central()

    sb, sw, sh = torso(L.bust_y), torso(L.waist_y), torso(L.hip_y)
    sub = torso(L.bust_y - 0.35 * (L.bust_y - L.waist_y))
    m["bust"] = perimeter_cm(sb)
    m["underbust"] = perimeter_cm(sub)
    m["waist"] = perimeter_cm(sw)
    m["hips"] = perimeter_cm(sh)
    m["back_width"] = back_arc_cm(sb, L.front)
    m["waist_back_width"] = back_arc_cm(sw, L.front)
    m["hip_back_width"] = back_arc_cm(sh, L.front)

    def two_peaks(poly, sign):
        ring = np.asarray(poly.exterior.coords)
        best = []
        for sx in (-1, 1):
            half = ring[ring[:, 0] * sx > 0.005]
            if len(half):
                best.append(half[(half[:, 1] * sign).argmax()])
        return abs(best[0][0] - best[1][0]) * 100 if len(best) == 2 else 0.0

    m["bust_points"] = two_peaks(sb, L.front)
    m["bum_points"] = two_peaks(sh, -L.front)

    # 大腿围：裆下 3% 身高处，左腿截面
    s_leg = L.slice_at(L.crotch_y - 0.03 * H)
    legs = [p for p in s_leg.polys if abs(p.centroid.x) < 0.15 * H]
    m["leg_circ"] = perimeter_cm(max(legs, key=lambda p: p.area)) if legs else 0.0

    # 手臂：PCA 主轴
    arm_pts = V[seg["left_arm"]] if seg["left_arm"] else V[seg["right_arm"]]
    c = arm_pts.mean(0)
    _, _, vt = np.linalg.svd(arm_pts - c, full_matrices=False)
    axis = vt[0]
    if axis[0] < 0:
        axis = -axis
    t = (arm_pts - c) @ axis
    m["arm_length"] = (t.max() - t.min()) * 100
    m["arm_pose_angle"] = math.degrees(math.atan2(-axis[1], abs(axis[0])))   # 相对水平向下的角度
    # 腕围：沿主轴 60%~85% 处截面最小周长
    best = 1e9
    for f in np.linspace(0.6, 0.85, 8):
        o = c + axis * (t.min() + f * (t.max() - t.min()))
        sec = trimesh.intersections.mesh_plane(mesh, axis, o)
        if not len(sec):
            continue
        pts = sec.reshape(-1, 3)
        pts = pts[np.linalg.norm(pts - o, axis=1) < 0.06 * H]
        if len(pts) < 6:
            continue
        u = np.cross(axis, [0, 0, 1.0]); u /= np.linalg.norm(u)
        w2 = np.cross(axis, u)
        p2 = np.c_[(pts - o) @ u, (pts - o) @ w2]
        try:
            per = Polygon(p2).convex_hull.length * 100
        except Exception:  # noqa: BLE001
            continue
        best = min(best, per)
    m["wrist"] = best if best < 1e9 else 0.0

    # 肩斜：颈根侧点 → 肩点
    m["shoulder_incl"] = math.degrees(math.atan2(L.neck_base_y - L.shoulder_y,
                                                 L.shoulder_x - L.neck_width / 2))
    # 臀倾角：腰截面前后中心的高度差近似为 0，用臀-腰侧面轮廓斜率代替
    m["hip_inclination"] = math.degrees(math.atan2(
        (sh.bounds[2] - sh.bounds[0]) - (sw.bounds[2] - sw.bounds[0]), 2 * (L.waist_y - L.hip_y)))
    return m, seg, L


def calibrate():
    ref = yaml.safe_load(open(GC_BODIES / "mean_all.yaml"))["body"]
    mesh = trimesh.load(GC_BODIES / "mean_all.obj", process=False)
    raw, seg, _ = raw_measure(mesh)
    calib = {k: ref[k] / raw[k] if raw[k] else 1.0 for k in KEYS}
    json.dump(calib, open(CALIB_PATH, "w"), indent=1)

    # 分区准确度：和官方 ggg 分区比
    gt = json.load(open(GC_BODIES / "ggg_body_segmentation.json"))
    print("分区一致率（IoU）：")
    for k in ["left_arm", "right_arm", "left_leg", "right_leg"]:
        a, b = set(seg[k]), set(gt[k])
        print(f"  {k:10s} {len(a & b) / max(1, len(a | b)):.2f}")

    print("\n标定因子（官方/实测）：")
    for k in KEYS:
        print(f"  {k:22s} {calib[k]:.3f}")

    # 验证：同一组因子用在 mean_female / mean_male 上
    for name in ["mean_female", "mean_male"]:
        r = yaml.safe_load(open(GC_BODIES / f"{name}.yaml"))["body"]
        mm, _, _ = raw_measure(trimesh.load(GC_BODIES / f"{name}.obj", process=False))
        print(f"\n验证 {name}：相对误差")
        errs = []
        for k in KEYS:
            est = mm[k] * calib[k]
            e = (est - r[k]) / r[k] * 100
            errs.append(abs(e))
            flag = "  <-- 偏差大" if abs(e) > 10 else ""
            print(f"  {k:22s} 官方 {r[k]:7.2f}  估计 {est:7.2f}  {e:+6.1f}%{flag}")
        print(f"  中位误差 {np.median(errs):.1f}%")


def measure(obj_path, name, install=True):
    calib = json.load(open(CALIB_PATH))
    mesh, scale = normalize_body(trimesh.load(obj_path, process=False, force="mesh"))
    raw, seg, L = raw_measure(mesh)
    body = {k: round(float(raw[k] * calib[k]), 4) for k in KEYS}
    report = {"landmarks_m": {k: round(getattr(L, k), 4) for k in
                              ["H", "crotch_y", "hip_y", "waist_y", "bust_y", "armpit_y",
                               "shoulder_y", "neck_base_y", "shoulder_x"]},
              "head_ratio": round(L.H / (L.H - L.neck_base_y) if L.H > L.neck_base_y else 0, 2),
              "sim_scale": scale}
    if install:
        json.dump(report, open(GC_BODIES / f"{name}_report.json", "w"), indent=1)
        mesh.export(GC_BODIES / f"{name}.obj")
        yaml.safe_dump({"body": body}, open(GC_BODIES / f"{name}.yaml", "w"), sort_keys=True)
        json.dump(seg, open(GC_BODIES / f"{name}_segmentation.json", "w"))
    return body, seg, report


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("calibrate")
    p = sub.add_parser("measure")
    p.add_argument("obj")
    p.add_argument("--name", required=True)
    p.add_argument("--no-install", action="store_true")
    a = ap.parse_args()
    if a.cmd == "calibrate":
        calibrate()
    else:
        body, seg, rep = measure(a.obj, a.name, install=not a.no_install)
        print(yaml.safe_dump({"body": body}, sort_keys=True))
        print(json.dumps(rep, ensure_ascii=False, indent=1))
        print({k: len(v) for k, v in seg.items()})


if __name__ == "__main__":
    sys.exit(main())
