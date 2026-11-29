# -*- coding: utf-8 -*-
"""把 AnimChar 姿势（Mixamo 骨架 .glb）套到角色模型上（Blender 无头运行）。

用法：
  blender --background --factory-startup --python pose_apply_blender.py -- \
      --pose pose.glb --mesh 角色.(obj|glb|gltf|fbx|stl) --out-dir 输出目录 --name 名称 \
      [--order-ref 原始.obj] [--proxy-res 160] [--rotate-z 0] [--json 结果.json]

两种模型：
  * 已绑定 Mixamo 骨架的 FBX/GLB（Mixamo、AccuRIG 等导出）：直接用它的骨骼和权重，按骨骼名对应。
  * 没有骨架的网格（ZBrush 转置大师导出的 TPoseMesh、Hunyuan3D 生成的 GLB 等）：
    把姿势文件里的 Mixamo 骨架按身高缩放对齐到模型，在体素代理网格上算自动权重，再把权重传回原网格。
    骨架比例与角色差异越大（大头、短腿的 Q 版），关节位置越不准，建议改用已绑定的模型。

输出（out-dir 下）：
  <name>_posed.glb      摆好姿势的模型（落地，可送去「生成 STL」）
  <name>_ZBrush.obj     仅当输入或 --order-ref 是 OBJ：顶点数量和顺序与原 OBJ 完全一致，
                        ZBrush 转置大师 TPose > SubT 可直接把姿势套回全部高模子工具。
"""
import bmesh
import bpy
import json
import math
import os
import re
import sys
from mathutils import Matrix, Vector
from mathutils.kdtree import KDTree

argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
opts = {"proxy-res": "160", "rotate-z": "0"}
i = 0
while i < len(argv):
    if not argv[i].startswith("--") or i + 1 >= len(argv):
        raise SystemExit(f"参数格式错误：{argv[i]}")
    opts[argv[i][2:]] = argv[i + 1]
    i += 2
for need in ("pose", "mesh", "out-dir", "name"):
    if not opts.get(need):
        raise SystemExit(f"缺少参数 --{need}")
POSE, MESH, OUT_DIR, NAME = opts["pose"], opts["mesh"], opts["out-dir"], opts["name"]
ORDER_REF = opts.get("order-ref") or (MESH if MESH.lower().endswith(".obj") else "")
PROXY_RES = max(60, min(400, int(float(opts["proxy-res"]))))
ROT_Z = math.radians(float(opts["rotate-z"]))
os.makedirs(OUT_DIR, exist_ok=True)
result = {"ok": False, "warnings": []}


def log(msg):
    print(msg, flush=True)


def norm_bone(name):
    """mixamorig:LeftArm / mixamorig1:LeftArm / mixamorig_LeftArm / LeftArm -> leftarm"""
    name = re.sub(r"^mixamorig\d*[:_]", "", name, flags=re.I)
    name = name.split(":")[-1]
    return name.replace("_", "").replace(" ", "").lower()


def import_any(path):
    before = set(bpy.data.objects)
    ext = os.path.splitext(path)[1].lower()
    if ext in (".glb", ".gltf"):
        bpy.ops.import_scene.gltf(filepath=path)
    elif ext == ".fbx":
        bpy.ops.import_scene.fbx(filepath=path)
    elif ext == ".obj":
        bpy.ops.wm.obj_import(filepath=path)
    elif ext == ".stl":
        bpy.ops.wm.stl_import(filepath=path)
    else:
        raise SystemExit(f"不支持的模型格式：{ext}")
    return [o for o in bpy.data.objects if o not in before]


def armature_of(objs):
    arms = [o for o in objs if o.type == "ARMATURE"]
    return max(arms, key=lambda a: len(a.data.bones)) if arms else None


def hierarchy(arm):
    out = []

    def walk(b):
        out.append(b.name)
        for c in b.children:
            walk(c)
    for b in arm.data.bones:
        if b.parent is None:
            walk(b)
    return out


def world_bbox(objs):
    lo = Vector((1e18, 1e18, 1e18))
    hi = -lo
    dg = bpy.context.evaluated_depsgraph_get()
    for o in objs:
        ev = o.evaluated_get(dg)
        me = ev.to_mesh()
        mw = o.matrix_world
        for v in me.vertices:
            p = mw @ v.co
            lo = Vector(map(min, lo, p))
            hi = Vector(map(max, hi, p))
        ev.to_mesh_clear()
    return lo, hi


