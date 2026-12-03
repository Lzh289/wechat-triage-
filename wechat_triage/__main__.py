"""命令行入口：python -m wechat_triage <命令>

    init        生成 config.json（不连微信）
    collect     只采集，不打分
    digest      采集 + 打分 + 打印未读概览
    sessions    列出微信会话（用于填写白名单）
    handle      把某个会话标记为已处理
"""
import argparse
import json
import logging
import os
import sys

from . import config as cfgmod
from .collector import Collector
from .digest import render_text, summarize
from .pipeline import build_sessions
from .source import SourceError, open_source
from .store import Store

DEFAULT_CONFIG = "triage.json"
DEFAULT_DB = "wechat_triage.db"

log = logging.getLogger("wechat_triage")


def _setup_logging(level: str = "INFO") -> None:
    logging.basicConfig(
        level=getattr(logging, str(level).upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )


def _console_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            pass


def _is_our_config(obj) -> bool:
    """判断这个 JSON 是不是本程序的配置。

    本工作区里可能还躺着旧「自动回复」项目的 config.json（结构完全不同），
    它的 auto_reply / wechat / logging 段落本程序并不认识。误把它当配置
    加载会得到一个「全是默认值」的结果，用户却以为设置生效了——所以要显式挡住。
    """
    return isinstance(obj, dict) and ("onboarding" in obj or "labels" in obj)


def _load_cfg(path: str) -> dict:
    if not os.path.exists(path):
        # 没有就自动建一份默认配置，省掉「先 init 再 serve」的额外一步
        cfg = cfgmod.normalize({})
        cfgmod.save(cfg, path)
        print(f"已自动生成默认配置：{path}")
        print("（可以在网页面板的「设置」里改，不用手动编辑文件）")
        return cfg
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except Exception as e:
        raise SystemExit(f"[配置错误] {path} 读取失败：{e}")
    if not _is_our_config(raw):
        raise SystemExit(
            f"[配置错误] {path} 存在，但不是本程序的配置（缺少 onboarding/labels 字段）。\n"
            "  这是旧「自动回复」项目的配置文件。请二选一：\n"
            "    1. 换一个路径： --config triage.json\n"
            "    2. 备份后重建：ren config.json config.legacy.json　再重试"
        )
    try:
        return cfgmod.normalize(raw)
    except cfgmod.ConfigError as e:
        raise SystemExit(f"[配置错误] {e}")


def _open_store(path: str) -> Store:
    return Store(path)


def _build_collector(args, cfg):
    source = open_source(db_dir=args.db_dir, kind=getattr(args, "source", "auto"))
    store = _open_store(args.db)
    return Collector(source, store, cfg), store


# ---------------- 命令 ----------------
def cmd_init(args) -> int:
    path = args.config
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                existing = json.load(f)
        except Exception:
            existing = None
        if _is_our_config(existing):
            if not args.force:
                print(f"{path} 已存在，未覆盖（加 --force 可重建）。")
                return 0
        else:
            print(f"[拒绝] {path} 存在但不是本程序的配置（缺少 onboarding/labels 字段）。")
            print("       为免误删其他文件，已中止。如确认要覆盖请加 --force。")
            return 1

    cfg = cfgmod.normalize({})
    cfgmod.save(cfg, path)
    print(f"已生成 {path}")
    print()
    print("下一步：")
    print("  1. 编辑该文件，把联系人/群填进 assignments 并指定标签，例如：")
    print('       "assignments": { "王总": "老板", "老妈": "家人" }')
    print("  2. 运行 python -m wechat_triage sessions   看清微信里的会话名")
    print("  3. 运行 python -m wechat_triage digest")
    return 0


def cmd_sessions(args) -> int:
    source = open_source(db_dir=args.db_dir, kind=getattr(args, "source", "auto"))
    try:
        source.connect()
        self_info = source.self_info()
        sessions = source.sessions(limit=args.limit)
    except SourceError as e:
        print(f"[无法读取微信数据] {e}")
        return 1

    print(f"当前账号：{self_info.get('nickname') or '(未知)'}  "
          f"(wxid={self_info.get('username') or '?'})")
    print(f"共 {len(sessions)} 个会话：\n")
    for i, s in enumerate(sessions, 1):
        tag = "[群]" if s["is_group"] else "    "
        unread = f"{s['unread']:>3} 未读" if s["unread"] else "       "
        print(f"  {i:>3}. {tag} {s['name']:<24} {unread}  {s['username']}")
    print("\n把想要的会话名填进 config.json 的 scope.contacts / scope.groups，")
    print("（默认 \"*\" 表示全部）。然后到 assignments 里给它们指定标签。")
    return 0


def cmd_transcribe(args) -> int:
    """把历史语音消息补转成文字（结果会缓存，不会重复转）。"""
    cfg = _load_cfg(args.config)
    usable, reason = _voice_available()
    if not usable:
        print(f"[语音识别不可用] {reason}")
        print("安装：pip install pilk faster-whisper")
        return 1
    store = _open_store(args.db)
    source = open_source(db_dir=args.db_dir)
    try:
        from .transcribe import run as run_transcribe

        def progress(index, total, username, local_id):
            print(f"  [{index}/{total}] {username}#{local_id} …", end="", flush=True)

        stats = run_transcribe(store, source, cfg,
                               session_filter=args.session,
                               limit_sessions=args.limit_sessions,
                               on_progress=progress)
        print()
        print(f"候选 {stats['候选']} 条，成功转写 {stats['转写']} 条，失败 {stats['失败']} 条")
    finally:
        store.close()
    return 0


def _voice_available():
    from . import voice
    return voice.available()


def cmd_prepare(args) -> int:
    """一键准备数据：用 wxq 取密钥并解密到本程序目录（macOS 用）。"""
    from .prepare import run as run_prepare
    return run_prepare(db_dir=args.db_dir, out_dir=args.out, force=args.force)


def cmd_doctor(args) -> int:
    """体检：配置 / 数据源 / 本地缓存，直接给出下一步。"""
    from .doctor import run as run_doctor
    result = run_doctor(db_dir=args.db_dir, db_path=args.db,
                        config_path=args.config)
    return 0 if result["ok"] else 1


def cmd_collect(args) -> int:
    cfg = _load_cfg(args.config)
    collector, store = _build_collector(args, cfg)
    try:
        stats = collector.sync(
            session_limit=args.session_limit,
            per_session=args.per_session,
            force=args.force,
            transcribe=_want_transcribe(args, cfg),
        )
    except SourceError as e:
        store.close()
        print(f"[无法读取微信数据] {e}")
        print("请确认：微信 PC 端已登录；依赖已安装（pip install -r requirements.txt）")
        return 1

    print("采集完成：")
    for k, v in stats.items():
        if k == "跳过类型":
            if v:
                detail = "、".join(f"{t}×{n}" for t, n in v.items())
                print(f"  {k}: {detail}")
        else:
            print(f"  {k}: {v}")
    print(f"  库统计: {store.stats()}")
    store.close()
    return 0


def cmd_digest(args) -> int:
    cfg = _load_cfg(args.config)
    collector, store = _build_collector(args, cfg)
    try:
        if not args.no_collect:
            try:
                stats = collector.sync(
                    session_limit=args.session_limit,
                    per_session=args.per_session,
                    force=False,
                        transcribe=_want_transcribe(args, cfg),
                )
                skipped = stats["非文本跳过"] + stats.get("空正文", 0)
                if skipped:
                    detail = "、".join(f"{t}×{n}" for t, n in stats["跳过类型"].items())
                    print(f"[提示] 另有 {skipped} 条消息没有可显示的正文（{detail}）")
                    if stats.get("空正文"):
                        print(f"       其中 {stats['空正文']} 条是正文为空的文本消息，已保留占位。")
            except SourceError as e:
                print(f"[采集失败，改用已有数据] {e}")

        sessions = build_sessions(store, cfg)
        print(render_text(sessions))
        print("\n" + "-" * 60)
        s = summarize(sessions)
        print(f"P0 {s['P0']} · P1 {s['P1']} · P2 {s['P2']} · P3 {s['P3']} "
              f"· 未处理 {s['总未读']} 条")
    finally:
        store.close()
    return 0


def cmd_handle(args) -> int:
    store = _open_store(args.db)
    try:
        username = store.resolve(args.session)
        store.ignore_session(username)
        print(f"已在本机忽略该会话当前未读（会话：{args.session}）")
        print("注意：微信里仍然算未读；有新消息时会重新出现。")
    finally:
        store.close()
    return 0


def cmd_serve(args) -> int:
    cfg = _load_cfg(args.config)
    store = _open_store(args.db)
    try:
        from .server import serve
        # 采集放后台：全量采集要一分钟，不能让人对着空窗口等
        serve(store, args.config, port=args.port,
              open_browser=not args.no_browser,
              background_collect=not args.no_collect,
              source_kwargs={"db_dir": args.db_dir, "kind": args.source})
    finally:
        store.close()
    return 0


def cmd_import_tags(args) -> int:
    """把微信联系人标签导入成本程序的标签与分配。"""
    cfg = _load_cfg(args.config)
    store = _open_store(args.db)
    try:
        source = open_source(db_dir=args.db_dir, kind=getattr(args, "source", "auto"))
        try:
            source.connect()
            tags = source.contact_labels()
        except SourceError as e:
            print(f"[无法读取微信数据] {e}")
            return 1
        if not tags:
            print("没有读到任何联系人标签。")
            return 0

        store.replace_contact_tags(tags)

        # 会话 username → 显示名，用来把标签落到会话上
        names = {s["username"]: s["name"] for s in store.sessions()}

        labels = cfg.setdefault("labels", {})
        assignments = cfg.setdefault("assignments", {})
        mapping = cfg.get("tag_mapping") or {}

        created, assigned = [], []
        for username, tag_list in tags.items():
            if username not in names:
                continue                      # 没有会话的纯联系人，先不管
            # 严格按微信里用户自己的标签顺序取第一个：
            # 「舅舅」的标签是 "1,4"（舅舅 + 非同学），应当归到「舅舅」。
            # 不能因为「非同学」先被别的联系人创建就退而求其次——那样家人会被
            # 分到一个泛标签上，排序全乱。
            target = None
            for tag in tag_list:
                if tag in mapping:
                    target = mapping[tag]
                    break
            if target is None:
                target = tag_list[0]          # 用微信标签原名
            if target not in labels:
                labels[target] = {"base": 50, "sla_minutes": 240}
                created.append(target)
            assignments[username] = target
            assigned.append((names[username], target))

        if args.dry_run:
            print(f"[预演] 将新建 {len(created)} 个标签，分配 {len(assigned)} 个会话：")
            for name, target in assigned[:30]:
                print(f"   {name}  ->  {target}")
            if len(assigned) > 30:
                print(f"   …还有 {len(assigned) - 30} 个")
            return 0

        cfgmod.save(cfg, args.config)
        print(f"已导入微信标签：{len(tags)} 个联系人带标签")
        if created:
            print(f"  新建标签 {len(created)} 个：{'、'.join(created)}")
        print(f"  分配会话 {len(assigned)} 个")
        for name, target in assigned[:20]:
            print(f"     {name}  ->  {target}")
        if len(assigned) > 20:
            print(f"     …还有 {len(assigned) - 20} 个")
        print()
        print("下一步：到设置页给这些标签调「基础分」和「回复时限」——")
        print("        新建的标签默认是 base=50 / 240 分钟，需要你按关系远近改。")
    finally:
        store.close()
    return 0


# ---------------- 入口 ----------------
def cmd_widget(args) -> int:
    """桌面火花挂件：未读越多，火花填得越满，满了开始燃烧。"""
    _load_cfg(args.config)
    store = _open_store(args.db)
    try:
        return _make_widget(store, args).run()
    finally:
        store.close()


def _make_widget(store, args):
    """渲染器选择：auto 优先 PyQt6（能画渐变光晕），没装就退回 Tk。"""
    choice = getattr(args, "renderer", "auto")
    asset = getattr(args, "asset", None) or os.environ.get("FLAME_ASSET")
    common = dict(capacity=args.capacity, interval=args.interval, size=args.size,
                  asset_path=asset,
                  source_kwargs={"db_dir": args.db_dir, "kind": args.source},
                  auto_collect=not args.no_collect,
                  title="未读火花 · 微信")
    if choice in ("auto", "qt"):
        try:
            from .widget_qt import QtFlameWidget
            return QtFlameWidget(store, args.config, **common)
        except ImportError:
            if choice == "qt":
                raise SystemExit("未安装 PyQt6。安装：pip install PyQt6")
            print("[提示] 没装 PyQt6，退回 Tk 渲染（没有渐变光晕）。")
            print("       想要更好看：pip install PyQt6")
    from .widget import FlameWidget
    return FlameWidget(store, args.config, **common)


def cmd_panel(args) -> int:
    """一键启动：起服务 + 打开应用窗口，关窗即退出（等同 start.bat）。"""
    from .panel import main as panel_main

    argv = ["--config", args.config, "--db", args.db, "--port", str(args.port)]
    argv.extend(["--source", args.source])
    if args.db_dir:
        argv.extend(["--db-dir", args.db_dir])
    if args.no_browser:
        argv.append("--no-browser")
    if args.no_collect:
        argv.append("--no-collect")
    return panel_main(argv) or 0


def build_parser() -> argparse.ArgumentParser:
    # 全局参数同时挂到主解析器和每个子命令上，这样
    # `wechat_triage --config x digest` 和 `wechat_triage digest --config x` 都能用。
    # 子命令那份用 SUPPRESS 作默认值，避免它把主解析器已经解析到的值覆盖成 None。
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", default=argparse.SUPPRESS)
    common.add_argument("--db", default=argparse.SUPPRESS)
    common.add_argument("--db-dir", default=argparse.SUPPRESS)
    common.add_argument("--source", default=argparse.SUPPRESS, choices=["auto", "wechat", "wecom"])
    common.add_argument("--verbose", action="store_true", default=argparse.SUPPRESS)

    p = argparse.ArgumentParser(
        prog="wechat_triage", description="微信未读消息识别与优先级概览（只读、本地）"
    )
    p.add_argument("--config", default=DEFAULT_CONFIG, help="配置文件路径")
    p.add_argument("--db", default=DEFAULT_DB, help="本地缓存数据库路径")
    p.add_argument("--db-dir", default=None,
                   help="数据库目录（macOS/企微指向解密后的目录）")
    p.add_argument("--source", default="auto", choices=["auto", "wechat", "wecom"],
                   help="数据源类型（默认按操作系统自动判断）")
    p.add_argument("--verbose", action="store_true", help="打印调试日志")
    sub = p.add_subparsers(dest="command")

    sp = sub.add_parser("init", parents=[common], help="生成默认配置文件")
    sp.add_argument("--force", action="store_true", help="覆盖已存在的配置")
    sp.set_defaults(func=cmd_init)

    sp = sub.add_parser("sessions", parents=[common], help="列出微信会话")
    sp.add_argument("--limit", type=int, default=500)
    sp.set_defaults(func=cmd_sessions)

    sp = sub.add_parser("collect", parents=[common], help="只采集，不打分")
    sp.add_argument("--session-limit", type=int, default=500)
    sp.add_argument("--per-session", type=int, default=300)
    sp.add_argument("--force", action="store_true", help="忽略增量检查，全量拉取")
    sp.add_argument("--transcribe", action="store_true",
                    help="把语音消息转成文字（本地识别，首次会下载模型）")
    sp.set_defaults(func=cmd_collect)

    sp = sub.add_parser("digest", parents=[common], help="采集并打印未读概览")
    sp.add_argument("--session-limit", type=int, default=500)
    sp.add_argument("--per-session", type=int, default=300)
    sp.add_argument("--no-collect", action="store_true", help="只用已有数据打分")
    sp.add_argument("--transcribe", action="store_true",
                    help="把语音消息转成文字（本地识别，首次会下载模型）")
    sp.set_defaults(func=cmd_digest)

    sp = sub.add_parser("handle", parents=[common], help="把会话标记为已处理")
    sp.add_argument("session", help="会话显示名")
    sp.set_defaults(func=cmd_handle)

    sp = sub.add_parser("serve", parents=[common], help="启动网页面板")
    sp.add_argument("--port", type=int, default=8765)
    sp.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
    sp.add_argument("--no-collect", action="store_true", help="启动时不采集")
    sp.set_defaults(func=cmd_serve)

    sp = sub.add_parser("panel", parents=[common],
                        help="一键启动：应用窗口 + 关窗即退出（等同 start.bat）")
    sp.add_argument("--port", type=int, default=8765)
    sp.add_argument("--no-browser", action="store_true", help="不打开浏览器窗口")
    sp.add_argument("--no-collect", action="store_true", help="启动时不采集")
    sp.set_defaults(func=cmd_panel)

    sp = sub.add_parser("import-tags", parents=[common],
                        help="从微信联系人标签导入标签与分配")
    sp.add_argument("--dry-run", action="store_true", help="只看结果，不写入配置")
    sp.set_defaults(func=cmd_import_tags)
    sp = sub.add_parser("widget", parents=[common],
                        help="桌面火花挂件：未读越多填得越满，满了就燃烧")
    sp.add_argument("--capacity", type=int, default=50, help="多少条未读填满（默认 50）")
    sp.add_argument("--interval", type=float, default=60.0, help="自动刷新间隔秒（默认 60）")
    sp.add_argument("--size", type=int, default=170, help="挂件大小像素（默认 170）")
    sp.add_argument("--no-collect", action="store_true", help="只读缓存，不主动采集")
    sp.add_argument("--asset", default=None,
                    help="自定义火花素材（透明背景 PNG），默认用包内 assets/spark.png")
    sp.add_argument("--renderer", default="auto", choices=["auto", "qt", "tk"],
                    help="渲染器：auto 优先 PyQt6（渐变光晕），没装就退回 Tk")
    sp.set_defaults(func=cmd_widget)

    sp = sub.add_parser("transcribe", parents=[common],
                        help="把历史语音消息转成文字（本地识别）")
    sp.add_argument("--session", default=None, help="只处理名字包含该字符串的会话")
    sp.add_argument("--limit-sessions", type=int, default=0, help="最多处理几个会话")
    sp.set_defaults(func=cmd_transcribe)

    sp = sub.add_parser("doctor", parents=[common],
                        help="体检：检查配置/数据源/缓存，告诉你怎么修")
    sp.set_defaults(func=cmd_doctor)

    sp = sub.add_parser("prepare", parents=[common],
                        help="一键准备数据：取密钥并解密（macOS 需要 wxq）")
    sp.add_argument("--out", default=None, help="解密输出目录（默认 ~/.wechat_triage/decrypted）")
    sp.add_argument("--force", action="store_true", help="重新提取密钥")
    sp.set_defaults(func=cmd_prepare)

    return p


def main(argv=None) -> int:
    _console_utf8()
    parser = build_parser()
    args = parser.parse_args(argv)
    _setup_logging("DEBUG" if args.verbose else "INFO")

    if not getattr(args, "func", None):
        parser.print_help()
        return 0
    return args.func(args) or 0


if __name__ == "__main__":
    sys.exit(main())
