"""Control-center ownership, idle detection and GPU release regression tests."""
import http.client
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import control_server as cs
import vram_release as vr


class VramReleaseTests(unittest.TestCase):
    def test_queue_must_explicitly_be_idle(self):
        for payload, busy in [({}, True), ([], True), (None, True),
                              ({"queue_running": [], "queue_pending": [1]}, True),
                              ({"queue_running": [], "queue_pending": []}, False)]:
            with mock.patch.object(vr, "_get_json", return_value=payload):
                self.assertEqual(vr.comfyui_busy(), busy)
        with mock.patch.object(vr, "_get_json", side_effect=TimeoutError):
            self.assertTrue(vr.comfyui_busy())

    def test_external_service_and_busy_process_are_preserved(self):
        with mock.patch.object(vr, "gpu_usage"), mock.patch.object(vr, "_post_json") as post:
            with self.assertRaises(ValueError):
                vr.release("full")
            proc = mock.Mock()
            with mock.patch.object(vr, "comfyui_busy", return_value=True), self.assertRaises(ValueError):
                vr.release("full", listener=proc)
            proc.terminate.assert_not_called()
            post.assert_not_called()

    def test_soft_release_only_contacts_owned_comfy_and_measures_usage(self):
        with mock.patch.object(vr, "gpu_usage", side_effect=[{"used_mb": 2000}, {"used_mb": 500, "total_mb": 8000}]), \
             mock.patch.object(vr, "comfyui_busy", return_value=False), \
             mock.patch.object(vr.time, "sleep"), mock.patch.object(vr, "_post_json") as post:
            proc = mock.Mock()
            data = vr.release("soft", listener=proc)
            post.assert_called_once_with(vr.COMFY + "/free", {"unload_models": True,"free_memory": True})
            proc.terminate.assert_not_called()
            self.assertEqual(data["freed_mb"], 1500)

    def test_full_release_only_terminates_owned_listener(self):
        proc = mock.Mock(pid=723)
        with mock.patch.object(vr, "gpu_usage", return_value=None), \
             mock.patch.object(vr, "comfyui_busy", return_value=False), mock.patch.object(vr.time, "sleep"):
            report = vr.release("full", listener=proc)
        self.assertEqual(report["comfyui_stopped_pids"], [723])
        proc.terminate.assert_called_once()
        proc.wait.assert_called_once()

    def test_bad_mode_rejected(self):
        with self.assertRaises(ValueError):
            vr.release("everything")


class ControlApiTests(unittest.TestCase):
    def setUp(self):
        cs.pages.clear()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(mock.patch.object(cs, "CACHE", Path(tmp.name)))
        self.server = cs.http.server.ThreadingHTTPServer(("127.0.0.1", 0), cs.Handler)
        threading.Thread(target=self.server.serve_forever,daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def post(self, path, data):
        port = self.server.server_port
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
        self.addCleanup(conn.close)
        conn.request("POST", cs.PREFIX + path, json.dumps(data),
                     {"Content-Type":"application/json", "Origin":f"http://127.0.0.1:{port}"})
        res = conn.getresponse()
        return res.status, json.loads(res.read())

    def test_busy_job_blocks_release(self):
        with mock.patch.object(cs, "_job_running", return_value=True), mock.patch.object(vr, "release") as rel:
            status, body = self.post("/api/release_vram", {"mode":"full"})
        self.assertEqual(status, 400)
        rel.assert_not_called()

    def test_each_page_has_a_separate_close_grace_period(self):
        with mock.patch.object(cs, "owned_comfy", mock.Mock()), \
             mock.patch.object(cs, "release_vram") as rel, mock.patch.object(vr, "comfyui_busy", return_value=False):
            with mock.patch.object(cs.time, "monotonic", return_value=1000):
                cs.page_event("still-open", True)
                self.post("/api/page_closed", {"tab":"closed", "auto":True})
            with mock.patch.object(cs.time, "monotonic", return_value=1030):
                cs.check_idle()
                rel.assert_not_called()
                self.post("/api/page_closed", {"tab":"still-open", "auto":True})
            with mock.patch.object(cs.time, "monotonic", return_value=1060):
                cs.check_idle()
                cs.check_idle()
            rel.assert_called_once()

    def test_opt_out_and_queue_timeout_block_auto_release(self):
        with mock.patch.object(cs, "owned_comfy", mock.Mock()), \
             mock.patch.object(cs, "release_vram") as rel, mock.patch.object(vr, "comfyui_busy", return_value=True):
            with mock.patch.object(cs.time, "monotonic", return_value=1000):
                cs.page_event("a", False, closed=True)
            with mock.patch.object(cs.time, "monotonic", return_value=1300):
                cs.check_idle()
                cs.page_event("b", True)
            with mock.patch.object(cs.time, "monotonic", return_value=1510):
                cs.check_idle()
            rel.assert_not_called()
