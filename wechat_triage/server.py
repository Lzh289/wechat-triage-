"""内置 HTTP 服务：给前端提供接口和静态文件。

只用标准库（http.server），不引入 Flask/FastAPI ——
这个项目想保持「clone 下来 pip install 一次就能跑」，不该为了一个本地面板
增加 Web 框架依赖。

安全：只绑定 127.0.0.1，不监听 0.0.0.0。消息内容属于隐私，
绝不能因为「本地面板」而暴露到局域网。
"""
import json
import logging
import os
import secrets
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

from . import config as cfgmod
from .collector import Collector
from .pipeline import snapshot
from .source import SourceError, open_source

log = logging.getLogger(__name__)

WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
}


class AppState:
    """服务端共享状态：一份配置 + 一个存储 + 一个（懒连接的）数据源。"""

    def __init__(self, store, config_path: str, source_kwargs: dict = None):
        self.store = store
        self.config_path = config_path
        self.cfg = cfgmod.load(config_path)
        self.source = None
        self.source_kwargs = dict(source_kwargs or {})
        self._lock = threading.Lock()
        self.api_token = secrets.token_urlsafe(32)
        # 前端点「退出程序」时置位，启动器据此收尾。
        # 这是兜底：万一浏览器关窗后进程没退（Edge 偶尔会这样），用户仍有办法彻底关掉。
        self.quit_event = threading.Event()
        # 采集放后台：全量采集实测要 1 分多钟，不能让人对着空窗口干等。
        self.collecting = False
        self.collect_stats = None
        self.collect_error = ""

    # ---------------- 后台采集 ----------------
    def start_background_collect(self) -> None:
        # 必须在调用线程里就占位：如果放到工作线程里才置位，
        # 短时间内连点两次「重新采集」会同时起两个采集线程（实测踩到过）。
        with self._lock:
            if self.collecting:
                return
            self.collecting = True
        self.collect_error = ""
        threading.Thread(target=self._collect_worker, daemon=True).start()

    def _collect_worker(self) -> None:
        try:
            stats = self.collector().sync()
            self.collect_stats = stats
            log.info("采集完成：新增 %s 条", stats.get("新增消息"))
        except SourceError as e:
            self.collect_error = str(e)
            log.warning("采集失败：%s", e)
        except Exception as e:                       # 任何意外都不该让服务挂掉
            self.collect_error = f"{type(e).__name__}: {e}"
            log.exception("采集异常")
        finally:
            self.collecting = False

    def collector(self) -> Collector:
        if self.source is None:
            self.source = open_source(**self.source_kwargs)
        return Collector(self.source, self.store, self.cfg)

    def state_payload(self) -> dict:
        data = snapshot(self.store, self.cfg)
        data["config"] = self.cfg
        data["stats"] = self.store.stats()
        data["collecting"] = self.collecting
        data["collect_stats"] = self.collect_stats
        data["collect_error"] = self.collect_error
        # 设置页要给人分配标签，所以需要「全部已知会话」，而不只是有未读的那些
        data["known_sessions"] = [
            {"username": s["username"], "name": s["name"], "is_group": bool(s["is_group"]),
             "tags": self.store.tags_of(s["username"])}
            for s in self.store.sessions()
        ]
        return data


