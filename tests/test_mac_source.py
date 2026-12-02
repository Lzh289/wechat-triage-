"""macOS 数据源测试。

macOS 上「取密钥 + 解密」交给现成工具，本模块只负责读**已解密**的库。
所以这里可以用一份纯明文、结构仿真的 SQLite 目录把整条链路跑通——
不需要 Mac、不需要真的微信数据。
"""
import hashlib
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

import zstandard

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from wechat_triage.mac_source import (
    SQLITE_HEADER, MacSource, find_accounts, is_plaintext_sqlite, msg_table_name,
    resolve_db_dir,
    decode_content,
    describe_os_error, listdir_retry,
)
from wechat_triage.source import SourceError


def _msg_table(username):
    return "Msg_" + hashlib.md5(username.encode()).hexdigest()


def build_fake_account(root, wxid="wxid_me"):
    """造一份「已解密」的 db_storage，结构对齐微信 4.x。"""
    acc = os.path.join(root, wxid)
    base = os.path.join(acc, "db_storage")
    os.makedirs(os.path.join(base, "message"), exist_ok=True)
    os.makedirs(os.path.join(base, "contact"), exist_ok=True)
    os.makedirs(os.path.join(base, "session"), exist_ok=True)

    c = sqlite3.connect(os.path.join(base, "contact", "contact.db"))
    c.execute("CREATE TABLE contact (id INTEGER PRIMARY KEY, username TEXT, local_type INT,"
              " nick_name TEXT, remark TEXT, extra_buffer BLOB)")
    c.execute("INSERT INTO contact VALUES (1, ?, 1, '我自己', '', NULL)", (wxid,))
    c.execute("INSERT INTO contact VALUES (2, 'wxid_boss', 1, '王总', '', NULL)")
    c.execute("INSERT INTO contact VALUES (3, 'wxid_mom', 1, '老妈', '', NULL)")
    c.execute("CREATE TABLE contact_label (label_id_ INTEGER, label_name_ TEXT, sort_order_ INT)")
    c.execute("INSERT INTO contact_label VALUES (7, '家人', 0)")
    # extra_buffer 里字段 30 = 标签 id 字符串
    eb = bytes([0x10, 0x02]) + bytes([0xF2, 0x01]) + bytes([0x01]) + b"7"
    c.execute("UPDATE contact SET extra_buffer=? WHERE username='wxid_mom'", (eb,))
    c.commit()
    c.close()

    s = sqlite3.connect(os.path.join(base, "session", "session.db"))
    s.execute("CREATE TABLE SessionTable (username TEXT, unread_count INT, summary TEXT,"
              " last_timestamp REAL, sort_timestamp REAL, last_msg_sender TEXT,"
              " last_sender_display_name TEXT, is_hidden INT DEFAULT 0)")
    s.execute("INSERT INTO SessionTable VALUES ('wxid_boss', 2, '', 1000, 1000, '', '', 0)")
    s.execute("INSERT INTO SessionTable VALUES ('wxid_mom', 0, '', 900, 900, '', '', 0)")
    s.execute("CREATE TABLE Name2Id (user_name TEXT)")
    s.execute("INSERT INTO Name2Id VALUES ('wxid_boss')")      # rowid = 1
    s.execute("CREATE TABLE SessionUnreadListTable_1 "
              "(username_id INT, server_id INT, create_time INT, local_id INT)")
    s.execute("INSERT INTO SessionUnreadListTable_1 VALUES (1, 11, 1000, 101)")
    s.commit()
    s.close()

    m = sqlite3.connect(os.path.join(base, "message", "message_0.db"))
    m.execute("CREATE TABLE Name2Id (user_name TEXT)")
    m.execute(f"CREATE TABLE {_msg_table('wxid_boss')} (local_id INT, local_type INT,"
              " real_sender_id INT, create_time REAL, message_content BLOB, sort_seq INT)")
    m.execute(f"INSERT INTO {_msg_table('wxid_boss')} VALUES (101, 1, 1, 1000, ?, 1000)",
              ("急！合同今天能发我吗？",))
    m.commit()
    m.close()

    r = sqlite3.connect(os.path.join(base, "message", "message_resource.db"))
    r.execute("CREATE TABLE SenderName2Id (user_name TEXT)")
    r.execute("INSERT INTO SenderName2Id VALUES ('wxid_boss')")   # rowid = 1
    r.execute("INSERT INTO SenderName2Id VALUES ('wxid_other')")  # rowid = 2
    r.commit()
    r.close()
    return acc


