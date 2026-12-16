"""生活宝石匣 WebUI 后端 API（全能新建/编辑/勾选/自定义本子/修订留痕回滚与删除/带锁暗格）。"""
from __future__ import annotations

import asyncio
import base64
from typing import Any, Callable

from astrbot.api import logger
from astrbot.api.web import request

from .attachments import image_suffix, make_image_thumbnail, mime_for_image_header
from .config import (
    ANCHOR_REPEATS,
    ANCHOR_SUBTYPES,
    BOOK_TEMPLATES,
    DEFAULT_TEMPLATE_SCHEMAS,
    KINDS,
    OWNER_ROLES,
    PLUGIN_NAME,
    STATUSES,
    TASK_SUBTYPES,
    NoteError,
)
from .main import positive_int
from .service import (
    normalize_custom_fields,
    string_list,
    validate_checklist,
    validate_day,
    validate_fields_schema,
    validate_text,
)
from .storage import _UNSET, compute_anchor_state


class NotesPage:
    def __init__(
        self,
        context,
        notebook,
        name_resolver: Callable[[], tuple[str, str]] | None = None,
        on_mutated: Callable[[], None] | None = None,
        mesh_connected_resolver: Callable[[], bool] | None = None,
    ):
        self.context = context
        self.notebook = notebook
        self.name_resolver = name_resolver
        self.on_mutated = on_mutated
        self.mesh_connected_resolver = mesh_connected_resolver
        self.handlers = []

    def _names(self) -> tuple[str, str]:
        if callable(self.name_resolver):
            try:
                return self.name_resolver()
            except Exception:
                pass
        return "", "生活宝石匣"

    def _mesh_connected(self) -> bool:
        if callable(self.mesh_connected_resolver):
            try:
                return bool(self.mesh_connected_resolver())
            except Exception:
                pass
        return False

    def _notify_mutated(self) -> None:
        if callable(self.on_mutated):
            try:
                self.on_mutated()
            except Exception:
                pass

    def register(self) -> None:
        routes = (
            ("scopes", self.scopes, "GET"),
            ("overview", self.overview, "POST"),
            ("search", self.search, "POST"),
            ("read", self.read, "POST"),
            ("create", self.create, "POST"),
            ("edit", self.edit, "POST"),
            ("toggle_task", self.toggle_task, "POST"),
            ("trash", self.trash, "POST"),
            ("attachment", self.attachment, "POST"),
            ("attachment_upload", self.attachment_upload, "POST"),
            ("attachment_delete", self.attachment_delete, "POST"),
            ("calendar", self.calendar, "POST"),
            ("policy", self.policy, "POST"),
            ("format", self.format_data, "POST"),
            ("revisions", self.revisions, "POST"),
            ("revision_restore", self.revision_restore, "POST"),
            ("revision_delete", self.revision_delete, "POST"),
            ("revision_clear", self.revision_clear, "POST"),
            ("books_list", self.books_list, "POST"),
            ("book_create", self.book_create, "POST"),
            ("book_update", self.book_update, "POST"),
            ("book_summary", self.book_summary, "POST"),
            ("albums_list", self.albums_list, "POST"),
            ("album_create", self.album_create, "POST"),
            ("album_update", self.album_update, "POST"),
            ("album_delete", self.album_delete, "POST"),
            ("album_photos", self.album_photos, "POST"),
            ("album_photo_upload", self.album_photo_upload, "POST"),
            ("album_photo_update", self.album_photo_update, "POST"),
            ("album_photo_delete", self.album_photo_delete, "POST"),
            ("album_photo_data", self.album_photo_data, "POST"),
            ("locked_summary", self.locked_summary, "GET"),
            ("locked_unlocked_list", self.locked_unlocked_list, "POST"),
            ("locked_unlocked_read", self.locked_unlocked_read, "POST"),
        )
        for path, handler, method in routes:
            self.context.register_web_api(f"/{PLUGIN_NAME}/page/{path}", handler, [method], "生活宝石匣")
            self.handlers.append(handler)

    def unregister(self) -> None:
        routes = getattr(self.context, "registered_web_apis", None)
        if isinstance(routes, list):
            routes[:] = [route for route in routes if route[1] not in self.handlers]
        self.handlers.clear()

    async def run(self, operation):
        try:
            return {"status": "ok", "data": await operation()}
        except NoteError as exc:
            return {"status": "error", "message": str(exc)}
        except Exception as exc:
            logger.error("生活宝石匣后台操作失败：%s", type(exc).__name__)
            return {"status": "error", "message": "操作失败，请查看插件日志。"}

    async def filters(self) -> tuple[dict[str, Any], str, bool]:
        try:
            data = await request.json()
        except (TypeError, ValueError) as exc:
            raise NoteError("请求格式有误。") from exc
        if not isinstance(data, dict):
            raise NoteError("请求格式有误。")
        scope = validate_text(data.get("scope"), "会话", 512, required=True)
        deleted = data.get("deleted", False)
        if type(deleted) is not bool:
            raise NoteError("回收站状态有误。")
        return data, scope, deleted

    # ------------------------------------------------------------------ #
    # 基础与总览
    # ------------------------------------------------------------------ #

    async def scopes(self):
        return await self.run(lambda: asyncio.to_thread(self.notebook.store.scopes))

    async def overview(self):
        async def operation():
            _, scope, _ = await self.filters()
            return await asyncio.to_thread(
                self.notebook.store.overview, scope, today=self.notebook.now().date()
            )

        return await self.run(operation)

    async def search(self):
        async def operation():
            data, scope, deleted = await self.filters()
            query = validate_text(data.get("query", ""), "关键词", 200)
            kind = validate_text(data.get("kind", ""), "类型", 16)
            subtype = validate_text(data.get("subtype", ""), "子类型", 24)
            status = validate_text(data.get("status", ""), "状态", 16)
            owner_role = validate_text(data.get("owner_role", ""), "归属", 16)
            tag = validate_text(data.get("tag", ""), "标签", 40)
            book_id = positive_int(data["book_id"], "本子编号") if data.get("book_id") else 0
            day = validate_day(data["day"]) if data.get("day") else ""
            page = positive_int(data.get("page", 1), "页码")
            return await asyncio.to_thread(
                self.notebook.store.search,
                scope,
                query,
                kind,
                day,
                page,
                20,
                deleted=deleted,
                tag=tag,
                subtype=subtype,
                book_id=book_id,
                status=status,
                owner_role=owner_role,
                today=self.notebook.now().date(),
            )

        return await self.run(operation)

    async def read(self):
        async def operation():
            data, scope, deleted = await self.filters()
            entry = await asyncio.to_thread(
                self.notebook.store.get, scope, positive_int(data.get("id")), deleted=deleted
            )
            out = {
                **{
                    key: entry[key]
                    for key in (
                        "id",
                        "kind",
                        "subtype",
                        "book_id",
                        "owner_role",
                        "status",
                        "title",
                        "body",
                        "reason",
                        "tags",
                        "links",
                        "meta",
                        "diary_date",
                        "due_date",
                        "created_at",
                        "updated_at",
                        "deleted_at",
                        "sources",
                        "revision_count",
                    )
                },
                "book": entry.get("book"),
                "attachments": [
                    {key: item[key] for key in ("id", "kind", "name", "size")}
                    for item in entry["attachments"]
                ],
            }
            if entry["kind"] == "anchor":
                rep = str((entry.get("meta") or {}).get("repeat") or ("yearly" if entry["subtype"] == "anniversary" else "none"))
                out["anchor_calc"] = compute_anchor_state(
                    str(entry.get("due_date") or ""), rep, self.notebook.now().date()
                )
            return out

        return await self.run(operation)

    # ------------------------------------------------------------------ #
    # 网页端直接新建 / 全能编辑 / 快捷打勾 / 回收站
    # ------------------------------------------------------------------ #

    async def create(self):
        async def operation():
            data, scope, _ = await self.filters()
            kind = validate_text(data.get("kind") or "note", "类型", 16).lower()
            if kind not in KINDS:
                raise NoteError("记录类型无效。")
            subtype = validate_text(data.get("subtype") or "", "子类型", 24).lower()
            owner_role = validate_text(data.get("owner_role") or "master", "归属", 16).lower()
            if owner_role not in OWNER_ROLES:
                raise NoteError("归属视角无效。")
            title = validate_text(data.get("title") or "", "标题", 120)
            body = validate_text(data.get("body") or "", "正文", 20000)
            reason = validate_text(data.get("reason") or "", "备注原因", 1000)
            tags = string_list(data.get("tags"), "标签", 30, 40)
            links = string_list(data.get("links"), "链接", 50, 2048)
            book_id = positive_int(data["book_id"], "本子编号") if data.get("book_id") else None
            if book_id and kind == "note":
                kind = "custom"
            if kind == "custom" and not book_id:
                raise NoteError("请选择一个自定义本子。")

            now = self.notebook.now()
            diary_date = validate_day(data.get("diary_date") or now.date().isoformat()) if kind == "diary" else None
            due_date = validate_day(data["due_date"]) if data.get("due_date") else None
            raw_meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
            meta: dict[str, Any] = {}

            if kind == "task":
                subtype = subtype or "todo"
                if subtype not in TASK_SUBTYPES:
                    raise NoteError("清单子类型无效。")
                if "checklist" in raw_meta:
                    meta["checklist"] = validate_checklist(raw_meta["checklist"])
                if raw_meta.get("target"):
                    meta["target"] = validate_text(raw_meta["target"], "对象", 40)
                if raw_meta.get("question"):
                    meta["question"] = validate_text(raw_meta["question"], "想问的话", 400)
                if raw_meta.get("priority") in ("low", "normal", "high"):
                    meta["priority"] = raw_meta["priority"]
            elif kind == "anchor":
                subtype = subtype or "anniversary"
                if subtype not in ANCHOR_SUBTYPES:
                    raise NoteError("纪念日子类型无效。")
                if not due_date:
                    raise NoteError("请填写纪念日或目标日期。")
                rep = str(raw_meta.get("repeat") or ("yearly" if subtype == "anniversary" else "none"))
                if rep not in ANCHOR_REPEATS:
                    raise NoteError("循环方式无效。")
                rd = int(raw_meta.get("remind_days", 7))
                meta = {
                    "repeat": rep,
                    "remind_days": max(0, min(90, rd)),
                    "sync_to_schedule": bool(raw_meta.get("sync_to_schedule", True)),
                }
            elif kind == "custom":
                fields = normalize_custom_fields(raw_meta.get("fields") if "fields" in raw_meta else raw_meta)
                if fields:
                    meta["fields"] = fields

            if not title:
                title = f"{diary_date} 日记" if kind == "diary" else (body.splitlines()[0][:40] if body else "新记录")
            if not body and not title and not meta:
                raise NoteError("请填写标题或正文。")

            async with self.notebook.lock:
                entry_id, _ = await asyncio.to_thread(
                    self.notebook.store.write,
                    scope=scope,
                    owner="web_admin",
                    source="",
                    kind=kind,
                    subtype=subtype,
                    book_id=book_id,
                    owner_role=owner_role,
                    status="open" if kind == "task" else "active",
                    title=title,
                    body=body,
                    reason=reason,
                    tags=tags,
                    links=links,
                    diary_date=diary_date,
                    due_date=due_date,
                    meta=meta,
                    automatic=False,
                    channel="web",
                    token=None,
                    now=now,
                    settings=self.notebook.settings,
                )
            if kind in ("task", "anchor"):
                await asyncio.to_thread(self._notify_mutated)
            return {"id": entry_id}

        return await self.run(operation)

    async def edit(self):
        async def operation():
            data, scope, deleted = await self.filters()
            if deleted:
                raise NoteError("请恢复后再编辑。")
            entry_id = positive_int(data.get("id"))
            expected = validate_text(data.get("updated_at") or "", "编辑版本", 64) or None
            title = validate_text(data["title"], "标题", 120, required=True) if "title" in data else None
            body = validate_text(data["body"], "正文", 60000) if "body" in data else None
            reason = validate_text(data["reason"], "备注原因", 1000) if "reason" in data else None
            tags = string_list(data["tags"], "标签", 50, 40) if "tags" in data else None
            status = validate_text(data["status"], "状态", 16) if "status" in data else None
            owner_role = validate_text(data["owner_role"], "归属", 16) if "owner_role" in data else None
            subtype = validate_text(data["subtype"], "子类型", 24) if "subtype" in data else None
            due_date = data["due_date"] if "due_date" in data else None
            book_id = positive_int(data["book_id"], "本子编号") if data.get("book_id") else None
            clear_book = bool(data.get("clear_book", False))
            meta_patch = data.get("meta") if isinstance(data.get("meta"), dict) else None
            checklist = None
            fields = None
            if isinstance(meta_patch, dict):
                meta_patch = dict(meta_patch)
                if "checklist" in meta_patch:
                    checklist = meta_patch.pop("checklist")
                if "fields" in meta_patch:
                    fields = meta_patch.pop("fields")

            res = await self.notebook.update(
                scope,
                entry_id,
                title=title,
                body=body,
                reason=reason,
                set_tags=tags,
                subtype=subtype,
                book_id=book_id,
                clear_book=clear_book,
                owner_role=owner_role,
                status=status,
                due_date=due_date,
                checklist=checklist,
                fields=fields,
                meta_patch=meta_patch,
                expected_updated_at=expected,
                editor="web",
                edit_summary=validate_text(data.get("edit_summary") or "网页端编辑", "修改说明", 200),
                automatic=False,
            )
            if res.get("changed"):
                await asyncio.to_thread(self._notify_mutated)
            return {"id": entry_id, "changed": res.get("changed", False), "revision_id": res.get("revision_id", 0)}

        return await self.run(operation)

    async def toggle_task(self):
        """快捷切换待办/心愿/待问状态，或切换单条清单子项的勾选状态。"""
        async def operation():
            data, scope, _ = await self.filters()
            entry_id = positive_int(data.get("id"))
            checklist_id = validate_text(data.get("checklist_id") or "", "子项编号", 40)
            if checklist_id:
                res = await self.notebook.update(
                    scope,
                    entry_id,
                    toggle_checklist_ids=[checklist_id],
                    editor="web",
                    edit_summary="勾选清单子项",
                    automatic=False,
                )
            else:
                current = await asyncio.to_thread(self.notebook.store.get, scope, entry_id)
                target_status = validate_text(data.get("status") or "", "状态", 16)
                if not target_status:
                    target_status = "open" if current["status"] == "done" else "done"
                if target_status not in STATUSES:
                    raise NoteError("状态无效。")
                res = await self.notebook.update(
                    scope,
                    entry_id,
                    status=target_status,
                    editor="web",
                    edit_summary=f"状态切换为 {target_status}",
                    automatic=False,
                )
            await asyncio.to_thread(self._notify_mutated)
            return {"id": entry_id, "entry": res["entry"]}

        return await self.run(operation)

    async def trash(self):
        async def operation():
            data, scope, deleted = await self.filters()
            entry_id = positive_int(data.get("id"))
            async with self.notebook.lock:
                if deleted:
                    await asyncio.to_thread(self.notebook.store.restore, scope, entry_id, "", True)
                else:
                    await asyncio.to_thread(
                        self.notebook.store.delete, scope, entry_id, "", True, self.notebook.now()
                    )
            await asyncio.to_thread(self._notify_mutated)
            return {"id": entry_id}

        return await self.run(operation)

    # ------------------------------------------------------------------ #
    # 修订留痕：查看 / 回滚 / 单条手动删除 / 清空全部留痕
    # ------------------------------------------------------------------ #

    async def revisions(self):
        async def operation():
            data, scope, _ = await self.filters()
            entry_id = positive_int(data.get("id"))
            items = await asyncio.to_thread(self.notebook.store.list_revisions, scope, entry_id)
            return {"entry_id": entry_id, "items": items}

        return await self.run(operation)

    async def revision_restore(self):
        async def operation():
            data, scope, _ = await self.filters()
            entry_id = positive_int(data.get("id"))
            rev_id = positive_int(data.get("revision_id"), "修订编号")
            async with self.notebook.lock:
                entry = await asyncio.to_thread(
                    self.notebook.store.restore_revision,
                    scope,
                    entry_id,
                    rev_id,
                    now=self.notebook.now(),
                    max_revisions=self.notebook.settings.max_revisions_per_entry,
                )
            await asyncio.to_thread(self._notify_mutated)
            return {"id": entry_id, "entry": entry}

        return await self.run(operation)

    async def revision_delete(self):
        async def operation():
            data, scope, _ = await self.filters()
            entry_id = positive_int(data.get("id"))
            rev_id = positive_int(data.get("revision_id"), "修订编号")
            async with self.notebook.lock:
                await asyncio.to_thread(self.notebook.store.delete_revision, scope, entry_id, rev_id)
            return {"id": entry_id, "deleted_revision_id": rev_id}

        return await self.run(operation)

    async def revision_clear(self):
        async def operation():
            data, scope, _ = await self.filters()
            entry_id = positive_int(data.get("id"))
            async with self.notebook.lock:
                removed = await asyncio.to_thread(self.notebook.store.clear_revisions, scope, entry_id)
            return {"id": entry_id, "cleared": removed}

        return await self.run(operation)

    # ------------------------------------------------------------------ #
    # 自定义小本子
    # ------------------------------------------------------------------ #

    async def books_list(self):
        async def operation():
            data, scope, _ = await self.filters()
            include_archived = bool(data.get("include_archived", False))
            items = await self.notebook.list_books(scope, include_archived=include_archived)
            return {"items": items, "templates": DEFAULT_TEMPLATE_SCHEMAS}

        return await self.run(operation)

    async def book_create(self):
        async def operation():
            data, scope, _ = await self.filters()
            name = validate_text(data.get("name") or "", "本子名称", 40, True)
            icon = validate_text(data.get("icon") or "📘", "图标", 8) or "📘"
            template = validate_text(data.get("template") or "free", "模板", 20).lower()
            if template not in BOOK_TEMPLATES:
                raise NoteError("模板类型无效。")
            description = validate_text(data.get("description") or "", "说明", 200)
            schema = validate_fields_schema(data.get("fields_schema"), template) if "fields_schema" in data else None
            book, created = await self.notebook.create_book(
                scope, name=name, icon=icon, template=template, description=description, fields_schema=schema
            )
            return {"created": created, "book": book}

        return await self.run(operation)

    async def book_update(self):
        async def operation():
            data, scope, _ = await self.filters()
            book_id = positive_int(data.get("book_id"), "本子编号")
            name = validate_text(data["name"], "本子名称", 40, True) if "name" in data else None
            icon = validate_text(data["icon"], "图标", 8) if "icon" in data else None
            description = validate_text(data["description"], "说明", 200) if "description" in data else None
            schema = validate_fields_schema(data["fields_schema"], "custom") if "fields_schema" in data else None
            archived = bool(data["archived"]) if "archived" in data else None
            book = await self.notebook.update_book(
                scope, book_id, name=name, icon=icon, description=description, fields_schema=schema, archived=archived
            )
            return {"book": book}

        return await self.run(operation)

    async def book_summary(self):
        async def operation():
            data, scope, _ = await self.filters()
            book_id = positive_int(data.get("book_id"), "本子编号")
            month = validate_text(data.get("month") or "", "月份", 7)
            return await asyncio.to_thread(self.notebook.store.book_summary, scope, book_id, month=month)

        return await self.run(operation)

    # ------------------------------------------------------------------ #
    # 附件 / 日历 / 策略 / 带锁暗格
    # ------------------------------------------------------------------ #

    def read_chunk(self, scope: str, deleted: bool, entry_id: int, attachment_id: int, offset: int) -> dict[str, Any]:
        entry = self.notebook.store.get(scope, entry_id, deleted=deleted)
        item = next((v for v in entry["attachments"] if v["id"] == attachment_id), None)
        if item is None:
            raise NoteError("没有找到这条记录的附件。")
        path = self.notebook.files.path(item["stored_name"])
        try:
            with path.open("rb") as file:
                header = file.read(16)
                file.seek(offset)
                chunk = file.read(512 * 1024)
        except FileNotFoundError as exc:
            raise NoteError("附件文件已找不到。") from exc
        if offset > item["size"] or len(chunk) != min(512 * 1024, item["size"] - offset):
            raise NoteError("附件大小与记录不符。")
        mime = {
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".gif": "image/gif",
            ".webp": "image/webp",
        }.get(image_suffix(header), "application/octet-stream")
        return {
            "chunk": base64.b64encode(chunk).decode("ascii"),
            "mime": mime,
            "next": offset + len(chunk),
            "size": item["size"],
        }

    async def attachment(self):
        async def operation():
            data, scope, deleted = await self.filters()
            offset = data.get("offset", 0)
            if type(offset) is not int or offset < 0:
                raise NoteError("附件偏移量无效。")
            return await asyncio.to_thread(
                self.read_chunk,
                scope,
                deleted,
                positive_int(data.get("id")),
                positive_int(data.get("attachment_id")),
                offset,
            )

        return await self.run(operation)

    async def attachment_upload(self):
        async def operation():
            data, scope, _ = await self.filters()
            entry_id = positive_int(data.get("id"), "记录编号")
            filename = validate_text(data.get("filename"), "文件名", 160, required=True)
            b64 = data.get("content_base64")
            if not isinstance(b64, str) or not b64.strip():
                raise NoteError("缺少上传文件内容。")
            max_b64_len = ((int(self.notebook.settings.max_attachment_mb) * 1024 * 1024 + 2) // 3) * 4 + 16
            if len(b64) > max_b64_len:
                raise NoteError(f"单文件不能超过 {self.notebook.settings.max_attachment_mb} MiB。")
            try:
                raw_bytes = base64.b64decode(b64, validate=True)
            except Exception as exc:
                raise NoteError("上传文件编码无效。") from exc
            return await self.notebook.upload_web_attachment(
                scope, entry_id, filename=filename, raw_bytes=raw_bytes
            )

        return await self.run(operation)

    async def attachment_delete(self):
        async def operation():
            data, scope, _ = await self.filters()
            entry_id = positive_int(data.get("id"), "记录编号")
            att_id = positive_int(data.get("attachment_id"), "附件编号")
            return await self.notebook.delete_web_attachment(scope, entry_id, att_id)

        return await self.run(operation)

    async def calendar(self):
        async def operation():
            data, scope, deleted = await self.filters()
            month = validate_day(validate_text(data.get("month"), "月份", 7) + "-01")[:7]
            return await asyncio.to_thread(self.notebook.store.diary_days, scope, month, deleted)

        return await self.run(operation)

    async def policy(self):
        async def operation():
            data, scope, _ = await self.filters()
            if "patch" in data:
                if not isinstance(data["patch"], dict):
                    raise NoteError("设置格式有误。")
                values = await self.notebook.set_policy(scope, data["patch"])
            else:
                values = await asyncio.to_thread(self.notebook.store.policy, scope)
            settings = self.notebook.settings
            return {
                "policy": values,
                "enabled": settings.auto_write_enabled,
                "cooldown": settings.auto_write_cooldown_seconds,
                "limit": settings.auto_write_daily_limit,
            }

        return await self.run(operation)

    async def format_data(self):
        """危险操作：清空当前会话或格式化整个宝石匣（需精确二次确认口令，不留备份）。"""
        async def operation():
            try:
                data = await request.json()
            except (TypeError, ValueError) as exc:
                raise NoteError("请求格式有误。") from exc
            if not isinstance(data, dict):
                raise NoteError("请求格式有误。")
            mode = str(data.get("mode") or "").strip().lower()
            confirm = str(data.get("confirm") or "").strip()
            if mode == "scope":
                if confirm != "确认清空":
                    raise NoteError("确认口令不正确，请输入「确认清空」。")
                scope = validate_text(data.get("scope"), "会话", 512, required=True)
                res = await self.notebook.format_data(mode="scope", scope=scope)
            elif mode == "all":
                if confirm != "确认清空全部":
                    raise NoteError("确认口令不正确，请输入「确认清空全部」。")
                res = await self.notebook.format_data(mode="all")
            else:
                raise NoteError("格式化模式无效，只能是 scope 或 all。")
            await asyncio.to_thread(self._notify_mutated)
            return res

        return await self.run(operation)

    # ------------------------------------------------------------------ #
    # 独立相册与子相册 Web API
    # ------------------------------------------------------------------ #

    async def albums_list(self):
        async def operation():
            _, scope, _ = await self.filters()
            items = await self.notebook.list_albums(scope)
            summary = await self.notebook.list_album_photos(scope, page=1, limit=1)
            return {
                "items": items,
                "all_count": summary["all_count"],
                "uncategorized_count": summary["uncategorized_count"],
            }

        return await self.run(operation)

    async def album_create(self):
        async def operation():
            data, scope, _ = await self.filters()
            album, created = await self.notebook.create_album(
                scope,
                name=validate_text(data.get("name"), "子相册名称", 40, required=True),
                icon=validate_text(data.get("icon") or "🖼️", "图标", 8) or "🖼️",
                description=validate_text(data.get("description") or "", "简介", 200),
            )
            return {"album": album, "created": created}

        return await self.run(operation)

    async def album_update(self):
        async def operation():
            data, scope, _ = await self.filters()
            album_id = positive_int(data.get("album_id"), "子相册编号")
            album = await self.notebook.update_album(
                scope,
                album_id,
                name=validate_text(data["name"], "子相册名称", 40, True) if "name" in data else None,
                icon=validate_text(data["icon"], "图标", 8) if "icon" in data else None,
                description=validate_text(data["description"], "简介", 200) if "description" in data else None,
            )
            return {"album": album}

        return await self.run(operation)

    async def album_delete(self):
        async def operation():
            data, scope, _ = await self.filters()
            album_id = positive_int(data.get("album_id"), "子相册编号")
            return await self.notebook.delete_album(scope, album_id)

        return await self.run(operation)

    async def album_photos(self):
        async def operation():
            data, scope, _ = await self.filters()
            album_id = positive_int(data["album_id"], "子相册编号") if data.get("album_id") else None
            uncategorized = bool(data.get("uncategorized", False))
            query = validate_text(data.get("query") or "", "关键词", 200)
            tag = validate_text(data.get("tag") or "", "标签", 40)
            owner_role = validate_text(data.get("owner_role") or "", "归属", 16)
            page = positive_int(data.get("page", 1), "页码")
            limit = int(data.get("limit", 36))
            return await self.notebook.list_album_photos(
                scope,
                album_id=album_id,
                uncategorized=uncategorized,
                query=query,
                tag=tag,
                owner_role=owner_role,
                page=page,
                limit=limit,
            )

        return await self.run(operation)

    async def album_photo_upload(self):
        async def operation():
            data, scope, _ = await self.filters()
            filename = validate_text(data.get("filename"), "文件名", 160, required=True)
            b64 = data.get("content_base64")
            if not isinstance(b64, str) or not b64.strip():
                raise NoteError("缺少上传图片内容。")
            max_b64_len = ((int(self.notebook.settings.max_attachment_mb) * 1024 * 1024 + 2) // 3) * 4 + 16
            if len(b64) > max_b64_len:
                raise NoteError(f"单张图片不能超过 {self.notebook.settings.max_attachment_mb} MiB。")
            try:
                raw_bytes = base64.b64decode(b64, validate=True)
            except Exception as exc:
                raise NoteError("上传图片编码无效。") from exc
            album_id = positive_int(data["album_id"], "子相册编号") if data.get("album_id") else None
            return await self.notebook.upload_web_album_photo(
                scope,
                filename=filename,
                raw_bytes=raw_bytes,
                album_id=album_id,
                title=validate_text(data.get("title") or "", "标题", 120),
                caption=validate_text(data.get("caption") or "", "配文", 2000),
                tags=string_list(data.get("tags"), "标签", 20, 40),
                owner_role=validate_text(data.get("owner_role") or "master", "归属", 16).lower(),
                taken_date=validate_day(data["taken_date"]) if data.get("taken_date") else "",
            )

        return await self.run(operation)

    async def album_photo_update(self):
        async def operation():
            data, scope, _ = await self.filters()
            photo_id = positive_int(data.get("id"), "照片编号")
            album_id = _UNSET
            if "album_id" in data:
                album_id = positive_int(data["album_id"], "子相册编号") if data.get("album_id") else 0
            return await self.notebook.update_album_photo(
                scope,
                photo_id,
                album_id=album_id,
                title=validate_text(data["title"], "标题", 120) if "title" in data else None,
                caption=validate_text(data["caption"], "配文", 2000) if "caption" in data else None,
                tags=string_list(data["tags"], "标签", 20, 40) if "tags" in data else None,
                owner_role=validate_text(data["owner_role"], "归属", 16).lower() if "owner_role" in data else None,
                taken_date=validate_day(data["taken_date"]) if data.get("taken_date") else ("" if "taken_date" in data else None),
            )

        return await self.run(operation)

    async def album_photo_delete(self):
        async def operation():
            data, scope, _ = await self.filters()
            photo_id = positive_int(data.get("id"), "照片编号")
            return await self.notebook.delete_album_photo(scope, photo_id)

        return await self.run(operation)

    def _read_album_photo_data(self, scope: str, photo_id: int, thumb: bool, offset: int) -> dict[str, Any]:
        photo = self.notebook.store.get_album_photo(scope, photo_id)
        path = self.notebook.files.path(photo["stored_name"])
        if not path.is_file():
            raise NoteError("照片本地文件已找不到。")
        if thumb:
            raw, mime = make_image_thumbnail(path, max_side=480)
            return {
                "chunk": base64.b64encode(raw).decode("ascii"),
                "mime": mime,
                "next": len(raw),
                "size": len(raw),
                "thumb": True,
            }
        with path.open("rb") as file:
            header = file.read(16)
            file.seek(offset)
            chunk = file.read(512 * 1024)
        if offset > photo["size"] or len(chunk) != min(512 * 1024, photo["size"] - offset):
            raise NoteError("照片大小与记录不符。")
        return {
            "chunk": base64.b64encode(chunk).decode("ascii"),
            "mime": mime_for_image_header(header),
            "next": offset + len(chunk),
            "size": photo["size"],
            "thumb": False,
        }

    async def album_photo_data(self):
        async def operation():
            data, scope, _ = await self.filters()
            photo_id = positive_int(data.get("id"), "照片编号")
            thumb = bool(data.get("thumb", True))
            offset = data.get("offset", 0)
            if type(offset) is not int or offset < 0:
                raise NoteError("偏移量无效。")
            return await asyncio.to_thread(self._read_album_photo_data, scope, photo_id, thumb, offset)

        return await self.run(operation)

    async def locked_summary(self):
        """前端元数据与悄悄话摘要：严格隐藏上锁篇数和最后上锁时间，仅返回已主动解锁分享的篇数。"""
        async def operation():
            summary = await asyncio.to_thread(self.notebook.store.locked_summary)
            owner_name, book_name = self._names()
            return {
                "enabled": bool(getattr(self.notebook.settings, "locked_notebook_enabled", True)),
                "unlocked_count": int(summary["unlocked_count"]),
                "owner_name": owner_name,
                "notebook_name": book_name,
                "mesh_connected": self._mesh_connected(),
                "max_attachment_mb": int(self.notebook.settings.max_attachment_mb),
            }

        return await self.run(operation)

    async def locked_unlocked_list(self):
        async def operation():
            try:
                data = await request.json()
            except (TypeError, ValueError):
                data = {}
            page = positive_int((data or {}).get("page", 1), "页码")
            return await asyncio.to_thread(self.notebook.store.list_unlocked_secrets, page, 20)

        return await self.run(operation)

    async def locked_unlocked_read(self):
        async def operation():
            try:
                data = await request.json()
            except (TypeError, ValueError) as exc:
                raise NoteError("请求格式有误。") from exc
            entry_id = positive_int((data or {}).get("id"), "编号")
            entry = await asyncio.to_thread(self.notebook.store.get_unlocked_secret, entry_id)
            return {
                "id": entry["id"],
                "kind": entry["kind"],
                "title": entry["title"],
                "body": entry["body"],
                "mood": entry["reason"],
                "tags": entry["tags"],
                "created_at": entry["created_at"],
                "updated_at": entry["updated_at"],
                "unlocked_for_master": True,
            }

        return await self.run(operation)
