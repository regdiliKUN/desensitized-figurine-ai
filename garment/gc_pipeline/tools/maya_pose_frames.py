# -*- coding: utf-8 -*-
"""mayapy：按姿势定义（FK 控制器旋转增量，度）从 A-pose 线性插值到目标姿势，导出每帧蒙皮后的顶点（世界坐标）。

姿势 JSON：{"ctrl_rot": {"FKShoulder_L": [rx, ry, rz], ...}, "legs_fk": true}
输出 npz：frames [N, V, 3]（Maya 单位，网格顺序 = 导出 OBJ 时的选择顺序 body→head），t [N]
用法: mayapy maya_pose_frames.py <in.mb> <pose.json> <out.npz> <N> [scale]
  scale：整体幅度系数（质检不过时降低姿势幅度重跑用）
"""
import json
import sys

import maya.standalone
maya.standalone.initialize(name="python")
import maya.cmds as cmds
import maya.api.OpenMaya as om
import numpy as np

src, pose_p, dst, n = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4])
amp = float(sys.argv[5]) if len(sys.argv) > 5 else 1.0
pose = json.load(open(pose_p, encoding="utf-8"))
cmds.file(src, open=True, force=True, ignoreVersion=True)
if pose.get("legs_fk", True):
    for s in ("FKIKLeg_L", "FKIKLeg_R"):
        cmds.setAttr(s + ".FKIKBlend", 0)

# 与 maya_export_obj.py 相同的网格顺序：可见网格变换节点按 ls 顺序
meshes = []
for m in cmds.ls(type="mesh", noIntermediate=True, long=True):
    t = cmds.listRelatives(m, parent=True, fullPath=True)[0]
    if cmds.getAttr(t + ".visibility"):
        meshes.append(m)


def points():
    out = []
    for m in meshes:
        sel = om.MSelectionList()
        sel.add(m)
        fn = om.MFnMesh(sel.getDagPath(0))
        pts = fn.getPoints(om.MSpace.kWorld)
        out.append(np.array([[p.x, p.y, p.z] for p in pts], np.float32))
    return np.vstack(out)


base = {c: cmds.getAttr(c + ".rotate")[0] for c in pose["ctrl_rot"]}
frames, ts = [], np.linspace(0, 1, n)
for t in ts:
    for c, d in pose["ctrl_rot"].items():
        for i, ax in enumerate("XYZ"):
            if d[i] and cmds.getAttr(f"{c}.rotate{ax}", settable=True):
                cmds.setAttr(f"{c}.rotate{ax}", base[c][i] + d[i] * t * amp)
    frames.append(points())
np.savez_compressed(dst, frames=np.stack(frames), t=ts, amp=amp)
print("[pose] frames", len(frames), "verts", frames[0].shape[0], "meshes", meshes)
