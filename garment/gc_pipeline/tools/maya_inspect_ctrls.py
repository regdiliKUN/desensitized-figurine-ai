# -*- coding: utf-8 -*-
"""mayapy：列出 FK/IK 控制器（nurbsCurve 的父节点）及其可旋转属性、蒙皮骨骼名。"""
import json
import sys

import maya.standalone
maya.standalone.initialize(name="python")
import maya.cmds as cmds

src, dst = sys.argv[1], sys.argv[2]
cmds.file(src, open=True, force=True, ignoreVersion=True)
ctrls = sorted({cmds.listRelatives(c, parent=True)[0] for c in cmds.ls(type="nurbsCurve")})
out = []
for c in ctrls:
    attrs = [a for a in ("rotateX", "rotateY", "rotateZ") if cmds.getAttr(f"{c}.{a}", settable=True)]
    out.append({"ctrl": c, "rot_settable": attrs, "rot": [round(x, 2) for x in cmds.getAttr(c + ".rotate")[0]],
                "pos": [round(x, 3) for x in cmds.xform(c, q=True, ws=True, t=True)]})
infl = cmds.skinCluster("skinCluster1", q=True, influence=True)
switches = [c for c in ctrls if "FKIK" in c]
sw = {s: {a: cmds.getAttr(f"{s}.{a}") for a in (cmds.listAttr(s, keyable=True) or []) if "FKIK" in a or "fkik" in a.lower()}
      for s in switches}
json.dump({"ctrls": out, "influences": infl, "fkik_switches": sw}, open(dst, "w"), indent=1)
print("[ctrl]", len(out), "ctrls;", len(infl), "influences; switches", sw)
