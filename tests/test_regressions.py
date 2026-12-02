"""审查修复回归：只用假数据源、临时缓存和临时 HTTP 服务。"""
import copy
import http.client
import json
import os
import socket
import sqlite3
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from test_collector import FakeSource, FakeSourceWithUnread, StoreCase, row, session
from wechat_triage import config as cfgmod
from wechat_triage.collector import Collector
from wechat_triage.pipeline import snapshot
from wechat_triage.scorer import MessageInput, Scorer
from wechat_triage.server import AppState, create_server, serve
from wechat_triage.store import Store

# CI runner（尤其共享 runner）的线程调度比本地慢一个量级，
# 固定 sleep 或极短超时会让测试偶发失败。统一用「等到真的能连上」。
HTTP_TIMEOUT = 15.0


def wait_for_port(port, timeout=20.0):
    """等端口真的可以建立连接；超时直接给出可读的失败信息。"""
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1.0):
                return
        except OSError as e:      # 还没监听：继续等
            last = e
            time.sleep(0.02)
    raise AssertionError(f"服务在 {timeout}s 内没有就绪（端口 {port}）：{last}")


class TestCollectionRegression(StoreCase):
    def test_empty_read_is_retried_without_new_session_time(self):
        src = FakeSource(sessions=[session()])
        collector = Collector(src, self.store, cfgmod.normalize({}))
        collector.sync()
        self.assertIsNone(self.store.session_synced_time("wxid_a"))
        src._messages = {"wxid_a": [row(1, "后来读到了")]}
        collector.sync()
        collector.sync()
        self.assertEqual(src.message_calls, ["wxid_a", "wxid_a"])
        self.assertEqual(self.store.incoming()[0]["content"], "后来读到了")

    def test_exception_does_not_advance_success_cursor(self):
        src = FakeSource(sessions=[session()], messages={"wxid_a": [row(1, "重试成功")]})
        collector = Collector(src, self.store, cfgmod.normalize({}))
        with patch.object(src, "messages", side_effect=RuntimeError("读取失败")):
            with self.assertRaises(RuntimeError):
                collector.sync()
        self.assertIsNone(self.store.session_synced_time("wxid_a"))
        collector.sync()
        self.assertEqual(self.store.session_synced_time("wxid_a"), 1000)

    def test_nontext_never_promotes_old_read_text(self):
        for exact in (False, True):
            with self.subTest(exact=exact):
                cls = FakeSourceWithUnread if exact else FakeSource
                src = cls(sessions=[session(unread=1, last_time=1002)],
                          messages={"wxid_a": [row(1, "已读 A"), row(2, "已读 B", t=1001),
                                                row(3, "", t=1002, msg_type="语音")]},
                          **({"unread": {"wxid_a": {3}}} if exact else {}))
                cfg = cfgmod.normalize({})
                Collector(src, self.store, cfg).sync(force=True)
                data = snapshot(self.store, cfg, now=1100)
                # 语音读不到正文，但会话不能消失：用占位消息展示，且**不能**
                # 拿更早的已读文本冒充未读内容。
                self.assertEqual(len(data["sessions"]), 1)
                self.assertEqual(data["sessions"][0]["preview"], "[1 条未读：语音]")
                self.assertNotIn("已读", data["sessions"][0]["preview"])
                self.assertEqual(data["summary"]["未显示的未读"], 0)

    def test_exact_missing_id_does_not_fall_back_to_old_text(self):
        src = FakeSourceWithUnread(sessions=[session()],
                                  messages={"wxid_a": [row(1, "已读")]},
                                  unread={"wxid_a": {99}})
        cfg = cfgmod.normalize({})
        Collector(src, self.store, cfg).sync()
        self.assertEqual(snapshot(self.store, cfg)["sessions"], [])

    def test_zero_unread_wins_over_stale_ids(self):
        src = FakeSourceWithUnread(sessions=[session(unread=0)],
                                  messages={"wxid_a": [row(1, "已读")]},
                                  unread={"wxid_a": {1}})
        cfg = cfgmod.normalize({})
        Collector(src, self.store, cfg).sync()
        self.assertEqual(snapshot(self.store, cfg)["sessions"], [])

    def test_cached_sessions_respect_updated_scope(self):
        cfg = cfgmod.normalize({})
        src = FakeSource(sessions=[session()], messages={"wxid_a": [row(1, "你好")]})
        Collector(src, self.store, cfg).sync()
        for scope in ({"exclude": ["wxid_a"]}, {"contacts": []}):
            with self.subTest(scope=scope):
                changed = cfgmod.normalize({"scope": scope})
                data = snapshot(self.store, changed)
                self.assertEqual(data["sessions"], [])
                self.assertEqual(data["summary"]["未显示的未读"], 1)

    def test_partial_and_excluded_unread_are_counted(self):
        src = FakeSource(sessions=[session(unread=400), session("gh_x", unread=100)],
                         messages={"wxid_a": [row(i, f"消息 {i}") for i in range(300)]})
        cfg = cfgmod.normalize({})
        Collector(src, self.store, cfg).sync()
        data = snapshot(self.store, cfg)
        self.assertEqual(src.message_calls, ["wxid_a"])
        self.assertEqual(data["summary"]["总未读"], 300)
        self.assertEqual(data["summary"]["未显示的未读"], 200)
        self.assertEqual(data["summary"]["微信未读"], 500)

    def test_group_filter_counts_unshown_part(self):
        src = FakeSource(sessions=[session(is_group=True, unread=2)],
                         messages={"wxid_a": [row(1, "闲聊"), row(2, "@我 看一下")]})
        cfg = cfgmod.normalize({"group_defaults": {"mention_only": True}})
        Collector(src, self.store, cfg).sync()
        data = snapshot(self.store, cfg)
        self.assertEqual(data["summary"]["总未读"], 1)
        self.assertEqual(data["summary"]["未显示的未读"], 1)

    def test_same_timestamp_uses_sequence_before_id(self):
        self.store.upsert_messages([
            {"username": "a", "local_id": 99, "sort_seq": 1, "create_time": 1000},
            {"username": "a", "local_id": 1, "sort_seq": 2, "create_time": 1000},
        ])
        self.assertEqual(self.store.incoming("a", limit=1)[0]["local_id"], 1)

    def test_old_database_migrates_and_refetches(self):
        path = os.path.join(self._dir.name, "old.db")
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE sessions (username TEXT PRIMARY KEY, name TEXT NOT NULL,"
                     "is_group INTEGER DEFAULT 0, unread INTEGER DEFAULT 0,"
                     "last_time REAL DEFAULT 0, updated_at REAL DEFAULT 0)")
        conn.execute("INSERT INTO sessions VALUES ('wxid_a', '张三', 0, 1, 1000, 1000)")
        conn.commit()
        conn.close()
        store = Store(path)
        try:
            src = FakeSource(sessions=[session()], messages={"wxid_a": [row(1, "", msg_type="图片")]})
            Collector(src, store, cfgmod.normalize({})).sync()
            self.assertEqual(src.message_calls, ["wxid_a"])
            self.assertEqual(store.incoming()[0]["msg_type"], "图片")
        finally:
            store.close()


