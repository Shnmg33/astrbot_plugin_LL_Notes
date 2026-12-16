"""生活宝石匣（astrbot_plugin_LL_Notes）<-> Life Core（生命中枢）深度适配层。

职责：
1. 注册能力：`notes.diary_write`、`notes.save`、`notes.organize`、`notes.secret_write`；
2. 注册规划信号：`notes.diary_status`、`notes.pending_wishes`、`notes.upcoming_anchors`；
3. 注册 ContextComposer 尾部感知 `notes.context`（绝不改写 system_prompt 保护 Prompt Cache），
   同步承接原 life_schedule 的 25 分钟防骚扰私聊待问提醒 + 临近纪念日预热 + 日记/整理实时状态；
4. 同步状态板槽位（供跨插件消费）：
   - `notes/pending_asks`（供 life_pulse 触发惦记待问的思念脉搏）
   - `notes/upcoming_anchors`（供 life_schedule 大日程表高亮投影与 life_pulse 纪念日感知）
   - `notes/open_commitments`（供 life_memory 后台反刍零成本对照已有约定/心愿）
5. 订阅跨插件事件：
   - `schedule.phase_entered`（自主写日记 / 午后整理补标签）
   - `notes.ask_suggested`（接收 life_schedule 夜间规划器与 2D 小世界投递的待问）
   - `schedule.event_confirmed`（正式日程排定后自动消单匹配待问）
   - `memory.record_detected`（接收 life_memory 后台反刍检测到的明确约定/心愿/纪念日与兑现）
6. 首次绑定自动一次性导入旧版 life_memory.commitments 与 life_schedule.pending_asks。
"""
from __future__ import annotations

import asyncio
import json
import re
import threading
import time
from datetime import datetime
from typing import Any

from astrbot.api import logger

from ._mesh_sdk import ActionRequest, ContextSlice, CoreBinding, find_life_core
from .config import PLUGIN_NAME
from .migration import migrate_legacy_memory_commitments, migrate_legacy_schedule_asks
from .service import NotebookService

DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")


