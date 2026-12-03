"""一键准备 macOS 数据：调用 wxq 取密钥并解密到本程序自己的目录。

为什么需要：微信 Mac 的数据库是加密的，本程序只读、不解密。
以前让用户自己去找第三方工具、读它的文档、记它的命令；现在只要：

    python -m pip install wxq
    python -m wechat_triage prepare
    python -m wechat_triage panel

三步就行，不需要去别的仓库学怎么用。

prepare 做四件事：
1. 找到微信数据目录（wxq 的 auto_detect）
2. 从微信进程内存提取密钥（macOS 首次可能需要重新签名/授权）
3. 把所有 .db（含 -wal）解密到 ~/.wechat_triage/decrypted/<账号>/db_storage/
4. 之后 doctor / panel 会自动认得这个目录，不用再传 --db-dir
"""
import json
import logging
import os
import sys

log = logging.getLogger(__name__)

SQLITE_HEADER = b"SQLite format 3\x00"
DEFAULT_OUT = os.path.join(os.path.expanduser("~"), ".wechat_triage", "decrypted")


def output_root() -> str:
    """解密输出根目录（本程序自己维护，不和 wxq 的缓存混用）。"""
    return DEFAULT_OUT


def load_wxq():
    """返回 (crypto, key_utils, wxq_config, extract_keys)；没装返回 None。"""
    try:
        from wxq.core import crypto, key_utils
        from wxq.core import config as wxq_config
        from wxq.keys import extract_keys
    except ImportError:
        return None
    return crypto, key_utils, wxq_config, extract_keys


def is_plaintext_sqlite(path: str) -> bool:
    try:
        with open(path, "rb") as f:
            return f.read(16) == SQLITE_HEADER
    except OSError:
        return False


def list_databases(db_dir: str) -> list:
    out = []
    for dirpath, dirs, names in os.walk(db_dir):
        dirs[:] = [d for d in dirs if d != "migrate"]
        for name in names:
            if name.endswith(".db") and not name.endswith(("-wal", "-shm")):
                out.append(os.path.join(dirpath, name))
    return sorted(out)


def decrypt_tree(db_dir: str, base_out: str, keys: dict, crypto, key_utils,
                 on_progress=None) -> dict:
    """按原目录结构解密，输出可以直接当 --db-dir 用。"""
    stats = {"成功": 0, "跳过": 0, "失败": 0, "输出": base_out}
    dbs = list_databases(db_dir)
    for index, path in enumerate(dbs, start=1):
        rel = os.path.relpath(path, db_dir)
        rel_key = rel.replace(os.sep, "/")
        if on_progress:
            on_progress(index, len(dbs), rel_key)
        info = key_utils.get_key_info(keys, rel_key)
        if not info:
            stats["跳过"] += 1
            continue
        out_path = os.path.join(base_out, rel)
        os.makedirs(os.path.dirname(out_path), exist_ok=True)
        try:
            enc_key = bytes.fromhex(str(info["enc_key"]))
            crypto.full_decrypt(path, out_path, enc_key)
            wal_path = path + "-wal"
            if os.path.exists(wal_path):
                crypto.decrypt_wal(wal_path, out_path, enc_key)
            stats["成功"] += 1
        except Exception as e:              # 单个库失败不影响其它库
            log.warning("解密 %s 失败：%s", rel_key, e)
            stats["失败"] += 1
    return stats


