import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import numpy as np
import trimesh
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import convert_3d as convert
import print_publication as publication


def _missing(*modules):
    """底座（manifold3d）与抽壳（vtkmodules）只在生产解释器 ~/.venvs/cadquery 里装着；
    ComfyUI venv 没有这两项。缺依赖时应当 skip 并说明原因，而不是让 3 个几何测试
    用 ModuleNotFoundError 假红——那会把"环境不对"误读成"功能坏了"。"""
    import importlib.util
    return [m for m in modules if importlib.util.find_spec(m) is None]


NEEDS_MANIFOLD = unittest.skipIf(_missing("manifold3d"), "需要 manifold3d（用 ~/.venvs/cadquery 的 python 跑）")
NEEDS_VTK = unittest.skipIf(_missing("vtkmodules"), "需要 vtkmodules（用 ~/.venvs/cadquery 的 python 跑）")


def convert_command(source, dest, *options):
    return [sys.executable, str(ROOT / "convert_3d.py"), str(source), "--to", "stl",
            "--out-dir", str(dest), "--no-diagnose", "--no-blender-repair", *options]


class PrintGeometryTests(unittest.TestCase):
    @NEEDS_MANIFOLD
    def test_offset_model_keeps_placement_and_connected_base(self):
        model = trimesh.creation.box([10, 20, 100]).apply_translation([100, 80, 50])
        base, _ = convert.add_base_plate(model)
        self.assertEqual(base.body_count, 1)
        self.assertTrue(base.is_volume)
        np.testing.assert_allclose(base.bounds.mean(axis=0), [100, 80, 50], atol=.01)
        voxels, pitch = convert.solidify(model, pitch_ratio=.04)
        np.testing.assert_allclose(voxels.bounds, model.bounds, atol=pitch)

    def test_positive_height_axis_is_up(self):
        for axis in [0, 1]:
            extents = [1, 1, 1]
            extents[axis] = 10
            model = trimesh.creation.box(extents)
            top = np.argmax(model.vertices[:, axis])
            upright, _ = convert.orient_upright(model)
            self.assertAlmostEqual(upright.vertices[top, 2], 10)

    @NEEDS_VTK
    def test_exported_shell_has_distance_based_walls_and_an_open_drain(self):
        model = trimesh.creation.box([10, 20, 100]).apply_translation([100, 80, 50])
        hollow, _ = convert.hollow_mesh(model, .03)
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "shell.stl"
            hollow.export(path)
            shell = trimesh.load_mesh(path)
        self.assertTrue(shell.is_volume)
        self.assertEqual(shell.body_count, 1)
        crosses = shell.ray.intersects_location([[80, 80, 55]], [[1, 0, 0]])[0]
        wall = np.linalg.norm(model.extents) * .03
        xs = np.sort(crosses[:, 0])
        np.testing.assert_allclose([xs[1]-xs[0], xs[3]-xs[2]], wall, atol=.45)
        up = shell.ray.intersects_location([[100, 80, -10]], [[0, 0, 1]])[0]
        self.assertEqual(len(up), 2)
        self.assertGreater(up[:, 2].min(), 90)

    @NEEDS_MANIFOLD
    def test_repairable_open_model_can_still_get_a_base(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "figure.ply"
            mesh = trimesh.creation.box([10, 20, 100])
            mesh.update_faces(np.arange(1, len(mesh.faces)))
            mesh.export(path)
            out = Path(d) / "out"
            run = subprocess.run(convert_command(path, out, "--base", ".03"),
                                 capture_output=True, timeout=60)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            model = trimesh.load_mesh(out / "figure.stl")
            self.assertTrue(model.is_volume)
            self.assertEqual(model.body_count, 1)


class PrintPublicationTests(unittest.TestCase):
    def test_rejection_leaves_official_package_intact(self):
        with tempfile.TemporaryDirectory() as d:
            source, out = Path(d) / "figure.glb", Path(d) / "good"
            mesh = trimesh.creation.box([10, 20, 100])
            mesh.export(source)
            cmd = convert_command(source, out, "--strict-single-body", "--no-orient")
            self.assertEqual(subprocess.run(cmd, capture_output=True).returncode, 0)
            previous = {f.name: f.read_bytes() for f in out.iterdir()}
            extra = mesh.copy().apply_translation([20, 0, 0])
            trimesh.util.concatenate([mesh, extra]).export(source)
            self.assertNotEqual(subprocess.run(cmd, capture_output=True).returncode, 0)
            self.assertTrue(all((out / name).read_bytes() == value for name, value in previous.items()))
            mesh.export(source)
            ref = Path(d) / "ref.png"
            image = Image.new("RGBA", (200, 200))
            ImageDraw.Draw(image).rectangle([75, 15, 125, 185], fill="black")
            image.save(ref)
            result = subprocess.run(cmd + ["--ref-image", str(ref), "--min-iou", ".2"],
                                    capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            report = next(out.glob("failed_runs/*/figure_fidelity.json"))
            self.assertIs(json.loads(report.read_text(encoding="utf-8"))["verdict"]["pass"], False)
            self.assertTrue(all((out / name).read_bytes() == value for name, value in previous.items()))

    def test_mid_publish_failure_rolls_back_every_artifact(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            src = root / "staged"
            src.write_bytes(b"new")
            manifest = root / "p_manifest.json"
            outputs = dict.fromkeys([root / "p.stl", root / "p.json", manifest], src)
            for dest in outputs:
                dest.write_bytes(b"old")
            install = publication._install

            def inject(source, dest):
                if source == src and dest.suffix == ".json":
                    raise OSError("simulated write error")
                return install(source, dest)

            with mock.patch.object(publication, "_install", inject), self.assertRaises(OSError):
                publication.publish(root, outputs, manifest)
            self.assertTrue(all(dest.read_bytes() == b"old" for dest in outputs))

    def test_concurrent_runs_leave_one_matching_manifest(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "published"
            procs = []
            for i in (1, 2):
                src = Path(d) / f"mesh{i}.glb"
                trimesh.creation.box([10, 20, 50 * i]).export(src)
                procs.append(subprocess.Popen(convert_command(src, out, "--out-prefix", "shared"),
                                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE))
            for proc in procs:
                _, error = proc.communicate(timeout=60)
                self.assertEqual(proc.returncode, 0, error)
            record = json.loads((out / "shared_manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(record["outputs"][0]["sha256"], hashlib.sha256((out / "shared.stl").read_bytes()).hexdigest())
