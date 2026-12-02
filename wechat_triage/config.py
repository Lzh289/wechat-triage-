"""配置：默认值、合并、校验、读写。

表单（前端）编辑的就是这份结构。用户配置可以只写一部分，
缺失的键由 DEFAULT_CONFIG 补齐（deep merge），所以升级加字段不会破坏旧配置。
"""
import copy
import json
import math
import os
import tempfile

CONFIG_VERSION = 2

# 敏感度预设：一键决定分级阈值，避免让用户直接理解「阈值」这种抽象概念。
SENSITIVITY_PRESETS = {
    # 只提醒最急的：P0 门槛最高，噪音最少
    "strict": {"p0": 88, "p1": 72, "p2": 50},
    # 平衡（默认）
    "balanced": {"p0": 80, "p1": 60, "p2": 40},
    # 尽量都提醒：低分也会露头
    "loose": {"p0": 70, "p1": 50, "p2": 30},
}

DEFAULT_CONFIG = {
    "version": CONFIG_VERSION,
    "onboarding": {"completed": False},

    # ---------------- 采集范围 ----------------
    "scope": {
        "contacts": ["*"],          # "*" = 全部好友会话
        "groups": ["*"],            # "*" = 全部群聊
        "backfill_days": 7,         # 首次回填多少天
        "exclude": [],              # 完全不采集的会话名
        # 公众号/服务号（gh_*）和微信内部占位会话（brandsessionholder）。
        # 它们不是「谁在等我」，而且消息库根本读不到正文；
        # 实测 747 条未读里有 712 条来自它们，混进来会把面板彻底带偏。
        "exclude_official_accounts": True,
    },

    # ---------------- 人的重要性（用户定义） ----------------
    "labels": {
        "家人": {"base": 85, "sla_minutes": 60, "notify": "always"},
        "老板": {"base": 95, "sla_minutes": 15, "notify": "always"},
        "客户": {"base": 80, "sla_minutes": 120, "notify": "normal"},
        "朋友": {"base": 65, "sla_minutes": 240, "notify": "normal"},
        "同事": {"base": 55, "sla_minutes": 480, "notify": "silent"},
        "路人": {"base": 20, "sla_minutes": 2880, "notify": "silent"},
    },
    "default_label": "同事",
    "assignments": {},              # 会话名/username -> 标签名
    # 把微信联系人标签折叠成本程序的标签，例如
    #   {"初中同学": "同学", "高中同学": "同学", "大学同学": "同学"}
    # 不写也可以：只要同名标签存在就会直接用。
    "tag_mapping": {},

    # ---------------- 群聊 ----------------
    "group_defaults": {
        # 普通发言的基础分。刻意给低但不为 0：不丢弃信息，只排到后面。
        "base": 25,
        "sla_minutes": 240,
        "notify": "silent",
        "mention_me": 40,           # 群里 @我
        "reply_to_me": 30,          # 回复/引用我
        "question": 15,             # 群里的问句（比私聊问句值钱）
        "mention_only": False,      # True = 只保留 @我/回复我，普通发言直接不进列表
        # 没被点名的群消息，最高只列到 P1 以下。群聊默认不该打扰人：
        # 否则关键词 + 连续未回的加成会让一个热闹的群把所有私聊都压下去。
        "cap_without_mention": True,
    },

    # ---------------- 权重 ----------------
    "weights": {
        # 身份分的计入比例。身份只是锚点，不应该单独决定一切，
        # 否则「老板发个表情包」也会是 P0。
        "identity_scale": 0.6,
        "content": 1.0,
        "context": 1.0,
        "urgency": 1.0,
    },

    # ---------------- 内容信号 ----------------
    "keywords": {
        # 关键词是累加的，必须封顶：否则一条塞满「急/今天/截止/马上」的
        # 营销消息会直接冲到 100 分，比老板的正常消息还高。
        "max_boost": 40,
        "max_suppress": -40,
        "boost": [
            {"w": "急", "d": 25},
            {"w": "马上", "d": 20},
            {"w": "今天", "d": 15},
            {"w": "截止", "d": 20},
            {"w": "合同", "d": 20},
            {"w": "付款", "d": 20},
            {"w": "转账", "d": 15},
            {"w": "帮我", "d": 15},
            {"w": "在吗", "d": 10},
        ],
        "suppress": [
            {"w": "收到", "d": -20},
            {"w": "好的", "d": -15},
            {"w": "哈哈", "d": -15},
            {"w": "[动画表情]", "d": -20},
        ],
    },
    # 消息类型加分：有实体内容的消息通常比一句闲聊更值得看
    "msg_type_bonus": {
        # 非文本消息也参与打分：读不到正文，但类型本身说明「有人要你知道点什么」。
        # 文件/卡片通常是要处理的材料，权重最高。
        # 「表情消息」= 整条只有一张图片或一个动画表情（不是文本里带 emoji），
        # 这类只是刷存在感：照样计数，但给低分，不让它把会话顶上来。
        "文件/链接/卡片": 15,
        "文件": 15,
        "位置": 10,
        "图片": -10,
        "视频": 5,
        "语音": 5,
        "其它": 3,
        "其他": 3,
        "动画表情": -10,
    },

    # ---------------- 文本长度 ----------------
    "text_length": {
        # 每条文本按字数给不同的分：太短的多半是「好」「嗯」，
        # 长段落通常有信息量。落在第一段区间内的取对应 delta。
        "bands": [[4, -3], [15, 0], [40, 4], [100, 7], [100000, 10]],
    },

    # ---------------- 上下文/时间信号 ----------------
    "signals": {
        "question": 10,             # 私聊里的问句
        "private_bonus": 8,         # 私聊相对群聊的加成
        # 「已回过」做成乘数而不是减分：减分会被关键词累加淹没，
        # 乘数则无论内容多急都能把已处理的消息压下去。
        "already_replied_factor": 0.5,
        "unanswered_streak": 8,     # 每多一条未回消息的递增
        "unanswered_streak_cap": 24,
    },

    "urgency": {
        "start_at": 0.5,            # SLA 过半才开始加急
        "max": 30,                  # 逾期后的上限
    },

    # ---------------- 免打扰 ----------------
    "quiet_hours": {
        "enabled": True,
        "from": "22:30",
        "to": "08:00",
        "except_labels": ["家人"],
        # 免打扰只影响「要不要提醒你」，不影响排序。
        # 半夜打开面板，你仍然应该能看出谁在等你。
    },

    # ---------------- 陈年未读 ----------------
    "staleness": {
        "enabled": True,
        "days": 3,              # 超过几天算「陈年」
        "penalty_per_day": 8,   # 每天扣多少分
        "max_penalty": 32,      # 最多扣多少
    },

    # ---------------- 语音转文字 ----------------
    "voice": {
        "enabled": False,       # 默认关：首次启用要下载识别模型
        "model": "small",       # tiny / base / small / medium
        "max_per_session": 5,   # 每次采集每个会话最多转几条
    },

    # ---------------- 分级 ----------------
    "sensitivity": "balanced",
    "tiers": {"p0": 80, "p1": 60, "p2": 40},
}


