"""语音转写相关测试（不下载模型、不需要真实微信）。"""
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from wechat_triage import config as cfgmod
from wechat_triage import transcribe as T
from wechat_triage import voice
from wechat_triage.store import Store


class TestVoiceAvailability(unittest.TestCase):
    def test_available_returns_reason_when_missing(self):
        real_import = __import__

        def fake_import(name, *args, **kwargs):
            if name in ("pilk", "faster_whisper"):
                raise ImportError(name)
            return real_import(name, *args, **kwargs)

        with patch("builtins.__import__", side_effect=fake_import):
            ok, reason = voice.available()
        self.assertFalse(ok)
        self.assertIn("pip install", reason)

    def test_cache_dir_created(self):
        with tempfile.TemporaryDirectory() as d:
            path = voice.cache_dir(os.path.join(d, "sub"))
            self.assertTrue(os.path.isdir(path))

    def test_silk_to_wav_missing_file(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(voice.silk_to_wav(os.path.join(d, "no.silk"),
                                               os.path.join(d, "no.wav")), "")


class TestConfigDefaults(unittest.TestCase):
    def test_voice_section_exists(self):
        cfg = cfgmod.normalize({})
        self.assertIn("voice", cfg)
        self.assertFalse(cfg["voice"]["enabled"], "默认不该开启（首次要下载模型）")
        self.assertIn(cfg["voice"]["model"], ("tiny", "base", "small", "medium"))
        self.assertGreater(cfg["voice"]["max_per_session"], 0)


class TestVoiceStore(unittest.TestCase):
    def test_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            store = Store(os.path.join(d, "t.db"))
            try:
                store.save_voice_text("wxid_a", 11, "第一条语音")
                store.save_voice_text("wxid_a", 12, "第二条语音")
                store.save_voice_text("wxid_b", 11, "另一个会话")
                mapping = store.voice_texts("wxid_a")
                self.assertEqual(mapping[11], "第一条语音")
                self.assertEqual(len(mapping), 2)
                all_map = store.voice_texts()
                self.assertEqual(all_map[("wxid_b", 11)], "另一个会话")
            finally:
                store.close()

    def test_upsert_overwrites(self):
        with tempfile.TemporaryDirectory() as d:
            store = Store(os.path.join(d, "t.db"))
            try:
                store.save_voice_text("u", 1, "旧")
                store.save_voice_text("u", 1, "新")
                self.assertEqual(store.voice_texts("u")[1], "新")
            finally:
                store.close()


class FakeSource:
    def __init__(self, files):
        self.files = files
        self.calls = []

    def voice_file(self, username, local_id, out_dir):
        self.calls.append((username, local_id))
        return self.files.get((username, local_id), "")


class TestTranscribeRun(unittest.TestCase):
    def _store(self, d):
        store = Store(os.path.join(d, "t.db"))
        store.upsert_session("wxid_a", "张三", False, 2, 1000)
        store.upsert_messages([
            {"username": "wxid_a", "local_id": 1, "create_time": 900,
             "content": "[语音]", "msg_type": "语音"},
            {"username": "wxid_a", "local_id": 2, "create_time": 950,
             "content": "你好", "msg_type": "文本"},
            {"username": "wxid_a", "local_id": 3, "create_time": 960,
             "content": "[语音]", "msg_type": "语音"},
        ])
        return store

    def test_transcribes_unread_voice_messages(self):
        with tempfile.TemporaryDirectory() as d:
            store = self._store(d)
            try:
                with tempfile.TemporaryDirectory() as vo:
                    silk = os.path.join(vo, "a.silk")
                    open(silk, "w").close()
                    source = FakeSource({("wxid_a", 1): silk, ("wxid_a", 3): silk})
                    with patch.object(voice, "available", return_value=(True, "")), \
                            patch.object(voice, "transcribe_silk", side_effect=["语音一", "语音二"]), \
                            patch.object(voice, "cache_dir", return_value=vo):
                        stats = T.run(store, source, cfgmod.normalize({}))
                self.assertEqual(stats["转写"], 2)
                self.assertEqual(stats["候选"], 2)
                self.assertEqual(store.voice_texts("wxid_a")[1], "语音一")
                self.assertEqual(store.voice_texts("wxid_a")[3], "语音二")
            finally:
                store.close()

    def test_skips_already_transcribed(self):
        with tempfile.TemporaryDirectory() as d:
            store = self._store(d)
            try:
                store.save_voice_text("wxid_a", 1, "已经转过了")
                pending = T.pending_voice_messages(store)
                ids = [lid for _u, lid in pending]
                self.assertNotIn(1, ids)
                self.assertIn(3, ids)
            finally:
                store.close()

    def test_reports_missing_dependency(self):
        with tempfile.TemporaryDirectory() as d:
            store = self._store(d)
            try:
                with patch.object(voice, "available", return_value=(False, "缺少 pilk")):
                    stats = T.run(store, FakeSource({}), cfgmod.normalize({}))
                self.assertEqual(stats["转写"], 0)
                self.assertIn("pilk", stats["跳过"])
            finally:
                store.close()

    def test_session_filter_ignores_unread_requirement(self):
        with tempfile.TemporaryDirectory() as d:
            store = Store(os.path.join(d, "t.db"))
            try:
                store.upsert_session("wxid_x", "李四", False, 0, 1000)
                store.upsert_messages([
                    {"username": "wxid_x", "local_id": 9, "create_time": 900,
                     "content": "[语音]", "msg_type": "语音"},
                ])
                self.assertEqual(T.pending_voice_messages(store), [])
                self.assertEqual(T.pending_voice_messages(store, "李四"), [("wxid_x", 9)])
            finally:
                store.close()


class TestPipelineUsesTranscript(unittest.TestCase):
    def test_voice_text_becomes_scoreable_content(self):
        """有转写结果的语音要能像文本一样参与打分和预览。"""
        from wechat_triage import config as cfgmod2
        from wechat_triage.pipeline import build_sessions

        with tempfile.TemporaryDirectory() as d:
            store = Store(os.path.join(d, "t.db"))
            try:
                store.upsert_session("wxid_a", "张三", False, 1, 1000)
                store.upsert_messages([
                    {"username": "wxid_a", "local_id": 1, "create_time": 1000,
                     "content": "[语音]", "msg_type": "语音"},
                ])
                cfg = cfgmod2.normalize({"quiet_hours": {"enabled": False}})
                before = build_sessions(store, cfg, now=1000)
                self.assertEqual(len(before), 1, "没转写时也要显示占位，不能消失")
                self.assertEqual(before[0].preview, "[1 条未读：语音]")

                store.save_voice_text("wxid_a", 1, "急！合同今天能发我吗")
                after = build_sessions(store, cfg, now=1000)
                self.assertEqual(len(after), 1, "有转写结果后语音应参与打分")
                self.assertEqual(after[0].preview, "急！合同今天能发我吗")
                self.assertGreater(after[0].score, 0)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