def set_active(obj, select=()):
    bpy.ops.object.select_all(action="DESELECT")
    for o in select:
        o.select_set(True)
    obj.select_set(True)
    bpy.context.view_layer.objects.active = obj


bpy.ops.wm.read_factory_settings(use_empty=True)
scene = bpy.context.scene

# ---------- 1. 姿势文件（AnimChar 输出：仅骨架 + 一帧姿势） ----------
log("[*] 读取姿势")
pose_objs = import_any(POSE)
src = armature_of(pose_objs)
if not src:
    raise SystemExit("姿势文件里没有骨架")
if src.animation_data and src.animation_data.action:
    scene.frame_set(int(src.animation_data.action.frame_range[0]))
for o in pose_objs:  # 姿势文件不应带网格；带了也不参与
    if o.type == "MESH":
        o.hide_set(True)
src_bones = {norm_bone(b.name): b.name for b in src.data.bones}
if "hips" not in src_bones:
    raise SystemExit("姿势骨架不是 Mixamo 命名（找不到 Hips）")

# ---------- 2. 角色模型 ----------
log("[*] 读取角色模型")
char_objs = import_any(MESH)
meshes = [o for o in char_objs if o.type == "MESH"]
if not meshes:
    raise SystemExit("模型文件里没有网格")
if ROT_Z:
    for o in char_objs:
        if o.parent is None:
            o.matrix_world = Matrix.Rotation(ROT_Z, 4, "Z") @ o.matrix_world
bpy.context.view_layer.update()

# 记录原网格（未变形）世界坐标：用于 OBJ 顶点顺序映射
dg = bpy.context.evaluated_depsgraph_get()
tgt = armature_of(char_objs)
if tgt and sum(1 for b in tgt.data.bones if norm_bone(b.name) in src_bones) >= 10:
    log(f"[*] 使用模型自带骨架：{tgt.name}（{len(tgt.data.bones)} 根骨骼）")
    tgt.data.pose_position = "REST"
    bpy.context.view_layer.update()
    rigged = [m for m in meshes if any(md.type == "ARMATURE" and md.object == tgt for md in m.modifiers)]
    if not rigged:
        raise SystemExit("模型带骨架，但网格没有绑定到它")
    meshes = rigged
    mode = "rigged"