class TestDiscovery(unittest.TestCase):
    def test_find_accounts_under_root(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "wxid_a", "db_storage"))
            os.makedirs(os.path.join(d, "wxid_b", "db_storage"))
            os.makedirs(os.path.join(d, "junk"))
            self.assertEqual(len(find_accounts(d)), 2)

    def test_find_accounts_accepts_account_dir(self):
        with tempfile.TemporaryDirectory() as d:
            acc = os.path.join(d, "wxid_a")
            os.makedirs(os.path.join(acc, "db_storage"))
            self.assertEqual(find_accounts(acc), [acc])

    def test_resolve_returns_parent(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "wxid_a", "db_storage"))
            self.assertEqual(resolve_db_dir(d), d)

    def test_msg_table_name(self):
        expect = "Msg_" + hashlib.md5(b"wxid_abc").hexdigest()
        self.assertEqual(msg_table_name("wxid_abc"), expect)


class TestPlaintextCheck(unittest.TestCase):
    def test_detects_sqlite(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "a.db")
            conn = sqlite3.connect(p)
            conn.execute("CREATE TABLE t (x)")      # 空库不会写文件头，必须建表
            conn.commit()
            conn.close()
            self.assertTrue(is_plaintext_sqlite(p))

    def test_detects_encrypted(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "enc.db")
            with open(p, "wb") as f:
                f.write(b"\x9a\x1f" * 64)          # 不是 SQLite 头
            self.assertFalse(is_plaintext_sqlite(p))

    def test_missing_file(self):
        self.assertFalse(is_plaintext_sqlite("/no/such/file.db"))