class ConfigError(ValueError):
    pass


def _deep_merge(base: dict, override: dict) -> dict:
    """把 override 合并进 base 的副本；dict 递归，其余类型整体替换。"""
    out = copy.deepcopy(base)
    for key, val in (override or {}).items():
        if isinstance(val, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], val)
        else:
            out[key] = copy.deepcopy(val)
    return out


def merge(base: dict, override: dict) -> dict:
    """公开的深合并：用于「在当前配置上试改一处」的预览场景。"""
    return _deep_merge(base or {}, override or {})


def normalize(raw: dict, *, complete: bool = False) -> dict:
    """补齐默认值。v1/无版本配置兼容局部合并；v2 的标签表完整保存。"""
    if not isinstance(raw, dict):
        raise ConfigError("配置必须是对象")
    _validate_shape(raw, DEFAULT_CONFIG)
    cfg = _deep_merge(DEFAULT_CONFIG, raw)
    if (complete or raw.get("version", 1) >= 2) and "labels" in raw:
        cfg["labels"] = copy.deepcopy(raw["labels"])
    cfg["version"] = CONFIG_VERSION
    preset_name = cfg.get("sensitivity") or "balanced"
    preset = SENSITIVITY_PRESETS.get(preset_name)
    if preset is None:
        raise ConfigError(f"未知的 sensitivity: {preset_name!r}（可选 {list(SENSITIVITY_PRESETS)}）")
    # 用户显式写过 tiers 就尊重用户；否则跟随预设
    if not (raw or {}).get("tiers"):
        cfg["tiers"] = dict(preset)
    validate(cfg)
    return cfg


