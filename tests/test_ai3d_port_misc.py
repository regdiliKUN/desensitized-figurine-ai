# -*- coding: utf-8 -*-
"""AI3D 非几何细节移植的回归测试（P1-5 caption 解析容错 / P1-7 可打印性提示）。

P1-5 ← AI3D multimodal.mjs::parseCaption（fenced JSON / 引导语 / 中英字段名）
P1-7 ← AI3D multimodal.mjs::PROMPT_RULES（命中只警告不拦截）
"""
import contextlib
import io
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import control_server
import fig


class CaptionJsonParsingTests(unittest.TestCase):
    """P1-5：_parse_caption_json 必须比旧版 json.loads 宽容，但不能把垃圾解析成'成功'"""

    def test_plain_json_still_works(self):
        d = control_server._parse_caption_json('{"subject": ["1girl"], "pose": ["standing"]}')
        self.assertEqual(d, {"subject": ["1girl"], "pose": ["standing"]})

    def test_fenced_json(self):
        d = control_server._parse_caption_json('```json\n{"subject": ["silver hair"]}\n```')
        self.assertEqual(d, {"subject": ["silver hair"]})

    def test_preamble_then_fenced_json(self):
        text = '好的，这是识别结果：\n```json\n{"clothing": ["sailor uniform"]}\n```\n以上。'
        d = control_server._parse_caption_json(text)
        self.assertEqual(d, {"clothing": ["sailor uniform"]})

    def test_bare_brace_block_without_fence(self):
        d = control_server._parse_caption_json('result: {"hair_and_face": ["red eyes"]} done')
        self.assertEqual(d, {"hair_and_face": ["red eyes"]})

    def test_chinese_field_names_are_mapped(self):
        d = control_server._parse_caption_json('{"主体": ["1girl"], "服装": ["泳装"], "配饰": "泳圈"}')
        self.assertEqual(d["subject"], ["1girl"])
        self.assertEqual(d["clothing"], ["泳装"])
        self.assertEqual(d["accessories"], ["泳圈"])   # 单个字符串也包成 list

    def test_string_value_becomes_single_item_list(self):
        d = control_server._parse_caption_json('{"style_and_composition": "anime style"}')
        self.assertEqual(d, {"style_and_composition": ["anime style"]})

    def test_unknown_fields_are_dropped_not_errors(self):
        d = control_server._parse_caption_json('{"confidence": 0.9, "subject": ["x"]}')
        self.assertEqual(d, {"subject": ["x"]})

    def test_garbage_returns_none_instead_of_raising(self):
        for bad in ("", "not json at all", "[1,2,3]", "```json\n{broken\n```", '{"unknown": 1}'):
            self.assertIsNone(control_server._parse_caption_json(bad), msg=bad)

    def test_end_to_end_with_clean_caption(self):
        details = control_server._parse_caption_json(
            '```json\n{"主体": ["银发, 红瞳"], "头发与面部": ["silver hair"]}\n```')
        prompt = control_server.clean_caption(details)
        self.assertIn("银发", prompt)
        self.assertIn("silver hair", prompt)


class DomainWarningTests(unittest.TestCase):
    """P1-7：可打印性提示——只警告、不拦截、不误伤常见二次元描述"""

    def test_clean_description_has_no_warning(self):
        self.assertEqual(fig.prompt_domain_warnings("银发红瞳双马尾少女，穿水手服，全身立绘，背景纯白"), [])
        self.assertEqual(fig.prompt_domain_warnings("1girl, sailor uniform, white background"), [])

    def test_thin_feature_is_flagged(self):
        codes = {c for c, _, _ in fig.prompt_domain_warnings("手持铁链的战士")}
        self.assertIn("THIN_FEATURE", codes)
        codes = {c for c, _, _ in fig.prompt_domain_warnings("a whip and a chain")}
        self.assertIn("THIN_FEATURE", codes)

    def test_normal_hair_is_not_flagged(self):
        # AI3D 原规则含「头发丝」；连着头皮的头发不是独立细长结构，这里故意不匹配
        self.assertEqual(fig.prompt_domain_warnings("银发红瞳双马尾少女，穿水手服"), [])

    def test_transparent_or_glowing_is_flagged(self):
        codes = {c for c, _, _ in fig.prompt_domain_warnings("水晶玻璃质感的水晶龙")}
        self.assertIn("NON_PRINTABLE_MATERIAL", codes)
        codes = {c for c, _, _ in fig.prompt_domain_warnings("glowing crystal sword")}
        self.assertIn("NON_PRINTABLE_MATERIAL", codes)

    def test_print_domain_warnings_never_raises(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            fig.print_domain_warnings(None)
            fig.print_domain_warnings(12345)
            fig.print_domain_warnings("铁链 + 透明玻璃")
        self.assertEqual(fig.print_domain_warnings(None), None)
        self.assertIn("可打印性提示", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
