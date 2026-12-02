"""只读数据源：直接打开微信本地数据库。

⚠️ 关键设计：这里**不使用** `wechatauto.WeChat`，只用 `wechatauto.db.WeChatDB`。

原因：`WeChat()` 会初始化 UI 自动化（热激活 UIA 树、抢窗口焦点、驱动鼠标键盘），
对一个「只看不发」的识别程序来说，那是完全不必要且有害的副作用 ——
它会打断用户正在做的事，也可能因为锁屏等原因失败。

`WeChatDB` 只做一件事：提取密钥、打开加密的 SQLite 文件、执行 SELECT。
它不碰微信窗口，不抢焦点，因此在后台静默运行是安全的。

依赖不可用时抛 SourceError，由上层降级为友好提示，而不是崩溃。
"""
import logging
import os
import sys

log = logging.getLogger(__name__)


def open_source(db_dir: str = None, workdir: str = None, kind: str = "auto"):
    """按平台/类型创建只读数据源。

    对上层来说这几种类是同一种东西（鸭子类型），只有 3 个必需方法：
    ``self_info()`` / ``sessions()`` / ``messages()``，
    外加两个可选方法 ``unread_map()`` / ``contact_labels()``。

    kind: ``auto``（默认，按操作系统判断）/ ``wechat`` / ``wecom``
    """
    if kind == "wecom":
        from .wecom_source import WeComSource
        return WeComSource(db_dir=db_dir, workdir=workdir)
    if kind == "wechat":
        return WeChatSource(db_dir=db_dir, workdir=workdir)
    if sys.platform == "darwin":
        from .mac_source import MacSource
        return MacSource(db_dir=db_dir, workdir=workdir)
    return WeChatSource(db_dir=db_dir, workdir=workdir)


def _read_varint(buf: bytes, i: int):
    shift = 0
    value = 0
    while i < len(buf):
        byte = buf[i]
        i += 1
        value |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return value, i
        shift += 7
    raise ValueError("varint 截断")


def _pb_fields(buf: bytes):
    """极简 protobuf 扫描，产出 (字段号, wire_type, 值)。只用于读微信的 blob。"""
    out = []
    i = 0
    while i < len(buf):
        key, i = _read_varint(buf, i)
        field_no, wire = key >> 3, key & 7
        if wire == 0:
            value, i = _read_varint(buf, i)
            out.append((field_no, 0, value))
        elif wire == 2:
            length, i = _read_varint(buf, i)
            out.append((field_no, 2, bytes(buf[i:i + length])))
            i += length
        elif wire == 5:
            i += 4
        elif wire == 1:
            i += 8
        else:
            break
    return out


def _pb_field(buf: bytes, field_no: int):
    """取某个 length-delimited 字段的原始字节，没有则返回 b""。"""
    try:
        for no, wire, value in _pb_fields(buf):
            if no == field_no and wire == 2:
                return value
    except (ValueError, IndexError):
        pass
    return b""


class SourceError(RuntimeError):
    pass


def _has_accounts(path: str) -> bool:
    """这个目录下面能不能找到「已登录账号」的 db_storage。"""
    if not path or not os.path.isdir(path):
        return False
    try:
        from wechatauto.db import _find_account_dirs
        return bool(_find_account_dirs(path))
    except Exception:
        return False


def resolve_db_dir(db_dir: str = None) -> str:
    """找出可用的微信数据目录。

    实测踩到的坑：微信配置里写的目录（形如 ``D:\\某个目录``）是**上一级**，
    真正的账号目录在它下面的 xwechat_files\\ 里。直接把它当 db_dir 传进去，
    库会报「未找到任何已登录账号的数据库」，很难猜。
    所以这里对每个候选都自动下沉一层试试。
    """
    candidates = []
    if db_dir:
        candidates += [db_dir, os.path.join(db_dir, "xwechat_files")]
    else:
        try:
            from wechatauto.db import auto_detect_db_dir
            base = auto_detect_db_dir()
        except Exception:
            base = None
        home = os.path.expanduser("~")
        for c in (base,
                  os.path.join(home, "Documents", "xwechat_files"),
                  os.path.join(home, "Documents", "WeChat Files")):
            if c:
                candidates += [c, os.path.join(c, "xwechat_files")]

    for path in candidates:
        if _has_accounts(path):
            return path
    # 都没找到就原样返回，交给库抛出它自己的错误
    return db_dir or ""


