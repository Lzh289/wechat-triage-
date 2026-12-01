"""微信联系人标签的解析与使用。

标签的存储位置是逆向出来的（2026-12 实测，微信 4.2.x）：
  - `contact_label` 表：标签 id → 名称
  - `contact.extra_buffer` protobuf 的**字段 30**：逗号分隔的标签 id 字符串

真实样本（脱敏）：
  备注「张三」→ "11" → 初中同学
  备注「舅舅」→ "1,4" → 舅舅 + 非同学
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from wechat_triage import config as cfgmod
from wechat_triage.pipeline import resolve_label
from wechat_triage.source import _pb_field, _pb_fields
from wechat_triage.store import Store


def encode_varint(n):
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def make_field(field_no, payload: bytes):
    return encode_varint((field_no << 3) | 2) + encode_varint(len(payload)) + payload


class TestProtoHelpers(unittest.TestCase):
    def test_extracts_field_30(self):
        """真实数据形态：字段 30 里是标签 id 字符串。"""
        blob = make_field(2, b"\x49\x53") + make_field(30, b"11") + make_field(37, b"")
        self.assertEqual(_pb_field(blob, 30), b"11")

    def test_multiple_labels(self):
        blob = make_field(30, b"4,7")
        self.assertEqual(_pb_field(blob, 30), b"4,7")

    def test_missing_field_returns_empty(self):
        self.assertEqual(_pb_field(make_field(2, b"IS"), 30), b"")

    def test_truncated_blob_is_safe(self):
        self.assertEqual(_pb_field(b"\xfa\x01\x05ab", 30), b"")   # 声称 5 字节但只有 2
        self.assertEqual(_pb_fields(b""), [])


class TestResolveLabel(unittest.TestCase):
    def setUp(self):
        import tempfile
        self._dir = tempfile.TemporaryDirectory()
        self.store = Store(os.path.join(self._dir.name, "t.db"))
        self.cfg = cfgmod.normalize({
            "labels": {"同学": {"base": 60}, "舅舅": {"base": 90}},
            "assignments": {},
        })

    def tearDown(self):
        self.store.close()
        self._dir.cleanup()

    def test_manual_assignment_by_username_wins(self):
        self.store.replace_contact_tags({"wxid_x": ["网友"]})
        self.cfg["assignments"]["wxid_x"] = "舅舅"
        self.assertEqual(resolve_label(self.cfg, self.store, "某人", "wxid_x"), "舅舅")

    def test_manual_assignment_by_name(self):
        self.cfg["assignments"]["某人"] = "同学"
        self.assertEqual(resolve_label(self.cfg, self.store, "某人", "wxid_x"), "同学")

    def test_falls_back_to_wechat_tag(self):
        self.store.replace_contact_tags({"wxid_x": ["舅舅", "非同学"]})
        self.assertEqual(resolve_label(self.cfg, self.store, "某人", "wxid_x"), "舅舅",
                         "应按微信里用户自己的标签顺序取第一个")

    def test_tag_mapping_folds_tags(self):
        self.store.replace_contact_tags({"wxid_x": ["初中同学"]})
        self.cfg["labels"]["同学"] = {"base": 60}
        self.cfg["tag_mapping"] = {"初中同学": "同学"}
        self.assertEqual(resolve_label(self.cfg, self.store, "某人", "wxid_x"), "同学")

    def test_unknown_tag_returns_none(self):
        self.store.replace_contact_tags({"wxid_x": ["没见过的标签"]})
        self.assertIsNone(resolve_label(self.cfg, self.store, "某人", "wxid_x"))


class TestTagStorage(unittest.TestCase):
    def setUp(self):
        import tempfile
        self._dir = tempfile.TemporaryDirectory()
        self.store = Store(os.path.join(self._dir.name, "t.db"))

    def tearDown(self):
        self.store.close()
        self._dir.cleanup()

    def test_order_is_preserved(self):
        self.store.replace_contact_tags({"wxid_x": ["舅舅", "非同学"]})
        self.assertEqual(self.store.tags_of("wxid_x"), ["舅舅", "非同学"])

    def test_replace_wipes_old(self):
        self.store.replace_contact_tags({"wxid_x": ["A"]})
        self.store.replace_contact_tags({"wxid_x": ["B"]})
        self.assertEqual(self.store.tags_of("wxid_x"), ["B"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
