"""补转历史语音：把「有未读的会话」里的语音消息转成文字。

采集时的 `--transcribe` 只处理本轮新拉到的消息；这个命令专门补历史，
适合第一次开启语音识别时跑一遍（结果会缓存，不会重复转）。
"""
import logging

from . import voice

log = logging.getLogger(__name__)


def pending_voice_messages(store, session_filter: str = None, limit_sessions: int = 0) -> list:
    """列出待转写的 (会话, local_id) 列表。"""
    done = store.voice_texts() if hasattr(store, "voice_texts") else {}
    # 默认只补「有未读」的会话；显式点名某个会话时不受这个限制
    sessions = list(store.sessions())
    if session_filter:
        sessions = [s for s in sessions
                    if session_filter in (s.get("name") or "")
                    or session_filter == s.get("username")]
    else:
        sessions = [s for s in sessions if int(s.get("unread") or 0) > 0]
    if limit_sessions:
        sessions = sessions[:limit_sessions]

    pending = []
    for session in sessions:
        username = session["username"]
        rows = store.messages_of(username, limit=200)
        for row in rows:
            if row.get("msg_type") != "语音" or row.get("is_self"):
                continue
            local_id = int(row.get("local_id") or 0)
            if not local_id or (username, local_id) in done:
                continue
            pending.append((username, local_id))
    return pending


def run(store, source, cfg: dict, session_filter: str = None,
        limit_sessions: int = 0, on_progress=None) -> dict:
    """执行补转，返回统计。"""
    usable, reason = voice.available()
    stats = {"候选": 0, "转写": 0, "失败": 0, "跳过": reason}
    if not usable:
        return stats

    pending = pending_voice_messages(store, session_filter, limit_sessions)
    stats["候选"] = len(pending)
    if not pending:
        return stats

    model_size = (cfg.get("voice") or {}).get("model")
    out_dir = voice.cache_dir()
    for index, (username, local_id) in enumerate(pending, start=1):
        if on_progress:
            on_progress(index, len(pending), username, local_id)
        silk = source.voice_file(username, local_id, out_dir)
        if not silk:
            stats["失败"] += 1
            continue
        text = voice.transcribe_silk(silk, model_size=model_size)
        try:
            import os
            os.remove(silk)
        except OSError:
            pass
        if text:
            store.save_voice_text(username, local_id, text)
            stats["转写"] += 1
        else:
            stats["失败"] += 1
    return stats