class TestConfigRegression(unittest.TestCase):
    def test_sensitivity_change_replaces_stale_preset(self):
        current = cfgmod.normalize({})
        form = copy.deepcopy(current)
        form["sensitivity"] = "strict"
        for raw, replace in ((form, True), ({"sensitivity": "strict"}, False)):
            cfg = cfgmod.apply_update(current, raw, replace=replace)
            self.assertEqual(cfg["tiers"], cfgmod.SENSITIVITY_PRESETS["strict"])

    def test_unrelated_change_keeps_custom_thresholds(self):
        current = cfgmod.normalize({"tiers": {"p0": 92, "p1": 67, "p2": 31}})
        cfg = cfgmod.apply_update(current, {"quiet_hours": {"enabled": False}})
        self.assertEqual(cfg["tiers"], current["tiers"])

    def test_deleted_labels_stay_deleted_on_reload(self):
        current = cfgmod.normalize({})
        form = copy.deepcopy(current)
        del form["labels"]["老板"]
        cfg = cfgmod.apply_update(current, form, replace=True)
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "config.json")
            cfgmod.save(cfg, path)
            self.assertNotIn("老板", cfgmod.load(path)["labels"])

    def test_legacy_partial_label_config_keeps_defaults(self):
        for raw in ({"labels": {"自定义": {"base": 60}}},
                    {"version": 1, "labels": {"自定义": {"base": 60}}}):
            cfg = cfgmod.normalize(raw)
            self.assertIn(cfg["default_label"], cfg["labels"])


