"""Life Mesh 零依赖内联接入助手（供生活宝石匣无硬依赖接入生命中枢，热重载自动自愈）。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

LIFE_CORE_PLUGIN_NAME = "astrbot_plugin_life_core"


@dataclass(frozen=True)
class ActionRequest:
    actor_id: str
    scope: str
    action_kind: str
    initiator: str = "system"
    sender_id: str = ""
    is_group: bool = False
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ContextSlice:
    tag: str
    priority: int
    text: str
    max_chars: int = 360


def find_life_core(context: Any) -> Any | None:
    get_stars = getattr(context, "get_all_stars", None)
    if not callable(get_stars):
        return None
    for star in get_stars():
        if getattr(star, "name", "") == LIFE_CORE_PLUGIN_NAME and getattr(star, "activated", False):
            cls_inst = getattr(star, "star_cls", None)
            if cls_inst is not None:
                return getattr(cls_inst, "runtime", cls_inst)
    return None


class CoreBinding:
    def __init__(self, owner_plugin: str, on_bind: Callable[[Any], None]):
        self.owner_plugin = owner_plugin
        self._on_bind = on_bind
        self._last_generation: str = ""

    def sync(self, core: Any | None) -> bool:
        if core is None:
            return False
        gen = str(getattr(core, "generation_id", ""))
        if not gen or gen == self._last_generation:
            return False
        if hasattr(core, "unregister_plugin"):
            core.unregister_plugin(self.owner_plugin)
        self._on_bind(core)
        self._last_generation = gen
        return True

    def detach(self, core: Any | None) -> None:
        if core is not None and hasattr(core, "unregister_plugin"):
            core.unregister_plugin(self.owner_plugin)
        self._last_generation = ""
