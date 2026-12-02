"""语音消息转文字——全程本地，不上传任何音频。

链路：
    微信消息（语音）→ 导出 SILK（wechatauto.MediaDownloader）
    → 解码成 WAV（pilk）
    → 本地识别（faster-whisper，CPU 推理）

两个依赖都是**可选**的，没装就整块跳过，语音仍显示为普通「语音」占位。

模型通过 HuggingFace 下载；国内网络直连经常被重置，所以默认走 hf-mirror 镜像，
也可以用环境变量 HF_ENDPOINT 自己指定。
"""
import logging
import os
import threading

log = logging.getLogger(__name__)

DEFAULT_MODEL = "small"
HF_MIRROR = "https://hf-mirror.com"

_lock = threading.Lock()
_model = None
_model_size = None


def configure_hf_mirror() -> str:
    """没手动指定时，把 HuggingFace 端点指向国内镜像。"""
    os.environ.setdefault("HF_ENDPOINT", HF_MIRROR)
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
    # faster-whisper 默认会 INFO 打印每段音频，太吵
    logging.getLogger("faster_whisper").setLevel(logging.WARNING)
    return os.environ["HF_ENDPOINT"]


def available() -> tuple:
    """返回 (是否可用, 原因)。"""
    try:
        import pilk  # noqa: F401
    except ImportError:
        return False, "缺少 pilk（pip install pilk）"
    try:
        import faster_whisper  # noqa: F401
    except ImportError:
        return False, "缺少 faster-whisper（pip install faster-whisper）"
    return True, ""


def silk_to_wav(silk_path: str, wav_path: str) -> str:
    """SILK → WAV（微信语音是 24kHz 单声道 16bit）。失败返回空串。"""
    try:
        import pilk
    except ImportError:
        return ""
    try:
        pilk.silk_to_wav(silk_path, wav_path)
    except Exception as e:
        log.warning("SILK 解码失败：%s", e)
        return ""
    return wav_path if os.path.exists(wav_path) else ""


def get_model(size: str = None):
    """懒加载识别模型；同一进程只加载一次。"""
    global _model, _model_size
    size = size or DEFAULT_MODEL
    with _lock:
        if _model is not None and _model_size == size:
            return _model
        configure_hf_mirror()
        from faster_whisper import WhisperModel
        log.info("正在加载语音识别模型 %s（首次使用需要下载，之后走本地缓存）…", size)
        _model = WhisperModel(size, device="cpu", compute_type="int8")
        _model_size = size
        return _model


def transcribe_wav(wav_path: str, model_size: str = None) -> str:
    """识别一个 WAV，返回简体中文文本（失败返回空串）。"""
    try:
        model = get_model(model_size)
        segments, _info = model.transcribe(
            wav_path,
            language="zh",
            beam_size=5,
            vad_filter=True,
            initial_prompt="以下是普通话的句子，请用简体中文输出。",
        )
        return "".join(segment.text for segment in segments).strip()
    except Exception as e:
        log.warning("语音识别失败：%s", e)
        return ""


def transcribe_silk(silk_path: str, model_size: str = None) -> str:
    """SILK 直接转文字。"""
    wav_path = os.path.splitext(silk_path)[0] + ".wav"
    try:
        if not silk_to_wav(silk_path, wav_path):
            return ""
        return transcribe_wav(wav_path, model_size)
    finally:
        try:
            if os.path.exists(wav_path):
                os.remove(wav_path)
        except OSError:
            pass


def cache_dir(root: str = None) -> str:
    """语音中间文件目录（临时，用完就删）。"""
    base = root or os.path.join(os.path.expanduser("~"), ".wechat_triage", "voice")
    os.makedirs(base, exist_ok=True)
    return base
