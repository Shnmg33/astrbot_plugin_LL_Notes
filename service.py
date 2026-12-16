"""生活宝石匣核心业务编排与参数校验层。"""
from __future__ import annotations

import asyncio
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from .attachments import (
    AttachmentStore,
    collect_attachments,
    resolve_local_attachment_path,
    validate_url,
)
from .config import (
    ANCHOR_REPEATS,
    ANCHOR_SUBTYPES,
    BOOK_TEMPLATES,
    DEFAULT_TEMPLATE_SCHEMAS,
    FIELD_TYPES,
    KINDS,
    OWNER_ROLES,
    STATUSES,
    TASK_SUBTYPES,
    NoteError,
    resolve_tz,
)
from .migration import migrate_legacy_luoxi_notes_dir
from .storage import _UNSET, NotebookStore, compute_anchor_state


def wake_control(event, origin):
    control = getattr(event, "wakeup_control", None)
    original = getattr(event, "original", event)
    if (
        control is not None
        and getattr(control, "event", None) is original
        and getattr(control, "umo", None) == origin
        and original.get_extra("self_wakeup")
        and origin.split(":")[1:2] == ["FriendMessage"]
    ):
        return control
    return None


SAVE_REQUEST_CORE = (
    r"(?:记一下|记下|记住|收藏|存一下|写(?:一篇|个|一下)?日记|建(?:一个|个)?本子|"
    r"把[^。！？!?\n]{1,150}(?:记进|记到|记在|写进|存进|保存到)(?:小记|日记|本子|宝石匣|手账|清单))"
)
SAVE_REQUEST_PREFIX = r"(?:请(?:你)?|麻烦(?:你)?|帮我|帮忙|能不能|可以)"
SAVE_REQUEST = re.compile(rf"^(?:{SAVE_REQUEST_PREFIX}[，,、\s]*)*{SAVE_REQUEST_CORE}")


def is_save_request(text: str, owner_name: str = "") -> bool:
    s = str(text or "").strip()
    if not s:
        return False
    if SAVE_REQUEST.match(s):
        return True
    clean_name = str(owner_name or "").strip()
    if clean_name:
        escaped = re.escape(clean_name)
        pat = re.compile(rf"^(?:(?:{SAVE_REQUEST_PREFIX}|{escaped})[，,、\s]*)*{SAVE_REQUEST_CORE}")
        return bool(pat.match(s))
    return False


def write_channel(event, automatic, owner_name: str = "") -> str:
    if not automatic:
        return "manual"
    if wake_control(event, str(event.unified_msg_origin or "")):
        return "wakeup"
    text = event.get_message_str().strip()
    return "requested" if is_save_request(text, owner_name=owner_name) else "chat"


def validate_policy(data: dict) -> dict:
    patch = {}
    if "mode" in data:
        if data["mode"] not in ("inherit", "autonomous", "manual"):
            raise NoteError("自主写入模式无效。")
        patch["mode"] = data["mode"]
    for kind in ("note", "diary"):
        for setting, minimum, maximum in (("cooldown", 0, 86400), ("limit", 1, 100000)):
            key = f"{kind}_{setting}"
            if key not in data:
                continue
            value = data[key]
            if value is not None and (type(value) is not int or not minimum <= value <= maximum):
                raise NoteError(f"{key} 必须在 {minimum}～{maximum} 之间，留空表示继承。")
            patch[key] = value
    return patch


def validate_text(value: Any, name: str, maximum: int, required: bool = False) -> str:
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise NoteError(f"{name}必须是字符串。")
    value = value.strip()
    if required and not value:
        raise NoteError(f"{name}不能为空。")
    if len(value) > maximum:
        raise NoteError(f"{name}最多 {maximum} 个字符。")
    return value


def string_list(value: Any, name: str, limit: int, item_limit: int) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        parts = [p.strip() for p in re.split(r"[,，、\n]+", value) if p.strip()]
        value = parts
    if not isinstance(value, list) or len(value) > limit:
        raise NoteError(f"{name}必须是列表，最多 {limit} 项。")
    return list(dict.fromkeys(validate_text(v, name, item_limit, True) for v in value))


def validate_day(value: str) -> str:
    try:
        if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value.strip()):
            raise ValueError
        return date.fromisoformat(value.strip()).isoformat()
    except ValueError as exc:
        raise NoteError("日期格式应为 YYYY-MM-DD，例如 2026-12-07。") from exc


def validate_checklist(raw: Any) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise NoteError("清单子项必须是列表。")
    if len(raw) > 50:
        raise NoteError("单条清单最多包含 50 个子项。")
    items: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for idx, row in enumerate(raw, start=1):
        if isinstance(row, str):
            text = validate_text(row, "清单子项", 200, True)
            done = False
            cid = f"c{idx}"
        elif isinstance(row, dict):
            text = validate_text(row.get("text") or row.get("title") or "", "清单子项", 200, True)
            done = bool(row.get("done", False))
            cid = validate_text(row.get("id") or f"c{idx}", "子项ID", 24) or f"c{idx}"
        else:
            raise NoteError("清单子项格式无效。")
        while cid in seen_ids:
            cid = f"{cid}_{idx}"
        seen_ids.add(cid)
        items.append({"id": cid, "text": text, "done": done})
    return items


def validate_fields_schema(raw: Any, template: str) -> list[dict[str, Any]]:
    if raw is None:
        return list(DEFAULT_TEMPLATE_SCHEMAS.get(template, []))
    if not isinstance(raw, list) or len(raw) > 12:
        raise NoteError("字段定义必须是列表，最多 12 个字段。")
    out: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for idx, row in enumerate(raw, start=1):
        if not isinstance(row, dict):
            raise NoteError("字段定义项必须是对象。")
        label = validate_text(row.get("label") or row.get("name") or row.get("key") or "", "字段名称", 30, True)
        key = validate_text(row.get("key") or "", "字段标识", 32)
        if not key:
            key = re.sub(r"[^a-zA-Z0-9_\u4e00-\u9fff]+", "_", label).strip("_") or f"f{idx}"
        if key in seen_keys:
            continue
        seen_keys.add(key)
        ftype = str(row.get("type") or "text").strip().lower()
        if ftype not in FIELD_TYPES:
            ftype = "text"
        item: dict[str, Any] = {"key": key, "label": label, "type": ftype}
        if ftype == "select":
            opts = string_list(row.get("options") or [], "选项", 20, 30)
            item["options"] = opts
        out.append(item)
    return out


