# -*- coding: utf-8 -*-
"""工具生命周期回归：显存清理、启动互斥、视图参数边界。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import fig  # noqa: E402


class _Resp:
    def __init__(self, body=b"{}"):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return self.body

    def close(self):
        return None


class TestCleanup(unittest.TestCase):
    def tearDown(self):
        fig._CLEANUP_DONE = False

    def test_external_cleanup_does_not_touch_comfy(self):
        with mock.patch.object(fig, "_OWNED_COMFY_PROC", None), \
             mock.patch.object(fig.urllib.request, "urlopen") as network:
            fig._cleanup_comfyui_on_exit()
        network.assert_not_called()

    def test_only_the_owned_listener_can_be_stopped_when_queue_is_idle(self):
        proc = mock.Mock()
        listener = mock.Mock()
        with mock.patch.object(fig, "_OWNED_COMFY_PROC", proc), \
             mock.patch("local_runtime.owned_comfy_listener", return_value=listener), \
             mock.patch.object(fig, "_comfyui_queue_idle", side_effect=[False, True]):
            fig._stop_owned_comfyui()
            listener.terminate.assert_not_called()
            fig._stop_owned_comfyui()
        listener.terminate.assert_called_once()

    def test_queue_idle_returns_false_on_network_error(self):
        with mock.patch.object(fig.urllib.request, "urlopen", side_effect=OSError("offline")):
            self.assertFalse(fig._comfyui_queue_idle())

    def test_queue_idle_requires_both_lists_empty(self):
        body = json.dumps({"queue_running": [], "queue_pending": []}).encode()
        with mock.patch.object(fig.urllib.request, "urlopen", return_value=_Resp(body)):
            self.assertTrue(fig._comfyui_queue_idle())
        body = json.dumps({"queue_running": [1], "queue_pending": []}).encode()
        with mock.patch.object(fig.urllib.request, "urlopen", return_value=_Resp(body)):
            self.assertFalse(fig._comfyui_queue_idle())


class TestViewArgs(unittest.TestCase):
    def test_same_file_cannot_be_two_views(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "a.png")
            with open(p, "wb") as f:
                f.write(b"x")
            with self.assertRaises(ValueError):
                fig._parse_mv_refs([f"front={p}", f"left={p}"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