class WeChatSource:
    """微信本地库的只读封装。"""

    def __init__(self, db_dir: str = None, workdir: str = None):
        self._db = None
        self._db_dir = db_dir
        self._workdir = workdir

    # ---------------- 连接 ----------------
    def connect(self):
        if self._db is not None:
            return
        try:
            from wechatauto.db import WeChatDB
        except ImportError as e:
            raise SourceError(
                "未安装 wechatauto-replica，请先执行：\n"
                "  .venv\\Scripts\\python.exe -m pip install -r requirements.txt"
            ) from e
        resolved = resolve_db_dir(self._db_dir)
        try:
            self._db = WeChatDB(db_dir=resolved or None, workdir=self._workdir)
        except Exception as e:
            msg = str(e)
            hint = ""
            if "Weixin.exe" in msg or "登录" in msg:
                hint = (
                    "\n可能的原因：\n"
                    "  1. 微信 PC 端没有登录（只是打开了登录界面不算）\n"
                    "  2. 程序跑在受限环境里，看不到/打不开微信进程\n"
                    "     —— 请在**你自己**的终端窗口里运行，不要在沙箱/服务里跑\n"
                    f"  3. 微信刚升级过（当前 4.2.1.11），wechatauto 可能尚未适配\n"
                    "     可尝试升级依赖：.venv\\Scripts\\python.exe -m pip install -U wechatauto-replica\n"
                    f"\n已确认的数据目录：{resolved or '(未找到)'}"
                )
            raise SourceError(f"打开微信数据库失败：{msg}{hint}") from e

    @property
    def db(self):
        if self._db is None:
            self.connect()
        return self._db

    # ---------------- 账号 ----------------
    def self_info(self) -> dict:
        info = self.db.get_self_info() or {}
        return {
            "username": info.get("username") or "",
            "nickname": info.get("nick_name") or info.get("remark") or "",
        }

    # ---------------- 会话 ----------------
    def sessions(self, limit: int = 500, known_names: dict = None) -> list:
        """返回 [{username, name, is_group, unread, last_time}, ...]

        名字解析顺序：会话自带 name → 批量群名 → 本地缓存 → 单个查询。

        性能上有讲究：微信的 get_sessions 不返回名字，逐个 get_nickname 每次约 51ms，
        384 个会话就是 20 秒。所以先用 get_groups() 一次拿全部群名（0.14 秒），
        再用调用方传进来的 known_names 缓存，最后才对真正没见过的会话单独查。
        """
        try:
            raw = self.db.get_sessions(limit=limit)
        except Exception as e:
            raise SourceError(f"读取会话列表失败：{e}") from e

        groups = self._group_names()
        known_names = known_names or {}
        self.resolved_names = {}
        out = []
        for s in raw or []:
            username = s.get("username") or ""
            if not username:
                continue
            is_group = username.endswith("@chatroom")
            name = s.get("name") or groups.get(username) or known_names.get(username) or ""
            if not name:
                # 实在没有才单查；群聊这里也能拿到真实群名
                try:
                    name = self.db.get_nickname(username) or username
                except Exception:
                    name = username
            if name and name != username:
                self.resolved_names[username] = name
            out.append({
                "username": username,
                "name": name,
                "is_group": is_group,
                "unread": int(s.get("unread") or 0),
                "last_time": float(s.get("last_time") or 0),
            })
        return out

    def _group_names(self) -> dict:
        """一次性取全部群名。

        比逐个 get_nickname 快两个数量级：实测 150 个群 0.14 秒 vs 7.6 秒。
        """
        if getattr(self, "_groups_cache", None) is not None:
            return self._groups_cache
        names = {}
        try:
            for group in self.db.get_groups() or []:
                username = group.get("username") or ""
                name = group.get("name") or ""
                if username and name:
                    names[username] = name
        except Exception as e:
            log.warning("批量读取群名失败，回退到逐个查询：%s", e)
        self._groups_cache = names
        return names

    # ---------------- 微信联系人标签 ----------------
    def contact_labels(self) -> dict:
        """返回 {username: [微信标签名, ...]}。

        逆向出来的存储位置（2026-12 实测，微信 4.2.x）：
          - 标签定义在 contact.db 的 ``contact_label``（label_id_, label_name_）
          - 联系人对应哪些标签，存在 ``contact.extra_buffer`` 这个 protobuf 的
            **字段 30**，值是逗号分隔的 id 字符串，如 ``"11"``、``"4,7"``。

        验证样本：备注「张三」→ "11" → 初中同学 ✅
        多标签：备注「舅舅」→ "1,4" → 舅舅 + 非同学 ✅
        """
        try:
            db = self.db
        except SourceError:
            return {}
        rel = None
        for r, path, _ in db._db_files:
            if os.path.basename(path.replace("\\", "/")) == "contact.db":
                rel = r
                break
        if rel is None:
            return {}
        try:
            conn = db._open(rel)
            names = {}
            for row in conn.execute("SELECT label_id_, label_name_ FROM contact_label"):
                if row["label_name_"]:
                    names[str(row["label_id_"])] = row["label_name_"]

            out = {}
            cursor = conn.execute(
                "SELECT username, extra_buffer FROM contact "
                "WHERE extra_buffer IS NOT NULL AND length(extra_buffer) > 0"
            )
            for row in cursor:
                ids = _pb_field(bytes(row["extra_buffer"]), 30)
                if not ids:
                    continue
                tags = [names.get(part.strip()) for part in ids.decode("utf-8", "ignore").split(",")]
                tags = [t for t in tags if t]
                if tags:
                    out[row["username"]] = tags
            return out
        except Exception as e:
            log.warning("读取联系人标签失败：%s", e)
            return {}

    # ---------------- 未读清单 ----------------
    def unread_map(self) -> dict:
        """返回 {username: set(local_id)} —— 微信自己维护的**精确**未读清单。

        会话表里只有 unread_count 这个数字，哪几条是未读没有直接说。
        但 session.db 的 SessionUnreadListTable_N 精确记录了每条未读消息的
        local_id，通过 username_id → Name2Id.rowid 关联到会话。

        实测与 unread_count 完全吻合（62→62、61→61、36→36），
        比「取最后 N 条」的推断可靠得多。读不到时返回空 dict，调用方回退。
        """
        try:
            db = self.db
        except SourceError:
            return {}
        rel = None
        for r, path, _ in db._db_files:
            if os.path.basename(path.replace("\\", "/")) == "session.db":
                rel = r
                break
        if rel is None:
            return {}
        try:
            conn = db._open(rel)
            tables = [row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type='table' AND name LIKE 'SessionUnreadListTable%'"
            )]
            out = {}
            for table in tables:
                cursor = conn.execute(
                    f"SELECT n.user_name AS name, u.local_id AS lid "  # noqa: S608 - 表名来自 sqlite_master
                    f"FROM {table} u JOIN Name2Id n ON n.rowid = u.username_id "
                    f"WHERE n.user_name IS NOT NULL AND u.local_id IS NOT NULL"
                )
                for row in cursor:
                    out.setdefault(row["name"], set()).add(int(row["lid"]))
            return out
        except Exception as e:
            log.warning("读取未读清单失败（将回退到推断模式）：%s", e)
            return {}

    # ---------------- 消息 ----------------
    def messages(self, username: str, limit: int = 300) -> list:
        """返回该会话最近 limit 条原始消息（库原始 dict）。"""
        try:
            return self.db.get_messages(username, limit=limit) or []
        except Exception as e:
            # 微信正在写入时可能读到不一致快照，不让它中断整轮采集
            log.warning("读取会话 %s 的消息失败：%s", username, e)
            return []

    # ---------------- 媒体：语音 ----------------
    def voice_file(self, username: str, local_id: int, out_dir: str) -> str:
        """把一条语音消息导出成 .silk 文件；失败返回空串。

        wechatauto 的 MediaDownloader 会从 media_0.db 里取 voice_data 落盘，
        不需要走网络，也不需要 UI 操作。
        """
        try:
            from wechatauto.media import MediaDownloader
        except ImportError:
            return ""
        try:
            if getattr(self, "_media_downloader", None) is None:
                self._media_downloader = MediaDownloader(self.db, save_dir=out_dir)
            path = self._media_downloader.download_voice(username, int(local_id),
                                                         save_dir=out_dir)
            return path or ""
        except Exception as e:
            log.warning("导出语音失败 %s#%s：%s", username, local_id, e)
            return ""