def _make_handler(app: AppState):
    class Handler(BaseHTTPRequestHandler):
        server_version = "wechat-triage/0.1"

        # ---------------- 工具 ----------------
        def _send(self, code: int, body: bytes, content_type: str):
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionAbortedError):
                pass

        def _json(self, code: int, obj):
            # 先把这个请求体的剩余部分读掉再回包。
            # 否则「提前拒绝」（401/403/415/400 超大）时，服务端已关闭而客户端
            # 还在写，客户端会拿到 ConnectionReset/Aborted —— 表现为随机失败。
            self._drain_pending()
            self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8")

        # ---------------- 请求体的读取与丢弃 ----------------
        MAX_JSON_BYTES = 1024 * 1024
        DRAIN_LIMIT = 32 * MAX_JSON_BYTES      # 超过这个就不再读，直接断开

        def _declared_body(self) -> int:
            values = self.headers.get_all("Content-Length", [])
            if len(values) != 1 or not values[0].isdigit():
                return 0
            return int(values[0])

        def _drain_pending(self) -> None:
            """丢弃尚未读取的请求体，避免提前关闭连接造成客户端连接重置。"""
            remaining = max(0, self._declared_body() - getattr(self, "_body_read", 0))
            if not remaining or remaining > self.DRAIN_LIMIT:
                return
            try:
                self.connection.settimeout(5)
                while remaining > 0:
                    chunk = self.rfile.read(min(65536, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                self._body_read = self._declared_body()
            except OSError:
                pass

        def _read_json(self) -> dict:
            lengths = self.headers.get_all("Content-Length", [])
            if self.headers.get("Transfer-Encoding") or len(lengths) != 1 or not lengths[0].isdigit():
                raise ValueError("需要有效的 Content-Length")
            length = int(lengths[0])
            if not 0 < length <= self.MAX_JSON_BYTES:
                raise ValueError("JSON 请求体须为 1 字节至 1 MiB")
            try:
                self.connection.settimeout(10)
                raw = self.rfile.read(length)
                self._body_read = len(raw)
                if len(raw) != length:
                    raise ValueError("请求体不完整")
                def reject_constant(value):
                    raise ValueError(f"无效 JSON 数值：{value}")
                body = json.loads(raw.decode("utf-8"), parse_constant=reject_constant)
            except (ValueError, UnicodeDecodeError, OSError, RecursionError) as e:
                raise ValueError("请求体不是有效的 JSON") from e
            if not isinstance(body, dict):
                raise ValueError("JSON 请求体必须是对象")
            return body

        def _trusted_request(self, mutation=False) -> bool:
            port = self.server.server_address[1]
            hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
            if port == 80:
                hosts.update({"127.0.0.1", "localhost"})
            host = self.headers.get("Host", "").lower()
            origin = self.headers.get("Origin")
            if (len(self.headers.get_all("Host", [])) != 1 or host not in hosts
                    or (origin is not None and origin != f"http://{host}")
                    or self.headers.get("Sec-Fetch-Site") == "cross-site"):
                self._json(403, {"error": "只接受本机面板的同源请求"})
                return False
            if mutation:
                token = self.headers.get("X-Triage-Token", "")
                if not secrets.compare_digest(token.encode("utf-8"), app.api_token.encode("ascii")):
                    self._json(403, {"error": "缺少或无效的面板令牌，请刷新页面"})
                    return False
                if self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
                    self._json(415, {"error": "请求必须使用 application/json"})
                    return False
            return True

        def _static(self, path: str):
            rel = path.lstrip("/") or "index.html"
            if rel in ("setup", "setup/"):
                rel = "setup.html"
            full = os.path.abspath(os.path.join(WEB_DIR, rel))
            # 防目录穿越
            if not full.startswith(os.path.abspath(WEB_DIR) + os.sep) and full != os.path.abspath(WEB_DIR):
                return self._json(403, {"error": "forbidden"})
            if not os.path.isfile(full):
                return self._json(404, {"error": "not found", "path": rel})
            ctype = CONTENT_TYPES.get(os.path.splitext(full)[1].lower(),
                                      "application/octet-stream")
            with open(full, "rb") as f:
                self._send(200, f.read(), ctype)

        # ---------------- 路由 ----------------
        def do_GET(self):
            if not self._trusted_request():
                return
            path = urlparse(self.path).path
            if path == "/api/token":
                return self._json(200, {"token": app.api_token})
            if path == "/api/state":
                return self._json(200, app.state_payload())
            if path == "/api/config":
                return self._json(200, app.cfg)
            return self._static(path)

        def do_POST(self):
            if not self._trusted_request(mutation=True):
                return
            path = urlparse(self.path).path
            try:
                body = self._read_json()
            except ValueError as e:
                return self._json(400, {"error": str(e)})

            if path in ("/api/preview", "/api/config"):
                try:
                    if not isinstance(body.get("config"), dict):
                        raise cfgmod.ConfigError("缺少 config 对象")
                    if not isinstance(body.get("replace", False), bool):
                        raise cfgmod.ConfigError("replace 必须是布尔值")
                    with app._lock:
                        cfg = cfgmod.apply_update(app.cfg, body["config"],
                                                  replace=body.get("replace", False))
                        if path == "/api/config":
                            cfgmod.save(cfg, app.config_path)
                            app.cfg = cfg
                except cfgmod.ConfigError as e:
                    return self._json(400, {"error": str(e)})
                except OSError:
                    log.exception("保存配置失败")
                    return self._json(500, {"error": "配置未保存，请检查文件权限或磁盘空间"})
                if path == "/api/preview":
                    return self._json(200, snapshot(app.store, cfg))
                log.info("配置已保存：%s", app.config_path)
                data = app.state_payload()
                return self._json(200, data)

            if path == "/api/collect":
                # 采集很慢（全量约 1 分钟），放后台跑，立刻返回，前端轮询状态。
                app.start_background_collect()
                data = app.state_payload()
                return self._json(200, data)

            if path == "/api/handle":
                username = body.get("username") or ""
                if not isinstance(username, str) or not username:
                    return self._json(400, {"error": "缺少 username"})
                # 只是「在本机忽略这次未读」，微信那边依然算未读；
                # 之后再来新消息会自动重新出现。
                app.store.ignore_session(app.store.resolve(username))
                data = app.state_payload()
                data["handled"] = 1
                return self._json(200, data)

            if path == "/api/quit":
                app.quit_event.set()
                return self._json(200, {"ok": True, "message": "正在退出"})

            return self._json(404, {"error": "unknown endpoint"})

        def log_message(self, fmt, *args):
            log.debug("%s - %s", self.address_string(), fmt % args)

    return Handler


def create_server(app: AppState, port: int) -> ThreadingHTTPServer:
    """建一个只监听本机的 HTTP 服务（不启动）。"""
    return ThreadingHTTPServer(("127.0.0.1", port), _make_handler(app))


def serve(store, config_path: str, port: int = 8765, open_browser: bool = True,
          background_collect: bool = False, source_kwargs: dict = None):
    """启动面板。阻塞运行，Ctrl+C 退出。"""
    app = AppState(store, config_path, source_kwargs)
    httpd = create_server(app, port)
    url = f"http://127.0.0.1:{httpd.server_address[1]}/"
    print(f"面板已启动：{url}")
    print("（只监听本机 127.0.0.1，不对外网开放；Ctrl+C 退出）")
    if background_collect:
        app.start_background_collect()          # 先开窗口，采集在后台跑
    if open_browser:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()
    try:
        httpd.timeout = 0.5
        while not app.quit_event.is_set():
            httpd.handle_request()
    except KeyboardInterrupt:
        print("\n正在关闭...")
    finally:
        httpd.server_close()