def apply_update(current: dict, raw: dict, *, replace: bool = False) -> dict:
    """预览和保存共用：局部更新合并，完整表单替换，切敏感度时更新阈值。"""
    if not isinstance(raw, dict):
        raise ConfigError("config 必须是对象")
    _validate_shape(raw, DEFAULT_CONFIG)
    updated = copy.deepcopy(raw) if replace else merge(current, raw)
    if (raw.get("sensitivity", current["sensitivity"]) != current["sensitivity"]
            and ("tiers" not in raw or raw["tiers"] == current["tiers"])):
        updated.pop("tiers", None)
    return normalize(updated, complete=True)


def _validate_shape(value, template, path="config") -> None:
    """拒绝错误容器类型与非有限数，防止错误请求进入持久化配置。"""
    if isinstance(template, dict):
        if not isinstance(value, dict):
            raise ConfigError(f"{path} 必须是对象")
        for key, item in value.items():
            if key in template:
                _validate_shape(item, template[key], f"{path}.{key}")
    elif isinstance(template, list):
        if not isinstance(value, list):
            raise ConfigError(f"{path} 必须是数组")
        for item in value:
            _validate_shape(item, template[0] if template else "", path)
    elif isinstance(template, bool):
        if not isinstance(value, bool):
            raise ConfigError(f"{path} 必须是布尔值")
    elif isinstance(template, (int, float)):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ConfigError(f"{path} 必须是有限数值")
    elif isinstance(template, str) and not isinstance(value, str):
        raise ConfigError(f"{path} 必须是字符串")


def validate(cfg: dict) -> None:
    """校验会影响排序正确性的字段，避免算出荒谬结果。"""
    tiers = cfg.get("tiers") or {}
    try:
        p0, p1, p2 = float(tiers["p0"]), float(tiers["p1"]), float(tiers["p2"])
    except (KeyError, TypeError, ValueError) as e:
        raise ConfigError("tiers 必须包含 p0/p1/p2 三个数值") from e
    if not (p0 > p1 > p2):
        raise ConfigError(f"分级阈值必须递减（p0 > p1 > p2），当前 {p0}/{p1}/{p2}")
    for name, tier in (("p0", p0), ("p1", p1), ("p2", p2)):
        if not 0 <= tier <= 100:
            raise ConfigError(f"{name} 阈值必须在 0-100 之间，当前 {tier}")

    for label, spec in (cfg.get("labels") or {}).items():
        if not isinstance(spec, dict):
            raise ConfigError(f"标签 {label!r} 的配置必须是对象")
        if not label.strip():
            raise ConfigError("标签名不能为空")
        _validate_shape(spec, {"base": 50, "sla_minutes": 240, "muted": False,
                               "notify": "normal"}, f"labels.{label}")
        base = spec.get("base", 50)
        if not 0 <= float(base) <= 100:
            raise ConfigError(f"标签 {label!r} 的 base 必须在 0-100 之间")
        sla = spec.get("sla_minutes", 240)
        if float(sla) <= 0:
            raise ConfigError(f"标签 {label!r} 的 sla_minutes 必须大于 0")

    if float((cfg.get("group_defaults") or {}).get("base", 25)) < 0:
        raise ConfigError("group_defaults.base 不能为负")

    default_label = cfg.get("default_label")
    if default_label not in (cfg.get("labels") or {}):
        raise ConfigError(f"default_label {default_label!r} 不在 labels 中")
    for field in ("assignments", "tag_mapping"):
        for key, value in cfg[field].items():
            if not isinstance(value, str):
                raise ConfigError(f"{field}.{key} 必须是标签名")
    for key, value in cfg["msg_type_bonus"].items():
        _validate_shape(value, 0, f"msg_type_bonus.{key}")
    for kind in ("boost", "suppress"):
        for item in cfg["keywords"][kind]:
            if "w" not in item or "d" not in item:
                raise ConfigError(f"keywords.{kind} 必须包含 w 和 d")


def load(path: str) -> dict:
    if not os.path.exists(path):
        return normalize({})
    with open(path, "r", encoding="utf-8") as f:
        try:
            raw = json.load(f)
        except json.JSONDecodeError as e:
            raise ConfigError(f"配置文件不是合法 JSON: {e}") from e
    if not isinstance(raw, dict):
        raise ConfigError("配置文件顶层必须是对象")
    return normalize(raw)


def save(cfg: dict, path: str) -> None:
    """原子写入：先写临时文件再替换，避免写坏配置。"""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".triage-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2, allow_nan=False)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
