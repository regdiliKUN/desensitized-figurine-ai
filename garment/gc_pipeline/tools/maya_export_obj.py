# -*- coding: utf-8 -*-
"""mayapy 无界面：打开 .mb/.ma，列出网格信息，把所有可见网格合并导出为 OBJ。
用法: mayapy maya_export_obj.py <in.mb> <out.obj>
"""
import sys
import maya.standalone
maya.standalone.initialize(name="python")
import maya.cmds as cmds

src, dst = sys.argv[1], sys.argv[2]
cmds.loadPlugin("objExport", quiet=True)
cmds.file(src, open=True, force=True, ignoreVersion=True)
print("[maya] units:", cmds.currentUnit(q=True, linear=True), "upAxis:", cmds.upAxis(q=True, axis=True))
meshes = cmds.ls(type="mesh", noIntermediate=True, long=True) or []
xf = []
for m in meshes:
    t = cmds.listRelatives(m, parent=True, fullPath=True)[0]
    vis = cmds.getAttr(t + ".visibility")
    bb = cmds.exactWorldBoundingBox(t)
    nv = cmds.polyEvaluate(m, vertex=True)
    print("[maya] mesh %s verts=%s visible=%s bbox=%s" % (t, nv, vis, [round(b, 2) for b in bb]))
    if vis:
        xf.append(t)
print("[maya] joints:", len(cmds.ls(type="joint") or []))
cmds.select(xf, replace=True)
cmds.file(dst, force=True, exportSelected=True, type="OBJexport",
          options="groups=1;ptgroups=1;materials=0;smoothing=1;normals=1")
print("[maya] exported", dst)
