# -*- coding: utf-8 -*-
"""Blender 无界面：素体 + 各层服装上不同颜色，渲染正/侧/背/45° 四视图拼成一张 PNG。
质检阶段（渲染比对）也用它。

用法:
  blender --background --factory-startup --python render_layers.py -- out.png body.obj[:m] layer1.obj[:cm] layer2.obj ...
  路径后缀 :m / :cm 指定单位（默认 body 为 m，服装为 cm）。
"""
import math
import sys

import bpy
from mathutils import Vector

argv = sys.argv[sys.argv.index("--") + 1:]
out_png, items = argv[0], argv[1:]
# 可选特写：zoom=y0,y1（米，Blender Z 即原 Y）只渲染该高度范围
zoom = None
flat = False          # flat：按面平直着色（与 3D Builder 等查看器一致，能看出网格棱角）
yaws = None           # yaw=a,b,c：自定义水平视角（度）；pitch=p：俯仰（负值从下往上看）
pitch = 0.0
center_xy = None      # at=x,y（米）：取景中心水平位置（看袖子等局部）
for it in list(items):
    if it.startswith("zoom="):
        zoom = [float(x) for x in it[5:].split(",")]
        items.remove(it)
    elif it == "flat":
        flat = True
        items.remove(it)
    elif it.startswith("yaw="):
        yaws = [float(x) for x in it[4:].split(",")]
        items.remove(it)
    elif it.startswith("pitch="):
        pitch = float(it[6:])
        items.remove(it)
    elif it.startswith("at="):
        center_xy = [float(x) for x in it[3:].split(",")]
        items.remove(it)

COLORS = [(0.18, 0.18, 0.2, 1), (0.95, 0.95, 0.97, 1), (0.85, 0.35, 0.5, 1), (0.35, 0.45, 0.85, 1),
          (0.95, 0.75, 0.3, 1), (0.4, 0.75, 0.5, 1)]

bpy.ops.wm.read_factory_settings(use_empty=True)
scene = bpy.context.scene
objs = []
for i, it in enumerate(items):
    head, _, suffix = it.rpartition(":")
    if suffix in ("m", "cm"):
        path, unit = head, suffix
    else:
        path, unit = it, ("m" if i == 0 else "cm")
    if path.lower().endswith(".stl"):      # 出件 STL：Z 向上、mm
        bpy.ops.wm.stl_import(filepath=path)
        unit = "mm"
    else:
        bpy.ops.wm.obj_import(filepath=path, forward_axis="NEGATIVE_Z", up_axis="Y")
    ob = bpy.context.selected_objects[0]
    s = {"m": 1.0, "cm": 0.01, "mm": 0.001}[unit]
    ob.scale = (s, s, s)
    mat = bpy.data.materials.new(f"m{i}")
    mat.diffuse_color = (0.9, 0.1, 0.1, 1) if "thin" in path.lower() else COLORS[i % len(COLORS)]
    ob.data.materials.clear()
    ob.data.materials.append(mat)
    for p in ob.data.polygons:
        p.use_smooth = not flat
    objs.append(ob)
bpy.context.view_layer.update()

# 包围盒
pts = [ob.matrix_world @ Vector(c) for ob in objs for c in ob.bound_box]
lo = Vector((min(p.x for p in pts), min(p.y for p in pts), min(p.z for p in pts)))
hi = Vector((max(p.x for p in pts), max(p.y for p in pts), max(p.z for p in pts)))
center = (lo + hi) / 2
height = hi.z - lo.z
full_extent = max(hi.x - lo.x, hi.y - lo.y, hi.z - lo.z)   # 相机距离按整个模型算（特写只缩取景，相机不能进到模型里）
if zoom:
    center.z = (zoom[0] + zoom[1]) / 2
    height = (zoom[1] - zoom[0]) * 1.5 / 1.08 * (2 / 3)   # 画幅 2:3，保证宽度够

scene.render.engine = "BLENDER_WORKBENCH"
scene.display.shading.light = "STUDIO"
scene.display.shading.color_type = "MATERIAL"
scene.display.shading.show_cavity = True
scene.display.shading.show_shadows = False
scene.render.resolution_x, scene.render.resolution_y = 600, 900
scene.render.film_transparent = False
world = bpy.data.worlds.new("w")
world.color = (1, 1, 1)
scene.world = world

cam_data = bpy.data.cameras.new("cam")
cam_data.type = "ORTHO"
cam_data.ortho_scale = height * 1.08
cam_data.clip_start = 0.001
cam_data.clip_end = full_extent * 20
cam = bpy.data.objects.new("cam", cam_data)
scene.collection.objects.link(cam)
scene.camera = cam

views = [("front", 0), ("side", 90), ("back", 180), ("q45", 45)]
if yaws:
    views = [(f"y{int(a)}", a) for a in yaws]
if center_xy:
    center.x, center.y = center_xy
tiles = []
for name, deg in views:
    a = math.radians(deg)
    # 导入后 Blender 为 Z 向上，人物脸朝 -Y（OBJ 的 +Z 前方）
    d = Vector((math.sin(a), -math.cos(a), 0)) * (full_extent * 3)
    pr = math.radians(pitch)
    d = Vector((math.sin(a) * math.cos(pr), -math.cos(a) * math.cos(pr), math.sin(pr))) * (full_extent * 3)
    cam.location = center + d
    cam.rotation_euler = (math.radians(90) - pr, 0, a)
    path = out_png.replace(".png", f"_{name}.png")
    scene.render.filepath = path
    bpy.ops.render.render(write_still=True)
    tiles.append(path)

# 拼图
imgs = [bpy.data.images.load(p) for p in tiles]
w, h = imgs[0].size
sheet = bpy.data.images.new("sheet", width=w * len(imgs), height=h)
px = [0.0] * (w * len(imgs) * h * 4)
for k, im in enumerate(imgs):
    src = list(im.pixels)
    for row in range(h):
        s0 = row * w * 4
        d0 = (row * w * len(imgs) + k * w) * 4
        px[d0:d0 + w * 4] = src[s0:s0 + w * 4]
sheet.pixels = px
sheet.filepath_raw = out_png
sheet.file_format = "PNG"
sheet.save()
print("[render] saved", out_png)