def normalize_custom_fields(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise NoteError("自定义字段值必须是对象。")
    if len(raw) > 20:
        raise NoteError("自定义字段最多 20 项。")
    out: dict[str, Any] = {}
    for k, v in raw.items():
        key = validate_text(str(k), "字段名", 40, True)
        if v is None or v == "":
            continue
        if isinstance(v, (bool, int, float)):
            out[key] = v
        elif isinstance(v, str):
            out[key] = v.strip()[:400]
        else:
            out[key] = str(v)[:400]
    return out


class NotebookService:
    def __init__(self, root: str | Path, settings: Any, *, auto_migrate_legacy: bool = True):
        self.root = Path(root)
        self.settings = settings
        self.migration_report: dict[str, Any] = {}
        if auto_migrate_legacy:
            self.migration_report = migrate_legacy_luoxi_notes_dir(self.root)
        self.store = NotebookStore(self.root)
        self.files = AttachmentStore(self.root, settings)
        self.lock = asyncio.Lock()

    def now(self) -> datetime:
        return datetime.now(resolve_tz(self.settings.timezone))

    @staticmethod
    def scope(event) -> str:
        origin = str(event.unified_msg_origin or "")
        if not origin:
            raise NoteError("无法识别当前会话，已停止读写。")
        group = str(event.get_group_id() or "")
        if group:
            platform = origin.split(":", 1)[0]
            return f"{platform}:{event.get_self_id()}:group:{group}"
        bot_id = event.get_self_id()
        wake = wake_control(event, origin)
        if wake is not None:
            observed = str(wake.state.get("bot_id") or "")
            if observed.isascii() and observed.isdecimal():
                bot_id = observed
            elif not (str(bot_id).isascii() and str(bot_id).isdecimal()):
                raise NoteError("请先在目标 QQ 私聊发一条消息，以识别宝石匣所属的机器人。")
        return f"{bot_id}:{origin}"

    async def set_policy(self, scope: str, data: dict) -> dict:
        patch = validate_policy(data)
        async with self.lock:
            return await asyncio.to_thread(self.store.set_policy, scope, patch)

    async def wake_index(self, event, scope: str) -> list[dict[str, Any]]:
        if not wake_control(event, str(event.unified_msg_origin or "")):
            return []
        day = self.now().date().isoformat()
        diary, notes, tasks = await asyncio.gather(
            asyncio.to_thread(self.store.search, scope, "", "diary", day, 1, 1),
            asyncio.to_thread(self.store.search, scope, "", "note", "", 1, 3),
            asyncio.to_thread(self.store.list_open_tasks, scope, limit=4),
        )
        out = [{"id": x["id"], "kind": x["kind"], "title": x["title"][:60]} for x in diary["items"] + notes["items"]]
        for t in tasks:
            out.append({"id": t["id"], "kind": "task", "subtype": t["subtype"], "title": t["title"][:60]})
        return out

    # ------------------------------------------------------------------ #
    # 自定义小本子
    # ------------------------------------------------------------------ #

    async def list_books(self, scope: str, *, include_archived: bool = False) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self.store.list_books, scope, include_archived=include_archived)

    async def create_book(
        self,
        scope: str,
        *,
        name: str,
        icon: str = "📘",
        template: str = "free",
        description: str = "",
        fields_schema: list[dict[str, Any]] | None = None,
        origin_actor: str = "",
    ) -> tuple[dict[str, Any], bool]:
        clean_name = validate_text(name, "本子名称", 40, True)
        clean_icon = validate_text(icon or "📘", "图标", 8) or "📘"
        clean_tpl = str(template or "free").strip().lower()
        if clean_tpl not in BOOK_TEMPLATES:
            raise NoteError(f"本子模板无效，可选：{', '.join(sorted(BOOK_TEMPLATES))}。")
        clean_desc = validate_text(description, "本子说明", 200)
        schema = validate_fields_schema(fields_schema, clean_tpl)
        async with self.lock:
            return await asyncio.to_thread(
                self.store.create_book,
                scope,
                name=clean_name,
                icon=clean_icon,
                template=clean_tpl,
                description=clean_desc,
                fields_schema=schema,
                now=self.now(),
                max_books=self.settings.max_custom_books_per_scope,
                origin_actor=origin_actor,
            )

    async def update_book(
        self,
        scope: str,
        book_id: int,
        *,
        name: str | None = None,
        icon: str | None = None,
        description: str | None = None,
        fields_schema: list[dict[str, Any]] | None = None,
        archived: bool | None = None,
    ) -> dict[str, Any]:
        clean_name = validate_text(name, "本子名称", 40, True) if name is not None else None
        clean_icon = validate_text(icon, "图标", 8) if icon is not None else None
        clean_desc = validate_text(description, "本子说明", 200) if description is not None else None
        clean_schema = validate_fields_schema(fields_schema, "custom") if fields_schema is not None else None
        async with self.lock:
            return await asyncio.to_thread(
                self.store.update_book,
                scope,
                int(book_id),
                name=clean_name,
                icon=clean_icon,
                description=clean_desc,
                fields_schema=clean_schema,
                archived=archived,
                now=self.now(),
            )

    # ------------------------------------------------------------------ #
    # 写入与续写
    # ------------------------------------------------------------------ #

    async def write(self, event, **kwargs):
        task = asyncio.create_task(self._write(event, **kwargs))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            try:
                await task
            except Exception:
                pass
            raise

    def _prepare_kind_meta(
        self,
        *,
        kind: str,
        subtype: str,
        due_date: str,
        meta: dict[str, Any] | None,
    ) -> tuple[str, str | None, dict[str, Any]]:
        raw_meta = dict(meta or {})
        clean_due = validate_day(due_date) if due_date else None
        clean_sub = str(subtype or "").strip().lower()

        if kind == "task":
            if not clean_sub:
                clean_sub = "todo"
            if clean_sub not in TASK_SUBTYPES:
                raise NoteError(f"清单子类型无效，可选：{', '.join(sorted(TASK_SUBTYPES))}。")
            out_meta: dict[str, Any] = {}
            if "checklist" in raw_meta:
                out_meta["checklist"] = validate_checklist(raw_meta.get("checklist"))
            if raw_meta.get("target"):
                out_meta["target"] = validate_text(raw_meta["target"], "对象", 40)
            if raw_meta.get("question"):
                out_meta["question"] = validate_text(raw_meta["question"], "想问的内容", 400)
            if raw_meta.get("priority") in ("low", "normal", "high"):
                out_meta["priority"] = raw_meta["priority"]
            if raw_meta.get("prefer_hint"):
                out_meta["prefer_hint"] = validate_text(raw_meta["prefer_hint"], "时机备注", 200)
            if raw_meta.get("mood"):
                out_meta["mood"] = validate_text(raw_meta["mood"], "心情", 120)
            return clean_sub, clean_due, out_meta

        if kind == "anchor":
            if not clean_sub:
                clean_sub = "anniversary"
            if clean_sub not in ANCHOR_SUBTYPES:
                raise NoteError(f"纪念日子类型无效，可选：{', '.join(sorted(ANCHOR_SUBTYPES))}。")
            if not clean_due:
                raise NoteError("纪念日/倒数日/重要节点必须填写日期 due_date（YYYY-MM-DD）。")
            default_rep = "yearly" if clean_sub == "anniversary" else "none"
            repeat = str(raw_meta.get("repeat") or default_rep).strip().lower()
            if repeat not in ANCHOR_REPEATS:
                raise NoteError("循环周期只能是 none、yearly 或 monthly。")
            remind_days = raw_meta.get("remind_days", 7)
            if isinstance(remind_days, bool) or not isinstance(remind_days, int) or not 0 <= remind_days <= 90:
                raise NoteError("提前提醒天数 remind_days 必须是 0～90 的整数。")
            sync_sched = bool(raw_meta.get("sync_to_schedule", True))
            out_meta = {
                "repeat": repeat,
                "remind_days": remind_days,
                "sync_to_schedule": sync_sched,
            }
            if raw_meta.get("mood"):
                out_meta["mood"] = validate_text(raw_meta["mood"], "备注心情", 120)
            return clean_sub, clean_due, out_meta

        if kind == "custom":
            out_meta = {}
            fields = normalize_custom_fields(raw_meta.get("fields") if "fields" in raw_meta else raw_meta)
            if fields:
                out_meta["fields"] = fields
            if raw_meta.get("mood"):
                out_meta["mood"] = validate_text(raw_meta["mood"], "心情", 120)
            return clean_sub[:24], clean_due, out_meta

        # note / diary
        out_meta = {}
        if raw_meta.get("mood"):
            out_meta["mood"] = validate_text(raw_meta["mood"], "心情", 120)
        return clean_sub[:24], clean_due, out_meta

    async def _write(
        self,
        event,
        *,
        kind: str = "note",
        subtype: str = "",
        book_id: int | None = None,
        book_name: str = "",
        owner_role: str = "self",
        status: str = "",
        title: str = "",
        body: str = "",
        reason: str = "",
        tags: list[str] | None = None,
        links: list[str] | None = None,
        diary_date: str = "",
        due_date: str = "",
        meta: dict[str, Any] | None = None,
        entry_id: int = 0,
        attachment_ids: list[int] | None = None,
        local_files: list[str] | None = None,
        allowed_roots: list[dict[str, Any]] | None = None,
        automatic: bool = True,
        owner_name: str = "",
    ) -> dict[str, Any]:
        scope = self.scope(event)
        channel = write_channel(event, automatic, owner_name=owner_name)
        spontaneous = channel in ("chat", "wakeup")

        kind = str(kind or "note").strip().lower()
        if kind not in KINDS:
            raise NoteError(f"类型无效，可选：{', '.join(sorted(KINDS))}。")
        owner_role = str(owner_role or "self").strip().lower()
        if owner_role not in OWNER_ROLES:
            raise NoteError("归属视角只能是 self（她的）、master（我的）或 shared（共同）。")

        resolved_book_id: int | None = None
        if book_id:
            bk = await asyncio.to_thread(self.store.get_book, scope, int(book_id))
            resolved_book_id = int(bk["id"])
            if kind == "note" and not entry_id:
                kind = "custom"
        elif book_name:
            bk = await asyncio.to_thread(self.store.find_book_by_name, scope, book_name)
            if not bk:
                raise NoteError(f"未找到名为「{book_name}」的自定义小本子，请先用 ll_book_manage 创建。")
            resolved_book_id = int(bk["id"])
            if kind == "note" and not entry_id:
                kind = "custom"
        if kind == "custom" and not resolved_book_id and not entry_id:
            raise NoteError("写入自定义小本子时请指定 book_id 或 book_name。")

        title = validate_text(title, "标题", 120)
        body = validate_text(body, "正文", 20000)
        reason = validate_text(reason, "想记住的原因", 1000)
        tags = string_list(tags, "标签", 20, 40)
        links = string_list(links, "链接", 30, 2048)
        for link in links:
            validate_url(link)
        for link in re.findall(r"https?://[^\s<>\"\u3000]+", body):
            link = link.rstrip(".,;!?)，。；！？）】")
            if link not in links and len(links) < 30 and len(link) <= 2048:
                links.append(link)

        if isinstance(entry_id, bool) or not isinstance(entry_id, int) or entry_id < 0:
            raise NoteError("记录编号必须是正整数。")

        now = self.now()
        diary_date_val = validate_day(diary_date or now.date().isoformat()) if kind == "diary" else ""
        if kind == "diary" and diary_date_val > now.date().isoformat():
            raise NoteError("不能写未来日期的日记。")

        if entry_id:
            clean_sub, clean_due, clean_meta = "", None, {}
        else:
            clean_sub, clean_due, clean_meta = self._prepare_kind_meta(
                kind=kind, subtype=subtype, due_date=due_date, meta=meta
            )

        candidates = collect_attachments(event)
        ids = [] if attachment_ids is None else attachment_ids
        if not isinstance(ids, list):
            raise NoteError("attachment_ids 必须是编号列表。")
        available = {candidate["id"]: candidate for candidate in candidates}
        if any(isinstance(i, bool) or not isinstance(i, int) or i not in available for i in ids):
            raise NoteError("附件编号无效，请先列出当前消息的附件清单。")
        ids = list(dict.fromkeys(ids))

        local_list = [] if local_files is None else local_files
        if not isinstance(local_list, list):
            raise NoteError("local_files 必须是路径列表。")
        clean_locals: list[str] = []
        for raw_p in local_list:
            if not isinstance(raw_p, str):
                raise NoteError("local_files 中的每项必须是文件路径字符串。")
            clean_p = raw_p.strip()
            if clean_p and clean_p not in clean_locals:
                clean_locals.append(clean_p)

        if len(ids) + len(clean_locals) > self.settings.max_attachments_per_write:
            raise NoteError(f"每次最多保存 {self.settings.max_attachments_per_write} 个附件。")

        has_structured_payload = bool(
            (kind == "task" and (title or clean_meta.get("checklist") or clean_meta.get("question")))
            or (kind == "anchor" and title and clean_due)
            or (kind == "custom" and (title or clean_meta.get("fields")))
        )
        if not body and not links and not ids and not clean_locals and not has_structured_payload:
            raise NoteError("至少写一点正文、标题、结构化字段、链接或选择一个附件。")

        if not title and not entry_id:
            title = (
                f"{diary_date_val} 日记"
                if kind == "diary"
                else (body.splitlines()[0][:40] if body else "收藏")
            )

        source = str(getattr(event.message_obj, "message_id", "") or "")
        token = self.store.token(
            source,
            dict(
                kind=kind,
                subtype=clean_sub,
                book_id=resolved_book_id,
                owner_role=owner_role,
                title=title,
                body=body,
                reason=reason,
                tags=tags,
                links=links,
                day=diary_date_val,
                due=clean_due,
                meta=clean_meta,
                entry_id=entry_id,
                attachments=ids,
                local_files=clean_locals,
                automatic=automatic,
            ),
        )
        saved, warnings = [], []
        async with self.lock:
            previous = await asyncio.to_thread(self.store.previous_write, scope, token)
            if previous:
                return {
                    "ok": True,
                    "id": previous,
                    "duplicate": True,
                    "attachments_saved": 0,
                    "warnings": ["该次写入已处理；状态请读取这条记录核对。"],
                }
            if ids or clean_locals:
                await asyncio.to_thread(
                    self.store.check_write, scope, kind, entry_id, now, self.settings, channel
                )
            if entry_id:
                await asyncio.to_thread(self.store.get, scope, entry_id)
            try:
                for attachment_id in ids:
                    try:
                        item = await self.files.save(available[attachment_id])
                        saved.append(item)
                    except Exception as exc:
                        detail = (
                            str(exc)
                            if isinstance(exc, NoteError)
                            else "下载或读取失败，请检查平台适配器和网络。"
                        )
                        warnings.append(f"附件 {attachment_id}：{detail}")
                for rel_or_abs in clean_locals:
                    try:
                        resolved_path = await asyncio.to_thread(
                            resolve_local_attachment_path, rel_or_abs, list(allowed_roots or ())
                        )
                        item = await self.files.save_local_file(resolved_path)
                        saved.append(item)
                    except Exception as exc:
                        detail = (
                            str(exc)
                            if isinstance(exc, NoteError)
                            else "本地工作区文件读取失败。"
                        )
                        warnings.append(f"工作区文件 {rel_or_abs}：{detail}")
                if not body and not links and not saved and not has_structured_payload:
                    raise NoteError("没有保存任何内容。" + "；".join(warnings))
                saved_id, changed = await asyncio.to_thread(
                    self.store.write,
                    scope=scope,
                    owner=str(event.get_sender_id()),
                    source=source,
                    kind=kind,
                    subtype=clean_sub,
                    book_id=resolved_book_id,
                    owner_role=owner_role,
                    status=status,
                    title=title,
                    body=body,
                    reason=reason,
                    tags=tags,
                    links=links,
                    diary_date=diary_date_val or None,
                    due_date=clean_due,
                    meta=clean_meta,
                    entry_id=entry_id,
                    attachments=saved,
                    automatic=spontaneous,
                    channel=channel,
                    token=token,
                    now=now,
                    settings=self.settings,
                )
                if not changed:
                    await asyncio.to_thread(self.files.remove, saved)
                    saved = []
                entry = await asyncio.to_thread(self.store.get, scope, saved_id)
            except BaseException:
                await asyncio.to_thread(self.files.remove, saved)
                raise

        res: dict[str, Any] = {
            "ok": True,
            "id": saved_id,
            "kind": entry["kind"],
            "subtype": entry["subtype"],
            "duplicate": not changed,
            "attachments_saved": len(saved),
            "warnings": warnings,
            "entry": entry,
        }
        if entry["kind"] == "anchor":
            rep = str(entry["meta"].get("repeat") or ("yearly" if entry["subtype"] == "anniversary" else "none"))
            res["anchor_calc"] = compute_anchor_state(str(entry.get("due_date") or ""), rep, now.date())
        return res

    # ------------------------------------------------------------------ #
    # 全能编辑（含标签增删改、状态勾选、自定义字段、覆写正文自动留痕）
    # ------------------------------------------------------------------ #

    async def update(
        self,
        scope: str,
        entry_id: int,
        *,
        title: str | None = None,
        body: str | None = None,
        reason: str | None = None,
        add_tags: list[str] | None = None,
        remove_tags: list[str] | None = None,
        set_tags: list[str] | None = None,
        links: list[str] | None = None,
        kind: str | None = None,
        subtype: str | None = None,
        book_id: int | None = None,
        book_name: str = "",
        clear_book: bool = False,
        owner_role: str | None = None,
        status: str | None = None,
        due_date: str | None = None,
        checklist: list[Any] | None = None,
        toggle_checklist_ids: list[str] | None = None,
        add_checklist_items: list[str] | None = None,
        fields: dict[str, Any] | None = None,
        meta_patch: dict[str, Any] | None = None,
        expected_updated_at: str | None = None,
        editor: str = "model",
        edit_summary: str = "",
        automatic: bool = True,
    ) -> dict[str, Any]:
        if automatic and editor == "model" and not self.settings.auto_write_enabled:
            raise NoteError("模型写入已关闭，当前仅可查阅。")

        clean_title = validate_text(title, "标题", 120, True) if title is not None else None
        clean_body = validate_text(body, "正文", 60000) if body is not None else None
        clean_reason = validate_text(reason, "原因", 1000) if reason is not None else None
        clean_add_tags = string_list(add_tags, "新增标签", 30, 40) if add_tags is not None else None
        clean_rm_tags = string_list(remove_tags, "移除标签", 30, 40) if remove_tags is not None else None
        clean_set_tags = string_list(set_tags, "标签", 50, 40) if set_tags is not None else None
        clean_links = None
        if links is not None:
            clean_links = string_list(links, "链接", 100, 2048)
            for lk in clean_links:
                validate_url(lk)

        clean_due = None
        if due_date is not None:
            clean_due = "" if due_date == "" else validate_day(due_date)

        resolved_book_id = book_id
        if book_name and resolved_book_id is None and not clear_book:
            bk = await asyncio.to_thread(self.store.find_book_by_name, scope, book_name)
            if not bk:
                raise NoteError(f"未找到名为「{book_name}」的小本子。")
            resolved_book_id = int(bk["id"])

        patch: dict[str, Any] = dict(meta_patch or {})
        if fields is not None:
            patch["fields"] = normalize_custom_fields(fields)

        if checklist is not None:
            patch["checklist"] = validate_checklist(checklist)
        elif toggle_checklist_ids or add_checklist_items:
            current = await asyncio.to_thread(self.store.get, scope, int(entry_id))
            cur_list = list((current.get("meta") or {}).get("checklist") or [])
            if toggle_checklist_ids:
                tset = {str(x).strip() for x in toggle_checklist_ids if str(x).strip()}
                for item in cur_list:
                    if item.get("id") in tset or item.get("text") in tset:
                        item["done"] = not bool(item.get("done"))
            if add_checklist_items:
                existing_ids = {item.get("id") for item in cur_list}
                idx = len(cur_list) + 1
                for raw_text in add_checklist_items:
                    txt = validate_text(raw_text, "清单子项", 200, True)
                    cid = f"c{idx}"
                    while cid in existing_ids:
                        idx += 1
                        cid = f"c{idx}"
                    existing_ids.add(cid)
                    cur_list.append({"id": cid, "text": txt, "done": False})
                    idx += 1
            patch["checklist"] = validate_checklist(cur_list)

        if "repeat" in patch and patch["repeat"] not in ANCHOR_REPEATS:
            raise NoteError("循环周期只能是 none、yearly 或 monthly。")
        if "remind_days" in patch:
            rd = patch["remind_days"]
            if isinstance(rd, bool) or not isinstance(rd, int) or not 0 <= rd <= 90:
                raise NoteError("提前提醒天数必须是 0～90 之间的整数。")

        async with self.lock:
            res = await asyncio.to_thread(
                self.store.update_entry,
                scope,
                int(entry_id),
                title=clean_title,
                body=clean_body,
                reason=clean_reason,
                add_tags=clean_add_tags,
                remove_tags=clean_rm_tags,
                set_tags=clean_set_tags,
                links=clean_links,
                kind=kind,
                subtype=subtype,
                book_id=resolved_book_id,
                clear_book=clear_book,
                owner_role=owner_role,
                status=status,
                due_date=clean_due,
                meta_patch=patch or None,
                expected_updated_at=expected_updated_at,
                editor=editor,
                edit_summary=validate_text(edit_summary, "修改说明", 200),
                now=self.now(),
                max_revisions=self.settings.max_revisions_per_entry,
                channel="web" if editor == "web" else "update",
            )
        return {"ok": True, **res}

    # ------------------------------------------------------------------ #
    # 查询与阅读
    # ------------------------------------------------------------------ #

    async def read(self, event, entry_id: int) -> dict[str, Any]:
        return await asyncio.to_thread(self.store.get, self.scope(event), int(entry_id))

    async def search(
        self,
        event,
        *,
        query: str = "",
        kind: str = "",
        subtype: str = "",
        book_id: int = 0,
        book_name: str = "",
        status: str = "",
        owner_role: str = "",
        day: str = "",
        page: int = 1,
        days_back: int = 0,
        tag: str = "",
    ) -> dict[str, Any]:
        scope = self.scope(event)
        query = validate_text(query, "关键词", 200)
        day = validate_day(day) if day else ""
        tag = validate_text(tag, "标签", 40)
        resolved_book_id = int(book_id or 0)
        if book_name and not resolved_book_id:
            bk = await asyncio.to_thread(self.store.find_book_by_name, scope, book_name)
            if not bk:
                return {"total": 0, "page": int(page), "items": []}
            resolved_book_id = int(bk["id"])
        date_from = ""
        if days_back:
            if isinstance(days_back, bool) or not isinstance(days_back, int) or not 1 <= days_back <= 365:
                raise NoteError("days_back 必须是 1～365 之间的整数。")
            date_from = (self.now() - timedelta(days=days_back - 1)).date().isoformat()
        return await asyncio.to_thread(
            self.store.search,
            scope,
            query,
            kind,
            day,
            int(page),
            12,
            date_from=date_from,
            tag=tag,
            subtype=subtype,
            book_id=resolved_book_id,
            status=status,
            owner_role=owner_role,
            today=self.now().date(),
        )

    # ------------------------------------------------------------------ #
    # 独立附件管理（工作区补挂 / 网页手动上传与删除）
    # ------------------------------------------------------------------ #

    async def attach_files(
        self,
        event,
        entry_id: int,
        *,
        local_files: list[str] | None = None,
        attachment_ids: list[int] | None = None,
        allowed_roots: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        scope = self.scope(event)
        ids = [] if attachment_ids is None else attachment_ids
        if not isinstance(ids, list):
            raise NoteError("attachment_ids 必须是编号列表。")
        candidates = collect_attachments(event) if ids else []
        available = {c["id"]: c for c in candidates}
        if any(isinstance(i, bool) or not isinstance(i, int) or i not in available for i in ids):
            raise NoteError("消息附件编号无效。")
        ids = list(dict.fromkeys(ids))

        clean_locals: list[str] = []
        for raw_p in local_files or ():
            if not isinstance(raw_p, str):
                raise NoteError("local_files 中的路径必须是字符串。")
            p = raw_p.strip()
            if p and p not in clean_locals:
                clean_locals.append(p)

        if not ids and not clean_locals:
            raise NoteError("请至少提供一个工作区文件路径（local_files）或消息附件编号（attachment_ids）。")
        if len(ids) + len(clean_locals) > self.settings.max_attachments_per_write:
            raise NoteError(f"单次最多附带 {self.settings.max_attachments_per_write} 个附件。")

        now = self.now()
        saved, warnings = [], []
        async with self.lock:
            await asyncio.to_thread(self.store.get, scope, int(entry_id))
            try:
                for aid in ids:
                    try:
                        saved.append(await self.files.save(available[aid]))
                    except Exception as exc:
                        detail = str(exc) if isinstance(exc, NoteError) else "读取消息附件失败。"
                        warnings.append(f"附件 {aid}：{detail}")
                for raw_p in clean_locals:
                    try:
                        resolved_path = await asyncio.to_thread(
                            resolve_local_attachment_path, raw_p, list(allowed_roots or ())
                        )
                        saved.append(await self.files.save_local_file(resolved_path))
                    except Exception as exc:
                        detail = str(exc) if isinstance(exc, NoteError) else "读取工作区文件失败。"
                        warnings.append(f"工作区文件 {raw_p}：{detail}")
                if not saved:
                    raise NoteError("没有成功保存任何附件。" + "；".join(warnings))
                inserted = await asyncio.to_thread(
                    self.store.add_attachments,
                    scope,
                    int(entry_id),
                    saved,
                    now=now,
                    channel="attach",
                )
            except BaseException:
                await asyncio.to_thread(self.files.remove, saved)
                raise

        return {
            "ok": True,
            "entry_id": int(entry_id),
            "attachments_saved": len(inserted),
            "attachments": [
                {k: item[k] for k in ("id", "kind", "name", "size")} for item in inserted
            ],
            "warnings": warnings,
        }

    async def upload_web_attachment(
        self,
        scope: str,
        entry_id: int,
        *,
        filename: str,
        raw_bytes: bytes,
    ) -> dict[str, Any]:
        now = self.now()
        saved: list[dict[str, Any]] = []
        async with self.lock:
            await asyncio.to_thread(self.store.get, scope, int(entry_id))
            try:
                item = await self.files.save_bytes(raw_bytes, filename)
                saved.append(item)
                inserted = await asyncio.to_thread(
                    self.store.add_attachments,
                    scope,
                    int(entry_id),
                    saved,
                    now=now,
                    channel="web",
                )
            except BaseException:
                await asyncio.to_thread(self.files.remove, saved)
                raise
        att = inserted[0]
        return {k: att[k] for k in ("id", "kind", "name", "size")}

    async def delete_web_attachment(self, scope: str, entry_id: int, attachment_id: int) -> dict[str, Any]:
        now = self.now()
        async with self.lock:
            deleted = await asyncio.to_thread(
                self.store.delete_attachment, scope, int(entry_id), int(attachment_id), now=now
            )
            await asyncio.to_thread(self.files.remove, [deleted])
        return {"deleted": True, "id": int(attachment_id)}

    async def format_data(self, *, mode: str, scope: str = "") -> dict[str, Any]:
        """执行数据格式化（scope: 清空当前会话公开数据；all: 彻底清空整个生活宝石匣，不留备份）。"""
        clean_mode = str(mode or "").strip().lower()
        if clean_mode not in ("scope", "all"):
            raise NoteError("格式化模式无效，只能是 scope 或 all。")
        async with self.lock:
            if clean_mode == "scope":
                clean_scope = validate_text(scope, "会话", 512, required=True)
                res = await asyncio.to_thread(self.store.format_scope, clean_scope)
                stored_names = res.pop("stored_names", [])
                if stored_names:
                    await asyncio.to_thread(
                        self.files.remove, [{"stored_name": name} for name in stored_names]
                    )
                res["files_removed"] = len(stored_names)
                return res
            res = await asyncio.to_thread(self.store.format_all)
            res["files_removed"] = await asyncio.to_thread(self.files.remove_all)
            return res

    # ------------------------------------------------------------------ #
    # 独立相册与子相册（仅存专门归入相册的图片）
    # ------------------------------------------------------------------ #

    async def list_albums(self, scope: str) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self.store.list_albums, scope)

    async def create_album(
        self,
        scope: str,
        *,
        name: str,
        icon: str = "🖼️",
        description: str = "",
    ) -> tuple[dict[str, Any], bool]:
        clean_name = validate_text(name, "子相册名称", 40, True)
        clean_icon = validate_text(icon or "🖼️", "图标", 8) or "🖼️"
        clean_desc = validate_text(description, "子相册说明", 200)
        async with self.lock:
            return await asyncio.to_thread(
                self.store.create_album,
                scope,
                name=clean_name,
                icon=clean_icon,
                description=clean_desc,
                now=self.now(),
            )

    async def update_album(
        self,
        scope: str,
        album_id: int,
        *,
        name: str | None = None,
        icon: str | None = None,
        description: str | None = None,
    ) -> dict[str, Any]:
        clean_name = validate_text(name, "子相册名称", 40, True) if name is not None else None
        clean_icon = validate_text(icon, "图标", 8) if icon is not None else None
        clean_desc = validate_text(description, "子相册说明", 200) if description is not None else None
        async with self.lock:
            return await asyncio.to_thread(
                self.store.update_album,
                scope,
                int(album_id),
                name=clean_name,
                icon=clean_icon,
                description=clean_desc,
                now=self.now(),
            )

    async def delete_album(self, scope: str, album_id: int) -> dict[str, Any]:
        async with self.lock:
            return await asyncio.to_thread(self.store.delete_album, scope, int(album_id))

    async def save_album_photos_from_event(
        self,
        event,
        *,
        album_name: str = "",
        album_id: int | None = None,
        title: str = "",
        caption: str = "",
        tags: list[str] | None = None,
        owner_role: str = "self",
        taken_date: str = "",
        attachment_ids: list[int] | None = None,
        local_files: list[str] | None = None,
        allowed_roots: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        scope = self.scope(event)
        clean_role = str(owner_role or "self").strip().lower()
        if clean_role not in OWNER_ROLES:
            raise NoteError("归属视角只能是 self、master 或 shared。")
        clean_title = validate_text(title, "标题", 120)
        clean_caption = validate_text(caption, "配文说明", 2000)
        clean_tags = string_list(tags, "标签", 20, 40)
        clean_date = validate_day(taken_date) if taken_date else self.now().date().isoformat()

        ids = [] if attachment_ids is None else attachment_ids
        if not isinstance(ids, list):
            raise NoteError("attachment_ids 必须是编号列表。")
        candidates = collect_attachments(event) if ids else []
        available = {c["id"]: c for c in candidates}
        if any(isinstance(i, bool) or not isinstance(i, int) or i not in available for i in ids):
            raise NoteError("消息图片编号无效，请先用 ll_note_attachment(action='list') 查看当前消息附件。")
        ids = list(dict.fromkeys(ids))

        clean_locals: list[str] = []
        for raw_p in local_files or ():
            if not isinstance(raw_p, str):
                raise NoteError("local_files 中的每项必须是路径字符串。")
            p = raw_p.strip()
            if p and p not in clean_locals:
                clean_locals.append(p)

        if not ids and not clean_locals:
            raise NoteError("存相册时请至少提供本轮消息图片编号（attachment_ids）或工作区图片路径（local_files）。")
        if len(ids) + len(clean_locals) > self.settings.max_attachments_per_write:
            raise NoteError(f"单次最多存入 {self.settings.max_attachments_per_write} 张照片。")

        now = self.now()
        saved_files: list[dict[str, Any]] = []
        saved_photos: list[dict[str, Any]] = []
        warnings: list[str] = []
        target_album: dict[str, Any] | None = None

        async with self.lock:
            resolved_album_id: int | None = None
            if album_id:
                target_album = await asyncio.to_thread(self.store.get_album, scope, int(album_id))
                resolved_album_id = int(target_album["id"])
            elif str(album_name or "").strip():
                clean_aname = validate_text(album_name, "子相册名称", 40, True)
                target_album, _ = await asyncio.to_thread(
                    self.store.create_album, scope, name=clean_aname, now=now
                )
                resolved_album_id = int(target_album["id"])

            try:
                for aid in ids:
                    try:
                        item = await self.files.save(available[aid])
                        if item["kind"] != "image":
                            await asyncio.to_thread(self.files.remove, [item])
                            warnings.append(f"附件 {aid} 不是图片文件，已跳过。")
                            continue
                        saved_files.append(item)
                    except Exception as exc:
                        detail = str(exc) if isinstance(exc, NoteError) else "读取消息图片失败。"
                        warnings.append(f"附件 {aid}：{detail}")
                for raw_p in clean_locals:
                    try:
                        resolved_path = await asyncio.to_thread(
                            resolve_local_attachment_path, raw_p, list(allowed_roots or ())
                        )
                        item = await self.files.save_local_file(resolved_path)
                        if item["kind"] != "image":
                            await asyncio.to_thread(self.files.remove, [item])
                            warnings.append(f"工作区文件 {raw_p} 不是图片（支持 PNG/JPG/GIF/WEBP/BMP），已跳过。")
                            continue
                        saved_files.append(item)
                    except Exception as exc:
                        detail = str(exc) if isinstance(exc, NoteError) else "读取工作区图片失败。"
                        warnings.append(f"工作区文件 {raw_p}：{detail}")

                if not saved_files:
                    raise NoteError("没有成功存入任何图片。" + "；".join(warnings))

                owner_id = str(event.get_sender_id() or "")
                ch = "workspace" if clean_locals and not ids else "chat"
                for idx, item in enumerate(saved_files):
                    per_title = clean_title if (clean_title and len(saved_files) == 1) else (
                        f"{clean_title} ({idx + 1})" if clean_title else ""
                    )
                    photo = await asyncio.to_thread(
                        self.store.add_album_photo,
                        scope,
                        album_id=resolved_album_id,
                        owner=owner_id,
                        owner_role=clean_role,
                        title=per_title,
                        caption=clean_caption,
                        tags=clean_tags,
                        taken_date=clean_date,
                        item=item,
                        channel=ch,
                        now=now,
                    )
                    saved_photos.append(photo)
            except BaseException:
                # 清理已落盘但未入库的文件
                stored_in_db = {p["stored_name"] for p in saved_photos}
                leftover = [f for f in saved_files if f["stored_name"] not in stored_in_db]
                if leftover:
                    await asyncio.to_thread(self.files.remove, leftover)
                raise

        return {
            "ok": True,
            "album": (
                {"id": target_album["id"], "name": target_album["name"], "icon": target_album["icon"]}
                if target_album
                else None
            ),
            "photos_saved": len(saved_photos),
            "photos": [
                {k: p[k] for k in ("id", "title", "album_id", "album_name", "name", "size", "taken_date")}
                for p in saved_photos
            ],
            "warnings": warnings,
        }

    async def upload_web_album_photo(
        self,
        scope: str,
        *,
        filename: str,
        raw_bytes: bytes,
        album_id: int | None = None,
        title: str = "",
        caption: str = "",
        tags: list[str] | None = None,
        owner_role: str = "master",
        taken_date: str = "",
    ) -> dict[str, Any]:
        clean_role = str(owner_role or "master").strip().lower()
        if clean_role not in OWNER_ROLES:
            raise NoteError("归属视角无效。")
        clean_title = validate_text(title, "标题", 120)
        clean_caption = validate_text(caption, "配文说明", 2000)
        clean_tags = string_list(tags, "标签", 20, 40)
        clean_date = validate_day(taken_date) if taken_date else self.now().date().isoformat()
        now = self.now()
        saved: list[dict[str, Any]] = []
        async with self.lock:
            if album_id:
                await asyncio.to_thread(self.store.get_album, scope, int(album_id))
            try:
                item = await self.files.save_bytes(raw_bytes, filename)
                saved.append(item)
                if item["kind"] != "image":
                    raise NoteError("相册仅支持上传图片文件（PNG / JPG / GIF / WEBP / BMP）。")
                photo = await asyncio.to_thread(
                    self.store.add_album_photo,
                    scope,
                    album_id=int(album_id) if album_id else None,
                    owner="web_admin",
                    owner_role=clean_role,
                    title=clean_title,
                    caption=clean_caption,
                    tags=clean_tags,
                    taken_date=clean_date,
                    item=item,
                    channel="web",
                    now=now,
                )
            except BaseException:
                await asyncio.to_thread(self.files.remove, saved)
                raise
        return photo

    async def list_album_photos(
        self,
        scope: str,
        *,
        album_id: int | None = None,
        uncategorized: bool = False,
        query: str = "",
        tag: str = "",
        owner_role: str = "",
        page: int = 1,
        limit: int = 36,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            self.store.list_album_photos,
            scope,
            album_id=album_id,
            uncategorized=uncategorized,
            query=validate_text(query, "关键词", 200),
            tag=validate_text(tag, "标签", 40),
            owner_role=owner_role,
            page=page,
            limit=limit,
        )

    async def get_album_photo(self, scope: str, photo_id: int) -> dict[str, Any]:
        return await asyncio.to_thread(self.store.get_album_photo, scope, int(photo_id))

    async def update_album_photo(
        self,
        scope: str,
        photo_id: int,
        *,
        album_id: Any = _UNSET,
        title: str | None = None,
        caption: str | None = None,
        tags: list[str] | None = None,
        owner_role: str | None = None,
        taken_date: str | None = None,
    ) -> dict[str, Any]:
        clean_title = validate_text(title, "标题", 120) if title is not None else None
        clean_caption = validate_text(caption, "配文说明", 2000) if caption is not None else None
        clean_tags = string_list(tags, "标签", 20, 40) if tags is not None else None
        clean_date = validate_day(taken_date) if taken_date else ("" if taken_date == "" else None)
        if owner_role is not None and owner_role not in OWNER_ROLES:
            raise NoteError("归属视角无效。")
        async with self.lock:
            return await asyncio.to_thread(
                self.store.update_album_photo,
                scope,
                int(photo_id),
                album_id=album_id,
                title=clean_title,
                caption=clean_caption,
                tags=clean_tags,
                owner_role=owner_role,
                taken_date=clean_date,
                now=self.now(),
            )

    async def delete_album_photo(self, scope: str, photo_id: int) -> dict[str, Any]:
        async with self.lock:
            deleted = await asyncio.to_thread(self.store.delete_album_photo, scope, int(photo_id))
            await asyncio.to_thread(self.files.remove, [deleted])
        return {"deleted": True, "id": int(photo_id)}

    # ------------------------------------------------------------------ #
    # 带锁暗格
    # ------------------------------------------------------------------ #

    @staticmethod
    def locked_scope_for_bot(bot_id: str) -> str:
        clean = str(bot_id or "").strip() or "self"
        return f"{clean}:self:locked"

    @classmethod
    def locked_scope(cls, event, fallback_bot_id: str = "") -> str:
        origin = str(event.unified_msg_origin or "")
        bot_id = str(event.get_self_id() or "").strip()
        wake = wake_control(event, origin)
        if wake is not None:
            observed = str(wake.state.get("bot_id") or "").strip()
            if observed.isascii() and observed.isdecimal():
                bot_id = observed
        if not (bot_id.isascii() and bot_id.isdecimal()) and fallback_bot_id:
            bot_id = str(fallback_bot_id).strip()
        return cls.locked_scope_for_bot(bot_id)

    async def write_locked(
        self,
        event,
        *,
        kind: str = "note",
        subtype: str = "",
        title: str = "",
        body: str = "",
        mood: str = "",
        tags: list[str] | None = None,
        due_date: str = "",
        fallback_bot_id: str = "",
    ) -> dict[str, Any]:
        lscope = self.locked_scope(event, fallback_bot_id=fallback_bot_id)
        title = validate_text(title, "标题", 120)
        body = validate_text(body, "正文", 20000, required=True)
        mood = validate_text(mood, "心情", 300)
        tags = string_list(tags, "标签", 20, 40)
        clean_due = validate_day(due_date) if due_date else None
        if not title:
            title = body.splitlines()[0][:36]
        now = self.now()
        source = str(getattr(event.message_obj, "message_id", "") or "")
        token = self.store.token(
            source,
            dict(locked=True, kind=kind, title=title, body=body, mood=mood, tags=tags, due=clean_due),
        )
        async with self.lock:
            entry_id, changed = await asyncio.to_thread(
                self.store.write_locked,
                locked_scope=lscope,
                owner=str(event.get_self_id() or "self"),
                source=source,
                kind=kind,
                subtype=subtype,
                title=title,
                body=body,
                mood=mood,
                tags=tags,
                due_date=clean_due,
                token=token,
                now=now,
                settings=self.settings,
                channel="secret",
            )
        return {"ok": True, "id": entry_id, "locked": True, "duplicate": not changed}

    async def update_locked(
        self,
        event,
        entry_id: int,
        *,
        title: str | None = None,
        body: str | None = None,
        append_body: str = "",
        mood: str | None = None,
        add_tags: list[str] | None = None,
        remove_tags: list[str] | None = None,
        set_tags: list[str] | None = None,
        status: str | None = None,
        due_date: str | None = None,
        edit_summary: str = "",
        fallback_bot_id: str = "",
    ) -> dict[str, Any]:
        if not getattr(self.settings, "locked_notebook_enabled", True):
            raise NoteError("带锁暗格功能当前未启用。")
        if not self.settings.auto_write_enabled:
            raise NoteError("模型写入已关闭。")
        lscope = self.locked_scope(event, fallback_bot_id=fallback_bot_id)
        clean_title = validate_text(title, "标题", 120, True) if title is not None else None
        clean_body = validate_text(body, "正文", 60000) if body is not None else None
        clean_append = validate_text(append_body, "追加内容", 20000)
        clean_mood = validate_text(mood, "心情", 300) if mood is not None else None
        clean_add = string_list(add_tags, "新增标签", 30, 40) if add_tags is not None else None
        clean_rm = string_list(remove_tags, "移除标签", 30, 40) if remove_tags is not None else None
        clean_set = string_list(set_tags, "标签", 50, 40) if set_tags is not None else None
        clean_due = ("" if due_date == "" else validate_day(due_date)) if due_date is not None else None
        async with self.lock:
            res = await asyncio.to_thread(
                self.store.update_locked,
                lscope,
                int(entry_id),
                title=clean_title,
                body=clean_body,
                append_body=clean_append,
                mood=clean_mood,
                add_tags=clean_add,
                remove_tags=clean_rm,
                set_tags=clean_set,
                status=status,
                due_date=clean_due,
                edit_summary=validate_text(edit_summary, "修改说明", 200),
                now=self.now(),
                max_revisions=self.settings.max_revisions_per_entry,
            )
        return {"ok": True, "locked": True, **res}

    async def search_locked(self, event, *, query: str = "", page: int = 1, fallback_bot_id: str = "") -> dict[str, Any]:
        if not getattr(self.settings, "locked_notebook_enabled", True):
            raise NoteError("带锁暗格功能当前未启用。")
        lscope = self.locked_scope(event, fallback_bot_id=fallback_bot_id)
        query = validate_text(query, "关键词", 200)
        return await asyncio.to_thread(self.store.search_locked, lscope, query, int(page))

    async def read_locked(self, event, entry_id: int, *, fallback_bot_id: str = "") -> dict[str, Any]:
        if not getattr(self.settings, "locked_notebook_enabled", True):
            raise NoteError("带锁暗格功能当前未启用。")
        lscope = self.locked_scope(event, fallback_bot_id=fallback_bot_id)
        return await asyncio.to_thread(self.store.get_locked, lscope, int(entry_id))

    async def unlock_locked(self, event, entry_id: int, *, reason: str = "", fallback_bot_id: str = "") -> dict[str, Any]:
        if not getattr(self.settings, "locked_notebook_enabled", True):
            raise NoteError("带锁暗格功能当前未启用。")
        lscope = self.locked_scope(event, fallback_bot_id=fallback_bot_id)
        clean_reason = validate_text(reason, "分享附言", 400)
        async with self.lock:
            res = await asyncio.to_thread(
                self.store.unlock_locked_entry,
                locked_scope=lscope,
                entry_id=int(entry_id),
                now=self.now(),
                reason=clean_reason,
            )
        return {"ok": True, "unlocked": True, **res}

    # ------------------------------------------------------------------ #
    # 删除 / 恢复
    # ------------------------------------------------------------------ #

    async def delete(self, event, entry_id: int) -> None:
        async with self.lock:
            await asyncio.to_thread(
                self.store.delete,
                self.scope(event),
                int(entry_id),
                str(event.get_sender_id()),
                event.is_admin(),
                self.now(),
            )

    async def restore(self, event, entry_id: int) -> None:
        async with self.lock:
            await asyncio.to_thread(
                self.store.restore,
                self.scope(event),
                int(entry_id),
                str(event.get_sender_id()),
                event.is_admin(),
            )