else:
    if tgt:
        result["warnings"].append("模型自带骨架不是 Mixamo 命名，已忽略并重新绑定")
        for m in meshes:
            for md in list(m.modifiers):
                if md.type == "ARMATURE":
                    m.modifiers.remove(md)
    mode = "auto"
    # 合并为一个网格（保持原顶点，不合并重合点）
    for m in meshes:
        m.parent = None if m.parent and m.parent.type == "ARMATURE" else m.parent
    if len(meshes) > 1:
        set_active(meshes[0], meshes)
        bpy.ops.object.join()
    body = meshes[0]
    set_active(body)
    bpy.ops.object.transform_apply(location=True, rotation=True, scale=True)
    meshes = [body]

    # 复制姿势骨架作为目标骨架（静止姿势），按身高与位置对齐到模型
    log("[*] 自动绑定：对齐骨架")
    tgt = src.copy()
    tgt.data = src.data.copy()
    tgt.animation_data_clear()
    scene.collection.objects.link(tgt)
    for pb in tgt.pose.bones:
        pb.matrix_basis = Matrix.Identity(4)
    bpy.context.view_layer.update()
    pts = []
    for b in tgt.data.bones:
        pts += [tgt.matrix_world @ b.head_local, tgt.matrix_world @ b.tail_local]
    a_lo = Vector(map(min, *pts)) if len(pts) > 1 else pts[0]
    a_hi = Vector(map(max, *pts)) if len(pts) > 1 else pts[0]
    m_lo, m_hi = world_bbox(meshes)
    a_h, m_h = a_hi.z - a_lo.z, m_hi.z - m_lo.z
    if a_h <= 1e-6 or m_h <= 1e-6:
        raise SystemExit("骨架或模型高度为 0")
    # 骨架只到头顶骨末端，略低于头顶网格：按 0.97 估计
    s = (m_h * 0.97) / a_h
    hips_w = tgt.matrix_world @ tgt.data.bones[src_bones["hips"]].head_local
    scale_m = Matrix.Scale(s, 4)
    moved = scale_m @ Vector((hips_w.x, hips_w.y, a_lo.z))
    target = Vector(((m_lo.x + m_hi.x) / 2, (m_lo.y + m_hi.y) / 2, m_lo.z))
    tgt.matrix_world = Matrix.Translation(target - moved) @ scale_m @ tgt.matrix_world
    bpy.context.view_layer.update()
    set_active(tgt)
    bpy.ops.object.transform_apply(location=True, rotation=True, scale=True)

    # 手臂对齐：AnimChar 骨架静止姿势是 T-pose，模型常是 A-pose（或别的手臂角度）。
    # 不对齐的话手臂顶点会被权重绑到躯干上。按模型两侧最外的顶点（手）估计手臂方向，旋转并缩放整条手臂骨链。
    body_pts = [v.co.copy() for v in body.data.vertices]
    names = {norm_bone(b.name): b.name for b in tgt.data.bones}
    bpy.ops.object.mode_set(mode="EDIT")
    ebs = tgt.data.edit_bones
    for side, sign in (("left", 1), ("right", -1)):
        arm_n, hand_n = names.get(side + "arm"), names.get(side + "hand")
        if not arm_n or not hand_n:
            continue
        shoulder = ebs[arm_n].head.copy()
        hand = ebs[hand_n]
        side_pts = [p for p in body_pts if (p.x - target.x) * sign > 0 and p.z > m_lo.z + 0.3 * m_h]
        if not side_pts:
            continue
        reach = max((p.x - target.x) * sign for p in side_pts)
        tips = [p for p in side_pts if (p.x - target.x) * sign > reach - 0.04 * m_h]
        tip = sum(tips, Vector()) / len(tips)
        if (tip.x - target.x) * sign < (shoulder.x - target.x) * sign * 1.15 or tip.z >= shoulder.z + 0.05 * m_h:
            result["warnings"].append(f"{'左' if sign > 0 else '右'}臂：没找到明显伸出的手，保持 T-pose 骨架")
            continue
        cur = (hand.tail - shoulder)
        want = (tip - shoulder)
        rot = cur.rotation_difference(want).to_matrix()
        k = want.length / max(cur.length, 1e-9)
        if not 0.5 < k < 2.0:
            k = 1.0
        xf = (Matrix.Translation(shoulder) @ (rot.to_4x4() @ Matrix.Scale(k, 4))
              @ Matrix.Translation(-shoulder))
        chain = [ebs[arm_n]] + list(ebs[arm_n].children_recursive)
        for eb in chain:
            roll_axis = eb.z_axis.copy()
            eb.head = xf @ eb.head
            eb.tail = xf @ eb.tail
            eb.align_roll(rot @ roll_axis)
        ang = math.degrees(cur.angle(want))
        log(f"    {'左' if sign > 0 else '右'}臂骨架按模型旋转 {ang:.0f}°")
    bpy.ops.object.mode_set(mode="OBJECT")

    # 体素代理网格上算自动权重（原网格常有非流形/重复点，直接算骨骼热量容易失败），再传回原网格
    log("[*] 自动绑定：体素代理 + 自动权重")
    proxy = body.copy()
    proxy.data = body.data.copy()
    scene.collection.objects.link(proxy)
    rem = proxy.modifiers.new("remesh", "REMESH")
    rem.mode = "VOXEL"
    rem.voxel_size = m_h / PROXY_RES
    set_active(proxy)
    bpy.ops.object.modifier_apply(modifier=rem.name)
    if len(proxy.data.vertices) > 120000:
        dec = proxy.modifiers.new("dec", "DECIMATE")
        dec.ratio = 120000 / len(proxy.data.vertices)
        bpy.ops.object.modifier_apply(modifier=dec.name)
    set_active(tgt, [proxy])
    bpy.ops.object.parent_set(type="ARMATURE_AUTO")
    weighted = sum(1 for v in proxy.data.vertices if any(g.weight > 1e-4 for g in v.groups))
    if weighted < 0.95 * len(proxy.data.vertices):
        result["warnings"].append(f"自动权重只覆盖 {weighted}/{len(proxy.data.vertices)} 个代理顶点，改用包络权重补齐")
        for vg in list(proxy.vertex_groups):
            proxy.vertex_groups.remove(vg)
        set_active(tgt, [proxy])
        bpy.ops.object.parent_set(type="ARMATURE_ENVELOPE")
    proxy.modifiers.clear()
    proxy.parent = None
    for vg in proxy.vertex_groups:
        body.vertex_groups.new(name=vg.name)
    dt = body.modifiers.new("weights", "DATA_TRANSFER")
    dt.object = proxy
    dt.use_vert_data = True
    dt.data_types_verts = {"VGROUP_WEIGHTS"}
    dt.vert_mapping = "POLYINTERP_NEAREST"
    dt.layers_vgroup_select_src = "ALL"
    dt.layers_vgroup_select_dst = "NAME"
    set_active(body)
    bpy.ops.object.modifier_apply(modifier=dt.name)
    bpy.data.objects.remove(proxy, do_unlink=True)
    arm_md = body.modifiers.new("Armature", "ARMATURE")
    arm_md.object = tgt
    body.parent = None

