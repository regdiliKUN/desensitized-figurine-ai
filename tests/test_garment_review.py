import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "garment" / "gc_pipeline"))
try:
    import numpy as np
    import trimesh
    import yaml
    import delivery
    import fill_params
    import garment_cli
    import qc
    import qc_loop
    from lolita import finish
except ImportError as exc:
    raise unittest.SkipTest(f"需要服装虚拟环境：{exc}")


def save(path, data):
    path.write_text(json.dumps(data), encoding="utf-8")


class GarmentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()

    def files(self, directory, open_body=False):
        detail = directory / "parts_detail"
        detail.mkdir(parents=True)
        body, dress = trimesh.creation.box(), trimesh.creation.box()
        dress.apply_translation([4, 0, 0])
        if open_body:
            body.update_faces(range(11))
        body.export(directory / "body.stl")
        dress.export(directory / "dress.stl")
        dress.export(detail / "dress_cloth.stl")
        combined = directory / "figure_195mm.stl"
        trimesh.util.concatenate([body, dress]).export(combined)
        export = {"mode": "parts", "height_mm":195, "stl":str(combined),
                  "parts":{k:str(directory / f"{k}.stl") for k in ("body", "dress")},
                  "layer_stats":{"dress":{"lace_bands":0}}}
        save(directory / "export_report.json", export)
        return export

    def test_delivered_open_body_cannot_pass(self):
        export = self.files(self.root, open_body=True)
        gpu = mock.Mock()
        gpu.internal_faces.side_effect = lambda m: np.zeros(len(m.faces), dtype=bool)
        gpu.wall_thickness_union.side_effect = lambda m, pts, normals: np.ones(len(pts))
        gpu.signed_distance.side_effect = lambda body, pts, radius: np.ones(len(pts))
        with mock.patch.dict(sys.modules, gpu_dist=gpu):
            geo = qc.geometry_qc_parts(self.root, export)
        self.assertFalse(geo["watertight"])
        self.assertFalse(geo["part_checks"]["body"]["watertight"])
        self.assertEqual(geo["components"], 2)
        self.assertTrue(qc.score_and_fixes(geo, [], {})[1])

    def test_geometry_evidence_required_and_tied_to_actual_parts(self):
        export = self.files(self.root)
        self.assertEqual(set(qc.part_evidence(self.root, export)), {"dress"})
        detail = self.root / "parts_detail/dress_cloth.stl"
        detail.unlink()
        with self.assertRaises(FileNotFoundError):
            qc.part_evidence(self.root, export)
        detail.write_bytes((self.root / "body.stl").read_bytes())
        with self.assertRaisesRegex(ValueError, "明细"):
            qc.part_evidence(self.root, export)
        detail.write_bytes((self.root / "dress.stl").read_bytes())
        (self.root / "figure_195mm.stl").write_bytes(detail.read_bytes())
        with self.assertRaisesRegex(ValueError, "合体"):
            qc.part_evidence(self.root, export)

    def test_cache_keys_body_and_settings(self):
        body = trimesh.creation.box()
        cache = self.root / "body__smooth.obj"
        first = finish.smooth_body(body, cache, subdiv=0)
        body.apply_translation([3, 0, 0])
        second = finish.smooth_body(body, cache, subdiv=0)
        self.assertFalse(np.allclose(first.bounds, second.bounds))
        repeated = finish.smooth_body(body, cache, subdiv=0)
        np.testing.assert_allclose(second.bounds, repeated.bounds)
        new = finish.smooth_body(body, cache, subdiv=1)
        self.assertGreater(len(new.faces), len(second.faces))

    def test_delivery_failed_changed_and_passed(self):
        run, dest = self.root / "round", self.root / "final"
        export = self.files(run)
        qc_report = {"passed":False, "issues":["broken"], "checked_files":delivery.checked_files(run, export)}
        save(run / "qc_report.json", qc_report)
        with self.assertRaisesRegex(ValueError, "broken"):
            delivery.publish(run, dest, "example")
        self.assertFalse(dest.exists())
        qc_report.update(passed=True, issues=[])
        save(run / "qc_report.json", qc_report)
        body = run / "body.stl"
        original = body.read_bytes()
        body.write_bytes(b"bad")
        with self.assertRaisesRegex(ValueError, "已改变"):
            delivery.publish(run, dest, "example")
        self.assertEqual(list(dest.iterdir()), [])
        body.write_bytes(original)
        stl, parts = delivery.publish(run, dest, "example")
        self.assertEqual(stl.read_bytes(), Path(export["stl"]).read_bytes())
        self.assertEqual(len(parts), 2)
        self.assertTrue((stl.parent / "qc_report.json").is_file())
        with self.assertRaises(OSError):
            delivery.publish(run, dest, "example")

    def loop(self, fail_qc=False):
        design = self.root / "sample.yaml"
        design.write_text("lolita: {export: {wall_mm: 1.0}}", encoding="utf-8")
        loop = self.root / "loop"
        def child(args, _log):
            if args[1] == "run_design.py":
                target = Path(args[args.index("--run-dir") + 1])
                self.files(target)
                (target / "design_override.yaml").write_bytes(design.read_bytes())
                (target / "leg.obj").touch()
            elif args[1] == "export_print.py":
                target = Path(args[2])
                self.assertFalse((target / "qc_report.json").exists())
                self.files(target)
                (target / "figure_195mm.stl").write_bytes(b"round2")
            elif args[1] == "qc.py":
                target = Path(args[2])
                score = 90 if target.name == "round1" else 80
                save(target / "qc_report.json", {"passed":False, "score":score, "issues":["thin"],
                                                  "fixes":{"export.wall_mm":"+0.2"}})
                if fail_qc and score == 80:
                    return 1
            return 0
        with mock.patch.object(qc_loop, "run", side_effect=child), mock.patch.object(
                sys, "argv", ["qc_loop.py", str(design), "--body", "body", "--loop-dir", str(loop)]):
            code = qc_loop.main()
        return code, loop

    def test_best_round_keeps_matching_files(self):
        code, loop = self.loop()
        self.assertEqual(code, 2)
        best = json.loads((loop / "qc_loop_summary.json").read_text())["best"]
        self.assertEqual(Path(best["run_dir"]), loop / "round1")
        self.assertNotEqual(Path(best["stl"]).read_bytes(), b"round2")
        self.assertEqual(json.loads((Path(best["run_dir"]) / "qc_report.json").read_text())["score"], 90)

    def test_failed_qc_process_never_scores_its_output(self):
        code, loop = self.loop(fail_qc=True)
        self.assertEqual(code, 1)
        self.assertFalse((loop / "qc_loop_summary.json").exists())

    def test_fill_requests_do_not_unload_models(self):
        img = self.root / "test.png"
        img.write_bytes(b"image")
        calls = []
        def reply(request, timeout):
            calls.append(json.loads(request.data))
            return io.BytesIO(b'{"response":"{}"}')
        with mock.patch.object(fill_params, "_model", None), mock.patch.object(
                fill_params.urllib.request, "urlopen", side_effect=reply):
            fill_params._gen("question", img)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["model"], fill_params.MODELS[0])
        self.assertEqual(calls[0]["keep_alive"], "30s")

    def test_cli_reads_exact_round_and_pose_and_gates_publication(self):
        (self.root / "designs").mkdir()
        for with_pose, final_pass in [(False, False), (True, False), (True, True)]:
            dest = self.root / f"out_{with_pose}_{final_pass}"
            def child(args):
                if args[1] == "fill_params.py":
                    tag = args[args.index("--name") + 1]
                    save(self.root / "designs" / f"auto_{tag}.yaml", {"template_params":{}})
                elif args[1] == "qc_loop.py":
                    loop = Path(args[args.index("--loop-dir") + 1])
                    rd = loop / "round1"
                    self.files(rd)
                    best = {"run_dir":str(rd), "score":75, "passed":False, "issues":["thin"]}
                    save(rd / "qc_report.json", best)
                    save(loop / "qc_loop_summary.json", {"best":best})
                    return 2, []
                elif args[1] == "pose_transition.py":
                    selected = Path(args[2]) / "pose_chosen"
                    export = self.files(selected)
                    save(selected / "qc_report.json", {"score":90, "passed":final_pass, "issues":[],
                                                       "checked_files":delivery.checked_files(selected, export)})
                    save(Path(args[args.index("--result-file")+1]), {"run_dir":str(selected)})
                    return (0 if final_pass else 2), []
                return 0, []
            argv = ["garment_cli.py", "--body", "model", "--art", "art.png", "--out-dir", str(dest)]
            if with_pose:
                argv += ["--pose", "example"]
            with mock.patch.object(garment_cli, "HERE", self.root), mock.patch.object(garment_cli, "OUT", self.root), \
                 mock.patch.object(garment_cli, "prepare_body", return_value=("body", "source.mb")), \
                 mock.patch.object(garment_cli, "ensure_ollama", return_value=True), \
                 mock.patch.object(garment_cli, "run", side_effect=child), mock.patch.object(sys, "argv", argv), \
                 contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(garment_cli.main(), 0 if final_pass else 1)
            self.assertEqual(dest.exists(), final_pass)


if __name__ == "__main__":
    unittest.main()