class LLNotesLifeMeshAdapter:
    def __init__(self, plugin: Any):
        self.plugin = plugin
        self.binding = CoreBinding(PLUGIN_NAME, self._bind_to_core)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._lock = threading.RLock()
        self._running_keys: set[str] = set()
        self._completed_phases: set[str] = set()
        self._last_inbound_ts: dict[str, float] = {}
        self._last_ctx_asks: dict[tuple[str, str], tuple[tuple[str, ...], float]] = {}
        self._last_ctx_anchors: dict[tuple[str, str], tuple[tuple[str, ...], float]] = {}

    def capture_loop(self) -> None:
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:
            pass

    def record_inbound_activity(self, umo: str) -> None:
        if umo:
            with self._lock:
                self._last_inbound_ts[str(umo)] = time.time()

    def is_core_connected(self) -> bool:
        ctx = getattr(self.plugin, "context", None)
        return find_life_core(ctx) is not None if ctx is not None else False

    def sync(self) -> Any | None:
        ctx = getattr(self.plugin, "context", None)
        if ctx is None:
            return None
        core = find_life_core(ctx)
        if core is not None:
            bound_new = self.binding.sync(core)
            if bound_new:
                self.run_legacy_cross_migrations(core)
                self.sync_board_slots(core)
        return core

    def detach(self) -> None:
        ctx = getattr(self.plugin, "context", None)
        if ctx is not None:
            self.binding.detach(find_life_core(ctx))

    def primary_bot_id(self, core: Any | None = None) -> str:
        if core is None:
            core = self.sync()
        if core is not None:
            primary = getattr(core, "primary_actor", "")
            for acc_id, aid in (getattr(core, "account_bindings", None) or {}).items():
                if aid == primary and str(acc_id).strip():
                    return str(acc_id).strip()
        nb_scope, _, _ = self._resolve_primary_target(core)
        if nb_scope and ":" in nb_scope and nb_scope.split(":", 1)[0].isdigit():
            return nb_scope.split(":", 1)[0]
        return ""

    def resolve_names(self, core: Any | None = None) -> tuple[str, str]:
        settings = getattr(self.plugin, "settings", None)
        cfg_owner = str(getattr(settings, "owner_display_name", "") or "").strip()
        cfg_book = str(getattr(settings, "notebook_name", "") or "").strip()
        actor_name = ""
        c = core
        if c is None:
            ctx = getattr(self.plugin, "context", None)
            c = find_life_core(ctx) if ctx is not None else None
        if c is not None and hasattr(c, "safe_directory"):
            try:
                primary = getattr(c, "primary_actor", "")
                for a in (c.safe_directory().get("actors") or []):
                    if a.get("actor_id") == primary and str(a.get("name") or "").strip():
                        actor_name = str(a["name"]).strip()
                        break
            except Exception:
                pass
        owner_name = cfg_owner or actor_name
        if cfg_book:
            book_name = cfg_book
        elif owner_name:
            book_name = f"{owner_name}的宝石匣"
        else:
            book_name = "生活宝石匣"
        return owner_name, book_name

    def _bind_to_core(self, core: Any) -> None:
        owner_name, book_name = self.resolve_names(core)
        if hasattr(core, "register_capability"):
            core.register_capability(
                capability_id="notes.diary_write",
                owner_plugin=PLUGIN_NAME,
                title=f"在{book_name}里写今天日记",
                tool_name="ll_diary_write",
                when_to_use="晚上睡前准备、安静独处回顾一天、或夜里失眠睡不着时，用第一人称记录今天真实发生的事、情绪起伏和想法（同一天自动续写，没新素材不编造）",
                trigger_mode="both",
                tags=("diary", "evening", "reflection", "insomnia"),
            )
            core.register_capability(
                capability_id="notes.save",
                owner_plugin=PLUGIN_NAME,
                title=f"记录进{book_name}（小记/清单/纪念日/自定义本子）",
                tool_name="ll_note_save",
                when_to_use="聊到值得记住的约定、待办、心愿、想顺口问的事、纪念日倒数日、灵感或书影音收藏时收进宝石匣",
                trigger_mode="soft_hint",
                tags=("note", "task", "wish", "anchor", "book"),
            )
            core.register_capability(
                capability_id="notes.organize",
                owner_plugin=PLUGIN_NAME,
                title=f"整理回顾{book_name}与旧日记",
                tool_name="ll_note_update",
                when_to_use="白天或午后闲暇时翻看最近几天的记录和日记，给漏掉的条目补标签、整理分类和梳理近期主线",
                trigger_mode="both",
                tags=("organize", "review", "afternoon"),
            )
            if getattr(self.plugin.settings, "locked_notebook_enabled", True):
                display_owner = owner_name or "角色"
                core.register_capability(
                    capability_id="notes.secret_write",
                    owner_plugin=PLUGIN_NAME,
                    title=f"写入{display_owner}的带锁暗格",
                    tool_name="ll_secret_write",
                    when_to_use="有不好意思让主人看到的小心事、害羞念头、秘密心愿或偷偷准备的惊喜时，锁进只有自己能翻看的带锁暗格",
                    trigger_mode="soft_hint",
                    tags=("secret", "private", "insomnia"),
                )
        if hasattr(core, "register_planning_signal"):
            core.register_planning_signal(
                signal_id="notes.diary_status",
                owner_plugin=PLUGIN_NAME,
                resolver=self._planning_signal_diary,
                priority=35,
            )
            core.register_planning_signal(
                signal_id="notes.pending_wishes",
                owner_plugin=PLUGIN_NAME,
                resolver=self._planning_signal_wishes,
                priority=38,
            )
            core.register_planning_signal(
                signal_id="notes.upcoming_anchors",
                owner_plugin=PLUGIN_NAME,
                resolver=self._planning_signal_anchors,
                priority=32,
            )
        if hasattr(core, "register_context_provider"):
            core.register_context_provider(
                provider_id="notes.context",
                owner_plugin=PLUGIN_NAME,
                priority=42,
                resolver=lambda q: self._compose_notes_context(core, q),
            )
        if hasattr(core, "subscribe"):
            core.subscribe(
                owner_plugin=PLUGIN_NAME,
                type_prefixes=(
                    "schedule.phase_entered",
                    "schedule.event_confirmed",
                    "notes.ask_suggested",
                    "memory.record_detected",
                ),
                handler=lambda evt: self._on_mesh_event(core, evt),
            )

    # ------------------------------------------------------------------ #
    # 目标主私聊本子解析 & 历史跨插件迁移
    # ------------------------------------------------------------------ #

    def _resolve_primary_target(
        self, core: Any | None = None, preferred_scopes: list[str] | None = None
    ) -> tuple[str, str, str]:
        """解析主私聊宝石匣 (notebook_scope, target_umo, owner_id)。"""
        store = self.plugin.notebook.store
        configured = str(getattr(self.plugin.settings, "diary_target_scope", "") or "").strip()
        bot_id = ""
        if core is not None:
            for acc_id, aid in (getattr(core, "account_bindings", None) or {}).items():
                if aid == getattr(core, "primary_actor", ""):
                    bot_id = str(acc_id).strip()
                    break

        def split_nb_scope(nb_scope: str) -> tuple[str, str, str]:
            parts = nb_scope.split(":", 1)
            if len(parts) == 2 and parts[0].isdigit() and ":" in parts[1]:
                umo = parts[1]
                owner = umo.rsplit(":", 1)[-1]
                return nb_scope, umo, owner
            if bot_id and ":" in nb_scope:
                umo = nb_scope
                owner = umo.rsplit(":", 1)[-1]
                return f"{bot_id}:{umo}", umo, owner
            return nb_scope, nb_scope, nb_scope.rsplit(":", 1)[-1]

        if configured:
            return split_nb_scope(configured)

        for sc in preferred_scopes or ():
            if ":FriendMessage:" in str(sc):
                return split_nb_scope(str(sc))

        # 优先历史主私聊（日记最多，其次总条目最多）
        try:
            with store.connect() as db:
                row = db.execute(
                    "SELECT scope, owner, COUNT(*) AS cnt, MAX(updated_at) AS latest "
                    "FROM entries WHERE deleted_at IS NULL AND locked=0 AND kind='diary' "
                    "AND scope LIKE '%:FriendMessage:%' GROUP BY scope ORDER BY cnt DESC, latest DESC LIMIT 1"
                ).fetchone()
                if row is None:
                    row = db.execute(
                        "SELECT scope, owner, COUNT(*) AS cnt, MAX(updated_at) AS latest "
                        "FROM entries WHERE deleted_at IS NULL AND locked=0 "
                        "AND scope LIKE '%:FriendMessage:%' GROUP BY scope ORDER BY cnt DESC, latest DESC LIMIT 1"
                    ).fetchone()
            if row is not None:
                nb_scope = str(row["scope"])
                _, umo, fallback_owner = split_nb_scope(nb_scope)
                return nb_scope, umo, str(row["owner"] or fallback_owner)
        except Exception:
            pass

        # 兜底：从 AstrBot 白名单识别唯一私聊
        try:
            ctx = getattr(self.plugin, "context", None)
            root_cfg = ctx.get_config() if ctx and hasattr(ctx, "get_config") else {}
            dms = [
                str(x).strip()
                for x in ((root_cfg.get("platform_settings") or {}).get("id_whitelist") or [])
                if ":FriendMessage:" in str(x)
            ]
            if len(dms) == 1:
                return split_nb_scope(dms[0])
        except Exception:
            pass
        return "", "", ""

    def run_legacy_cross_migrations(self, core: Any) -> dict[str, Any]:
        """首次绑定时自动迁入旧 life_memory.commitments 与 life_schedule.pending_asks（幂等）。"""
        nb_scope, _, owner_id = self._resolve_primary_target(core)
        if not nb_scope:
            return {}
        now_dt = self.plugin.notebook.now()
        actor_id = str(getattr(core, "primary_actor", "") or "")
        r1 = migrate_legacy_memory_commitments(
            self.plugin.notebook.store,
            target_scope=nb_scope,
            owner_id=owner_id or actor_id,
            now=now_dt,
            settings=self.plugin.settings,
        )
        r2 = migrate_legacy_schedule_asks(
            self.plugin.notebook.store,
            core=core,
            actor_id=actor_id,
            target_scope=nb_scope,
            owner_id=owner_id or actor_id,
            now=now_dt,
            settings=self.plugin.settings,
        )
        if r1.get("count") or r2.get("count"):
            logger.info(
                "[生活宝石匣] 历史跨插件迁徙完成：memory_commitments=%s schedule_asks=%s",
                r1.get("count", 0),
                r2.get("count", 0),
            )
        return {"memory": r1, "schedule": r2}

    # ------------------------------------------------------------------ #
    # 状态板实时同步（pending_asks / upcoming_anchors / open_commitments）
    # ------------------------------------------------------------------ #

    def sync_board_slots(self, core: Any | None = None) -> None:
        c = core or find_life_core(getattr(self.plugin, "context", None))
        if c is None or not hasattr(c, "board"):
            return
        actor_id = str(getattr(c, "primary_actor", "") or "").strip()
        if not actor_id:
            return
        nb_scope, _, _ = self._resolve_primary_target(c)
        if not nb_scope:
            return

        store = self.plugin.notebook.store
        now_dt = self.plugin.notebook.now()
        today = now_dt.date()
        horizon = int(getattr(self.plugin.settings, "anchor_sync_horizon_days", 45) or 45)

        try:
            # 1. 未完成待问 -> notes/pending_asks（供 life_pulse 触发思念 + 私聊防骚扰提醒）
            asks = store.list_open_tasks(nb_scope, subtypes=("ask",), limit=12)
            ask_items = [
                {
                    "entry_id": int(a["id"]),
                    "record_id": f"note_{a['id']}",
                    "day": str(a.get("due_date") or ""),
                    "title": str(a["title"])[:80],
                    "target": str((a.get("meta") or {}).get("target") or "主人")[:32],
                    "question": str((a.get("meta") or {}).get("question") or a["body"] or a["title"])[:160],
                    "prefer_hint": str((a.get("meta") or {}).get("prefer_hint") or a["reason"] or "")[:100],
                }
                for a in asks
            ]
            c.board.set_slot(
                actor_id=actor_id,
                namespace="notes",
                key="pending_asks",
                payload={"items": ask_items, "count": len(ask_items)},
                sync_mode="local",
                visibility="private",
                nature="subjective",
                ttl_seconds=18 * 3600.0,
                source_plugin=PLUGIN_NAME,
                initiator="system",
            )

            # 2. 即将到来的公开纪念日/倒数日/重要节点 -> notes/upcoming_anchors（投影给 life_schedule 大日程表）
            anchors = store.upcoming_anchors(
                nb_scope, today=today, horizon_days=horizon, include_past_days=0, only_schedule_sync=True, limit=20
            )
            anchor_items = [
                {
                    "entry_id": int(an["id"]),
                    "title": str(an["title"])[:80],
                    "subtype": an["subtype"] or "anniversary",
                    "owner_role": an["owner_role"],
                    "due_date": str(an.get("due_date") or ""),
                    "next_date": str(an["anchor_calc"]["next_date"]),
                    "days_until": an["anchor_calc"]["days_until"],
                    "repeat": str(an["anchor_calc"]["repeat"]),
                    "remind_days": int((an.get("meta") or {}).get("remind_days", 7)),
                    "label": str(an["anchor_calc"]["label"]),
                    "body_preview": str(an.get("body") or "")[:120],
                }
                for an in anchors
            ]
            c.board.set_slot(
                actor_id=actor_id,
                namespace="notes",
                key="upcoming_anchors",
                payload={"items": anchor_items, "count": len(anchor_items), "horizon_days": horizon},
                sync_mode="local",
                visibility="public",
                nature="objective",
                ttl_seconds=18 * 3600.0,
                source_plugin=PLUGIN_NAME,
                initiator="system",
            )

            # 3. 公开未完成待办/心愿清单 -> notes/open_commitments（供 life_memory 反刍防重复与识别已兑现）
            open_tasks = store.list_open_tasks(nb_scope, limit=18)
            commit_items = [
                {
                    "entry_id": int(t["id"]),
                    "subtype": t["subtype"] or "todo",
                    "owner_role": t["owner_role"],
                    "title": str(t["title"])[:80],
                    "due_date": str(t.get("due_date") or ""),
                    "tags": t.get("tags") or [],
                }
                for t in open_tasks
            ]
            c.board.set_slot(
                actor_id=actor_id,
                namespace="notes",
                key="open_commitments",
                payload={"items": commit_items, "count": len(commit_items)},
                sync_mode="local",
                visibility="private",
                nature="objective",
                ttl_seconds=18 * 3600.0,
                source_plugin=PLUGIN_NAME,
                initiator="system",
            )
        except Exception as exc:
            logger.debug("[生活宝石匣] 同步状态板槽位失败：%s", type(exc).__name__)

    # ------------------------------------------------------------------ #
    # 规划信号：今日日记 + 待办心愿待问 + 临近纪念日锚点
    # ------------------------------------------------------------------ #

    def _planning_signal_diary(self, _actor_id: str, day_str: str) -> dict[str, Any] | None:
        _, book_name = self.resolve_names()
        nb_scope, _, _ = self._resolve_primary_target()
        if not nb_scope:
            return {
                "hint": f"「{book_name}」已接入生命中枢；晚上睡前或独处时可留出 15~25 分钟写今天日记（可关联能力 notes.diary_write）"
            }
        try:
            res = self.plugin.notebook.store.search(nb_scope, "", "diary", day_str, 1, 1)
            if res.get("items"):
                return {
                    "hint": f"{day_str} 已在「{book_name}」写过日记；若晚上还有新经历可顺手续写（可关联能力 notes.diary_write）"
                }
            return {
                "hint": f"{day_str} 尚未在「{book_name}」写日记，晚上睡前准备或独处时适合安排 15~25 分钟写日记（可关联能力 notes.diary_write）"
            }
        except Exception:
            return None

    def _planning_signal_wishes(self, _actor_id: str, _day_str: str) -> dict[str, Any] | None:
        _, book_name = self.resolve_names()
        nb_scope, _, _ = self._resolve_primary_target()
        if not nb_scope:
            return None
        try:
            wishes = self.plugin.notebook.store.pending_wish_notes(
                nb_scope, days=14, limit=6, now=self.plugin.notebook.now()
            )
            if not wishes:
                return None
            snippets: list[str] = []
            for w in wishes:
                sub = w.get("subtype") or ""
                prefix = {"ask": "待问", "wish": "心愿", "todo": "待办", "checklist": "清单"}.get(sub, "记挂")
                title = str(w.get("title") or "")[:30]
                due = f"({w['due_date']})" if w.get("due_date") else ""
                snippets.append(f"#{w['id']}[{prefix}]「{title}」{due}")
            return {
                "hint": (
                    f"「{book_name}」里近期未完成的清单/心愿/待问（自己能决定的可酌情排进空闲时段；需先商量的保持待问，也可安排午后整理 notes.organize）："
                    + "、".join(snippets)
                )
            }
        except Exception:
            return None

    def _planning_signal_anchors(self, _actor_id: str, day_str: str) -> dict[str, Any] | None:
        _, book_name = self.resolve_names()
        nb_scope, _, _ = self._resolve_primary_target()
        if not nb_scope:
            return None
        try:
            try:
                ref_day = datetime.fromisoformat(day_str).date() if day_str else self.plugin.notebook.now().date()
            except ValueError:
                ref_day = self.plugin.notebook.now().date()
            anchors = self.plugin.notebook.store.upcoming_anchors(
                nb_scope, today=ref_day, horizon_days=14, include_past_days=0, only_schedule_sync=True, limit=5
            )
            if not anchors:
                return None
            snippets = [
                f"「{a['title'][:26]}」({a['anchor_calc']['next_date']}，{a['anchor_calc']['label']})"
                for a in anchors
            ]
            return {
                "hint": f"「{book_name}」即将到来的重要纪念日/倒数日（规划前几天和当天日程时可自然提前准备或安排庆祝）：" + "、".join(snippets)
            }
        except Exception:
            return None

    # ------------------------------------------------------------------ #
    # ContextComposer 尾部感知（零破坏 Prompt Cache）
    # ------------------------------------------------------------------ #

    def _compose_notes_context(self, core: Any, query: Any) -> ContextSlice | None:
        actor_id = str(getattr(query, "actor_id", "") or "")
        if not actor_id or not hasattr(core, "board"):
            return None
        _, book_name = self.resolve_names(core)
        now_dt = self.plugin.notebook.now()
        today = now_dt.date().isoformat()
        now_ts = time.time()
        ctx_key = (actor_id, str(getattr(query, "scope", "") or ""))
        is_group = bool(getattr(query, "is_group", False))
        parts: list[str] = []

        writable = getattr(self.plugin.settings, "auto_write_enabled", True)
        locked_on = getattr(self.plugin.settings, "locked_notebook_enabled", True)
        if writable:
            base = (
                f"{book_name}可用：查记录用 ll_note_search/ll_note_read，记小记/待办/心愿/待问/纪念日/自定义本子用 ll_note_save，"
                "改标签/打勾/修订正文用 ll_note_update，建新本子用 ll_book_manage，独立相册存图/建子相册用 ll_album"
            )
            if locked_on:
                base += "；不想给主人看的小心事锁进带锁暗格 ll_secret_write/ll_secret_update/ll_secret_read"
            parts.append(base)
        else:
            parts.append(f"{book_name}当前只可查阅（ll_note_search / ll_note_read）")

        try:
            slots, _ = core.board.get_slots_fast(
                actor_ids=[actor_id],
                namespaces=["notes"],
                viewer_actor_id=actor_id,
                include_private_self=True,
                include_inertia=False,
            )
            by_key = {s["key"]: s.get("payload") or {} for s in slots}

            act = by_key.get("activity_status") or {}
            if act.get("state") == "writing_diary":
                parts.append(f"此刻你正打开{book_name}准备/正在写今天的日记，聊天时可自然顺嘴带过")

            last_d = by_key.get("last_diary") or {}
            if last_d.get("diary_date") == today:
                summary = str(last_d.get("summary") or "").strip()[:55]
                gn = "且已顺手跟主人道过晚安" if last_d.get("sent_goodnight") else "尚未单独道晚安"
                msg = f"今晚已在{book_name}写好今天日记（#{last_d.get('entry_id')}，{gn}）"
                if summary:
                    msg += f"，关于：{summary}"
                parts.append(msg)

            last_org = by_key.get("last_organize") or {}
            if last_org.get("day") == today and last_org.get("reflection"):
                parts.append(f"今天翻看旧记录时的感想：{str(last_org['reflection'])[:65]}")

            # 私聊待问温和提醒（承接原 life_schedule 的 25 分钟防骚扰冷却）
            if not is_group:
                asks = (by_key.get("pending_asks") or {}).get("items") or []
                if asks:
                    asks_sig = tuple(str(it.get("title") or "") for it in asks[:4])
                    prev = self._last_ctx_asks.get(ctx_key)
                    if prev is None or prev[0] != asks_sig or (now_ts - prev[1]) >= 1500.0:
                        snips = [f"#{it['entry_id']}「{it['title'][:24]}」" for it in asks[:3]]
                        more = f"等共{len(asks)}件" if len(asks) > 3 else ""
                        parts.append(
                            f"心里惦记着想顺口问问：{'、'.join(snips)}{more}（自然挑时机提一句，聊完用 ll_note_update 标 done 即可）"
                        )
                        self._last_ctx_asks[ctx_key] = (asks_sig, now_ts)

                # 临近纪念日 / 倒数日预热（按每条 remind_days 触发，同组 60 分钟至多提示一次）
                anchors = (by_key.get("upcoming_anchors") or {}).get("items") or []
                due_soon = [
                    a for a in anchors
                    if a.get("days_until") is not None and 0 <= int(a["days_until"]) <= int(a.get("remind_days", 7))
                ]
                if due_soon:
                    anc_sig = tuple(f"{a['entry_id']}:{a['days_until']}" for a in due_soon[:3])
                    prev_a = self._last_ctx_anchors.get(ctx_key)
                    if prev_a is None or prev_a[0] != anc_sig or (now_ts - prev_a[1]) >= 3600.0:
                        snips = [f"「{a['title'][:22]}」({a['label']})" for a in due_soon[:2]]
                        parts.append(f"临近重要日子：{'、'.join(snips)}")
                        self._last_ctx_anchors[ctx_key] = (anc_sig, now_ts)
        except Exception:
            pass

        return ContextSlice(
            tag="notes.context",
            priority=42,
            text="；".join(parts),
            max_chars=420,
        )

    # ------------------------------------------------------------------ #
    # 领域事件路由（schedule / memory / world）
    # ------------------------------------------------------------------ #

    def _on_mesh_event(self, core: Any, event: dict[str, Any]) -> None:
        etype = str(event.get("type") or event.get("event_type") or "")
        actor_id = str(event.get("actor_id") or "").strip()
        if not actor_id:
            return

        if etype == "schedule.phase_entered":
            if not getattr(self.plugin.settings, "auto_write_enabled", True):
                return
            payload = event.get("payload") or {}
            caps = set(payload.get("capabilities") or [])
            coro = None
            if "notes.diary_write" in caps and getattr(self.plugin.settings, "auto_diary_on_schedule_phase", True):
                coro = self.run_scheduled_diary(core, event)
            elif "notes.organize" in caps and getattr(self.plugin.settings, "auto_organize_on_schedule_phase", True):
                coro = self.run_scheduled_organize(core, event)
            if coro is not None:
                self._schedule_coro(coro)
            return

        if etype == "notes.ask_suggested":
            self._handle_ask_suggested(core, actor_id, event.get("payload") or {}, event.get("scopes") or [])
            return

        if etype == "schedule.event_confirmed":
            self._handle_schedule_event_confirmed(core, actor_id, event.get("payload") or {}, event.get("scopes") or [])
            return

        if etype == "memory.record_detected":
            if getattr(self.plugin.settings, "accept_memory_detected_records", True):
                self._handle_memory_record_detected(core, actor_id, event.get("payload") or {}, event.get("scopes") or [])
            return

    def _schedule_coro(self, coro) -> None:
        loop = self._loop
        if loop is None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                coro.close()
                return
        if loop.is_closed():
            coro.close()
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            loop.create_task(coro)
        else:
            loop.call_soon_threadsafe(loop.create_task, coro)

    def _handle_ask_suggested(
        self, core: Any, actor_id: str, payload: dict[str, Any], scopes: list[str]
    ) -> None:
        """接收 life_schedule 夜间规划器或 2D 小世界投递的待问小念头并去重入库。"""
        if not getattr(self.plugin.settings, "auto_write_enabled", True):
            return
        title = str(payload.get("title") or "").strip()[:120]
        question = str(payload.get("question") or "").strip()[:240]
        if not title and question:
            title = question[:48]
        if not title:
            return
        nb_scope, _, owner_id = self._resolve_primary_target(core, scopes)
        if not nb_scope:
            return
        target = str(payload.get("target") or "主人").strip()[:40] or "主人"
        prefer_hint = str(payload.get("prefer_hint") or "").strip()[:160]
        due_day = str(payload.get("day") or "").strip()
        due_date = due_day if re.fullmatch(r"\d{4}-\d{2}-\d{2}", due_day) else None
        source_ref = str(payload.get("source_ref") or f"ask_suggested:{actor_id}:{title[:24]}")
        try:
            self.plugin.notebook.store.upsert_external_task(
                scope=nb_scope,
                owner=owner_id or actor_id,
                subtype="ask",
                title=title,
                body=question or title,
                owner_role="self",
                due_date=due_date,
                tags=["待问"],
                meta={"target": target, "question": question or title, "prefer_hint": prefer_hint},
                source_ref=source_ref,
                channel="ask_bridge",
                now=self.plugin.notebook.now(),
                settings=self.plugin.settings,
            )
            self.sync_board_slots(core)
        except Exception as exc:
            logger.debug("[生活宝石匣] 接收待问建议失败：%s", type(exc).__name__)

    def _handle_schedule_event_confirmed(
        self, core: Any, actor_id: str, payload: dict[str, Any], scopes: list[str]
    ) -> None:
        """正式日程排定后，自动将匹配的待问小念头标为已完成。"""
        title = str(payload.get("title") or "").strip()
        if not title:
            return
        nb_scope, _, _ = self._resolve_primary_target(core, scopes)
        if not nb_scope:
            return
        try:
            done_ids = self.plugin.notebook.store.complete_matching_tasks(
                nb_scope,
                title=title,
                subtypes=("ask",),
                new_status="done",
                done_note=f"已正式排进日程：{title[:40]}",
                now=self.plugin.notebook.now(),
                max_revisions=self.plugin.settings.max_revisions_per_entry,
            )
            if done_ids:
                self.sync_board_slots(core)
        except Exception:
            pass

    def _handle_memory_record_detected(
        self, core: Any, actor_id: str, payload: dict[str, Any], scopes: list[str]
    ) -> None:
        """接收 life_memory 反刍聊天检测到的明确约定、心愿、纪念日或兑现通知。"""
        if not getattr(self.plugin.settings, "auto_write_enabled", True):
            return
        action = str(payload.get("action") or "add").strip().lower()
        kind = str(payload.get("kind") or "promise").strip().lower()
        summary = str(payload.get("summary") or payload.get("title") or "").strip()[:120]
        if not summary:
            return
        nb_scope, _, owner_id = self._resolve_primary_target(core, scopes)
        if not nb_scope:
            return
        now_dt = self.plugin.notebook.now()
        try:
            if action in ("fulfill", "cancel"):
                new_status = "done" if action == "fulfill" else "dropped"
                done_ids = self.plugin.notebook.store.complete_matching_tasks(
                    nb_scope,
                    title=summary,
                    new_status=new_status,
                    done_note=str(payload.get("evidence") or ("对话中已兑现" if action == "fulfill" else "对话中已取消"))[:160],
                    now=now_dt,
                    max_revisions=self.plugin.settings.max_revisions_per_entry,
                )
                if done_ids:
                    self.sync_board_slots(core)
                return

            due_hint = str(payload.get("due_hint") or "").strip()
            evidence = str(payload.get("evidence") or "").strip()
            m_date = DATE_RE.search(due_hint) or DATE_RE.search(summary)
            due_date = m_date.group(1) if m_date else None
            who = str(payload.get("who") or "").strip()
            owner_role = "master" if who in {"主人"} else ("self" if who in {"我", "自己"} else "shared")
            source_ref = str(payload.get("source_ref") or f"memory_detected:{kind}:{summary[:24]}")

            if kind == "anniversary":
                self.plugin.notebook.store.upsert_external_anchor(
                    scope=nb_scope,
                    owner=owner_id or actor_id,
                    subtype="anniversary",
                    title=summary,
                    due_date=due_date,
                    body=evidence or due_hint,
                    owner_role=owner_role,
                    repeat="yearly",
                    tags=["纪念日"],
                    source_ref=source_ref,
                    channel="memory_bridge",
                    now=now_dt,
                    settings=self.plugin.settings,
                )
            else:
                subtype = "wish" if kind == "wish" else "todo"
                self.plugin.notebook.store.upsert_external_task(
                    scope=nb_scope,
                    owner=owner_id or actor_id,
                    subtype=subtype,
                    title=summary,
                    body=evidence,
                    owner_role=owner_role,
                    due_date=due_date,
                    tags=["心愿" if subtype == "wish" else "约定"],
                    meta={"prefer_hint": due_hint, "who": who, "evidence": evidence[:200]},
                    source_ref=source_ref,
                    channel="memory_bridge",
                    now=now_dt,
                    settings=self.plugin.settings,
                )
            self.sync_board_slots(core)
        except Exception as exc:
            logger.debug("[生活宝石匣] 接收记忆反刍记录失败：%s", type(exc).__name__)

    # ------------------------------------------------------------------ #
    # 多会话素材汇总 + 人格获取 + 活跃避让 + 晚安回写
    # ------------------------------------------------------------------ #

    async def _resolve_persona_and_history(self, umo: str) -> tuple[str | None, list[dict[str, str]], float]:
        try:
            ctx = self.plugin.context
            conv_mgr = getattr(ctx, "conversation_manager", None)
            persona_mgr = getattr(ctx, "persona_manager", None)
            if not conv_mgr:
                return None, [], 0.0
            cid = await conv_mgr.get_curr_conversation_id(umo)
            conv = await conv_mgr.get_conversation(umo, cid) if cid else None
            updated_ts = 0.0
            raw_upd = getattr(conv, "updated_at", None) if conv else None
            if isinstance(raw_upd, (int, float)):
                updated_ts = float(raw_upd)
            elif isinstance(raw_upd, datetime):
                updated_ts = raw_upd.timestamp()
            elif isinstance(raw_upd, str) and raw_upd:
                try:
                    updated_ts = datetime.fromisoformat(raw_upd.replace("Z", "+00:00")).timestamp()
                except ValueError:
                    pass

            persona_prompt = None
            if persona_mgr:
                platform = ctx.get_platform_inst(umo.split(":", 1)[0]) if hasattr(ctx, "get_platform_inst") else None
                _, persona, _, _ = await persona_mgr.resolve_selected_persona(
                    umo=umo,
                    conversation_persona_id=conv.persona_id if conv else None,
                    platform_name=platform.meta().name if platform else "",
                    provider_settings=ctx.get_config(umo).get("provider_settings", {}),
                )
                persona_prompt = persona["prompt"] if persona else None

            history = json.loads(conv.history or "[]") if conv and getattr(conv, "history", None) else []
            recent = [
                {"role": row["role"], "content": str(row.get("content") or "")[:450]}
                for row in history[-20:]
                if row.get("role") in {"user", "assistant"} and isinstance(row.get("content"), str)
            ]
            return persona_prompt, recent, updated_ts
        except Exception:
            return None, [], 0.0

    async def _collect_other_session_snippets(self, core: Any, target_umo: str) -> list[dict[str, Any]]:
        if not getattr(self.plugin.settings, "diary_collect_multi_session", True):
            return []
        ctx = getattr(self.plugin, "context", None)
        conv_mgr = getattr(ctx, "conversation_manager", None) if ctx else None
        if not conv_mgr:
            return []

        candidate_umos: list[str] = []
        try:
            root_cfg = ctx.get_config() if hasattr(ctx, "get_config") else {}
            for entry in (root_cfg.get("platform_settings") or {}).get("id_whitelist") or []:
                s = str(entry or "").strip()
                if ":" in s and s != target_umo and s not in candidate_umos:
                    candidate_umos.append(s)
        except Exception:
            pass
        try:
            if hasattr(core, "bus"):
                for ev in core.bus.recent_events(40):
                    for sc in ev.get("scopes") or ():
                        s = str(sc or "").strip()
                        if ":" in s and s != target_umo and s not in candidate_umos:
                            candidate_umos.append(s)
        except Exception:
            pass

        cutoff_ts = time.time() - 18 * 3600.0
        snippets: list[dict[str, Any]] = []
        for umo in candidate_umos[:6]:
            try:
                cid = await conv_mgr.get_curr_conversation_id(umo)
                if not cid:
                    continue
                conv = await conv_mgr.get_conversation(umo, cid)
                if not conv:
                    continue
                upd = getattr(conv, "updated_at", None)
                upd_ts = 0.0
                if isinstance(upd, (int, float)):
                    upd_ts = float(upd)
                elif isinstance(upd, datetime):
                    upd_ts = upd.timestamp()
                elif isinstance(upd, str) and upd:
                    try:
                        upd_ts = datetime.fromisoformat(upd.replace("Z", "+00:00")).timestamp()
                    except ValueError:
                        pass
                if upd_ts and upd_ts < cutoff_ts:
                    continue
                history = json.loads(conv.history or "[]") if getattr(conv, "history", None) else []
                msgs = [
                    {"role": r["role"], "content": str(r.get("content") or "")[:200]}
                    for r in history[-6:]
                    if r.get("role") in {"user", "assistant"} and isinstance(r.get("content"), str) and str(r.get("content")).strip()
                ]
                if msgs:
                    label = "群聊互动" if ":GroupMessage:" in umo else "其他私聊互动"
                    snippets.append({"来源": label, "片段": msgs})
                    if len(snippets) >= 3:
                        break
            except Exception:
                continue
        return snippets

    async def _append_goodnight_to_history(self, umo: str, text: str) -> None:
        if not text:
            return
        try:
            ctx = self.plugin.context
            conv_mgr = getattr(ctx, "conversation_manager", None)
            if not conv_mgr:
                return
            cid = await conv_mgr.get_curr_conversation_id(umo)
            if not cid:
                return
            conv = await conv_mgr.get_conversation(umo, cid)
            if not conv:
                return
            history = json.loads(conv.history or "[]") if getattr(conv, "history", None) else []
            if not isinstance(history, list):
                return
            history.append({"role": "assistant", "content": text})
            updater = getattr(conv_mgr, "update_conversation", None)
            if callable(updater):
                await updater(umo, cid, history=history)
        except Exception:
            pass

    def _is_chat_recently_active(self, target_umo: str, conv_updated_ts: float) -> bool:
        mins = int(getattr(self.plugin.settings, "quiet_goodnight_when_active_minutes", 15) or 0)
        if mins <= 0:
            return False
        now_ts = time.time()
        with self._lock:
            last_in = self._last_inbound_ts.get(target_umo, 0.0)
        latest = max(last_in, conv_updated_ts)
        return latest > 0 and (now_ts - latest) < mins * 60.0

    def _collect_today_schedule_materials(self, core: Any, actor_id: str, today: str) -> dict[str, Any]:
        events_summary: list[dict[str, str]] = []
        reflections_summary: list[str] = []
        try:
            rows = core.hub.list_records(
                world_id=core.world_id,
                collection="schedule_events",
                participant_actor_id=actor_id,
                viewer_actor_id=actor_id,
                include_private_self=True,
                include_scoped_self=True,
            )["records"]
            for row in rows:
                d = row.get("data") or {}
                if d.get("status") in {"cancelled"}:
                    continue
                if str(d.get("start") or "").startswith(today):
                    events_summary.append(
                        {
                            "时间": f"{str(d['start'])[11:16]}~{str(d.get('end') or '')[11:16]}",
                            "事项": str(d.get("title") or "")[:80],
                            "备注": str(d.get("detail") or "")[:120],
                        }
                    )
        except Exception:
            pass
        try:
            refs = core.hub.list_records(
                world_id=core.world_id,
                collection="schedule_reflections",
                participant_actor_id=actor_id,
                viewer_actor_id=actor_id,
                include_private_self=True,
                include_scoped_self=True,
            )["records"]
            for row in refs[-4:]:
                feeling = str((row.get("data") or {}).get("feeling") or "").strip()[:140]
                if feeling:
                    reflections_summary.append(feeling)
        except Exception:
            pass
        return {"今日日程": events_summary[:12], "近期主观感受": reflections_summary}

    def _publish_capability_executed(
        self,
        core: Any,
        *,
        actor_id: str,
        day: str,
        activity_id: str,
        phase_title: str,
        capability_id: str,
        summary: str,
        entry_id: int = 0,
    ) -> None:
        if hasattr(core, "bus"):
            core.bus.publish_sync(
                event_type="capability.executed",
                actor_id=actor_id,
                shared=False,
                visibility="private",
                initiator="actor",
                source_plugin=PLUGIN_NAME,
                payload={
                    "day": day,
                    "activity_id": activity_id,
                    "phase_title": phase_title,
                    "capability_id": capability_id,
                    "status": "done",
                    "summary": summary[:120],
                    "entry_id": entry_id,
                },
            )

    def _set_activity_status(self, core: Any, actor_id: str, payload: dict[str, Any], ttl: float = 120.0) -> None:
        if hasattr(core, "board"):
            core.board.set_slot(
                actor_id=actor_id,
                namespace="notes",
                key="activity_status",
                payload=payload,
                sync_mode="local",
                visibility="private",
                nature="subjective",
                ttl_seconds=ttl,
                source_plugin=PLUGIN_NAME,
                initiator="actor",
            )

    # ------------------------------------------------------------------ #
    # 日程触发 1：自主写今日日记
    # ------------------------------------------------------------------ #

    async def run_scheduled_diary(self, core: Any, event: dict[str, Any]) -> dict[str, Any]:
        actor_id = str(event.get("actor_id") or "").strip()
        payload = event.get("payload") or {}
        now_dt = self.plugin.notebook.now()
        today = now_dt.date().isoformat()
        activity_id = str(payload.get("activity_id") or "")
        phase_title = str(payload.get("phase_title") or payload.get("title") or "写今天的日记")
        phase_key = f"{actor_id}:{today}:{activity_id}:{phase_title}"
        is_late_night = (0 <= now_dt.hour < 6) or ("失眠" in phase_title) or ("睡不着" in phase_title)

        with self._lock:
            if phase_key in self._running_keys:
                return {"skipped": True, "reason": "already_running"}
            if phase_key in self._completed_phases:
                return {"skipped": True, "reason": "phase_already_done"}
            self._running_keys.add(phase_key)

        try:
            nb_scope, target_umo, owner_id = await asyncio.to_thread(
                self._resolve_primary_target, core, list(event.get("scopes") or [])
            )
            if not nb_scope or not target_umo:
                return {"skipped": True, "reason": "no_target_scope"}

            gate = core.can_act(
                ActionRequest(
                    actor_id=actor_id,
                    scope=target_umo,
                    action_kind="background_task:diary",
                    initiator="actor",
                    is_group=":GroupMessage:" in target_umo,
                )
            )
            if not gate.allow:
                return {"skipped": True, "reason": f"policy:{gate.reason}"}

            self._set_activity_status(core, actor_id, {"state": "writing_diary", "phase_title": phase_title}, ttl=120.0)

            existing_body = ""
            existing_search = await asyncio.to_thread(
                self.plugin.notebook.store.search, nb_scope, "", "diary", today, 1, 1
            )
            if existing_search.get("items"):
                existing_entry = await asyncio.to_thread(
                    self.plugin.notebook.store.get, nb_scope, existing_search["items"][0]["id"]
                )
                existing_body = str(existing_entry.get("body") or "")[-1500:]
            recent_diaries = await asyncio.to_thread(
                self.plugin.notebook.store.recent_entries, nb_scope, kind="diary", days=5, limit=5, now=now_dt
            )
            recent_diary_outline = [
                {"日期": r.get("diary_date") or str(r.get("updated_at", ""))[:10], "标题": r["title"], "标签": r["tags"]}
                for r in recent_diaries
                if r.get("diary_date") != today
            ]

            sched_materials = await asyncio.to_thread(self._collect_today_schedule_materials, core, actor_id, today)
            persona_prompt, recent_chat, conv_updated_ts = await self._resolve_persona_and_history(target_umo)
            other_sessions = await self._collect_other_session_snippets(core, target_umo)

            provider = await self.plugin.context.get_current_chat_provider_id(target_umo)
            if not provider:
                return {"skipped": True, "reason": "no_provider"}

            locked_on = getattr(self.plugin.settings, "locked_notebook_enabled", True)
            prompt_payload = {
                "今天日期": today,
                "当前时间": now_dt.strftime("%H:%M"),
                "当前日程阶段": phase_title,
                "是否深夜失眠时段": is_late_night,
                "今日已有日记（若已有则只续写真实的新进展，不要重复复述）": existing_body,
                "近几日日记脉络（仅作衔接回忆）": recent_diary_outline,
                **sched_materials,
                "近期私聊片段（真实素材，绝不编造）": recent_chat[-14:],
                "今日其他会话/群聊片段（真实素材，可自然写进日记）": other_sessions,
            }
            secret_field_hint = (
                '，"secret_thought": "可选，只有真有不好意思让主人看到的小心事/害羞想法才写，会锁进带锁暗格，没有就留空"'
                if locked_on
                else ""
            )
            goodnight_hint = (
                '"goodnight": ""（当前是深夜失眠时段，严禁打扰主人睡觉，必须留空）'
                if is_late_night
                else '"goodnight": "可选，写完想顺手给主人留的一句简短晚安，不想打扰可留空"'
            )
            _, book_name = self.resolve_names(core)
            prompt = (
                "现在到了你今天日程里「写日记」的时间。请用你一贯的第一人称口吻（自然带情绪与颜文字），"
                f"把今天真实发生的事（包含和主人的私聊、群里的趣事、日程体验）、心情起伏或小想法记进「{book_name}」的今日日记里。\n"
                "要求：\n"
                "1. 严格区分真实发生的事和主观感受，没发生的事绝不编造；\n"
                "2. 如果今日已有日记且之后确实没有新进展，diary 字段只回复 SKIP；\n"
                "3. 仅输出 JSON 对象：{"
                "\"diary\": \"日记正文（或 SKIP）\", "
                "\"summary\": \"一句话主观摘要（30字内，用于自己记住今晚写了啥）\", "
                "\"tags\": [\"标签\"], "
                f"{goodnight_hint}"
                f"{secret_field_hint}, "
                "\"rhythm_nudge\": \"可选，若刚写完心绪起伏较大想晚 15 分钟睡填 stay_up_15m，平时留空\""
                "}。\n"
                + json.dumps(prompt_payload, ensure_ascii=False)
            )
            resp = await asyncio.wait_for(
                self.plugin.context.llm_generate(
                    chat_provider_id=provider,
                    prompt=prompt,
                    system_prompt=persona_prompt,
                    request_max_retries=1,
                ),
                75,
            )
            raw_text = str(getattr(resp, "completion_text", "") or "").strip()
            parsed = self._parse_diary_response(raw_text)
            diary_body = parsed["diary"]
            summary = parsed["summary"] or diary_body[:40].replace("\n", " ")
            tags = parsed["tags"]
            goodnight = "" if is_late_night else parsed["goodnight"]
            secret_thought = parsed["secret_thought"] if locked_on else ""
            rhythm_nudge = parsed["rhythm_nudge"]

            secret_entry_id = 0
            if secret_thought:
                bot_id = self.primary_bot_id(core) or nb_scope.split(":", 1)[0]
                lscope = NotebookService.locked_scope_for_bot(bot_id)
                sec_token = self.plugin.notebook.store.token(
                    f"schedule_secret:{phase_key}", {"day": today, "body": secret_thought}
                )
                async with self.plugin.notebook.lock:
                    secret_entry_id, _ = await asyncio.to_thread(
                        self.plugin.notebook.store.write_locked,
                        locked_scope=lscope,
                        owner=actor_id,
                        source=f"schedule_secret:{today}",
                        title=f"{today} 悄悄话",
                        body=secret_thought,
                        mood="深夜失眠悄悄话" if is_late_night else "写日记时藏起来的心事",
                        tags=["悄悄话", "深夜" if is_late_night else "日记余韵"],
                        token=sec_token,
                        now=now_dt,
                        settings=self.plugin.settings,
                        channel="secret",
                    )

            if not diary_body or diary_body.upper() == "SKIP":
                with self._lock:
                    self._completed_phases.add(phase_key)
                self._set_activity_status(core, actor_id, {"state": "idle"}, ttl=10.0)
                if secret_entry_id:
                    self._publish_capability_executed(
                        core,
                        actor_id=actor_id,
                        day=today,
                        activity_id=activity_id,
                        phase_title=phase_title,
                        capability_id="notes.secret_write",
                        summary="悄悄在带锁暗格锁了一点小心事",
                    )
                return {"skipped": True, "reason": "actor_chose_skip", "secret_saved": bool(secret_entry_id)}

            async with self.plugin.notebook.lock:
                token = self.plugin.notebook.store.token(
                    f"schedule_diary:{phase_key}",
                    {"day": today, "body": diary_body, "tags": tags},
                )
                entry_id, changed = await asyncio.to_thread(
                    self.plugin.notebook.store.write,
                    scope=nb_scope,
                    owner=owner_id or actor_id,
                    source=f"schedule_diary:{today}",
                    kind="diary",
                    owner_role="self",
                    title=f"{today} 日记",
                    body=diary_body,
                    reason="按当日生活日程自主写日记",
                    tags=tags,
                    links=[],
                    diary_date=today,
                    entry_id=0,
                    attachments=[],
                    automatic=True,
                    channel="schedule",
                    token=token,
                    now=now_dt,
                    settings=self.plugin.settings,
                )

            with self._lock:
                self._completed_phases.add(phase_key)

            sent_goodnight = False
            chat_active = self._is_chat_recently_active(target_umo, conv_updated_ts)
            if (
                changed
                and goodnight
                and not is_late_night
                and not chat_active
                and getattr(self.plugin.settings, "send_goodnight_after_diary", True)
            ):
                out_decision = core.try_acquire_outbound(
                    ActionRequest(
                        actor_id=actor_id,
                        scope=target_umo,
                        action_kind="proactive_send:diary_goodnight",
                        initiator="actor",
                        is_group=":GroupMessage:" in target_umo,
                    )
                )
                if out_decision.allow:
                    from astrbot.api.event import MessageChain

                    await self.plugin.context.send_message(target_umo, MessageChain().message(goodnight))
                    await self._append_goodnight_to_history(target_umo, goodnight)
                    sent_goodnight = True

            self._set_activity_status(core, actor_id, {"state": "diary_done", "entry_id": entry_id}, ttl=60.0)
            if hasattr(core, "board"):
                core.board.set_slot(
                    actor_id=actor_id,
                    namespace="notes",
                    key="last_diary",
                    payload={
                        "diary_date": today,
                        "entry_id": entry_id,
                        "changed": changed,
                        "summary": summary[:80],
                        "sent_goodnight": sent_goodnight,
                        "quiet_due_to_active_chat": chat_active,
                    },
                    sync_mode="local",
                    visibility="private",
                    nature="subjective",
                    ttl_seconds=12 * 3600.0,
                    source_plugin=PLUGIN_NAME,
                    initiator="actor",
                )
            if hasattr(core, "bus"):
                core.bus.publish_sync(
                    event_type="notes.diary_written",
                    actor_id=actor_id,
                    shared=False,
                    visibility="private",
                    initiator="actor",
                    source_plugin=PLUGIN_NAME,
                    payload={"diary_date": today, "entry_id": entry_id, "changed": changed},
                )
                if rhythm_nudge == "stay_up_15m" and not is_late_night:
                    core.bus.publish_sync(
                        event_type="notes.rhythm_nudge",
                        actor_id=actor_id,
                        shared=False,
                        visibility="private",
                        initiator="actor",
                        source_plugin=PLUGIN_NAME,
                        payload={
                            "day": today,
                            "mode": "stay_up",
                            "duration_minutes": 15,
                            "reason": "刚写完今天的日记还有点感慨，想多缓一会儿再睡",
                        },
                    )
            self._publish_capability_executed(
                core,
                actor_id=actor_id,
                day=today,
                activity_id=activity_id,
                phase_title=phase_title,
                capability_id="notes.diary_write",
                summary=f"已写入今日日记 #{entry_id}" + ("（并锁了点悄悄话）" if secret_entry_id else ""),
                entry_id=entry_id,
            )
            return {
                "ok": True,
                "entry_id": entry_id,
                "changed": changed,
                "sent_goodnight": sent_goodnight,
                "quiet_due_to_active_chat": chat_active,
                "secret_saved": bool(secret_entry_id),
                "rhythm_nudged": rhythm_nudge == "stay_up_15m" and not is_late_night,
            }
        except Exception as exc:
            logger.warning("[生活宝石匣] 日程触发写日记失败：%s", type(exc).__name__)
            return {"ok": False, "error": str(exc)}
        finally:
            with self._lock:
                self._running_keys.discard(phase_key)

    # ------------------------------------------------------------------ #
    # 日程触发 2：整理回顾旧记录
    # ------------------------------------------------------------------ #

    async def run_scheduled_organize(self, core: Any, event: dict[str, Any]) -> dict[str, Any]:
        actor_id = str(event.get("actor_id") or "").strip()
        payload = event.get("payload") or {}
        now_dt = self.plugin.notebook.now()
        today = now_dt.date().isoformat()
        activity_id = str(payload.get("activity_id") or "").strip()
        phase_title = str(payload.get("phase_title") or payload.get("title") or "整理生活宝石匣")
        org_scope_id = activity_id or "daily"
        phase_key = f"org:{actor_id}:{today}:{org_scope_id}"
        ref_record_id = f"ref_org_{actor_id}_{today}_{org_scope_id}"[:110]

        with self._lock:
            if phase_key in self._running_keys:
                return {"skipped": True, "reason": "already_running"}
            if phase_key in self._completed_phases:
                return {"skipped": True, "reason": "phase_already_done"}
            self._running_keys.add(phase_key)

        try:
            try:
                existing_ref = await asyncio.to_thread(
                    core.hub.get_record,
                    world_id=core.world_id,
                    collection="schedule_reflections",
                    record_id=ref_record_id,
                    viewer_actor_id=actor_id,
                    include_private_self=True,
                )
                if existing_ref:
                    with self._lock:
                        self._completed_phases.add(phase_key)
                    return {"skipped": True, "reason": "already_organized_persisted"}
            except Exception:
                pass

            nb_scope, target_umo, _ = await asyncio.to_thread(
                self._resolve_primary_target, core, list(event.get("scopes") or [])
            )
            if not nb_scope or not target_umo:
                return {"skipped": True, "reason": "no_target_scope"}

            gate = core.can_act(
                ActionRequest(
                    actor_id=actor_id,
                    scope=target_umo,
                    action_kind="background_task:organize",
                    initiator="actor",
                    is_group=False,
                )
            )
            if not gate.allow:
                return {"skipped": True, "reason": f"policy:{gate.reason}"}

            recent = await asyncio.to_thread(
                self.plugin.notebook.store.recent_entries, nb_scope, days=7, limit=8, now=now_dt
            )
            if not recent:
                with self._lock:
                    self._completed_phases.add(phase_key)
                return {"skipped": True, "reason": "no_recent_entries"}

            persona_prompt, _, _ = await self._resolve_persona_and_history(target_umo)
            provider = await self.plugin.context.get_current_chat_provider_id(target_umo)
            if not provider:
                return {"skipped": True, "reason": "no_provider"}

            _, book_name = self.resolve_names(core)
            prompt = (
                f"你现在正在日程里「整理和翻看最近一周的{book_name}」。\n"
                "请帮有需要补充分类的条目提炼 1~2 个简短精准的中文标签（已有足够标签的可跳过），"
                "并用第一人称写一句简短的真实翻阅感想（30~80字）。\n"
                '仅输出 JSON：{"tag_updates": [{"id": 12, "add_tags": ["标签"]}], "reflection": "你的感想"}。\n'
                + json.dumps(
                    [
                        {
                            "id": r["id"],
                            "kind": r["kind"],
                            "title": r["title"],
                            "tags": r["tags"],
                            "preview": r["preview"][:140],
                        }
                        for r in recent
                    ],
                    ensure_ascii=False,
                )
            )
            resp = await asyncio.wait_for(
                self.plugin.context.llm_generate(
                    chat_provider_id=provider,
                    prompt=prompt,
                    system_prompt=persona_prompt,
                    request_max_retries=1,
                ),
                60,
            )
            raw_text = str(getattr(resp, "completion_text", "") or "").strip()
            tag_updates, reflection = self._parse_organize_response(raw_text)

            valid_ids = {r["id"] for r in recent}
            tagged_count = 0
            async with self.plugin.notebook.lock:
                for upd in tag_updates[:6]:
                    eid = upd.get("id")
                    new_tags = upd.get("add_tags") or []
                    if isinstance(eid, int) and eid in valid_ids and new_tags:
                        added = await asyncio.to_thread(
                            self.plugin.notebook.store.add_tags_only,
                            nb_scope,
                            eid,
                            new_tags[:3],
                            now_dt,
                            "organize",
                        )
                        if added:
                            tagged_count += 1

            with self._lock:
                self._completed_phases.add(phase_key)

            if reflection:
                try:
                    core.hub.upsert_record(
                        world_id=core.world_id,
                        collection="schedule_reflections",
                        record_id=ref_record_id,
                        owner_actor_id=actor_id,
                        participants=[actor_id],
                        visibility="private",
                        data={
                            "activity_id": activity_id,
                            "title": phase_title,
                            "feeling": reflection[:200],
                            "recorded_at": now_dt.isoformat(timespec="seconds"),
                        },
                    )
                except Exception:
                    pass
                if hasattr(core, "board"):
                    core.board.set_slot(
                        actor_id=actor_id,
                        namespace="notes",
                        key="last_organize",
                        payload={"day": today, "tagged_count": tagged_count, "reflection": reflection[:140]},
                        sync_mode="local",
                        visibility="private",
                        nature="subjective",
                        ttl_seconds=12 * 3600.0,
                        source_plugin=PLUGIN_NAME,
                        initiator="actor",
                    )

            summary = f"已翻阅 {len(recent)} 篇记录" + (f"，补标签 {tagged_count} 篇" if tagged_count else "")
            self._publish_capability_executed(
                core,
                actor_id=actor_id,
                day=today,
                activity_id=activity_id,
                phase_title=phase_title,
                capability_id="notes.organize",
                summary=summary,
            )
            return {"ok": True, "reviewed": len(recent), "tagged_count": tagged_count, "reflection": reflection}
        except Exception as exc:
            logger.warning("[生活宝石匣] 日程整理记录失败：%s", type(exc).__name__)
            return {"ok": False, "error": str(exc)}
        finally:
            with self._lock:
                self._running_keys.discard(phase_key)

    @staticmethod
    def _parse_diary_response(raw_text: str) -> dict[str, Any]:
        empty = {"diary": "", "summary": "", "tags": [], "goodnight": "", "secret_thought": "", "rhythm_nudge": ""}
        cleaned = raw_text.strip()
        if not cleaned or cleaned.upper() == "SKIP":
            return empty
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start != -1 and end > start:
            try:
                parsed = json.loads(cleaned[start : end + 1])
                if isinstance(parsed, dict):
                    body = str(parsed.get("diary") or parsed.get("body") or "").strip()[:15000]
                    raw_tags = parsed.get("tags") or []
                    tags = [str(t).strip()[:30] for t in raw_tags if str(t).strip()][:8] if isinstance(raw_tags, list) else []
                    goodnight = str(parsed.get("goodnight") or "").strip()[:300]
                    summary = str(parsed.get("summary") or "").strip()[:100]
                    secret_thought = str(parsed.get("secret_thought") or "").strip()[:4000]
                    rhythm_nudge = str(parsed.get("rhythm_nudge") or "").strip()[:40]
                    return {
                        "diary": body,
                        "summary": summary,
                        "tags": tags,
                        "goodnight": goodnight,
                        "secret_thought": secret_thought,
                        "rhythm_nudge": rhythm_nudge,
                    }
            except json.JSONDecodeError:
                pass
        return {**empty, "diary": cleaned[:15000], "tags": ["日常"]}

    @staticmethod
    def _parse_organize_response(raw_text: str) -> tuple[list[dict[str, Any]], str]:
        cleaned = raw_text.strip()
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start != -1 and end > start:
            try:
                parsed = json.loads(cleaned[start : end + 1])
                if isinstance(parsed, dict):
                    updates = parsed.get("tag_updates")
                    if not isinstance(updates, list):
                        updates = []
                    reflection = str(parsed.get("reflection") or "").strip()[:200]
                    return updates, reflection
            except json.JSONDecodeError:
                pass
        return [], ""
