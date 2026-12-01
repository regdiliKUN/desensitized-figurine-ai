# -*- coding: utf-8 -*-
"""AI3D 几何细节移植的回归测试（P1-2 / P1-3 / P1-4）。

三条原则：
1. 默认参数下的行为必须与移植前**逐字节**一致——R29 的 info 字段、--height 的 Z 基准、
   print_diagnostic 原有 6 项输出都不能变。
2. 新参数只在显式指定时生效。
3. 每条移植都要对应 AI3D 的一个具体函数（keep_components / scale_plan / voxelShellWarning），
   测试名里写明来源，方便以后对照。
"""
import contextlib
import io
from pathlib import Path
import sys
import unittest

import numpy as np
import trimesh

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import convert_3d as convert


def _tetra():
    """trimesh 5.x 没有 creation.tetrahedron；手工构一个 4 面体并统一法线。"""
    m = trimesh.Trimesh(vertices=[[0, 0, 0], [1, 0, 0], [0, 1, 0], [0, 0, 1]],
                        faces=[[0, 1, 2], [0, 1, 3], [0, 2, 3], [1, 2, 3]], process=False)
    m.fix_normals()
    return m


def _shells():
    """主块 1280 面（icosphere subdiv 3）+ 中等件 80 面（subdiv 1，占主块 6.25%）+ 碎屑 4 面（四面体）。"""
    main = trimesh.creation.icosphere(subdivisions=3).apply_translation([0, 0, 0])
    prop = trimesh.creation.icosphere(subdivisions=1, radius=.5).apply_translation([5, 0, 0])
    dust = _tetra().apply_translation([-5, 0, 0])
    assert len(main.faces) == 1280 and len(prop.faces) == 80 and len(dust.faces) == 4
    return trimesh.util.concatenate([main, prop, dust])


class KeepPartsRatioTests(unittest.TestCase):
    """P1-2 ← AI3D blender/postprocess.py::keep_components（保留面数 >= 主块 × min_ratio 的独立部件）"""

    def test_default_keeps_only_largest_block_and_r29_fields_unchanged(self):
        mesh = _shells()
        cleaned, info = convert.drop_floating_parts(mesh)
        self.assertTrue(info["accepted"])
        self.assertEqual(info["keep_parts_ratio"], 0.0)
        self.assertEqual(info["connected_parts_before"], 3)
        self.assertEqual(info["removed_parts"], 2)
        self.assertEqual(info["removed_faces"], 84)
        self.assertEqual(info["faces_after"], 1280)
        self.assertEqual(cleaned.body_count, 1)
        self.assertIn("保留最大连通块", info["reason"])

    def test_ratio_keeps_substantial_parts_and_drops_dust(self):
        mesh = _shells()
        cleaned, info = convert.drop_floating_parts(mesh, keep_parts_ratio=0.05)
        self.assertTrue(info["accepted"])
        self.assertEqual(info["removed_parts"], 1)          # 四面体（0.3%）仍被剔
        self.assertEqual(info["removed_faces"], 4)
        self.assertEqual(info["faces_after"], 1280 + 80)     # 80 面道具（6.25%）保留
        self.assertEqual(cleaned.body_count, 2)
        self.assertEqual(info["keep_parts_ratio"], 0.05)
        self.assertIn("保留 2 个部件", info["reason"])

    def test_ratio_never_drops_main_block_even_if_threshold_exceeds_it(self):
        mesh = _shells()
        cleaned, info = convert.drop_floating_parts(mesh, keep_parts_ratio=1.0)
        self.assertTrue(info["accepted"])
        self.assertEqual(cleaned.body_count, 1)
        self.assertEqual(info["faces_after"], 1280)

    def test_single_body_short_circuit_untouched(self):
        sphere = trimesh.creation.icosphere(subdivisions=2)
        cleaned, info = convert.drop_floating_parts(sphere, keep_parts_ratio=0.5)
        self.assertTrue(info["accepted"])
        self.assertEqual(info["reason"], "已是单实体，无需剔除")
        self.assertEqual(info["main_body_face_ratio"], 1.0)