bpy.context.view_layer.update()
dg = bpy.context.evaluated_depsgraph_get()


def eval_coords(objs):
    dg = bpy.context.evaluated_depsgraph_get()
    co = []
    for o in objs:
        ev = o.evaluated_get(dg)
        me = ev.to_mesh()
        mw = o.matrix_world
        co += [mw @ v.co for v in me.vertices]
        ev.to_mesh_clear()
    return co


tgt.data.pose_position = "REST"
bpy.context.view_layer.update()
rest_co = eval_coords(meshes)

# ---------- 3. 重定向：逐骨骼对齐世界方向，保留扭转 ----------
log("[*] 套用姿势")
tgt.data.pose_position = "POSE"
for pb in tgt.pose.bones:
    pb.matrix_basis = Matrix.Identity(4)
bpy.context.view_layer.update()
Y = Vector((0, 1, 0))
src_w = src.matrix_world
tgt_w = tgt.matrix_world
tgt_w_inv = tgt_w.inverted()

# 站姿扶正：单张图识别的姿势会带上拍摄俯仰角（整个人前倾/后仰）。
# 把躯干（髋 → 颈）转到竖直；腿、手臂、头相对躯干的角度保持识别结果。
# （单图深度估计里腿的前后位置最不可靠，不用脚来定竖直。）坐、躺、跳跃等姿势应关闭（--upright 0）。
upright = Matrix.Identity(3)
if opts.get("upright", "1") != "0":
    def src_head(key):
        n = src_bones.get(key)
        return (src_w @ src.pose.bones[n].matrix).to_translation() if n else None
    hips = src_head("hips")
    neck = src_head("neck") or src_head("head")
    if hips and neck:
        axis = neck - hips
        tilt = math.degrees(axis.angle(Vector((0, 0, 1))))
        if 2.0 < tilt < 60.0:
            upright = axis.rotation_difference(Vector((0, 0, 1))).to_matrix()
            log(f"    站姿扶正：修正 {tilt:.0f}° 倾斜")
        elif tilt >= 60.0:
            result["warnings"].append(f"身体倾斜 {tilt:.0f}°，不像站姿，未做扶正")
matched = 0
for name in hierarchy(tgt):
    key = norm_bone(name)
    if key not in src_bones:
        continue
    sb = src.data.bones[src_bones[key]]
    spb = src.pose.bones[src_bones[key]]
    s_rest = (src_w @ sb.matrix_local).to_3x3().normalized()
    s_post = upright @ (src_w @ spb.matrix).to_3x3().normalized()
    t_rest = (tgt_w @ tgt.data.bones[name].matrix_local).to_3x3().normalized()
    delta = s_post @ s_rest.inverted()
    new = delta @ t_rest
    fix = (new @ Y).normalized().rotation_difference((s_post @ Y).normalized()).to_matrix()
    new = fix @ new
    pb = tgt.pose.bones[name]
    head = (tgt_w @ pb.matrix).to_translation()
    world = Matrix.Translation(head) @ new.to_4x4()
    pb.matrix = tgt_w_inv @ world
    bpy.context.view_layer.update()
    matched += 1
