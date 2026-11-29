# -*- coding: utf-8 -*-
"""AI3D 工程契约移植的回归测试（P0-2 错误码 / P0-5 结构化进度）。

P0-2 ← AI3D errors.mjs（稳定 E_* 码 + 可执行 hint）
P0-5 ← AI3D blender/postprocess.py 的 PROGRESS 标记 + PROGRESS_SEQUENCE 单调递增约束
"""
import contextlib
import io
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import control_server
import convert_3d
import fig
import job_runner


class ErrorContractTests(unittest.TestCase):
    """P0-2：错误响应 = {error, code, hint}，且 FigError 仍是 ValueError"""

    def test_fig_error_is_a_value_error_for_backward_compat(self):
        e = control_server.FigError('x', 'E_JOB_BUSY')
        self.assertIsInstance(e, ValueError)
        self.assertEqual(str(e), 'x')
        self.assertEqual((e.code, e.hint), ('E_JOB_BUSY', ''))

    def test_payload_with_code_and_default_hint(self):
        p = control_server._error_payload(control_server.FigError('已有任务正在运行', 'E_JOB_BUSY'))
        self.assertEqual(p['error'], '已有任务正在运行')
        self.assertEqual(p['code'], 'E_JOB_BUSY')
        self.assertEqual(p['hint'], control_server.ERROR_CODES['E_JOB_BUSY'])

    def test_explicit_hint_overrides_default(self):
        p = control_server._error_payload(control_server.FigError('x', 'E_JOB_BUSY', '自定义'))
        self.assertEqual(p['hint'], '自定义')

    def test_plain_value_error_falls_back_to_generic_code(self):
        # 107 个 raise ValueError 里只接了最常见的一批；其余必须仍能被序列化，不能崩
        p = control_server._error_payload(ValueError('随便什么'))
        self.assertEqual(p['code'], 'E_BAD_REQUEST')
        self.assertEqual(p['error'], '随便什么')
        self.assertTrue(p['hint'])

    def test_arbitrary_exception_never_crashes_payload(self):
        p = control_server._error_payload(RuntimeError('boom'))
        self.assertEqual(p['code'], 'E_BAD_REQUEST')
        self.assertEqual(p['error'], 'boom')

    def test_every_code_used_has_an_entry(self):
        import re
        src = (ROOT / 'control_server.py').read_text(encoding='utf-8')
        used = set(re.findall(r"raise FigError\([^\n]*?'(E_[A-Z_]+)'", src))
        self.assertTrue(used, '应至少接入了若干错误码')
        missing = used - set(control_server.ERROR_CODES)
        self.assertEqual(missing, set(), f'这些码没有默认提示: {missing}')

    def test_known_sites_are_coded(self):
        src = (ROOT / 'control_server.py').read_text(encoding='utf-8')
        self.assertIn("raise FigError('已有任务正在运行', 'E_JOB_BUSY')", src)
        self.assertIn("raise FigError('请求过大', 'E_REQUEST_TOO_LARGE')", src)
        self.assertNotIn("raise ValueError('已有任务正在运行')", src)

    def test_frontend_surfaces_hint_and_progress(self):
        html = (ROOT / '启动器.html').read_text(encoding='utf-8')
        self.assertIn('result.hint', html)
        self.assertIn('state.progress.pct', html)


class ProgressProtocolTests(unittest.TestCase):
    """P0-5：[FIG_PROGRESS] 行协议——解析、单调、容错"""

    def _emit(self, pct, stage):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            convert_3d.emit_progress(pct, stage)
        return buf.getvalue().splitlines()[-1]

    def test_emit_format_is_parseable(self):
        line = self._emit(35, 'Blender 修复')
        self.assertTrue(line.startswith('[FIG_PROGRESS] '))
        state = {}
        self.assertTrue(job_runner.progress(line, state))
        self.assertEqual(state['progress'], {'pct': 35, 'stage': 'Blender 修复'})

    def test_fig_and_convert_emit_same_protocol(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            fig.emit_progress(40, '图生 3D')
        state = {}
        self.assertTrue(job_runner.progress(buf.getvalue().strip(), state))
        self.assertEqual(state['progress']['pct'], 40)

    def test_non_progress_lines_are_ignored(self):
        state = {}
        for line in ('[*] 普通日志', '[FIG_ARTIFACT] {"kind":"image"}', '', '[FIG_PROGRESS] not json'):
            self.assertFalse(job_runner.progress(line, state))
        self.assertNotIn('progress', state)

    def test_percentage_is_monotonic_non_decreasing(self):
        state = {}
        for pct, stage in ((30, 'a'), (58, 'b'), (20, 'c'), (58, 'd'), (96, 'e')):
            job_runner.progress(json.dumps({'pct': pct, 'stage': stage}).join(['[FIG_PROGRESS] ', '']), state)
        self.assertEqual(state['progress'], {'pct': 96, 'stage': 'e'})

    def test_out_of_range_or_empty_stage_rejected(self):
        state = {}
        for entry in ({'pct': 101, 'stage': 'x'}, {'pct': -1, 'stage': 'x'},
                      {'pct': 10, 'stage': ''}, {'pct': 10, 'stage': 'y' * 81}, {'pct': 'abc', 'stage': 'x'}):
            line = '[FIG_PROGRESS] ' + json.dumps(entry)
            self.assertFalse(job_runner.progress(line, state), msg=entry)
        self.assertNotIn('progress', state)

    def test_emit_never_raises_on_odd_input(self):
        for pct, stage in ((None, None), ('x', 1), (35.7, 'ok')):
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    convert_3d.emit_progress(pct, stage)
            except Exception as exc:  # noqa: BLE001
                self.fail(f'emit_progress 不应抛错: {exc!r}')

    def test_convert_3d_marks_all_stages_in_order(self):
        import re
        src = (ROOT / 'convert_3d.py').read_text(encoding='utf-8')
        pcts = [int(x) for x in re.findall(r'emit_progress\((\d+), ', src)]
        self.assertGreaterEqual(len(pcts), 7)
        self.assertEqual(pcts, sorted(pcts), 'convert_3d 的阶段百分比必须按执行顺序递增')
        self.assertEqual(pcts[-1], 100)

    def test_fig_marks_pipeline_phases_in_order(self):
        # 源码里 cmd_all 排在 cmd_auto 之前，但执行顺序是 auto(4) → all(10/40/75)；
        # 所以按集合断言：四个阶段、互不重复、严格递增。
        import re
        src = (ROOT / 'fig.py').read_text(encoding='utf-8')
        pcts = sorted(int(x) for x in re.findall(r'emit_progress\((\d+), ', src))
        self.assertEqual(pcts, [4, 10, 40, 75])


if __name__ == "__main__":
    unittest.main()
