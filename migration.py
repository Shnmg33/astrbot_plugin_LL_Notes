"""生活宝石匣平滑无损数据迁移工具。

负责三类一次性自动迁徙（均只读源库、不删旧数据、幂等防重复）：
1. 旧版 `astrbot_plugin_luoxi_notes` 的 `notes.sqlite3`（使用 SQLite 在线 backup API 安全热拷贝）及 `attachments/`；
2. 旧版 `astrbot_plugin_life_memory` 遗留的 open `commitments`（promise/wish -> 清单，anniversary -> 纪念日）；
3. 旧版 `astrbot_plugin_life_schedule` 在 Hub 遗留的 open `schedule_pending_asks`（-> 清单·待问）。
"""
from __future__ import annotations

import re
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import LEGACY_PLUGIN_NAME

DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")


def migrate_legacy_luoxi_notes_dir(target_root: Path, *, legacy_root: Path | None = None) -> dict[str, Any]:
    """当新目录尚无 notes.sqlite3 时，安全热拷贝旧版 astrbot_plugin_luoxi_notes 的库与附件。"""
    target_root = Path(target_root)
    target_root.mkdir(parents=True, exist_ok=True)
    target_db = target_root / "notes.sqlite3"
    if target_db.is_file() and target_db.stat().st_size > 0:
        return {"migrated": False, "reason": "target_already_exists"}

    src_root = Path(legacy_root) if legacy_root else (target_root.parent / LEGACY_PLUGIN_NAME)
    src_db = src_root / "notes.sqlite3"
    if not src_db.is_file():
        return {"migrated": False, "reason": "no_legacy_db"}

    tmp_db = target_root / "notes.sqlite3.migrating"
    try:
        src_conn = sqlite3.connect(f"file:{src_db}?mode=ro", uri=True, timeout=10.0)
        dst_conn = sqlite3.connect(str(tmp_db), timeout=10.0)
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
            src_conn.close()
        tmp_db.replace(target_db)
    except Exception as exc:
        tmp_db.unlink(missing_ok=True)
        return {"migrated": False, "reason": f"backup_failed:{type(exc).__name__}"}

    copied_files = 0
    src_att = src_root / "attachments"
    dst_att = target_root / "attachments"
    if src_att.is_dir():
        dst_att.mkdir(parents=True, exist_ok=True)
        for item in src_att.iterdir():
            if item.is_file() and not item.is_symlink():
                dest = dst_att / item.name
                if not dest.exists():
                    shutil.copy2(item, dest)
                    copied_files += 1

    (target_root / ".migrated_from_luoxi_notes").write_text(
        f"source={src_root}\nattachments_copied={copied_files}\n",
        encoding="utf-8",
    )
    return {"migrated": True, "source": str(src_root), "attachments_copied": copied_files}


