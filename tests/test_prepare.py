"""prepare（一键解密）测试：用假 wxq 模块验证镜像目录、跳过/失败、自动识别。"""
import os
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from wechat_triage import prepare

SQLITE = b"SQLite format 3\x00" + b"\x00" * 48


class FakeCrypto:
    def __init__(self, fail=()):
        self.calls = []
        self.wal_calls = []
        self.fail = set(fail)

    def full_decrypt(self, db_path, out_path, enc_key):
        self.calls.append((os.path.basename(db_path), enc_key))
        if os.path.basename(db_path) in self.fail:
            raise RuntimeError("boom")
        with open(db_path, "rb") as f:
            f.read()
        os.makedirs(os.path.dirname(out_path), exist_ok=True)
        with open(out_path, "wb") as f:
            f.write(SQLITE)

    def decrypt_wal(self, wal_path, out_path, enc_key):
        self.wal_calls.append((os.path.basename(wal_path), os.path.basename(out_path)))


class FakeKeyUtils:
    def __init__(self, keys):
        self.keys = keys

    def get_key_info(self, keys, rel_key):
        return keys.get(rel_key)


def _make_db(root, rel, wal=False):
    path = os.path.join(root, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(b"\x9d\x1f" * 32)          # 密文
    if wal:
        with open(path + "-wal", "wb") as f:
            f.write(b"wal")
    return path


class TestDecryptTree(unittest.TestCase):
    def test_mirrors_structure_and_decrypts(self):
        with tempfile.TemporaryDirectory() as src, tempfile.TemporaryDirectory() as dst:
            _make_db(src, "session/session.db", wal=True)
            _make_db(src, "message/message_0.db")
            keys = {
                "session/session.db": {"enc_key": "00" * 16},
                "message/message_0.db": {"enc_key": "11" * 16},
            }
            crypto = FakeCrypto()
            stats = prepare.decrypt_tree(src, dst, keys, crypto, FakeKeyUtils(keys))
            self.assertEqual(stats["成功"], 2)
            self.assertEqual(stats["跳过"], 0)
            out = os.path.join(dst, "session", "session.db")
            self.assertTrue(os.path.exists(out))
            with open(out, "rb") as f:
                self.assertEqual(f.read(16), SQLITE[:16])
            self.assertEqual(len(crypto.wal_calls), 1, "有 -wal 时要一起解")

    def test_skips_databases_without_key(self):
        with tempfile.TemporaryDirectory() as src, tempfile.TemporaryDirectory() as dst:
            _make_db(src, "a/a.db")
            _make_db(src, "b/b.db")
            keys = {"a/a.db": {"enc_key": "00" * 16}}
            stats = prepare.decrypt_tree(src, dst, keys, FakeCrypto(), FakeKeyUtils(keys))
            self.assertEqual(stats["成功"], 1)
            self.assertEqual(stats["跳过"], 1)

    def test_single_failure_does_not_stop_others(self):
        with tempfile.TemporaryDirectory() as src, tempfile.TemporaryDirectory() as dst:
            _make_db(src, "a/a.db")
            _make_db(src, "b/b.db")
            keys = {"a/a.db": {"enc_key": "00" * 16}, "b/b.db": {"enc_key": "11" * 16}}
            crypto = FakeCrypto(fail=("a.db",))
            stats = prepare.decrypt_tree(src, dst, keys, crypto, FakeKeyUtils(keys))
            self.assertEqual(stats["失败"], 1)
            self.assertEqual(stats["成功"], 1, "一个库失败不该连累其它库")

    def test_ignores_migrate_and_wal_shm(self):
        with tempfile.TemporaryDirectory() as src:
            _make_db(src, "session/session.db")
            _make_db(src, "migrate/old.db")
            os.makedirs(os.path.join(src, "x"), exist_ok=True)
            open(os.path.join(src, "x", "a.db-wal"), "wb").close()
            names = [os.path.basename(p) for p in prepare.list_databases(src)]
            self.assertEqual(names, ["session.db"])


class TestRun(unittest.TestCase):
    def test_missing_wxq_gives_install_hint(self):
        with patch.object(prepare, "load_wxq", return_value=None):
            self.assertEqual(prepare.run(verbose=False), 1)

    def test_full_run_with_fake_wxq(self):
        with tempfile.TemporaryDirectory() as src, tempfile.TemporaryDirectory() as out:
            db_dir = os.path.join(src, "wxid_test", "db_storage")
            _make_db(db_dir, "session/session.db")
            keys = {"session/session.db": {"enc_key": "00" * 16}}
            crypto = FakeCrypto()

            class FakeCfg:
                KEYS_FILE = os.path.join(src, "keys.json")
                @staticmethod
                def auto_detect_db_dir():
                    return db_dir

            fake_extract = lambda *a, **k: keys
            with patch.object(prepare, "load_wxq",
                              return_value=(crypto, FakeKeyUtils(keys),
                                            types.SimpleNamespace(KEYS_FILE=FakeCfg.KEYS_FILE,
                                                                  auto_detect_db_dir=FakeCfg.auto_detect_db_dir),
                                            fake_extract)):
                code = prepare.run(out_dir=out, verbose=False)
            self.assertEqual(code, 0)
            out_db = os.path.join(out, "wxid_test", "db_storage", "session", "session.db")
            self.assertTrue(os.path.exists(out_db), "输出要保留账号/db_storage 结构")

    def test_no_data_dir_returns_error(self):
        with tempfile.TemporaryDirectory() as src:
            class FakeCfg:
                KEYS_FILE = os.path.join(src, "keys.json")
                @staticmethod
                def auto_detect_db_dir():
                    return None
            with patch.object(prepare, "load_wxq",
                              return_value=(FakeCrypto(), FakeKeyUtils({}),
                                            FakeCfg, lambda *a, **k: {})):
                self.assertEqual(prepare.run(verbose=False), 1)


class TestAutoDetection(unittest.TestCase):
    def test_mac_source_resolves_prepared_dir_first(self):
        from wechat_triage import mac_source
        with tempfile.TemporaryDirectory() as d:
            storage = os.path.join(d, "wxid_x", "db_storage")
            os.makedirs(storage)
            with patch.object(prepare, "output_root", return_value=d):
                self.assertEqual(mac_source.resolve_db_dir(None), d)

    def test_doctor_uses_prepared_dir(self):
        from wechat_triage import doctor
        import sqlite3
        with tempfile.TemporaryDirectory() as d:
            db = os.path.join(d, "wxid_x", "db_storage", "session", "session.db")
            os.makedirs(os.path.dirname(db))
            conn = sqlite3.connect(db)
            conn.execute("CREATE TABLE t (x INTEGER)")
            conn.commit()
            conn.close()
            with patch.object(prepare, "output_root", return_value=d), \
                    patch.object(sys, "platform", "darwin"):
                result = doctor.run(verbose=False)
        self.assertTrue(result["ok"], "体检应该自动发现 prepare 解好的目录")


if __name__ == "__main__":
    unittest.main(verbosity=2)
