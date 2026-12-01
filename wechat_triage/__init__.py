"""wechat_triage —— 微信未读消息识别与优先级概览。

设计原则：
1. 只读：不发送、不操控 UI，只读取本地数据库。
2. 本地：不调用任何云端接口，消息内容不出本机。
3. 可解释：重要性完全由用户定义的规则算出，每一条分数都能给出理由链。
4. 确定性：相同输入必然得到相同输出，因此改配置可以立即重算并对比。
"""

__version__ = "2.0.0"

import sys as _sys


def _make_console_safe() -> None:
    """让控制台输出不会因为编码问题直接崩掉。

    Windows 的默认代码页可能是 cp1252/cp437（英文系统）或 cp936（中文系统）。
    往 cp1252 控制台 print 中文会抛 UnicodeEncodeError，把整个命令打断——
    这类崩溃在 CI 上实测出现过（GitHub Actions 的 windows-latest）。

    这里只把 errors 改成 replace：编码保持不变（中文系统下中文照常显示），
    装不下的字符变成 "?"，而不是让程序挂掉。
    """
    for stream in (_sys.stdout, _sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except Exception:
            pass          # 被重定向到非文本流时没有 reconfigure，忽略即可


_make_console_safe()
