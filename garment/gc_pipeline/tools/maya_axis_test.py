# -*- coding: utf-8 -*-
"""mayapy：测试 FK 控制器各轴旋转对末端骨骼世界位置的影响（判断摆姿势的轴向和正负）。"""
import json
import sys

import maya.standalone
maya.standalone.initialize(name="python")
import maya.cmds as cmds

src, dst = sys.argv[1], sys.argv[2]
cmds.file(src, open=True, force=True, ignoreVersion=True)
for s in ("FKIKLeg_L", "FKIKLeg_R"):
    cmds.setAttr(s + ".FKIKBlend", 0)
tests = {"FKShoulder_L": "Wrist_L", "FKElbow_L": "Wrist_L", "FKHip_L": "Ankle_L", "FKKnee_L": "Ankle_L",
         "FKShoulder_R": "Wrist_R", "FKSpine1_M": "Neck_M", "FKHead_M": "Head_M"}
res = {}
for ctrl, end in tests.items():
    base = cmds.xform(end, q=True, ws=True, t=True)
    r0 = cmds.getAttr(ctrl + ".rotate")[0]
    res[ctrl] = {"end": end, "base": [round(v, 2) for v in base]}
    for i, ax in enumerate("XYZ"):
        if not cmds.getAttr(f"{ctrl}.rotate{ax}", settable=True):
            continue
        cmds.setAttr(f"{ctrl}.rotate{ax}", r0[i] + 30)
        p = cmds.xform(end, q=True, ws=True, t=True)
        res[ctrl][ax] = [round(p[k] - base[k], 2) for k in range(3)]
        cmds.setAttr(f"{ctrl}.rotate{ax}", r0[i])
json.dump(res, open(dst, "w"), indent=1)
for k, v in res.items():
    print("[axis]", k, v)
