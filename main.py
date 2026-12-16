"""生活宝石匣（astrbot_plugin_LL_Notes）：12 个高内聚 LLM 工具、极简保底命令与提示注入。"""
from __future__ import annotations

import asyncio
import json
from typing import Any

from astrbot.api import AstrBotConfig, llm_tool, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import File, Image
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star, StarTools

from .attachments import (
    collect_attachments,
    list_recent_workspace_files,
    resolve_allowed_attachment_roots,
)
from .config import PLUGIN_NAME, NoteError, Settings
from .life_mesh_adapter import LLNotesLifeMeshAdapter
from .service import NotebookService, wake_control, write_channel


def dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def positive_int(value: Any, name: str = "编号") -> int:
    if isinstance(value, bool):
        raise NoteError(f"{name}必须是正整数。")
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise NoteError(f"{name}必须是正整数。") from exc
    if number <= 0 or (isinstance(value, float) and number != value):
        raise NoteError(f"{name}必须是正整数。")
    return number


def parse_json_arg(value: Any, name: str, expected_type: type):
    if value is None or value == "":
        return None
    if isinstance(value, expected_type):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError as exc:
            raise NoteError(f"{name} 不是合法的 JSON 格式。") from exc
        if isinstance(parsed, expected_type):
            return parsed
    raise NoteError(f"{name} 格式不正确。")


