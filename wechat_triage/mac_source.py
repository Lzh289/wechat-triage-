"""macOS 数据源。

微信 Mac 和 Windows 用的是同一套 WCDB（SQLCipher 4）加密方案，数据库结构也一致，
所以**上层逻辑完全可以复用**：sessions / messages / unread_map / contact_labels
的查询和 Windows 版一模一样。

分工：

- **解密**交给成熟工具做。市面上已有多个经过真机验证的实现
  （wxq、wechat-decrypt、wechat-mac-export），它们从微信进程内存里扫出
  ``x'<64hex_key><32hex_salt>'`` 格式的密钥再解页。
  本模块**不自己实现加密**——手写 SQLCipher 页解密一旦在保留区长度或页首布局上
  差一点，产出的不是报错而是坏数据，比不做更糟。

- **本模块负责**：找到解密后的库 → 按和 Windows 完全相同的 SQL 查询 → 交给打分引擎。

用法：先用上述任一工具把 ``db_storage`` 解密到一个目录，然后：

    python -m wechat_triage sessions --db-dir <解密后目录>

目录结构要求与微信原版一致（下面任一即可）：:

    <dir>/                                      # 直接就是账号目录
    └── db_storage/{contact,session,message_0}.db

    <dir>/                                      # 或者上一层
    └── wxid_xxx/db_storage/...
"""
import hashlib
import logging
import os
import sqlite3
import time

from .source import SourceError, _pb_field

log = logging.getLogger(__name__)

SQLITE_HEADER = b"SQLite format 3\x00"
MAX_CONTENT_BYTES = 8 * 1024 * 1024


def listdir_retry(path: str, attempts: int = 5) -> list:
    """os.listdir 的 EINTR 重试。

    CPython 不会自动重试 readdir()——PEP 475 只覆盖 read/write/select 等，
    目录流被信号打断时无法安全恢复，于是直接把 InterruptedError 抛上来。

    macOS 上访问微信的容器目录（更别说首次授权弹窗）时，系统信号、
    子进程退出都可能打断这一次扫描。这是**瞬时**状态，重试就能过去；
    权限不足、目录不存在之类的重试也没用，所以只吞 InterruptedError。
    """
    for i in range(attempts):
        try:
            return os.listdir(path)
        except InterruptedError:
            if i == attempts - 1:
                raise
            log.debug("os.listdir 被信号打断，第 %d 次重试：%s", i + 1, path)
            time.sleep(0.05 * (i + 1))
    return []


def describe_os_error(exc: OSError, path: str = "") -> str:
    """把底层 OSError 翻成用户能照做的说明。"""
    where = path or getattr(exc, "filename", "") or "微信数据目录"
    if isinstance(exc, InterruptedError):
        return (
            "读取微信数据目录时被系统打断（重试多次仍失败）。\n"
            "macOS 首次访问其它 App 的容器目录会弹授权，期间系统调用会被中断。\n"
            "请到「系统设置 → 隐私与安全性 → 完全磁盘访问权限」里允许你的终端（或运行本程序的 App），\n"
            "然后点「重新采集」再试一次。\n"
            f"路径：{where}"
        )
    if isinstance(exc, PermissionError):
        return (
            "没有权限读取微信数据目录。\n"
            "macOS 上需要在「系统设置 → 隐私与安全性 → 完全磁盘访问权限」里\n"
            "允许你的终端（或运行本程序的 App），然后重启终端再试。\n"
            f"路径：{where}"
        )
    return f"读取微信数据目录失败：{exc}\n路径：{where}"