def run(db_dir: str = None, out_dir: str = None, force: bool = False,
        verbose: bool = True) -> int:
    mods = load_wxq()
    if not mods:
        print("[缺少依赖] 解密微信数据库需要 wxq（纯 Python，一条命令装好）：")
        print("   python -m pip install wxq")
        print("然后再运行：python -m wechat_triage prepare")
        return 1
    crypto, key_utils, wxq_config, extract_keys = mods

    # 1) 找数据目录
    if db_dir:
        db_dir = os.path.abspath(os.path.expanduser(db_dir))
    else:
        db_dir = wxq_config.auto_detect_db_dir() or ""
    if not db_dir or not os.path.isdir(db_dir):
        print("[找不到微信数据目录]")
        print("   macOS 默认在：~/Library/Containers/com.tencent.xinWeChat/"
              "Data/Documents/xwechat_files/<账号>/db_storage")
        print("   如果不在默认位置，用 --db-dir 指定这个 db_storage 目录。")
        return 1
    if verbose:
        print(f"[1/3] 微信数据目录：{db_dir}")

    # 2) 取密钥（有缓存就直接用）
    keys_file = wxq_config.KEYS_FILE
    keys = {}
    if os.path.exists(keys_file) and not force:
        try:
            with open(keys_file, encoding="utf-8") as f:
                keys = json.load(f) or {}
        except (OSError, ValueError):
            keys = {}
    if keys:
        if verbose:
            print(f"[2/3] 复用已提取的密钥：{len(keys)} 个")
    else:
        if verbose:
            print("[2/3] 正在从微信进程内存提取密钥"
                  "（macOS 首次可能需要给微信重新签名/授权）…")
        try:
            keys = extract_keys(db_dir, keys_file) or {}
        except Exception as e:
            print(f"[提取密钥失败] {e}")
            if sys.platform == "win32":
                print("   Windows 上一般不需要 prepare：程序会直接用 wechatauto 读库。")
                print("   若确实要解密（比如导出明文做备份），请以管理员身份重试")
                print("   （读取微信进程内存需要权限）：")
                print("     右键「终端/PowerShell」→ 以管理员身份运行，再执行同样的命令")
            elif sys.platform == "darwin":
                print("   macOS 的提示：")
                print("   · 允许「终端」拥有完全磁盘访问权限")
                print("   · 系统完整性保护会拦截读进程内存，wxq 会尝试给微信重新签名并重启它")
                print("   · 微信需要保持登录；必要时用 sudo 重新运行本命令")
            else:
                print("   Linux 的提示：")
                print("   · 读取 /proc/<pid>/mem 需要足够权限，必要时用 sudo 运行")
                print("   · 确认微信正在运行且已登录")
            return 1
    if not keys:
        print("[提取密钥失败] 没拿到任何密钥，微信是否已登录？")
        return 1

    # 3) 解密到本程序自己的目录
    account = os.path.basename(os.path.dirname(db_dir.rstrip(os.sep))) or "account"
    root = os.path.abspath(os.path.expanduser(out_dir)) if out_dir else output_root()
    base_out = os.path.join(root, account, "db_storage")
    if verbose:
        print(f"[3/3] 解密到 {root} …")
        stats = decrypt_tree(db_dir, base_out, keys, crypto, key_utils,
                             on_progress=_progress_printer())
    else:
        stats = decrypt_tree(db_dir, base_out, keys, crypto, key_utils)
    if verbose:
        print()
    print(f"完成：成功 {stats['成功']} 个库"
          f"（跳过 {stats['跳过']} 个没有密钥，失败 {stats['失败']} 个）")
    if not stats["成功"]:
        print("[失败] 一个库都没解出来，请核对数据目录是否正确。")
        return 1

    # 校验：至少 session.db 是明文
    sample = os.path.join(base_out, "session", "session.db")
    if os.path.exists(sample) and not is_plaintext_sqlite(sample):
        print("[异常] 解出来的 session.db 不是明文，请把这次输出发给我。")
        return 1

    print()
    print("接下来直接运行（会自动使用这个目录，不用再传 --db-dir）：")
    print("   python -m wechat_triage doctor      # 确认数据可用")
    print("   python -m wechat_triage panel       # 打开面板")
    print("   python -m wechat_triage collect     # 采集一次")
    return 0


def _progress_printer():
    def show(index, total, rel):
        # 每 10 个打一次，避免刷屏
        if index == 1 or index == total or index % 10 == 0:
            print(f"   [{index}/{total}] {rel}", flush=True)
    return show