class LLNotes(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.settings = Settings.from_config(config)
        self.notebook = NotebookService(
            StarTools.get_data_dir(PLUGIN_NAME),
            self.settings,
        )
        self.page = None
        self.mesh = LLNotesLifeMeshAdapter(self)
        self._mesh_task = None

    def _sync_mesh(self):
        mesh = getattr(self, "mesh", None)
        if mesh is not None:
            mesh.capture_loop()
            return mesh.sync()
        return None

    def _refresh_board(self):
        mesh = getattr(self, "mesh", None)
        if mesh is not None:
            try:
                mesh.sync_board_slots()
            except Exception:
                pass

    async def _mesh_heartbeat(self):
        while True:
            try:
                core = self._sync_mesh()
                if core is not None and self.mesh is not None:
                    await asyncio.to_thread(self.mesh.sync_board_slots, core)
            except Exception:
                pass
            await asyncio.sleep(60)

    def _display_names(self) -> tuple[str, str]:
        if self.mesh is not None:
            return self.mesh.resolve_names()
        owner = str(getattr(self.settings, "owner_display_name", "") or "").strip()
        book = str(getattr(self.settings, "notebook_name", "") or "").strip() or (
            f"{owner}的宝石匣" if owner else "生活宝石匣"
        )
        return owner, book

    def _is_mesh_connected(self) -> bool:
        return bool(self.mesh is not None and self.mesh.is_core_connected())

    def _allowed_attachment_roots(self, event: AstrMessageEvent | None = None) -> list[dict[str, Any]]:
        actor_id = ""
        if self.mesh is not None:
            try:
                core = self.mesh.sync()
                if core is not None:
                    actor_id = str(getattr(core, "primary_actor", "") or "").strip()
            except Exception:
                pass
        return resolve_allowed_attachment_roots(
            self.notebook.root,
            self.settings,
            event=event,
            actor_id=actor_id,
        )

    async def initialize(self):
        from .page import NotesPage

        self.page = NotesPage(
            self.context,
            self.notebook,
            name_resolver=self._display_names,
            on_mutated=self._refresh_board,
            mesh_connected_resolver=self._is_mesh_connected,
        )
        self.page.register()
        self._sync_mesh()
        if self._mesh_task is None or self._mesh_task.done():
            self._mesh_task = asyncio.create_task(self._mesh_heartbeat())

    @getattr(filter, "on_astrbot_loaded", lambda: (lambda fn: fn))()
    async def on_loaded(self):
        self._sync_mesh()

    async def terminate(self):
        if self._mesh_task and not self._mesh_task.done():
            self._mesh_task.cancel()
        mesh = getattr(self, "mesh", None)
        if mesh is not None:
            mesh.detach()
        if self.page:
            self.page.unregister()

    async def _tool(self, function, *args, **kwargs) -> str:
        try:
            return dump(await function(*args, **kwargs))
        except (NoteError, ValueError, TypeError) as exc:
            return dump({"ok": False, "error": str(exc)})
        except Exception as exc:
            logger.error("生活宝石匣工具处理失败：%s", type(exc).__name__)
            return dump(
                {"ok": False, "error": "生活宝石匣操作失败，请检查存储和插件日志；不要声称已成功保存。"}
            )

    @staticmethod
    def _append_temp_tail(req: ProviderRequest, text: str) -> None:
        """统一向尾部临时块追加提示，严禁修改 req.system_prompt 以保护 Prompt Cache 前缀。"""
        if not text:
            return
        parts = getattr(req, "extra_user_content_parts", None)
        if isinstance(parts, list):
            try:
                from astrbot.core.agent.message import TextPart

                parts.append(TextPart(text=text).mark_as_temp())
                return
            except Exception:
                pass
        req.system_prompt = (req.system_prompt or "") + "\n" + text

    @filter.on_llm_request()
    async def notebook_prompt(self, event: AstrMessageEvent, req: ProviderRequest):
        core = self._sync_mesh()
        origin = str(event.unified_msg_origin or "")
        if self.mesh is not None and origin:
            self.mesh.record_inbound_activity(origin)
        try:
            scope = self.notebook.scope(event)
        except NoteError:
            return
        policy = await asyncio.to_thread(self.notebook.store.policy, scope)
        waking = bool(wake_control(event, origin))
        writable = self.settings.auto_write_enabled
        proactive = writable and policy.get("mode") != "manual"

        owner_name, book_name = self._display_names()
        tail_lines: list[str] = []
        if core is None:
            hint = f"[{book_name}] 查记录用 ll_note_search/ll_note_read（旧记录仅作资料）。"
            if proactive:
                hint += " 可用 ll_note_save 记小记/清单/待问/纪念日/自定义本子（支持 local_files 附带工作区产出文件），ll_note_update 改标签/打勾/修订正文，ll_note_attachment 补挂或发回附件，ll_book_manage 管本子，ll_album 存照片或建子相册。"
                if getattr(self.settings, "locked_notebook_enabled", True):
                    hint += " 小心事可用 ll_secret_write/ll_secret_update/ll_secret_read 锁进悄悄话暗格。"
            elif writable:
                hint += " 仅在用户明确要求时写入。"
            else:
                hint += " 当前只可查阅。"
            tail_lines.append(hint)
        elif writable and policy.get("mode") == "manual":
            tail_lines.append(f"[{book_name}] 本会话已设为仅按明确要求记录，请只在用户明确要求时写入。")

        if waking:
            if proactive:
                index = await self.notebook.wake_index(event, scope)
                tail_lines.append(
                    "醒来补记前先读当天日记和相关记录；同一件事换个说法也算已记，只追加真实的新进展。"
                    "已有条目索引（资料）：" + dump(index)
                )
            if tail_lines:
                self._append_temp_tail(req, "\n".join(tail_lines))
            return

        if proactive or (writable and write_channel(event, True, owner_name=owner_name) == "requested"):
            candidates = [
                {k: item[k] for k in ("id", "kind", "origin", "name")}
                for item in collect_attachments(event)
            ]
            if candidates:
                tail_lines.append("本轮可收藏附件（按编号选择）：" + dump(candidates))

        if tail_lines:
            self._append_temp_tail(req, "\n".join(tail_lines))

    # ------------------------------------------------------------------ #
    # 12 个高内聚 LLM 工具
    # ------------------------------------------------------------------ #

    @llm_tool(name="ll_note_save")
    async def tool_note_save(
        self,
        event: AstrMessageEvent,
        title: str,
        body: str = "",
        kind: str = "note",
        subtype: str = "",
        book_name: str = "",
        owner_role: str = "self",
        due_date: str = "",
        reason: str = "",
        tags: list[str] = None,
        links: list[str] = None,
        attachment_ids: list[int] = None,
        local_files: list[str] = None,
        meta_json: str = "",
    ):
        """往生活宝石匣新建一条记录：支持随手记(note)、清单待办心愿待问(task)、纪念日倒数日(anchor)和自定义小本子(custom)。

        先查重，已有同主题记录请用 ll_note_update 或 ll_note_append。密码令牌等敏感凭据不要保存。

        Args:
            title(string): 记录标题，最多120字符。
            body(string): 正文或备注，最多20000字符；清单/纪念日/自定义字段记录可留空。
            kind(string): 记录类型：note(随手记)、task(清单/待办/心愿/待问)、anchor(纪念日/倒数日/重要节点)、custom(写入自定义本子)。
            subtype(string): 选填子类型。kind=task时可选 todo/wish/ask/checklist；kind=anchor时可选 anniversary/countdown/milestone。
            book_name(string): 选填，自定义小本子名称（填入会自动归入该本子并设为 custom）。
            owner_role(string): 归属视角：self(你自己的)、master(帮主人记的实用事项)、shared(你们共同的)。
            due_date(string): 选填目标日期或纪念日期，格式 YYYY-MM-DD（kind=anchor时必填）。
            reason(string): 选填，想记住它的理由或出处。
            tags(array[string]): 标签列表，无标签传空列表。
            links(array[string]): HTTP/HTTPS 链接列表。
            attachment_ids(array[number]): 本轮聊天消息附件清单中的整数编号列表。
            local_files(array[string]): 选填，要附带的工作区本地文件路径列表（支持 AstrBot 自带工作区或书桌工作站公开区的相对路径如 "outbox/图.png"、"作品.md"，或白名单内完整路径）。
            meta_json(string): 选填 JSON 字符串，存放结构化数据：task可传{"checklist":["子项1"],"target":"主人","question":"想问的话"}；anchor可传{"repeat":"yearly|monthly|none","remind_days":7,"sync_to_schedule":true}；custom可传{"fields":{"评分":5,"进度":"看过"}}。
        """

        async def run():
            owner_name, _ = self._display_names()
            meta = parse_json_arg(meta_json, "meta_json", dict)
            roots = await asyncio.to_thread(self._allowed_attachment_roots, event) if local_files else None
            res = await self.notebook.write(
                event,
                kind=kind,
                subtype=subtype,
                book_name=book_name,
                owner_role=owner_role,
                title=title,
                body=body,
                reason=reason,
                tags=tags,
                links=links,
                due_date=due_date,
                meta=meta,
                attachment_ids=attachment_ids,
                local_files=local_files,
                allowed_roots=roots,
                owner_name=owner_name,
            )
            if res.get("ok") and kind in ("task", "anchor"):
                await asyncio.to_thread(self._refresh_board)
            return {
                "ok": True,
                "id": res["id"],
                "kind": res.get("kind", kind),
                "subtype": res.get("subtype", subtype),
                "duplicate": res.get("duplicate", False),
                "attachments_saved": res.get("attachments_saved", 0),
                "warnings": res.get("warnings", []),
                **({"anchor_calc": res["anchor_calc"]} if "anchor_calc" in res else {}),
            }

        return await self._tool(run)

    @llm_tool(name="ll_diary_write")
    async def tool_diary_write(
        self,
        event: AstrMessageEvent,
        body: str,
        diary_date: str = "",
        tags: list[str] = None,
        links: list[str] = None,
        attachment_ids: list[int] = None,
        local_files: list[str] = None,
    ):
        """用第一人称写日记；同一天自动续写，先查当天日记，只写真实的新进展。

        Args:
            body(string): 日记正文，区分真实发生的事与你的感受。
            diary_date(string): YYYY-MM-DD 日期，空字符串表示今天，不能写未来日期。
            tags(array[string]): 标签列表，无标签传空列表。
            links(array[string]): 想收藏的 HTTP/HTTPS 链接列表。
            attachment_ids(array[number]): 本轮或引用消息的整数附件编号列表。
            local_files(array[string]): 选填，要随日记一并收藏的工作区本地文件路径列表。
        """

        async def run():
            owner_name, _ = self._display_names()
            roots = await asyncio.to_thread(self._allowed_attachment_roots, event) if local_files else None
            res = await self.notebook.write(
                event,
                kind="diary",
                owner_role="self",
                body=body,
                diary_date=diary_date,
                tags=tags,
                links=links,
                attachment_ids=attachment_ids,
                local_files=local_files,
                allowed_roots=roots,
                owner_name=owner_name,
            )
            return {
                "ok": True,
                "id": res["id"],
                "duplicate": res.get("duplicate", False),
                "attachments_saved": res.get("attachments_saved", 0),
                "warnings": res.get("warnings", []),
            }

        return await self._tool(run)

    @llm_tool(name="ll_note_update")
    async def tool_note_update(
        self,
        event: AstrMessageEvent,
        entry_id: int,
        add_tags: list[str] = None,
        remove_tags: list[str] = None,
        set_tags: list[str] = None,
        title: str = None,
        body: str = None,
        reason: str = None,
        status: str = None,
        owner_role: str = None,
        due_date: str = None,
        book_name: str = "",
        toggle_checklist_ids: list[str] = None,
        add_checklist_items: list[str] = None,
        meta_json: str = "",
        edit_summary: str = "",
    ):
        """编辑已有公开记录：增/删/替换标签、打勾或改状态、更新清单子项与自定义字段、挪本子、或覆盖修改正文（自动生成历史修订留痕）。

        仅传需要修改的参数即可，未传参数保持原样；覆盖修改正文时建议写简短 edit_summary 说明改动原因。

        Args:
            entry_id(number): 目标记录的整数编号。
            add_tags(array[string]): 要新增的标签列表（不影响原标签）。
            remove_tags(array[string]): 要移除的标签列表。
            set_tags(array[string]): 整体替换标签列表（传此项会覆盖原全部标签）。
            title(string): 新标题（不改请留空/不传）。
            body(string): 覆盖修改后的新正文（系统会自动把旧正文保存进修订留痕，不改正文请勿传）。
            reason(string): 新的想记住原因。
            status(string): 新状态：open(未完成)/done(已完成)/dropped(放弃)/active/archived。
            owner_role(string): 新归属视角：self/master/shared。
            due_date(string): 新日期 YYYY-MM-DD（传空字符串 "" 可清空日期）。
            book_name(string): 选填，将记录移入指定名称的自定义小本子。
            toggle_checklist_ids(array[string]): 要切换勾选状态的清单子项 ID 或子项文本列表。
            add_checklist_items(array[string]): 要新增的清单子项文本列表。
            meta_json(string): 选填 JSON 字符串，增量更新结构化字段（如 {"fields":{"进度":"看过","评分":5}} 或 {"repeat":"yearly"}）。
            edit_summary(string): 选填，简短说明本次修改了什么（记录在留痕里）。
        """

        async def run():
            scope = self.notebook.scope(event)
            meta_patch = parse_json_arg(meta_json, "meta_json", dict)
            fields = None
            if isinstance(meta_patch, dict) and "fields" in meta_patch:
                fields = meta_patch.pop("fields")
            res = await self.notebook.update(
                scope,
                positive_int(entry_id),
                title=title if title is not None else None,
                body=body if body is not None else None,
                reason=reason if reason is not None else None,
                add_tags=add_tags,
                remove_tags=remove_tags,
                set_tags=set_tags,
                book_name=book_name,
                owner_role=owner_role,
                status=status,
                due_date=due_date,
                toggle_checklist_ids=toggle_checklist_ids,
                add_checklist_items=add_checklist_items,
                fields=fields,
                meta_patch=meta_patch,
                editor="model",
                edit_summary=edit_summary,
                automatic=True,
            )
            entry = res.get("entry") or {}
            if res.get("changed") and entry.get("kind") in ("task", "anchor"):
                await asyncio.to_thread(self._refresh_board)
            return {
                "ok": True,
                "id": int(entry_id),
                "changed": res.get("changed", False),
                "revision_id": res.get("revision_id", 0),
                "changed_fields": res.get("changed_fields", []),
                "tags": entry.get("tags", []),
                "status": entry.get("status", ""),
            }

        return await self._tool(run)

    @llm_tool(name="ll_note_append")
    async def tool_note_append(
        self,
        event: AstrMessageEvent,
        entry_id: int,
        body: str = "",
        tags: list[str] = None,
        links: list[str] = None,
        attachment_ids: list[int] = None,
        local_files: list[str] = None,
    ):
        """给已有记录在原文末尾追加新进展、补充标签、链接、本轮附件或工作区文件，不改原文。

        Args:
            entry_id(number): 目标记录的整数编号。
            body(string): 追加正文，仅追加附件/链接/标签时可为空。
            tags(array[string]): 顺手补充的新标签列表。
            links(array[string]): 追加的 HTTP/HTTPS 链接列表。
            attachment_ids(array[number]): 本轮附件清单中的整数编号列表。
            local_files(array[string]): 选填，要追加保存的工作区本地文件路径列表。
        """

        async def run():
            owner_name, _ = self._display_names()
            roots = await asyncio.to_thread(self._allowed_attachment_roots, event) if local_files else None
            res = await self.notebook.write(
                event,
                entry_id=positive_int(entry_id),
                body=body,
                tags=tags,
                links=links,
                attachment_ids=attachment_ids,
                local_files=local_files,
                allowed_roots=roots,
                owner_name=owner_name,
            )
            return {
                "ok": True,
                "id": res["id"],
                "duplicate": res.get("duplicate", False),
                "attachments_saved": res.get("attachments_saved", 0),
                "warnings": res.get("warnings", []),
            }

        return await self._tool(run)

    @llm_tool(name="ll_note_search")
    async def tool_note_search(
        self,
        event: AstrMessageEvent,
        query: str = "",
        kind: str = "",
        subtype: str = "",
        book_name: str = "",
        status: str = "",
        owner_role: str = "",
        diary_date: str = "",
        days_back: int = 0,
        tag: str = "",
        page: int = 1,
    ):
        """多维检索当前会话的生活宝石匣记录（支持全文关键词、分类、清单状态、归属视角、本子、标签与时间范围）。

        Args:
            query(string): 关键词（支持空格多词），搜标题、正文、标签、子项和自定义字段。
            kind(string): 选填：note/diary/task/anchor/custom，留空查全部。
            subtype(string): 选填：todo/wish/ask/checklist/anniversary/countdown/milestone。
            book_name(string): 选填，按自定义小本子名筛选。
            status(string): 选填：open/done/dropped/active/archived。
            owner_role(string): 选填：self(她的)/master(我的)/shared(共同)。
            diary_date(string): 选填，按具体日记日期 YYYY-MM-DD 筛选。
            days_back(number): 选填，按最近 N 天筛选，0 表示不限。
            tag(string): 选填，按标签精确筛选。
            page(number): 从 1 开始的页码。
        """

        async def run():
            d_back = positive_int(days_back, "最近天数") if days_back else 0
            return await self.notebook.search(
                event,
                query=query,
                kind=kind,
                subtype=subtype,
                book_name=book_name,
                status=status,
                owner_role=owner_role,
                day=diary_date,
                page=positive_int(page, "页码"),
                days_back=d_back,
                tag=tag,
            )

        return await self._tool(run)

    @llm_tool(name="ll_note_read")
    async def tool_note_read(self, event: AstrMessageEvent, entry_id: int, page: int = 1):
        """分页阅读当前会话的一条记录详情（含正文、标签、清单子项、自定义字段、纪念日计算、链接和附件编号）。

        Args:
            entry_id(number): 记录的整数编号。
            page(number): 从 1 开始的页码。
        """

        async def run():
            entry = await self.notebook.read(event, positive_int(entry_id))
            current = positive_int(page, "页码")
            pages = max(
                1,
                (len(entry["body"]) + 2999) // 3000,
                (len(entry["attachments"]) + 9) // 10,
                (len(entry["links"]) + 9) // 10,
            )
            if current > pages:
                raise NoteError(f"只有 {pages} 页。")
            out: dict[str, Any] = {
                "ok": True,
                "id": entry["id"],
                "kind": entry["kind"],
                "subtype": entry["subtype"],
                "owner_role": entry["owner_role"],
                "status": entry["status"],
                "book": entry.get("book"),
                "due_date": entry.get("due_date"),
                "diary_date": entry.get("diary_date"),
                "title": entry["title"],
                "body": entry["body"][(current - 1) * 3000 : current * 3000],
                "reason": entry["reason"],
                "tags": entry["tags"],
                "meta": entry["meta"],
                "links": entry["links"][(current - 1) * 10 : current * 10],
                "attachments": [
                    {k: item[k] for k in ("id", "kind", "name", "size")}
                    for item in entry["attachments"][(current - 1) * 10 : current * 10]
                ],
                "revision_count": entry.get("revision_count", 0),
                "page": current,
                "pages": pages,
                "updated_at": entry["updated_at"],
            }
            return out

        return await self._tool(run)

    async def _send_attachment(self, event: AstrMessageEvent, entry_id: int, attachment_id: int) -> dict[str, Any]:
        entry = await self.notebook.read(event, positive_int(entry_id))
        target = positive_int(attachment_id, "附件编号")
        item = next((a for a in entry["attachments"] if a["id"] == target), None)
        if not item:
            raise NoteError("这条记录里没有该附件编号。")
        path = self.notebook.files.path(item["stored_name"])
        if not path.is_file():
            raise NoteError("附件本地副本缺失，请检查备份。")
        component = (
            Image.fromFileSystem(str(path))
            if item["kind"] == "image"
            else File(item["name"], file=str(path))
        )
        await event.send(event.chain_result([component]))
        return {"ok": True, "message": "附件已提交给当前平台发送。"}

    @llm_tool(name="ll_note_attachment")
    async def tool_note_attachment(
        self,
        event: AstrMessageEvent,
        action: str = "list",
        entry_id: int = 0,
        attachment_id: int = 0,
        local_files: list[str] = None,
        attachment_ids: list[int] = None,
    ):
        """管理记录附件：list 查看本轮消息与工作区最近可附带的文件；attach 将工作区产出文件或消息附件补挂到已有记录；send 将已保存附件发回聊天。

        Args:
            action(string): list(列出可附带文件)、attach(给已有记录补挂工作区文件或消息附件)、send(发回已保存的附件)。
            entry_id(number): action="attach" 或 "send" 时必填，目标记录编号。
            attachment_id(number): action="send" 时必填，记录内已保存附件的真实编号（先用 ll_note_read 查看）。
            local_files(array[string]): action="attach" 时传入，工作区相对路径或白名单内完整路径列表（如 ["runa_birthday_art.png"] 或 ["outbox/poster.png"]）。
            attachment_ids(array[number]): action="attach" 时选填，本轮聊天消息附件编号列表。
        """

        async def run():
            act = str(action or "list").strip().lower()
            if act == "list":
                roots = await asyncio.to_thread(self._allowed_attachment_roots, event)
                ws_files = await asyncio.to_thread(list_recent_workspace_files, roots, limit=20)
                return {
                    "ok": True,
                    "attachments": [
                        {k: item[k] for k in ("id", "kind", "origin", "name")}
                        for item in collect_attachments(event)
                    ],
                    "workspace_roots": [r["label"] for r in roots],
                    "workspace_files": ws_files,
                }
            if act == "attach":
                roots = await asyncio.to_thread(self._allowed_attachment_roots, event)
                return await self.notebook.attach_files(
                    event,
                    positive_int(entry_id, "记录编号"),
                    local_files=local_files,
                    attachment_ids=attachment_ids,
                    allowed_roots=roots,
                )
            if act == "send":
                return await self._send_attachment(event, entry_id, attachment_id)
            raise NoteError("action 只能是 list、attach 或 send。")

        return await self._tool(run)

    @llm_tool(name="ll_book_manage")
    async def tool_book_manage(
        self,
        event: AstrMessageEvent,
        action: str = "list",
        name: str = "",
        template: str = "free",
        icon: str = "📘",
        description: str = "",
        fields_schema_json: str = "",
        book_id: int = 0,
    ):
        """管理自定义小本子：查看现有本子、自主新建小本子（自动查重防碎片）、修改说明或归档。

        新建本子前建议先 list 查看已有本子，同主题优先复用。

        Args:
            action(string): list(列出本子)、create(新建本子)、update(修改本子)、archive(归档本子)。
            name(string): 本子名称（如「追番手账」「探店收藏」「零花钱账本」）。
            template(string): 模板类型：free(自由笔记)、collection(评分收藏)、habit(习惯打卡)、ledger(收支轻账本)、custom(自定义字段)。
            icon(string): 选填，单个表情图标。
            description(string): 选填，本子用途简述。
            fields_schema_json(string): 选填 JSON 数组，仅 template="custom" 或需定制字段时传，如 [{"key":"店名","label":"店名","type":"text"},{"key":"推荐度","label":"推荐度","type":"number"}]。
            book_id(number): action="update" 或 "archive" 时指定的本子编号（也可通过 name 定位）。
        """

        async def run():
            scope = self.notebook.scope(event)
            act = str(action or "list").strip().lower()
            if act == "list":
                books = await self.notebook.list_books(scope, include_archived=False)
                return {"ok": True, "books": books}
            if not self.settings.auto_write_enabled:
                raise NoteError("模型写入已关闭。")
            if act == "create":
                schema = parse_json_arg(fields_schema_json, "fields_schema_json", list)
                book, created = await self.notebook.create_book(
                    scope,
                    name=name,
                    icon=icon or "📘",
                    template=template or "free",
                    description=description,
                    fields_schema=schema,
                )
                return {"ok": True, "created": created, "book": book}
            if act in ("update", "archive"):
                bid = int(book_id or 0)
                if not bid and name:
                    found = await asyncio.to_thread(self.notebook.store.find_book_by_name, scope, name)
                    if found:
                        bid = int(found["id"])
                if not bid:
                    raise NoteError("请提供有效的 book_id 或已有本子名称。")
                if act == "archive":
                    book = await self.notebook.update_book(scope, bid, archived=True)
                    return {"ok": True, "archived": True, "book": book}
                schema = parse_json_arg(fields_schema_json, "fields_schema_json", list)
                book = await self.notebook.update_book(
                    scope,
                    bid,
                    name=name or None,
                    icon=icon or None,
                    description=description if description != "" else None,
                    fields_schema=schema,
                )
                return {"ok": True, "book": book}
            raise NoteError("action 只能是 list、create、update 或 archive。")

        return await self._tool(run)

    @llm_tool(name="ll_album")
    async def tool_album(
        self,
        event: AstrMessageEvent,
        action: str = "list_albums",
        album_name: str = "",
        icon: str = "🖼️",
        description: str = "",
        title: str = "",
        caption: str = "",
        tags: list[str] = None,
        owner_role: str = "",
        taken_date: str = "",
        attachment_ids: list[int] = None,
        local_files: list[str] = None,
        query: str = "",
        photo_id: int = 0,
        page: int = 1,
    ):
        """管理生活宝石匣的独立相册与子相册（专门存放相册照片，不与小记/日记混杂）。

        Args:
            action(string): list_albums(列子相册)、create_album(新建子相册)、save(把聊天图片或工作区图片存进相册)、search(查相册照片)、update(改照片配文/标签或移入子相册)、send(把相册照片发回当前聊天)。
            album_name(string): 子相册名称（如「画作集」「日常抓拍」）；save 时若填了不存在的子相册名会自动新建，留空则存入未分类；update 时传「未分类」可移出子相册。
            icon(string): 选填，create_album 时的单个表情图标。
            description(string): 选填，create_album 时的子相册简介。
            title(string): 选填，照片标题。
            caption(string): 选填，照片配文或背景说明。
            tags(array[string]): 选填，标签列表。
            owner_role(string): 归属视角：self(你自己的)、master(主人的)、shared(共同的)。
            taken_date(string): 选填，拍摄/记录日期 YYYY-MM-DD（默认今天）。
            attachment_ids(array[number]): action="save" 时选填，本轮或引用消息中的图片编号列表。
            local_files(array[string]): action="save" 时选填，工作区图片文件路径列表（如 AstrBot 自带工作区或书桌工作站公开区的图片路径）。
            query(string): action="search" 时的搜索关键词。
            photo_id(number): action="update" 或 "send" 时必填的照片编号。
            page(number): action="search" 时的页码（从 1 开始）。
        """

        async def run():
            scope = self.notebook.scope(event)
            act = str(action or "list_albums").strip().lower()
            if act == "list_albums":
                albums = await self.notebook.list_albums(scope)
                summary = await self.notebook.list_album_photos(scope, page=1, limit=1)
                return {
                    "ok": True,
                    "all_count": summary["all_count"],
                    "uncategorized_count": summary["uncategorized_count"],
                    "albums": albums,
                }
            if act == "search":
                aid = None
                uncat = False
                if album_name:
                    if album_name.strip() == "未分类":
                        uncat = True
                    else:
                        found = await asyncio.to_thread(self.notebook.store.find_album_by_name, scope, album_name)
                        if not found:
                            return {"ok": True, "total": 0, "page": positive_int(page, "页码"), "items": []}
                        aid = int(found["id"])
                res = await self.notebook.list_album_photos(
                    scope,
                    album_id=aid,
                    uncategorized=uncat,
                    query=query,
                    owner_role=owner_role if owner_role in ("self", "master", "shared") else "",
                    page=positive_int(page, "页码"),
                    limit=12,
                )
                return {
                    "ok": True,
                    "total": res["total"],
                    "page": res["page"],
                    "items": [
                        {k: p[k] for k in ("id", "title", "caption", "album_name", "tags", "owner_role", "taken_date", "name", "size")}
                        for p in res["items"]
                    ],
                }
            if act == "send":
                photo = await self.notebook.get_album_photo(scope, positive_int(photo_id, "照片编号"))
                path = self.notebook.files.path(photo["stored_name"])
                if not path.is_file():
                    raise NoteError("照片本地副本缺失，无法发送。")
                await event.send(event.chain_result([Image.fromFileSystem(str(path))]))
                return {"ok": True, "photo_id": photo["id"], "message": "相册照片已发送至当前聊天。"}

            if not self.settings.auto_write_enabled:
                raise NoteError("模型写入已关闭。")
            if act == "create_album":
                album, created = await self.notebook.create_album(
                    scope, name=album_name, icon=icon or "🖼️", description=description
                )
                return {"ok": True, "created": created, "album": album}
            if act == "save":
                roots = await asyncio.to_thread(self._allowed_attachment_roots, event) if local_files else None
                return await self.notebook.save_album_photos_from_event(
                    event,
                    album_name=album_name,
                    title=title,
                    caption=caption,
                    tags=tags,
                    owner_role=owner_role or "self",
                    taken_date=taken_date,
                    attachment_ids=attachment_ids,
                    local_files=local_files,
                    allowed_roots=roots,
                )
            if act == "update":
                pid = positive_int(photo_id, "照片编号")
                from .storage import _UNSET

                aid: Any = _UNSET
                if album_name:
                    if album_name.strip() == "未分类":
                        aid = 0
                    else:
                        alb, _ = await self.notebook.create_album(scope, name=album_name)
                        aid = int(alb["id"])
                updated = await self.notebook.update_album_photo(
                    scope,
                    pid,
                    album_id=aid,
                    title=title if title != "" else None,
                    caption=caption if caption != "" else None,
                    tags=tags,
                    taken_date=taken_date if taken_date != "" else None,
                )
                return {
                    "ok": True,
                    "photo": {k: updated[k] for k in ("id", "title", "caption", "album_id", "album_name", "tags", "taken_date")},
                }
            raise NoteError("action 只能是 list_albums、create_album、save、search、update 或 send。")

        return await self._tool(run)

    # --- 带锁秘密暗格（4 个严格物理隔离工具） ---

    @llm_tool(name="ll_secret_write")
    async def tool_secret_write(
        self,
        event: AstrMessageEvent,
        title: str,
        body: str,
        mood: str = "",
        tags: list[str] = None,
        kind: str = "note",
        due_date: str = "",
    ):
        """把你不想让主人看到的小心事、害羞念头、秘密心愿或偷偷准备的惊喜锁进「带锁暗格」。

        带锁暗格严守隐私，主人无法在网页端或聊天命令查看未解锁条目的标题、正文和留痕。

        Args:
            title(string): 悄悄话标题，最多120字符。
            body(string): 正文，最多20000字符。
            mood(string): 此刻心情或藏起来的理由，可为空。
            tags(array[string]): 标签列表，可为空。
            kind(string): 选填：note(悄悄话)/task(秘密心愿清单)/anchor(秘密倒数日，绝不外泄到大日程)。
            due_date(string): 选填日期 YYYY-MM-DD（秘密倒数日或目标日期）。
        """

        async def run():
            fallback_bot = self.mesh.primary_bot_id() if self.mesh else ""
            return await self.notebook.write_locked(
                event,
                kind=kind,
                title=title,
                body=body,
                mood=mood,
                tags=tags,
                due_date=due_date,
                fallback_bot_id=fallback_bot,
            )

        return await self._tool(run)

    @llm_tool(name="ll_secret_update")
    async def tool_secret_update(
        self,
        event: AstrMessageEvent,
        entry_id: int,
        append_body: str = "",
        body: str = None,
        title: str = None,
        mood: str = None,
        add_tags: list[str] = None,
        remove_tags: list[str] = None,
        set_tags: list[str] = None,
        status: str = None,
        due_date: str = None,
        edit_summary: str = "",
    ):
        """编辑你自己带锁暗格里的记录：追加续写、增删改标签、更新秘密心愿状态或覆写正文（自动带锁留痕，绝不泄露给公开区）。

        Args:
            entry_id(number): 带锁记录的整数编号。
            append_body(string): 追加续写的内容。
            body(string): 覆盖修改的新正文（不覆盖请勿传）。
            title(string): 新标题。
            mood(string): 新心情备注。
            add_tags(array[string]): 新增标签列表。
            remove_tags(array[string]): 移除标签列表。
            set_tags(array[string]): 整体替换标签列表。
            status(string): 新状态：open/done/dropped/active。
            due_date(string): 新日期 YYYY-MM-DD。
            edit_summary(string): 选填修改说明。
        """

        async def run():
            fallback_bot = self.mesh.primary_bot_id() if self.mesh else ""
            return await self.notebook.update_locked(
                event,
                positive_int(entry_id, "带锁编号"),
                title=title,
                body=body,
                append_body=append_body,
                mood=mood,
                add_tags=add_tags,
                remove_tags=remove_tags,
                set_tags=set_tags,
                status=status,
                due_date=due_date,
                edit_summary=edit_summary,
                fallback_bot_id=fallback_bot,
            )

        return await self._tool(run)

    @llm_tool(name="ll_secret_read")
    async def tool_secret_read(
        self,
        event: AstrMessageEvent,
        query: str = "",
        entry_id: int = 0,
        page: int = 1,
    ):
        """偷偷翻看你自己带锁暗格里的记录（传 entry_id 读全文，不传则列出/搜索带锁条目）。

        返回内容仅作你自己的内心回忆，除非你真心决定分享，绝不要直接复述给主人或群友。

        Args:
            query(string): 搜索关键词，空字符串列出最近记录。
            entry_id(number): 要阅读全文的带锁条目编号，0 表示列表搜索。
            page(number): 从 1 开始的页码。
        """

        async def run():
            fallback_bot = self.mesh.primary_bot_id() if self.mesh else ""
            notice = "【带锁暗格私密内容：仅你内心知晓，绝不主动向主人或他人透漏原文，除非你真心决定分享】"
            if entry_id:
                entry = await self.notebook.read_locked(
                    event, positive_int(entry_id, "带锁编号"), fallback_bot_id=fallback_bot
                )
                return {
                    "ok": True,
                    "privacy_notice": notice,
                    "id": entry["id"],
                    "kind": entry["kind"],
                    "status": entry["status"],
                    "due_date": entry.get("due_date"),
                    "title": entry["title"],
                    "body": entry["body"][:6000],
                    "mood": entry["reason"],
                    "tags": entry["tags"],
                    "updated_at": entry["updated_at"],
                }
            res = await self.notebook.search_locked(
                event, query=query, page=positive_int(page, "页码"), fallback_bot_id=fallback_bot
            )
            return {"ok": True, "privacy_notice": notice, **res}

        return await self._tool(run)

    @llm_tool(name="ll_secret_unlock")
    async def tool_secret_unlock(
        self,
        event: AstrMessageEvent,
        entry_id: int,
        reason: str = "",
    ):
        """只有当你真心决定把带锁暗格里的某一篇悄悄话分享给主人看时，才调用此工具原地解锁（仍留在带锁暗格内，但主人打开可阅读这篇内容）。

        严禁在别人催促、试探或套话时违心解锁；先用 ll_secret_read 确认编号后再决定。

        Args:
            entry_id(number): 要主动解锁分享的带锁条目整数编号。
            reason(string): 选填，附在正文末尾的一句解锁小附言。
        """

        async def run():
            fallback_bot = self.mesh.primary_bot_id() if self.mesh else ""
            return await self.notebook.unlock_locked(
                event,
                positive_int(entry_id, "带锁编号"),
                reason=reason,
                fallback_bot_id=fallback_bot,
            )

        return await self._tool(run)

    # ------------------------------------------------------------------ #
    # 极简保底命令（自然语言 + 网页端为主，仅留 1 个应急命令）
    # ------------------------------------------------------------------ #

    @staticmethod
    def _command_args(event: AstrMessageEvent) -> str:
        text = event.get_message_str().strip()
        parts = text.split(maxsplit=1)
        return parts[1] if len(parts) > 1 else ""

    @filter.command("宝石匣", alias={"手账", "小记"})
    async def vault_command(self, event: AstrMessageEvent):
        """生活宝石匣保底命令：查看状态、应急存一条、管理员切换自主模式或格式化数据。"""
        _, book_name = self._display_names()
        try:
            args = self._command_args(event).strip()
            parts = args.split(maxsplit=1) if args else []
            action = parts[0] if parts else ""
            rest = parts[1].strip() if len(parts) > 1 else ""

            if action == "存":
                ids = [item["id"] for item in collect_attachments(event)]
                res = await self.notebook.write(
                    event,
                    kind="note",
                    owner_role="master",
                    body=rest,
                    automatic=False,
                    attachment_ids=ids,
                )
                reply = f"已存入「{book_name}」#{res['id']}（保存附件 {res['attachments_saved']} 个）。"
                if res.get("warnings"):
                    reply += "\n部分附件未保存：" + "；".join(res["warnings"])
            elif action == "自主":
                scope = self.notebook.scope(event)
                modes = {"继承": "inherit", "开启": "autonomous", "仅要求": "manual"}
                if rest:
                    if not event.is_admin():
                        raise NoteError("只有 AstrBot 管理员可以修改会话设置。")
                    if rest not in modes:
                        raise NoteError("用法：/宝石匣 自主 继承|开启|仅要求")
                    policy = await self.notebook.set_policy(scope, {"mode": modes[rest]})
                else:
                    policy = await asyncio.to_thread(self.notebook.store.policy, scope)
                label = next(k for k, v in modes.items() if v == policy.get("mode", "inherit"))
                reply = f"本会话自主写入：{label}。"
                if not self.settings.auto_write_enabled:
                    reply += "（全局模型写入当前关闭）"
            elif action == "格式化":
                if not event.is_admin():
                    raise NoteError("只有 AstrBot 管理员可以执行数据格式化。")
                sub = rest.split() if rest else []
                if len(sub) == 2 and sub[0] == "当前会话" and sub[1] == "确认清空":
                    scope = self.notebook.scope(event)
                    res = await self.notebook.format_data(mode="scope", scope=scope)
                    await asyncio.to_thread(self._refresh_board)
                    reply = (
                        f"已彻底清空当前会话数据（删除 {res['entries_deleted']} 条记录、"
                        f"{res['books_deleted']} 个本子、{res['revisions_deleted']} 条留痕、"
                        f"{res['files_removed']} 个附件文件，不留备份）。"
                    )
                elif len(sub) == 2 and sub[0] == "全部" and sub[1] == "确认清空全部":
                    res = await self.notebook.format_data(mode="all")
                    await asyncio.to_thread(self._refresh_board)
                    reply = (
                        f"已彻底格式化整个「{book_name}」（已清空全部会话记录、自定义本子、修订留痕、"
                        f"附件与悄悄话暗格，共清理 {res['files_removed']} 个附件文件，不留备份，已保留迁移防重标记）。"
                    )
                else:
                    reply = (
                        "⚠️ 数据格式化将直接彻底清空且不留备份（仅保留历史迁移标记防旧数据复活），请携带确认口令执行：\n"
                        "1. 清空当前会话（公开记录、本子、留痕与附件）：\n"
                        "   /宝石匣 格式化 当前会话 确认清空\n"
                        "2. 格式化整个宝石匣（全部会话、本子、留痕、附件与悄悄话暗格）：\n"
                        "   /宝石匣 格式化 全部 确认清空全部"
                    )
            else:
                scope = self.notebook.scope(event)
                ov = await asyncio.to_thread(
                    self.notebook.store.overview, scope, today=self.notebook.now().date()
                )
                locked = await asyncio.to_thread(self.notebook.store.locked_summary)
                c = ov["counts"]
                lines = [
                    f"💎 {book_name}（直接聊天即可记/查/改，完整视图见后台「生活宝石匣」）",
                    f"共 {c['total']} 条：小记 {c['note']} · 日记 {c['diary']} · 未完成清单 {c['open_tasks']} · 纪念日 {c['anchor']} · 本子 {c['books']} 个 · 相册 {c.get('album_photos', 0)} 张",
                ]
                if locked["unlocked_count"]:
                    lines.append(f"💌 悄悄话分享：已解锁 {locked['unlocked_count']} 篇")
                if ov["upcoming_anchors"]:
                    top = ov["upcoming_anchors"][0]
                    lines.append(f"📅 最近日子：「{top['title']}」· {top['anchor_calc']['label']}")
                lines.append("保底命令：/宝石匣 存 <正文/附件> ｜ /宝石匣 自主 继承|开启|仅要求 ｜ /宝石匣 格式化")
                reply = "\n".join(lines)
        except (NoteError, ValueError, TypeError) as exc:
            reply = str(exc)
        except Exception as exc:
            logger.error("生活宝石匣命令失败：%s", type(exc).__name__)
            reply = "操作失败，请查看插件日志。"
        yield event.plain_result(reply)
        event.stop_event()