class HeightBasisTests(unittest.TestCase):
    """P1-3 ← AI3D blender/postprocess.py::scale_plan（Z_DOMINANT_RATIO=1.2）"""

    def test_default_z_basis_is_r29_behaviour(self):
        # 手办竖立：Z 是主方向，两种基准结果相同
        self.assertEqual(convert.height_basis_extent([60, 40, 150]), 150.0)
        self.assertEqual(convert.height_basis_extent([60, 40, 150], "auto"), 150.0)

    def test_auto_rescues_flat_relief(self):
        # 100×100×40 的浮雕：z 基准会按 40 缩放（放大 2.5 倍），auto 改按最大边 100
        self.assertEqual(convert.height_basis_extent([100, 100, 40]), 40.0)
        self.assertEqual(convert.height_basis_extent([100, 100, 40], "auto"), 100.0)

    def test_auto_is_largest_extent_and_subsumes_ai3d_threshold(self):
        # AI3D 原版 base = z if z > max(x,y)*1.2 else max(x,y,z)：z 过阈值时必然是最大边，
        # 两分支同值，所以恒等于 max(x,y,z)。auto 直接取最大边。
        for ext in ([150, 100, 180], [150, 100, 181], [150, 100, 118], [100, 100, 40]):
            self.assertEqual(convert.height_basis_extent(ext, "auto"), float(max(ext)), msg=ext)

    def test_degenerate_extent_returns_zero_not_crash(self):
        self.assertEqual(convert.height_basis_extent([0, 0, 0]), 0.0)
        self.assertEqual(convert.height_basis_extent([np.nan, 1, 1]), 0.0)
        self.assertEqual(convert.height_basis_extent([1, 1]), 0.0)


class ThinShellWarningTests(unittest.TestCase):
    """P1-4 ← AI3D blender/postprocess.py::build_report（voxelShellWarning）"""

    def _diagnose(self, mesh):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            ok = convert.print_diagnostic(mesh)
        return ok, buf.getvalue()

    def test_solid_box_reports_fill_ratio_without_warning(self):
        ok, out = self._diagnose(trimesh.creation.box([10, 20, 100]))
        self.assertTrue(ok)
        self.assertIn("实体填充率: 100.0%", out)
        self.assertNotIn("疑似薄壳", out)

    def test_thin_ring_triggers_shell_warning_but_not_failure(self):
        # 外径 100、内径 99、厚 1 的细环：体积 ≈ π×(50²−49.5²)×1 ≈ 156，包围盒 100×100×1 = 10000
        # → 填充率 ≈ 1.6%，命中 <2% 阈值。盒子不行——它天然填满自己的包围盒。
        ring = trimesh.creation.annulus(r_min=49.5, r_max=50, height=1, sections=96)
        self.assertTrue(ring.is_volume, "测试件本身必须是闭合实体")
        ok, out = self._diagnose(ring)
        self.assertTrue(ok, "薄壳只是警告，不能把水密模型判成失败")
        self.assertIn("疑似薄壳", out)
        self.assertIn("1.6%", out)

    def test_open_mesh_skips_fill_check(self):
        box = trimesh.creation.box([10, 10, 10])
        box.update_faces(np.arange(1, len(box.faces)))   # 去掉一个面 → 非水密
        ok, out = self._diagnose(box)
        self.assertFalse(ok)
        self.assertNotIn("实体填充率", out)
        self.assertNotIn("疑似薄壳", out)


class CliWiringTests(unittest.TestCase):
    """两个新参数在 argparse 层可达且默认值不改变旧行为"""

    def test_parser_defaults(self):
        import argparse
        src = (ROOT / "convert_3d.py").read_text(encoding="utf-8")
        self.assertIn('"--keep-parts-ratio", type=float, default=0.0', src)
        self.assertIn('"--height-basis", choices=["z", "auto"], default="z"', src)
        self.assertEqual(convert.SHELL_VOLUME_RATIO, 0.02)


if __name__ == "__main__":
    unittest.main()