def decode_content(content) -> str:
    """微信 4.x 正文可能是 UTF-8 或 zstd；失败时保留空正文而非乱码。"""
    if isinstance(content, str):
        return content
    if not isinstance(content, (bytes, bytearray)):
        return ""
    data = bytes(content)
    if data.startswith(b"\x28\xb5\x2f\xfd"):
        try:
            import zstandard
        except ImportError as e:
            raise SourceError("读取压缩消息需要 zstandard，请安装项目依赖") from e
        try:
            # 已知长度先校验；未知长度由 max_output_size 限制，并拒绝截断帧。
            if zstandard.frame_content_size(data) > MAX_CONTENT_BYTES:
                log.warning("压缩消息正文超过解码大小上限")
                return ""
            data = zstandard.ZstdDecompressor(
                max_window_size=MAX_CONTENT_BYTES // 1024
            ).decompress(data, max_output_size=MAX_CONTENT_BYTES, allow_extra_data=False)
        except zstandard.ZstdError:
            log.warning("无法解压消息正文")
            return ""
    if len(data) > MAX_CONTENT_BYTES:
        log.warning("消息正文超过解码大小上限")
        return ""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return ""

# 微信 Mac 4.x 的默认数据根目录
DB_ROOT_CANDIDATES = [
    "~/Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files",
    "~/Library/Containers/com.tencent.xinWeChat/Data/Library/Application Support/com.tencent.xinWeChat",
    "~/Documents/xwechat_files",
]

MSG_TYPE_NAMES = {
    1: "文本", 3: "图片", 34: "语音", 43: "视频", 47: "动画表情",
    48: "位置", 49: "文件/链接/卡片", 10000: "系统消息",
}


# ---------------------------------------------------------------- 目录
def default_db_roots() -> list:
    return [os.path.expanduser(p) for p in DB_ROOT_CANDIDATES]


def find_accounts(root: str) -> list:
    """返回 root 下所有「含 db_storage 的账号目录」。root 本身是账号目录时也认。

    目录扫描用 listdir_retry：macOS 上被信号打断是常事，一次 EINTR 不该让整次采集失败。
    重试后仍然失败的 OSError 会抛出去，由 connect() 翻成人话。
    """
    if not root or not os.path.isdir(root):
        return []
    if os.path.isdir(os.path.join(root, "db_storage")):
        return [root]
    out = []
    for name in sorted(listdir_retry(root)):
        path = os.path.join(root, name)
        if os.path.isdir(os.path.join(path, "db_storage")):
            out.append(path)
    return out


def resolve_db_dir(db_dir: str = None) -> str:
    """找到含账号目录的上一层（和 Windows 版语义一致）。

    多个候选里只要有一个读不了（权限/被打断），不应该连累其它候选，
    所以逐个试、记下最后一个错误，全都失败时再抛出来。
    """
    if not db_dir:
        # 本程序 prepare 解密出来的目录优先（那是明文，能直接读）
        try:
            from .prepare import output_root

            prepared = output_root()
            if prepared and find_accounts(prepared):
                return prepared
        except Exception:          # 没装 wxq 或目录不存在都不影响正常流程
            pass
    candidates = [os.path.expanduser(db_dir)] if db_dir else default_db_roots()
    last_error = None
    for root in candidates:
        try:
            if find_accounts(root):
                return root
        except OSError as e:              # 这个候选读不了，换下一个
            last_error = e
            log.warning("候选目录无法读取，跳过：%s（%s）", root, e)
    if last_error is not None and not db_dir:
        raise last_error
    return os.path.expanduser(db_dir) if db_dir else ""


def is_plaintext_sqlite(path: str) -> bool:
    try:
        with open(path, "rb") as f:
            return f.read(16) == SQLITE_HEADER
    except OSError:
        return False


def msg_table_name(username: str) -> str:
    """微信 4.x 的消息表名规则：``Msg_`` + md5(用户名)。"""
    return "Msg_" + hashlib.md5(username.encode()).hexdigest()