log(f"    对应骨骼 {matched} 根（模式：{'已绑定模型' if mode == 'rigged' else '自动绑定'}）")
if matched < 15:
    result["warnings"].append(f"只对应上 {matched} 根骨骼，姿势可能不完整")
posed_co = eval_coords(meshes)

# ---------- 4. ZBrush 用 OBJ：按原 OBJ 顶点顺序写回 ----------
if ORDER_REF:
    log("[*] 写出 ZBrush 用 OBJ（保持顶点顺序）")
    with open(ORDER_REF, "r", encoding="utf-8", errors="surrogateescape") as f:
        lines = f.readlines()
    orig = []
    for ln in lines:
        if ln.startswith("v "):
            p = ln.split()
            orig.append(Vector((float(p[1]), -float(p[3]), float(p[2]))))  # OBJ Y-up -> Blender Z-up
    if not orig:
        raise SystemExit("参考 OBJ 没有顶点")
    if ROT_Z:
        rz = Matrix.Rotation(ROT_Z, 3, "Z")
        orig = [rz @ v for v in orig]
    # 原 OBJ 与（可能来自 Mixamo 等的）绑定网格单位不同：按包围盒等比对齐
    o_lo, o_hi = Vector(map(min, *orig)), Vector(map(max, *orig))
    r_lo, r_hi = Vector(map(min, *rest_co)), Vector(map(max, *rest_co))
    k = (r_hi.z - r_lo.z) / max(o_hi.z - o_lo.z, 1e-9)
    o_c, r_c = (o_lo + o_hi) / 2, (r_lo + r_hi) / 2
    tree = KDTree(len(rest_co))
    for idx, v in enumerate(rest_co):
        tree.insert(v, idx)
    tree.balance()
    out_pts, worst = [], 0.0
    for v in orig:
        q = (v - o_c) * k + r_c
        _, idx, dist = tree.find(q)
        worst = max(worst, dist / k)
        p = (posed_co[idx] - r_c) / k + o_c
        if ROT_Z:
            p = Matrix.Rotation(-ROT_Z, 3, "Z") @ p
        out_pts.append(p)
    tol = (o_hi - o_lo).length * 1e-3
    if worst > tol:
        result["warnings"].append(
            f"OBJ 顶点映射最大偏差 {worst:.4g}（模型尺寸的 {worst / (o_hi - o_lo).length:.2%}），"
            "绑定网格可能被改过拓扑，ZBrush SubT 结果需检查")
    zb = os.path.join(OUT_DIR, f"{NAME}_ZBrush.obj")
    it = iter(out_pts)
    with open(zb, "w", encoding="utf-8", errors="surrogateescape", newline="") as f:
        for ln in lines:
            if ln.startswith("v "):
                p = next(it)
                rest = ln.split()[4:]  # 保留顶点色等附加字段
                f.write("v {:.6f} {:.6f} {:.6f}{}{}".format(
                    p.x, p.z, -p.y, (" " + " ".join(rest)) if rest else "",
                    "\r\n" if ln.endswith("\r\n") else "\n"))
            else:
                f.write(ln)
    result["zbrush_obj"] = zb
    result["obj_vertices"] = len(orig)

# ---------- 5. 摆好姿势的 GLB（应用骨架、落地） ----------
log("[*] 导出摆姿势模型")
for m in meshes:
    set_active(m)
    for md in list(m.modifiers):
        if md.type == "ARMATURE":
            bpy.ops.object.modifier_apply(modifier=md.name)
    m.parent = None
    m.matrix_world = m.matrix_world.copy()
lo, _ = world_bbox(meshes)
for m in meshes:
    m.matrix_world = Matrix.Translation((0, 0, -lo.z)) @ m.matrix_world
for o in list(bpy.data.objects):
    if o not in meshes:
        bpy.data.objects.remove(o, do_unlink=True)
set_active(meshes[0], meshes)
glb = os.path.join(OUT_DIR, f"{NAME}_posed.glb")
bpy.ops.export_scene.gltf(filepath=glb, export_format="GLB", use_selection=True,
                          export_apply=True, export_animations=False, export_skins=False)
result.update(ok=True, posed_glb=glb, mode=mode, matched_bones=matched)
if opts.get("json"):
    with open(opts["json"], "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
for w in result["warnings"]:
    log("[!] " + w)
log("[OK] " + glb)