def migrate_legacy_memory_commitments(
    store: Any,
    *,
    target_scope: str,
    owner_id: str,
    now: datetime,
    settings: Any,
    memory_db_path: Path | None = None,
) -> dict[str, Any]:
    """将旧版 life_memory.sqlite3 中尚未完成的 commitments 一次性导入生活宝石匣。"""
    if not target_scope:
        return {"migrated": False, "reason": "no_target_scope", "count": 0}
    if store.get_kv("migrated_memory_commitments_v1") == "1":
        return {"migrated": False, "reason": "already_done", "count": 0}

    mem_db = Path(memory_db_path) if memory_db_path else (store.root.parent / "astrbot_plugin_life_memory" / "life_memory.sqlite3")
    if not mem_db.is_file():
        return {"migrated": False, "reason": "no_memory_db", "count": 0}

    imported = 0
    try:
        conn = sqlite3.connect(f"file:{mem_db}?mode=ro", uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "commitments" not in tables:
                store.set_kv("migrated_memory_commitments_v1", "1")
                return {"migrated": False, "reason": "no_commitments_table", "count": 0}
            rows = conn.execute(
                "SELECT id, kind, who, summary, due_hint, evidence, source_scope "
                "FROM commitments WHERE status='open' ORDER BY id ASC LIMIT 200"
            ).fetchall()
        finally:
            conn.close()
    except Exception as exc:
        return {"migrated": False, "reason": f"read_error:{type(exc).__name__}", "count": 0}

    for r in rows:
        summary = str(r["summary"] or "").strip()
        if not summary:
            continue
        kind = str(r["kind"] or "promise").strip().lower()
        due_hint = str(r["due_hint"] or "").strip()
        evidence = str(r["evidence"] or "").strip()
        m_date = DATE_RE.search(due_hint) or DATE_RE.search(summary)
        due_date = m_date.group(1) if m_date else None
        source_ref = f"legacy_memory_commitment:{r['id']}"
        try:
            if kind == "anniversary":
                _, created = store.upsert_external_anchor(
                    scope=target_scope,
                    owner=owner_id or "migration",
                    subtype="anniversary",
                    title=summary[:120],
                    due_date=due_date,
                    body=evidence or due_hint,
                    owner_role="shared",
                    repeat="yearly",
                    tags=["纪念日", "历史迁移"],
                    source_ref=source_ref,
                    channel="migration",
                    now=now,
                    settings=settings,
                )
            else:
                subtype = "wish" if kind == "wish" else "todo"
                _, created = store.upsert_external_task(
                    scope=target_scope,
                    owner=owner_id or "migration",
                    subtype=subtype,
                    title=summary[:120],
                    body=evidence,
                    owner_role="shared",
                    due_date=due_date,
                    tags=["约定" if kind == "promise" else "心愿", "历史迁移"],
                    meta={"prefer_hint": due_hint, "who": str(r["who"] or "")},
                    source_ref=source_ref,
                    channel="migration",
                    now=now,
                    settings=settings,
                )
            if created:
                imported += 1
        except Exception:
            continue

    store.set_kv("migrated_memory_commitments_v1", "1")
    return {"migrated": True, "count": imported}


def migrate_legacy_schedule_asks(
    store: Any,
    *,
    core: Any,
    actor_id: str,
    target_scope: str,
    owner_id: str,
    now: datetime,
    settings: Any,
) -> dict[str, Any]:
    """将旧版 life_schedule 留在 Hub 中的 open schedule_pending_asks 一次性导入生活宝石匣「待问」。"""
    if not target_scope or core is None or not actor_id or not hasattr(core, "hub"):
        return {"migrated": False, "reason": "missing_context", "count": 0}
    kv_key = f"migrated_schedule_asks_v1:{actor_id}"
    if store.get_kv(kv_key) == "1":
        return {"migrated": False, "reason": "already_done", "count": 0}

    imported = 0
    try:
        rows = core.hub.list_records(
            world_id=core.world_id,
            collection="schedule_pending_asks",
            participant_actor_id=actor_id,
            viewer_actor_id=actor_id,
            include_private_self=True,
            include_scoped_self=True,
        )["records"]
    except Exception as exc:
        return {"migrated": False, "reason": f"hub_error:{type(exc).__name__}", "count": 0}

    for r in rows:
        data = r.get("data") or {}
        if str(data.get("status") or "open") != "open":
            continue
        title = str(data.get("title") or "").strip()
        if not title:
            continue
        try:
            _, created = store.upsert_external_task(
                scope=target_scope,
                owner=owner_id or actor_id,
                subtype="ask",
                title=title[:120],
                body=str(data.get("question") or "").strip(),
                owner_role="self",
                due_date=str(data.get("day") or "").strip() or None,
                tags=["待问", "历史迁移"],
                meta={
                    "target": str(data.get("target") or "主人")[:40],
                    "question": str(data.get("question") or title)[:240],
                    "prefer_hint": str(data.get("prefer_hint") or "")[:160],
                },
                source_ref=f"legacy_schedule_ask:{r.get('record_id', '')}",
                channel="migration",
                now=now,
                settings=settings,
            )
            if created:
                imported += 1
        except Exception:
            continue

    store.set_kv(kv_key, "1")
    return {"migrated": True, "count": imported}