class TestHTTPRegression(StoreCase):
    def setUp(self):
        super().setUp()
        self.path = os.path.join(self._dir.name, "config.json")
        cfgmod.save(cfgmod.normalize({"assignments": {"wxid_a": "老板"}}), self.path)
        self.app = AppState(self.store, self.path)
        self.server = create_server(self.app, 0)
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()
        self.port = self.server.server_address[1]
        wait_for_port(self.port)
        self.store.upsert_session("wxid_a", "张三", False, 1, 1000)
        self.store.upsert_messages([{"username": "wxid_a", "local_id": 1,
                                     "create_time": 1000, "content": "你好"}])

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=HTTP_TIMEOUT)
        super().tearDown()

    def request(self, path, body=None, headers=None, token=True, raw=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=HTTP_TIMEOUT)
        h = {"Content-Type": "application/json"}
        if token:
            h["X-Triage-Token"] = self.app.api_token
        h.update(headers or {})
        data = raw if raw is not None else (json.dumps(body).encode("utf-8") if body is not None else None)
        try:
            conn.request("POST" if data is not None else "GET", path, body=data, headers=h)
            res = conn.getresponse()
            return res.status, json.loads(res.read())
        finally:
            conn.close()

    def test_same_origin_token_and_mutations_work(self):
        code, data = self.request("/api/token", token=False)
        self.assertEqual(code, 200)
        self.assertEqual(data["token"], self.app.api_token)
        code, _ = self.request("/api/config", {"config": {"sensitivity": "strict"}},
                               {"Origin": f"http://127.0.0.1:{self.port}"})
        self.assertEqual(code, 200)
        self.assertEqual(self.app.cfg["tiers"], cfgmod.SENSITIVITY_PRESETS["strict"])
        self.assertEqual(self.request("/api/handle", {"username": "wxid_a"})[0], 200)
        with patch.object(self.app, "start_background_collect") as collect:
            self.assertEqual(self.request("/api/collect", {})[0], 200)
            collect.assert_called_once()
        self.assertEqual(self.request("/api/quit", {})[0], 200)
        self.assertTrue(self.app.quit_event.is_set())

    def test_cross_origin_and_untrusted_host_are_rejected(self):
        before = cfgmod.load(self.path)
        for headers in ({"Origin": "https://example.invalid"}, {"Host": f"evil.invalid:{self.port}"},
                        {"Sec-Fetch-Site": "cross-site"}):
            for endpoint, body in (("/api/config", {"config": {}}), ("/api/quit", {}),
                                   ("/api/handle", {"username": "wxid_a"}), ("/api/collect", {})):
                with self.subTest(headers=headers, endpoint=endpoint):
                    self.assertEqual(self.request(endpoint, body, headers)[0], 403)
            self.assertEqual(self.request("/api/token", headers=headers)[0], 403)
            self.assertEqual(self.request("/api/state", headers=headers)[0], 403)
        self.assertEqual(cfgmod.load(self.path), before)
        self.assertFalse(self.app.quit_event.is_set())
        self.assertIsNone(self.store.sessions()[0]["ignored_at"])

    def test_token_and_json_content_type_required(self):
        self.assertEqual(self.request("/api/quit", {}, token=False)[0], 403)
        self.assertEqual(self.request("/api/quit", {}, {"Content-Type": "text/plain"})[0], 415)
        self.assertFalse(self.app.quit_event.is_set())

    def test_invalid_json_and_schema_never_overwrite_file(self):
        with open(self.path, "rb") as f:
            before = f.read()
        bad = [b"invalid", b"null", b"[]", b"{}", b'{"config":null}', b'{"config":[]}',
               b'{"config":{"labels":[]}}', b'{"config":{"weights":{"content":"bad"}}}',
               b'{"config":{"keywords":{"boost":[null]}}}',
               b'{"config":{"weights":{"content":NaN}}}',
               b'{"config":{"extra":NaN}}',
               b'{"config":{"labels":{"custom":{"base":null}}}}']
        for raw in bad:
            with self.subTest(raw=raw):
                self.assertEqual(self.request("/api/config", raw=raw)[0], 400)
        self.assertEqual(self.request("/api/config", raw=b"x" * (1024 * 1024 + 1))[0], 400)
        with open(self.path, "rb") as f:
            self.assertEqual(f.read(), before)

    def test_complete_preview_matches_save_and_reload(self):
        form = copy.deepcopy(self.app.cfg)
        form["assignments"] = {}
        del form["labels"]["老板"]
        form["sensitivity"] = "strict"
        body = {"config": form, "replace": True}
        code, preview = self.request("/api/preview", body)
        self.assertEqual(code, 200)
        self.assertEqual(self.app.cfg["assignments"], {"wxid_a": "老板"})
        code, saved = self.request("/api/config", body)
        self.assertEqual(code, 200)
        self.assertEqual(preview["sessions"], saved["sessions"])
        self.assertEqual(saved["config"]["assignments"], {})
        self.assertNotIn("老板", cfgmod.load(self.path)["labels"])

    def test_partial_preview_retains_assignments(self):
        code, preview = self.request("/api/preview", {"config": {"quiet_hours": {"enabled": False}}})
        self.assertEqual(code, 200)
        self.assertTrue(any("老板" in s["name"] for s in preview["sessions"][0]["signals"]))

    def test_concurrent_partial_saves_keep_both_updates(self):
        updates = [{"config": {"quiet_hours": {"enabled": False}}},
                   {"config": {"sensitivity": "strict"}}]
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda body: self.request("/api/config", body), updates))
        self.assertEqual([code for code, _ in results], [200, 200])
        saved = cfgmod.load(self.path)
        self.assertFalse(saved["quiet_hours"]["enabled"])
        self.assertEqual(saved["sensitivity"], "strict")
        self.assertEqual(saved, self.app.cfg)


