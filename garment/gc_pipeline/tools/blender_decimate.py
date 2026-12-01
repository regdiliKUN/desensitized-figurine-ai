# -*- coding: utf-8 -*-
"""Blender 无界面减面（Collapse，三角化、保持封闭），输出 STL。
用法: blender --background --factory-startup --python blender_decimate.py -- in.stl out.stl target_faces
"""
import sys

import bpy

argv = sys.argv[sys.argv.index("--") + 1:]
src, dst, target = argv[0], argv[1], int(argv[2])
bpy.ops.wm.read_factory_settings(use_empty=True)
bpy.ops.wm.stl_import(filepath=src)
ob = bpy.context.selected_objects[0]
bpy.context.view_layer.objects.active = ob
n = len(ob.data.polygons)
mod = ob.modifiers.new("dec", "DECIMATE")
mod.decimate_type = "COLLAPSE"
mod.ratio = min(1.0, target / max(1, n))
mod.use_collapse_triangulate = True
bpy.ops.object.modifier_apply(modifier=mod.name)
bpy.ops.wm.stl_export(filepath=dst, export_selected_objects=True, ascii_format=False)
print(f"[decimate] {n} -> {len(ob.data.polygons)} faces")
