# -*- coding: utf-8 -*-
"""mayapy：列出骨骼层级（名称、父子、世界坐标）与蒙皮信息，写 JSON。
用法: mayapy maya_inspect_rig.py <in.mb> <out.json>
"""
import json
import sys

import maya.standalone
maya.standalone.initialize(name="python")
import maya.cmds as cmds

src, dst = sys.argv[1], sys.argv[2]
cmds.file(src, open=True, force=True, ignoreVersion=True)
joints = cmds.ls(type="joint", long=True) or []
info = []
for j in joints:
    p = cmds.listRelatives(j, parent=True, fullPath=True)
    info.append({"name": j.split("|")[-1], "path": j, "parent": p[0].split("|")[-1] if p else None,
                 "pos": [round(x, 3) for x in cmds.xform(j, q=True, ws=True, t=True)],
                 "rot": [round(x, 2) for x in cmds.getAttr(j + ".rotate")[0]],
                 "jo": [round(x, 2) for x in cmds.getAttr(j + ".jointOrient")[0]]})
skins = []
for sc in cmds.ls(type="skinCluster") or []:
    geo = cmds.skinCluster(sc, q=True, geometry=True)
    infl = cmds.skinCluster(sc, q=True, influence=True)
    skins.append({"skin": sc, "geometry": geo, "n_influences": len(infl)})
json.dump({"joints": info, "skins": skins}, open(dst, "w"), indent=1)
print("[rig] joints", len(info), "skins", skins)
