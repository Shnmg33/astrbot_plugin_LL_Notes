"""生活宝石匣配置定义、业务异常与统一领域枚举。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta, timezone, tzinfo
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_FALLBACK_TZ: dict[str, tzinfo] = {
    "Asia/Shanghai": timezone(timedelta(hours=8), "Asia/Shanghai"),
    "Asia/Chongqing": timezone(timedelta(hours=8), "Asia/Chongqing"),
    "Asia/Hong_Kong": timezone(timedelta(hours=8), "Asia/Hong_Kong"),
    "Asia/Taipei": timezone(timedelta(hours=8), "Asia/Taipei"),
    "Asia/Singapore": timezone(timedelta(hours=8), "Asia/Singapore"),
    "UTC": timezone.utc,
    "Etc/UTC": timezone.utc,
}


def resolve_tz(name: str) -> tzinfo:
    clean = str(name or "").strip()
    if not clean:
        raise ValueError("timezone 不能为空")
    try:
        return ZoneInfo(clean)
    except (ZoneInfoNotFoundError, TypeError, ValueError) as exc:
        if clean in _FALLBACK_TZ:
            return _FALLBACK_TZ[clean]
        raise ValueError("timezone 必须是有效的 IANA 时区，例如 Asia/Shanghai") from exc

PLUGIN_NAME = "astrbot_plugin_LL_Notes"
LEGACY_PLUGIN_NAME = "astrbot_plugin_luoxi_notes"

KINDS = frozenset({"note", "diary", "task", "anchor", "custom"})
TASK_SUBTYPES = frozenset({"todo", "wish", "ask", "checklist"})
ANCHOR_SUBTYPES = frozenset({"anniversary", "countdown", "milestone"})
OWNER_ROLES = frozenset({"self", "master", "shared"})
STATUSES = frozenset({"open", "done", "dropped", "active", "archived"})
ANCHOR_REPEATS = frozenset({"none", "yearly", "monthly"})
BOOK_TEMPLATES = frozenset({"free", "collection", "habit", "ledger", "custom"})
FIELD_TYPES = frozenset({"text", "number", "select", "bool", "date"})

KIND_LABELS = {
    "note": "小记",
    "diary": "日记",
    "task": "清单",
    "anchor": "纪念日",
    "custom": "本子",
}

SUBTYPE_LABELS = {
    "todo": "待办",
    "wish": "心愿",
    "ask": "待问",
    "checklist": "清单",
    "anniversary": "纪念日",
    "countdown": "倒数日",
    "milestone": "重要节点",
}

OWNER_ROLE_LABELS = {
    "self": "TA 的",
    "master": "我的",
    "shared": "共同",
}

STATUS_LABELS = {
    "open": "未完成",
    "done": "已完成",
    "dropped": "已放弃",
    "active": "记录中",
    "archived": "已归档",
}

DEFAULT_TEMPLATE_SCHEMAS: dict[str, list[dict[str, Any]]] = {
    "free": [],
    "collection": [
        {"key": "category", "label": "分类", "type": "select", "options": ["番剧", "电影", "书籍", "游戏", "美食探店", "音乐", "其他"]},
        {"key": "progress", "label": "进度", "type": "select", "options": ["想看/想去", "进行中", "已完成", "搁置"]},
        {"key": "rating", "label": "评分(1-5)", "type": "number"},
    ],
    "habit": [
        {"key": "done_flag", "label": "已打卡", "type": "bool"},
        {"key": "metric", "label": "数值/时长", "type": "number"},
        {"key": "unit", "label": "单位", "type": "text"},
    ],
    "ledger": [
        {"key": "direction", "label": "收支", "type": "select", "options": ["支出", "收入"]},
        {"key": "amount", "label": "金额", "type": "number"},
        {"key": "category", "label": "分类", "type": "select", "options": ["餐饮", "购物", "娱乐", "交通", "礼物", "日常", "其他"]},
    ],
    "custom": [],
}


@dataclass(frozen=True)
class Settings:
    auto_write_enabled: bool = True
    auto_write_cooldown_seconds: int = 45
    auto_write_daily_limit: int = 40
    timezone: str = "Asia/Shanghai"
    max_attachment_mb: int = 10
    max_attachments_per_write: int = 8
    total_attachment_mb: int = 512
    allow_private_attachment_urls: bool = False
    auto_detect_workspace_attachments: bool = True
    allowed_attachment_dirs: tuple[str, ...] = ()
    max_custom_books_per_scope: int = 30
    max_revisions_per_entry: int = 50
    locked_notebook_enabled: bool = True
    auto_diary_on_schedule_phase: bool = True
    auto_organize_on_schedule_phase: bool = True
    send_goodnight_after_diary: bool = True
    quiet_goodnight_when_active_minutes: int = 15
    diary_collect_multi_session: bool = True
    accept_memory_detected_records: bool = True
    anchor_sync_horizon_days: int = 45
    notebook_name: str = ""
    owner_display_name: str = ""
    diary_target_scope: str = ""

    @classmethod
    def from_config(cls, config):
        values = {}
        bounds = {
            "auto_write_cooldown_seconds": (0, 86400),
            "quiet_goodnight_when_active_minutes": (0, 180),
            "max_attachments_per_write": (1, 32),
            "max_custom_books_per_scope": (1, 200),
            "max_revisions_per_entry": (5, 200),
            "anchor_sync_horizon_days": (7, 365),
        }
        for name, field in cls.__dataclass_fields__.items():
            value = config.get(name, field.default) if hasattr(config, "get") else field.default
            if isinstance(field.default, bool):
                if not isinstance(value, bool):
                    raise ValueError(f"{name} 必须是布尔值")
            elif isinstance(field.default, int):
                if isinstance(value, bool) or not isinstance(value, int):
                    raise ValueError(f"{name} 必须是整数")
                minimum, maximum = bounds.get(name, (1, 100000))
                if not minimum <= value <= maximum:
                    raise ValueError(f"{name} 必须在 {minimum}～{maximum} 之间")
            elif isinstance(field.default, str):
                if value is None:
                    value = ""
                elif not isinstance(value, str):
                    raise ValueError(f"{name} 必须是字符串")
            elif isinstance(field.default, tuple):
                if value is None or value == "":
                    value = ()
                elif isinstance(value, str):
                    value = tuple(p.strip() for p in value.replace(";", "\n").splitlines() if p.strip())
                elif isinstance(value, (list, tuple)):
                    items: list[str] = []
                    for item in value:
                        if not isinstance(item, str):
                            raise ValueError(f"{name} 中的目录路径必须是字符串")
                        clean = item.strip()
                        if clean:
                            items.append(clean)
                    value = tuple(items)
                else:
                    raise ValueError(f"{name} 必须是路径列表")
            values[name] = value
        resolve_tz(values["timezone"])
        return cls(**values)


class NoteError(ValueError):
    """可向用户或模型展示的业务错误。"""