class TestServeQuit(StoreCase):
    def test_quit_endpoint_stops_serve_loop(self):
        app = AppState(self.store, os.path.join(self._dir.name, "config.json"))
        server = create_server(app, 0)
        port = server.server_address[1]
        with patch("wechat_triage.server.AppState", return_value=app), \
                patch("wechat_triage.server.create_server", return_value=server):
            # 关掉后台采集：这个测试只验证「退出能停掉循环」，
            # 真去开数据源会在 CI 上多线程里抛无关的错、拖慢启动。
            worker = threading.Thread(target=serve, args=(self.store, app.config_path),
                                      kwargs={"port": 0, "open_browser": False,
                                              "background_collect": False},
                                      daemon=True)
            worker.start()
            try:
                wait_for_port(port)
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=HTTP_TIMEOUT)
                try:
                    conn.request("POST", "/api/quit", body=b"{}", headers={
                        "Content-Type": "application/json", "X-Triage-Token": app.api_token,
                    })
                    response = conn.getresponse()
                    response.read()
                    self.assertEqual(response.status, 200)
                finally:
                    conn.close()
                worker.join(timeout=HTTP_TIMEOUT)
                self.assertFalse(worker.is_alive(), "quit 之后 serve 循环应当退出")
            finally:
                app.quit_event.set()
                worker.join(timeout=HTTP_TIMEOUT)


class TestWeightedExplanations(unittest.TestCase):
    def test_weighted_signals_caps_and_floor_reconcile(self):
        for text, weights in (("急", {"content": 2, "context": 1.5}),
                              ("急今天截止马上", {"content": 3, "context": 0.5}),
                              ("好的收到哈哈", {"content": 2}),
                              ("急", {"identity_scale": 0.637, "content": 0.913, "context": 1.237})):
            for replied in (False, True):
                with self.subTest(text=text, weights=weights, replied=replied):
                    cfg = cfgmod.normalize({"weights": weights, "quiet_hours": {"enabled": False}})
                    msg = MessageInput(content=text, create_time=1000, already_replied=replied)
                    score = Scorer(cfg).score(msg, now=1000)
                    total = 0
                    for signal in score.signals:
                        if signal.name == "我已回过该会话":
                            total *= cfg["signals"]["already_replied_factor"]
                        else:
                            total += signal.delta
                    self.assertAlmostEqual(total, score.total, delta=0.11)


if __name__ == "__main__":
    unittest.main()