# ---------------------------------------------------------------- 数据源
class MacSource:
    """实现和 ``WeChatSource`` 相同的鸭子类型接口。"""

    def __init__(self, db_dir: str = None, workdir: str = None):
        self._db_dir = db_dir
        self._workdir = workdir            # 保留参数，和 Windows 版签名一致
        self._account_dir = ""
        self._connected = False

    # ---------------- 连接 ----------------
    def connect(self):
        if self._connected:
            return
        try:
            root = resolve_db_dir(self._db_dir)
            accounts = find_accounts(root)
        except OSError as e:
            # 之前这里会把 InterruptedError 原样抛到界面上，
            # 用户只看到「[Errno 4] Interrupted system call: '/Users/...'」，完全无从下手。
            raise SourceError(describe_os_error(e)) from e
        if not accounts:
            raise SourceError(
                "没找到微信 Mac 的数据库目录。\n"
                "默认位置：~/Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files\n"
                "若数据库已解密到别处，用 --db-dir 指向它。"
            )
        self._account_dir = accounts[0]
        base = os.path.join(self._account_dir, "db_storage")

        dbs = []
        for dirpath, dirs, names in os.walk(base):
            dirs[:] = [d for d in dirs if d != "migrate"]
            for name in names:
                if name.endswith(".db") and not name.endswith(("-wal", "-shm")):
                    dbs.append(os.path.join(dirpath, name))
        if not dbs:
            raise SourceError(f"{base} 里没有任何 .db 文件。")

        # 微信原版库是加密的，开头不是 SQLite 头。这里明确区分，
        # 免得后面 sqlite3 报一个不知所云的 "file is not a database"。
        encrypted = [p for p in dbs if not is_plaintext_sqlite(p)]
        if encrypted:
            raise SourceError(
                "数据库还是加密状态（开头不是 SQLite 头），需要先解密。\n"
                "最快的做法是让本程序自己解密（需要 wxq）：\n"
                "  python -m pip install wxq\n"
                "  python -m wechat_triage prepare\n"
                "  python -m wechat_triage panel\n"
                "也可以自己用 wxq / wechat-mac-export 解密出 db_storage，\n"
                "再用 --db-dir <目录> 重新运行。\n"
                f"例如：{os.path.relpath(encrypted[0], base)} 仍然是密文。"
            )
        self._connected = True
        log.info("macOS 数据源就绪：%s（%d 个库）",
                 os.path.basename(self._account_dir), len(dbs))

    def _open(self, rel_suffix: str) -> sqlite3.Connection:
        """打开 db_storage 下某个库（按路径后缀匹配）。"""
        self.connect()
        base = os.path.join(self._account_dir, "db_storage")
        for dirpath, _, names in os.walk(base):
            for name in names:
                path = os.path.join(dirpath, name)
                if name.endswith(".db") and path.replace("\\", "/").endswith(rel_suffix):
                    conn = sqlite3.connect(path)
                    conn.row_factory = sqlite3.Row
                    return conn
        raise SourceError(f"没有找到 {rel_suffix}")

    def _all_message_conns(self) -> list:
        self.connect()
        base = os.path.join(self._account_dir, "db_storage", "message")
        conns = []
        if os.path.isdir(base):
            try:
                names = sorted(listdir_retry(base))
            except OSError as e:
                raise SourceError(describe_os_error(e)) from e
            for name in names:
                if name.endswith(".db") and not name.endswith(("-wal", "-shm")):
                    try:
                        conn = sqlite3.connect(os.path.join(base, name))
                        conn.row_factory = sqlite3.Row
                        conns.append(conn)
                    except sqlite3.Error:
                        continue
        return conns

    # ---------------- 查询 ----------------
    def self_info(self) -> dict:
        try:
            conn = self._open("contact.db")
        except SourceError:
            return {"username": "", "nickname": ""}
        try:
            row = conn.execute(
                "SELECT username, nick_name, remark FROM contact "
                "WHERE local_type=1 AND username NOT LIKE 'gh_%' "
                "AND username NOT LIKE '%@chatroom' ORDER BY id LIMIT 1"
            ).fetchone()
            if row:
                return {"username": row["username"],
                        "nickname": row["nick_name"] or row["remark"] or ""}
            return {"username": "", "nickname": ""}
        finally:
            conn.close()

    def sessions(self, limit: int = 500) -> list:
        conn = self._open("session.db")
        try:
            rows = conn.execute(
                "SELECT username, unread_count, last_timestamp FROM SessionTable "
                "WHERE is_hidden=0 ORDER BY sort_timestamp DESC LIMIT ?", (limit,)
            ).fetchall()
        finally:
            conn.close()

        names = {}
        try:
            c = self._open("contact.db")
            try:
                for r in c.execute("SELECT username, nick_name, remark FROM contact"):
                    if r["username"]:
                        names[r["username"]] = r["remark"] or r["nick_name"] or r["username"]
            finally:
                c.close()
        except SourceError:
            pass

        out = []
        for r in rows:
            u = r["username"] or ""
            if not u:
                continue
            out.append({
                "username": u,
                "name": names.get(u, u),
                "is_group": u.endswith("@chatroom"),
                "unread": int(r["unread_count"] or 0),
                "last_time": float(r["last_timestamp"] or 0),
            })
        return out

    def messages(self, username: str, limit: int = 300) -> list:
        table = msg_table_name(username)
        conns = self._all_message_conns()
        try:
            rows = []
            for conn in conns:
                try:
                    hit = conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                        (table,)
                    ).fetchone()
                except sqlite3.Error:
                    continue
                if not hit:
                    continue
                try:
                    rows = conn.execute(
                        f"SELECT local_id, local_type, real_sender_id, create_time, "
                        f"message_content, sort_seq FROM {table} "
                        f"ORDER BY sort_seq DESC LIMIT ?", (limit,)
                    ).fetchall()
                except sqlite3.Error as e:
                    log.warning("读取 %s 失败：%s", table, e)
                break                      # 表只会出现在一个库里
            if not rows:
                return []
            sender_index = self._sender_index()
            out = []
            for r in rows:
                content = decode_content(r["message_content"])
                mtype = r["local_type"] or 0
                sender_id = int(r["real_sender_id"] or 0)
                out.append({
                    "local_id": r["local_id"],
                    "type": MSG_TYPE_NAMES.get(mtype, "其他"),
                    "sender_id": sender_id,
                    "sender_username": sender_index.get(sender_id, ""),
                    "create_time": float(r["create_time"] or 0),
                    "content": content,
                    "sort_seq": int(r["sort_seq"] or 0),
                })
            return out
        finally:
            for c in conns:
                try:
                    c.close()
                except Exception:
                    pass

    def _sender_index(self) -> dict:
        try:
            conn = self._open("message_resource.db")
        except SourceError:
            return {}
        try:
            return {int(rid): (u or "") for rid, u in
                    conn.execute("SELECT rowid, user_name FROM SenderName2Id")}
        except sqlite3.Error:
            return {}
        finally:
            conn.close()

    def unread_map(self) -> dict:
        try:
            conn = self._open("session.db")
        except SourceError:
            return {}
        try:
            tables = [r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name LIKE 'SessionUnreadListTable%'")]
            out = {}
            for t in tables:
                for r in conn.execute(
                    f"SELECT n.user_name AS name, u.local_id AS lid FROM {t} u "
                    f"JOIN Name2Id n ON n.rowid = u.username_id "
                    f"WHERE n.user_name IS NOT NULL AND u.local_id IS NOT NULL"
                ):
                    out.setdefault(r["name"], set()).add(int(r["lid"]))
            return out
        except sqlite3.Error as e:
            log.warning("读取未读清单失败：%s", e)
            return {}
        finally:
            conn.close()

    def contact_labels(self) -> dict:
        try:
            conn = self._open("contact.db")
        except SourceError:
            return {}
        try:
            names = {str(r["label_id_"]): r["label_name_"]
                     for r in conn.execute("SELECT label_id_, label_name_ FROM contact_label")
                     if r["label_name_"]}
            out = {}
            for r in conn.execute(
                "SELECT username, extra_buffer FROM contact "
                "WHERE extra_buffer IS NOT NULL AND length(extra_buffer) > 0"
            ):
                ids = _pb_field(bytes(r["extra_buffer"]), 30)
                if not ids:
                    continue
                tags = [names.get(p.strip()) for p in ids.decode("utf-8", "ignore").split(",")]
                tags = [t for t in tags if t]
                if tags:
                    out[r["username"]] = tags
            return out
        except sqlite3.Error as e:
            log.warning("读取联系人标签失败：%s", e)
            return {}
        finally:
            conn.close()