class TestMacSource(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.root = self._dir.name
        self.acc = build_fake_account(self.root)
        self.src = MacSource(db_dir=self.root)

    def tearDown(self):
        self._dir.cleanup()

    def test_connect(self):
        self.src.connect()

    def test_self_info(self):
        info = self.src.self_info()
        self.assertEqual(info["username"], "wxid_me")

    def test_sessions(self):
        rows = self.src.sessions()
        self.assertEqual(len(rows), 2)
        boss = next(r for r in rows if r["username"] == "wxid_boss")
        self.assertEqual(boss["name"], "王总")
        self.assertEqual(boss["unread"], 2)
        self.assertFalse(boss["is_group"])

    def test_messages_uses_md5_table(self):
        rows = self.src.messages("wxid_boss")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["content"], "急！合同今天能发我吗？")
        self.assertEqual(rows[0]["type"], "文本")
        self.assertEqual(rows[0]["sender_username"], "wxid_boss")

    def test_messages_unknown_user(self):
        self.assertEqual(self.src.messages("wxid_nobody"), [])

    def test_compressed_text_from_database(self):
        expected = "长消息：急！合同今天能发我吗？" * 200
        path = os.path.join(self.acc, "db_storage", "message", "message_0.db")
        conn = sqlite3.connect(path)
        try:
            conn.execute(f"UPDATE {msg_table_name('wxid_boss')} SET message_content=?",
                         (zstandard.ZstdCompressor().compress(expected.encode("utf-8")),))
            conn.commit()
        finally:
            conn.close()
        self.assertEqual(self.src.messages("wxid_boss")[0]["content"], expected)

    def test_compressed_text_without_declared_size(self):
        text = "无长度帧" * 100
        frame = zstandard.ZstdCompressor(write_content_size=False).compress(text.encode("utf-8"))
        self.assertEqual(decode_content(frame), text)

    def test_invalid_or_truncated_compressed_text_is_hidden(self):
        frame = zstandard.ZstdCompressor().compress(("测试" * 200).encode("utf-8"))
        for data in (frame[:-3], b"\x28\xb5\x2f\xfdinvalid", b"\xff\xff"):
            with self.subTest(data=data):
                self.assertEqual(decode_content(data), "")

    def test_decompression_limit_with_and_without_declared_size(self):
        for declared in (False, True):
            frame = zstandard.ZstdCompressor(write_content_size=declared).compress(b"x" * 10000)
            with patch("wechat_triage.mac_source.MAX_CONTENT_BYTES", 1024):
                self.assertEqual(decode_content(frame), "")

    def test_unread_map(self):
        m = self.src.unread_map()
        self.assertEqual(m["wxid_boss"], {101})

    def test_contact_labels(self):
        labels = self.src.contact_labels()
        self.assertEqual(labels.get("wxid_mom"), ["家人"])

    def test_encrypted_dir_gives_clear_error(self):
        with tempfile.TemporaryDirectory() as d:
            base = os.path.join(d, "wxid_x", "db_storage")
            os.makedirs(base)
            with open(os.path.join(base, "session.db"), "wb") as f:
                f.write(b"\x00" * 4096)
            src = MacSource(db_dir=d)
            with self.assertRaises(SourceError) as ctx:
                src.connect()
            self.assertIn("需要先解密", str(ctx.exception))

    def test_empty_dir_gives_clear_error(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(SourceError):
                MacSource(db_dir=d).connect()


class TestPipelineIntegration(unittest.TestCase):
    """macOS 数据源接上打分引擎，验证整条链路。"""

    def test_source_feeds_pipeline(self):
        from wechat_triage import config as cfgmod
        from wechat_triage.collector import Collector
        from wechat_triage.pipeline import build_sessions
        from wechat_triage.store import Store

        with tempfile.TemporaryDirectory() as d:
            root = os.path.join(d, "mac")
            build_fake_account(root)
            store = Store(os.path.join(d, "t.db"))
            try:
                cfg = cfgmod.normalize({"assignments": {"wxid_boss": "老板"}})
                stats = Collector(MacSource(db_dir=root), store, cfg).sync()
                self.assertEqual(stats["未读清单"], 1)
                self.assertEqual(stats["联系人标签"], 1)
                sessions = build_sessions(store, cfg, now=1060.0)
                self.assertEqual(len(sessions), 1)
                self.assertEqual(sessions[0].name, "王总")
            finally:
                store.close()


class TestInterruptedDirectoryScan(unittest.TestCase):
    """macOS 上 os.listdir 会被信号打断（EINTR），一次失败不该让整次采集挂掉。

    真实场景：访问微信容器目录时系统弹授权、子进程退出等都会打断 readdir；
    CPython 不会自动重试，异常一路冒到界面变成「[Errno 4] Interrupted system call」。
    """

    def _flaky_listdir(self, failures, real=None):
        """前 failures 次抛 InterruptedError，之后正常。"""
        real = real or os.listdir
        state = {"n": 0}

        def inner(path):
            state["n"] += 1
            if state["n"] <= failures:
                raise InterruptedError(4, "Interrupted system call", path)
            return real(path)

        return inner, state

    def test_retries_transient_eintr(self):
        with tempfile.TemporaryDirectory() as d:
            open(os.path.join(d, "a"), "w").close()
            flaky, state = self._flaky_listdir(2)
            with patch("wechat_triage.mac_source.os.listdir", side_effect=flaky):
                names = listdir_retry(d)
            self.assertEqual(names, ["a"])
            self.assertEqual(state["n"], 3, "前两次失败后第三次应成功")

    def test_gives_up_after_attempts_and_raises(self):
        with tempfile.TemporaryDirectory() as d:
            flaky, state = self._flaky_listdir(99)
            with patch("wechat_triage.mac_source.os.listdir", side_effect=flaky):
                with self.assertRaises(InterruptedError):
                    listdir_retry(d, attempts=3)
            self.assertEqual(state["n"], 3)

    def test_find_accounts_survives_one_interruption(self):
        with tempfile.TemporaryDirectory() as d:
            account = os.path.join(d, "wxid_demo")
            os.makedirs(os.path.join(account, "db_storage"))
            flaky, _ = self._flaky_listdir(1)
            with patch("wechat_triage.mac_source.os.listdir", side_effect=flaky):
                accounts = find_accounts(d)
            self.assertEqual(accounts, [account])

    def test_connect_reports_actionable_error_not_raw_eintr(self):
        """重试仍失败时，必须给用户能照做的说明，而不是裸的 Errno 4。"""
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "wxid_demo", "db_storage"))
            flaky, _ = self._flaky_listdir(99)
            with patch("wechat_triage.mac_source.os.listdir", side_effect=flaky):
                with self.assertRaises(SourceError) as ctx:
                    MacSource(db_dir=d).connect()
            msg = str(ctx.exception)
            self.assertIn("完全磁盘访问权限", msg)
            self.assertIn("系统设置", msg)
            self.assertNotIn("Interrupted system call", msg)

    def test_permission_error_has_its_own_hint(self):
        msg = describe_os_error(PermissionError(1, "Operation not permitted", "/x"))
        self.assertIn("完全磁盘访问权限", msg)
        self.assertIn("/x", msg)

    def test_keyboard_interrupt_is_not_swallowed(self):
        """只吞 EINTR，别的异常照常抛——免得把真问题藏起来。"""
        with tempfile.TemporaryDirectory() as d:
            def boom(path):
                raise PermissionError(1, "Operation not permitted", path)
            with patch("wechat_triage.mac_source.os.listdir", side_effect=boom):
                with self.assertRaises(PermissionError):
                    listdir_retry(d)


if __name__ == "__main__":
    unittest.main(verbosity=2)
