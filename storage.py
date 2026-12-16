"""生活宝石匣核心 SQLite 持久化引擎（Schema v4）。

安全与兼容红线：
1. 保留 entries 表核心字段（id, scope, owner, source_message, kind, diary_date, title, body,
   reason, tags, links, created_at, updated_at, deleted_at, locked），向后完全兼容
   life_memory / life_dream 的只读 SQL；
2. 所有公开查询与留痕接口硬编码 `locked=0`，带锁暗格（locked=1）物理隔离；
3. 覆盖修改正文或关键字段前自动记录修订留痕（entry_revisions），支持网页端回滚及主人手动删除留痕；
4. 旧版 luoxi_notes 数据库（user_version <= 3，含旧 CHECK 约束）在事务内平滑重建迁移，零数据丢失。
"""
from __future__ import annotations

import calendar
import hashlib
import json
import re
import sqlite3
import unicodedata
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from .config import (
    ANCHOR_REPEATS,
    ANCHOR_SUBTYPES,
    BOOK_TEMPLATES,
    DEFAULT_TEMPLATE_SCHEMAS,
    KINDS,
    OWNER_ROLES,
    STATUSES,
    TASK_SUBTYPES,
    NoteError,
)

SCHEMA_VERSION = 5
_UNSET = object()

WISH_TAGS = frozenset({"约定", "想做", "待办", "计划", "想看", "愿望", "提醒", "清单", "todo", "wish", "待问", "商量"})
WISH_HINT_RE = re.compile(r"(约定|想看|想去|想吃|想买|打算|下次|一起去|记得要|记得问|待办|计划|等.{0,10}问|找机会问|问一句|想问|商量)")


def comparable(text: str) -> str:
    return "".join(
        c for c in unicodedata.normalize("NFKC", str(text or "")).casefold()
        if unicodedata.category(c)[0] in "LN"
    )


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _extract_meta_search_text(meta: dict[str, Any]) -> str:
    """将结构化 meta 中的可搜索文本平铺，供 FTS5 全文检索。"""
    if not isinstance(meta, dict):
        return ""
    bits: list[str] = []
    for item in meta.get("checklist") or ():
        if isinstance(item, dict) and item.get("text"):
            bits.append(str(item["text"]))
    for key in ("target", "question", "mood", "done_note", "prefer_hint"):
        if meta.get(key):
            bits.append(str(meta[key]))
    fields = meta.get("fields")
    if isinstance(fields, dict):
        for k, v in fields.items():
            if v is not None and v != "":
                bits.append(f"{k}:{v}")
    return " ".join(bits)[:4000]


def _safe_date_in_year(year: int, month: int, day: int) -> date:
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(day, last_day))


def compute_anchor_state(due_date_str: str, repeat: str, today: date) -> dict[str, Any]:
    """计算纪念日 / 倒数日 / 重要节点的精准天数状态。"""
    if not due_date_str:
        return {
            "due_date": "",
            "repeat": repeat or "none",
            "next_date": "",
            "days_until": None,
            "days_since_origin": None,
            "years_elapsed": None,
            "is_today": False,
            "label": "未设日期",
        }
    try:
        origin = date.fromisoformat(due_date_str[:10])
    except ValueError:
        return {
            "due_date": due_date_str,
            "repeat": repeat or "none",
            "next_date": "",
            "days_until": None,
            "days_since_origin": None,
            "years_elapsed": None,
            "is_today": False,
            "label": "日期无效",
        }

    rep = repeat if repeat in ANCHOR_REPEATS else "none"
    days_since_origin = (today - origin).days if today >= origin else None

    if rep == "yearly":
        candidate = _safe_date_in_year(today.year, origin.month, origin.day)
        if candidate < today:
            candidate = _safe_date_in_year(today.year + 1, origin.month, origin.day)
        days_until = (candidate - today).days
        years_elapsed = candidate.year - origin.year if candidate.year >= origin.year else 0
        if days_until == 0:
            label = f"就是今天（第 {years_elapsed} 周年）" if years_elapsed > 0 else "就是今天"
        else:
            suffix = f"（第 {years_elapsed} 周年）" if years_elapsed > 0 else ""
            label = f"还有 {days_until} 天{suffix}"
        return {
            "due_date": origin.isoformat(),
            "repeat": rep,
            "next_date": candidate.isoformat(),
            "days_until": days_until,
            "days_since_origin": days_since_origin,
            "years_elapsed": years_elapsed,
            "is_today": days_until == 0,
            "label": label,
        }

    if rep == "monthly":
        candidate = _safe_date_in_year(today.year, today.month, origin.day)
        if candidate < today:
            ny = today.year + (1 if today.month == 12 else 0)
            nm = 1 if today.month == 12 else today.month + 1
            candidate = _safe_date_in_year(ny, nm, origin.day)
        days_until = (candidate - today).days
        label = "就是今天" if days_until == 0 else f"还有 {days_until} 天"
        return {
            "due_date": origin.isoformat(),
            "repeat": rep,
            "next_date": candidate.isoformat(),
            "days_until": days_until,
            "days_since_origin": days_since_origin,
            "years_elapsed": None,
            "is_today": days_until == 0,
            "label": label,
        }

    days_until = (origin - today).days
    if days_until == 0:
        label = "就是今天"
    elif days_until > 0:
        label = f"倒数 {days_until} 天"
    else:
        label = f"已过去 {abs(days_until)} 天"
    return {
        "due_date": origin.isoformat(),
        "repeat": "none",
        "next_date": origin.isoformat(),
        "days_until": days_until,
        "days_since_origin": days_since_origin,
        "years_elapsed": None,
        "is_today": days_until == 0,
        "label": label,
    }


def _topic_tokens(text: str) -> set[str]:
    clean = re.sub(r"[\s，。、？！：；（）()【】\[\]「」『』·\-_]+", " ", str(text or "").lower())
    clean = re.sub(r"^(?:问(?:一下|一句|问)?(?:主人|妹妹|他|她)?|想问|记得问|顺口问|约定|心愿|待办)[:：\s]*", "", clean).strip()
    tokens: set[str] = set()
    for part in clean.split():
        if len(part) >= 2:
            tokens.add(part)
        if len(part) >= 3 and re.search(r"[\u4e00-\u9fff]", part):
            for i in range(len(part) - 1):
                tokens.add(part[i : i + 2])
    return tokens


def titles_similar(a: str, b: str) -> bool:
    ca, cb = comparable(a), comparable(b)
    if not ca or not cb:
        return False
    if ca == cb or (min(len(ca), len(cb)) >= 4 and (ca in cb or cb in ca)):
        return True
    ta, tb = _topic_tokens(a), _topic_tokens(b)
    if not ta or not tb:
        return False
    inter = len(ta & tb)
    denom = min(len(ta), len(tb))
    return denom > 0 and (inter / denom) >= 0.6


class NotebookStore:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.db_path = self.root / "notes.sqlite3"
        self.fts_enabled = False
        self._init_schema()

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.db_path, timeout=15)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            with db:
                yield db
        finally:
            db.close()

    def _init_schema(self) -> None:
        conn = sqlite3.connect(self.db_path, timeout=15)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=15000")
            ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
            existing_tables = {
                r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }

            if "entries" not in existing_tables:
                conn.execute("PRAGMA foreign_keys=ON")
                with conn:
                    self._create_v4_tables(conn)
                    self._init_fts(conn)
                    conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            elif ver < 4:
                # 安全事务重建 entries 以解除旧版 CHECK(kind IN ('note','diary')) 限制并补齐全部新表新列
                conn.execute("PRAGMA foreign_keys=OFF")
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    self._migrate_to_v4(conn, existing_tables)
                    self._init_fts(conn, force_rebuild=True)
                    conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
                finally:
                    conn.execute("PRAGMA foreign_keys=ON")
            elif ver < SCHEMA_VERSION:
                # v4 -> v5 仅增量创建独立相册表，绝不重建已有 entries 表
                conn.execute("PRAGMA foreign_keys=ON")
                with conn:
                    self._ensure_aux_tables(conn)
                    self._init_fts(conn)
                    conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            else:
                conn.execute("PRAGMA foreign_keys=ON")
                with conn:
                    self._ensure_aux_tables(conn)
                    self._init_fts(conn)
        finally:
            conn.close()

    def _ensure_aux_tables(self, db: sqlite3.Connection) -> None:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS books (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                scope TEXT NOT NULL,
                slug TEXT NOT NULL,
                name TEXT NOT NULL,
                icon TEXT NOT NULL DEFAULT '📘',
                template TEXT NOT NULL DEFAULT 'free'
                    CHECK(template IN ('free','collection','habit','ledger','custom')),
                description TEXT NOT NULL DEFAULT '',
                fields_schema_json TEXT NOT NULL DEFAULT '[]',
                archived INTEGER NOT NULL DEFAULT 0,
                sort_order INTEGER NOT NULL DEFAULT 0,
                sync_scope TEXT NOT NULL DEFAULT 'local',
                origin_actor TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(scope, slug)
            );
            CREATE INDEX IF NOT EXISTS idx_books_scope ON books(scope, archived, sort_order, id);

            CREATE TABLE IF NOT EXISTS attachments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                entry_id INTEGER NOT NULL REFERENCES entries(id),
                kind TEXT NOT NULL,
                name TEXT NOT NULL,
                stored_name TEXT NOT NULL UNIQUE,
                size INTEGER NOT NULL,
                sha256 TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS writes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                scope TEXT NOT NULL,
                entry_id INTEGER NOT NULL REFERENCES entries(id),
                token TEXT,
                automatic INTEGER NOT NULL,
                day TEXT NOT NULL,
                timestamp REAL NOT NULL,
                channel TEXT,
                UNIQUE(scope, token)
            );
            CREATE INDEX IF NOT EXISTS idx_writes_quota
                ON writes(scope, automatic, day, timestamp);

            CREATE TABLE IF NOT EXISTS entry_revisions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                entry_id INTEGER NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
                scope TEXT NOT NULL,
                locked INTEGER NOT NULL DEFAULT 0,
                version INTEGER NOT NULL,
                title TEXT NOT NULL,
                body TEXT NOT NULL,
                reason TEXT NOT NULL DEFAULT '',
                tags TEXT NOT NULL DEFAULT '[]',
                links TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL DEFAULT 'active',
                due_date TEXT,
                meta_json TEXT NOT NULL DEFAULT '{}',
                editor TEXT NOT NULL DEFAULT 'model',
                edit_summary TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_revisions_entry
                ON entry_revisions(entry_id, locked, version DESC, id DESC);

            CREATE TABLE IF NOT EXISTS session_settings (
                scope TEXT PRIMARY KEY,
                policy TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS kv_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS albums (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                scope TEXT NOT NULL,
                slug TEXT NOT NULL,
                name TEXT NOT NULL,
                icon TEXT NOT NULL DEFAULT '🖼️',
                description TEXT NOT NULL DEFAULT '',
                sort_order INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(scope, slug)
            );
            CREATE INDEX IF NOT EXISTS idx_albums_scope
                ON albums(scope, sort_order, id);

            CREATE TABLE IF NOT EXISTS album_photos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                scope TEXT NOT NULL,
                album_id INTEGER REFERENCES albums(id) ON DELETE SET NULL,
                owner TEXT NOT NULL DEFAULT '',
                owner_role TEXT NOT NULL DEFAULT 'self' CHECK(owner_role IN ('self','master','shared')),
                title TEXT NOT NULL DEFAULT '',
                caption TEXT NOT NULL DEFAULT '',
                tags TEXT NOT NULL DEFAULT '[]',
                taken_date TEXT NOT NULL DEFAULT '',
                name TEXT NOT NULL,
                stored_name TEXT NOT NULL UNIQUE,
                size INTEGER NOT NULL,
                sha256 TEXT NOT NULL,
                channel TEXT NOT NULL DEFAULT 'web',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_album_photos_scope
                ON album_photos(scope, album_id, created_at DESC, id DESC);
            CREATE INDEX IF NOT EXISTS idx_album_photos_date
                ON album_photos(scope, taken_date DESC, id DESC);
            """
        )

    def _create_v4_tables(self, db: sqlite3.Connection) -> None:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS books (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                scope TEXT NOT NULL,
                slug TEXT NOT NULL,
                name TEXT NOT NULL,
                icon TEXT NOT NULL DEFAULT '📘',
                template TEXT NOT NULL DEFAULT 'free'
                    CHECK(template IN ('free','collection','habit','ledger','custom')),
                description TEXT NOT NULL DEFAULT '',
                fields_schema_json TEXT NOT NULL DEFAULT '[]',
                archived INTEGER NOT NULL DEFAULT 0,
                sort_order INTEGER NOT NULL DEFAULT 0,
                sync_scope TEXT NOT NULL DEFAULT 'local',
                origin_actor TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(scope, slug)
            );

            CREATE TABLE IF NOT EXISTS entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                scope TEXT NOT NULL,
                owner TEXT NOT NULL,
                source_message TEXT NOT NULL,
                kind TEXT NOT NULL CHECK(kind IN ('note','diary','task','anchor','custom')),
                subtype TEXT NOT NULL DEFAULT '',
                book_id INTEGER REFERENCES books(id) ON DELETE SET NULL,
                owner_role TEXT NOT NULL DEFAULT 'self' CHECK(owner_role IN ('self','master','shared')),
                status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('open','done','dropped','active','archived')),
                diary_date TEXT,
                due_date TEXT,
                title TEXT NOT NULL,
                body TEXT NOT NULL,
                reason TEXT NOT NULL,
                tags TEXT NOT NULL,
                links TEXT NOT NULL,
                meta_json TEXT NOT NULL DEFAULT '{}',
                sync_scope TEXT NOT NULL DEFAULT 'local',
                origin_actor TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                deleted_at TEXT,
                locked INTEGER NOT NULL DEFAULT 0
            );
            """
        )
        self._create_entry_indexes(db)
        self._ensure_aux_tables(db)

    def _create_entry_indexes(self, db: sqlite3.Connection) -> None:
        db.executescript(
            """
            CREATE INDEX IF NOT EXISTS idx_entries_scope ON entries(scope, id);
            CREATE UNIQUE INDEX IF NOT EXISTS idx_diary_day
                ON entries(scope, diary_date)
                WHERE kind='diary' AND locked=0 AND deleted_at IS NULL;
            CREATE INDEX IF NOT EXISTS idx_entries_locked
                ON entries(scope, locked, deleted_at, updated_at);
            CREATE INDEX IF NOT EXISTS idx_entries_kind_status
                ON entries(scope, locked, deleted_at, kind, status, updated_at);
            CREATE INDEX IF NOT EXISTS idx_entries_book
                ON entries(scope, locked, deleted_at, book_id, updated_at);
            CREATE INDEX IF NOT EXISTS idx_entries_due
                ON entries(scope, locked, deleted_at, due_date);
            """
        )

    def _migrate_to_v4(self, db: sqlite3.Connection, existing_tables: set[str]) -> None:
        self._ensure_aux_tables(db)
        old_cols = {r["name"] for r in db.execute("PRAGMA table_info(entries)").fetchall()}
        if "writes" in existing_tables:
            w_cols = {r["name"] for r in db.execute("PRAGMA table_info(writes)").fetchall()}
            if "channel" not in w_cols:
                db.execute("ALTER TABLE writes ADD COLUMN channel TEXT")

        db.execute("DROP TABLE IF EXISTS entries_v4_tmp")
        db.execute(
            """
            CREATE TABLE entries_v4_tmp (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                scope TEXT NOT NULL,
                owner TEXT NOT NULL,
                source_message TEXT NOT NULL,
                kind TEXT NOT NULL CHECK(kind IN ('note','diary','task','anchor','custom')),
                subtype TEXT NOT NULL DEFAULT '',
                book_id INTEGER REFERENCES books(id) ON DELETE SET NULL,
                owner_role TEXT NOT NULL DEFAULT 'self' CHECK(owner_role IN ('self','master','shared')),
                status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('open','done','dropped','active','archived')),
                diary_date TEXT,
                due_date TEXT,
                title TEXT NOT NULL,
                body TEXT NOT NULL,
                reason TEXT NOT NULL,
                tags TEXT NOT NULL,
                links TEXT NOT NULL,
                meta_json TEXT NOT NULL DEFAULT '{}',
                sync_scope TEXT NOT NULL DEFAULT 'local',
                origin_actor TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                deleted_at TEXT,
                locked INTEGER NOT NULL DEFAULT 0
            )
            """
        )

        locked_expr = "COALESCE(locked, 0)" if "locked" in old_cols else "0"
        subtype_expr = "COALESCE(subtype, '')" if "subtype" in old_cols else "''"
        book_expr = "book_id" if "book_id" in old_cols else "NULL"
        owner_role_expr = "COALESCE(owner_role, 'self')" if "owner_role" in old_cols else "'self'"
        status_expr = "COALESCE(status, 'active')" if "status" in old_cols else "'active'"
        due_expr = "due_date" if "due_date" in old_cols else "NULL"
        meta_expr = "COALESCE(meta_json, '{}')" if "meta_json" in old_cols else "'{}'"
        sync_expr = "COALESCE(sync_scope, 'local')" if "sync_scope" in old_cols else "'local'"
        origin_expr = "COALESCE(origin_actor, '')" if "origin_actor" in old_cols else "''"

        db.execute(
            f"""
            INSERT INTO entries_v4_tmp (
                id, scope, owner, source_message, kind, subtype, book_id, owner_role,
                status, diary_date, due_date, title, body, reason, tags, links,
                meta_json, sync_scope, origin_actor, created_at, updated_at, deleted_at, locked
            )
            SELECT
                id, scope, owner, source_message, kind, {subtype_expr}, {book_expr}, {owner_role_expr},
                {status_expr}, diary_date, {due_expr}, title, body, reason, tags, links,
                {meta_expr}, {sync_expr}, {origin_expr}, created_at, updated_at, deleted_at, {locked_expr}
            FROM entries
            """
        )
        db.execute("DROP TABLE entries")
        db.execute("ALTER TABLE entries_v4_tmp RENAME TO entries")
        self._create_entry_indexes(db)

    def _init_fts(self, db: sqlite3.Connection, *, force_rebuild: bool = False) -> None:
        """初始化 SQLite FTS5 trigram 全文索引（仅索引 locked=0 且未删除条目）。"""
        try:
            if force_rebuild:
                db.execute("DROP TABLE IF EXISTS entries_fts")
            else:
                # 若旧表列定义缺少 meta_text，则重建
                row = db.execute(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name='entries_fts'"
                ).fetchone()
                if row and "meta_text" not in str(row["sql"] or ""):
                    db.execute("DROP TABLE IF EXISTS entries_fts")
            db.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS entries_fts USING fts5("
                "title, body, reason, tags, links, meta_text, tokenize='trigram')"
            )
            self.fts_enabled = True
            missing = db.execute(
                "SELECT id, title, body, reason, tags, links, meta_json FROM entries "
                "WHERE locked=0 AND deleted_at IS NULL "
                "AND id NOT IN (SELECT rowid FROM entries_fts)"
            ).fetchall()
            for r in missing:
                meta_text = _extract_meta_search_text(json.loads(r["meta_json"] or "{}"))
                self._fts_upsert(db, r["id"], r["title"], r["body"], r["reason"], r["tags"], r["links"], meta_text)
        except sqlite3.OperationalError:
            self.fts_enabled = False

    def _fts_upsert(
        self,
        db: sqlite3.Connection,
        entry_id: int,
        title: str,
        body: str,
        reason: str,
        tags_json: str,
        links_json: str,
        meta_text: str = "",
    ) -> None:
        if not self.fts_enabled:
            return
        try:
            db.execute("DELETE FROM entries_fts WHERE rowid=?", (entry_id,))
            db.execute(
                "INSERT INTO entries_fts(rowid, title, body, reason, tags, links, meta_text) VALUES(?,?,?,?,?,?,?)",
                (entry_id, title, body, reason, tags_json, links_json, meta_text),
            )
        except sqlite3.OperationalError:
            pass

    def _fts_delete(self, db: sqlite3.Connection, entry_id: int) -> None:
        if not self.fts_enabled:
            return
        try:
            db.execute("DELETE FROM entries_fts WHERE rowid=?", (entry_id,))
        except sqlite3.OperationalError:
            pass

    # ------------------------------------------------------------------ #
    # KV Meta & Policy
    # ------------------------------------------------------------------ #

    def get_kv(self, key: str, default: str = "") -> str:
        with self.connect() as db:
            row = db.execute("SELECT value FROM kv_meta WHERE key=?", (key,)).fetchone()
            return str(row["value"]) if row else default

    def set_kv(self, key: str, value: str) -> None:
        with self.connect() as db:
            db.execute(
                "INSERT INTO kv_meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, str(value)),
            )

    @staticmethod
    def token(source: str, payload: dict) -> str | None:
        if not source:
            return None
        data = json.dumps([source, payload], ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(data.encode()).hexdigest()

    def previous_write(self, scope: str, token: str | None) -> int | None:
        if not token:
            return None
        with self.connect() as db:
            row = db.execute(
                "SELECT entry_id FROM writes WHERE scope=? AND token=?",
                (scope, token),
            ).fetchone()
        return int(row[0]) if row else None

    @staticmethod
    def _policy(db: sqlite3.Connection, scope: str) -> dict:
        row = db.execute("SELECT policy FROM session_settings WHERE scope=?", (scope,)).fetchone()
        return json.loads(row["policy"]) if row else {}

    def policy(self, scope: str) -> dict:
        with self.connect() as db:
            return self._policy(db, scope)

    def set_policy(self, scope: str, patch: dict) -> dict:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            policy = self._policy(db, scope)
            for key, value in patch.items():
                if value is None or value == "inherit":
                    policy.pop(key, None)
                else:
                    policy[key] = value
            if policy:
                db.execute(
                    "INSERT INTO session_settings VALUES(?,?) "
                    "ON CONFLICT(scope) DO UPDATE SET policy=excluded.policy",
                    (scope, json.dumps(policy)),
                )
            else:
                db.execute("DELETE FROM session_settings WHERE scope=?", (scope,))
        return policy

    @staticmethod
    def _allow_model(policy: dict, channel: str, settings: Any) -> None:
        if channel in ("manual", "web", "migration"):
            return
        if channel in ("schedule", "organize", "secret", "memory_bridge", "ask_bridge"):
            if not settings.auto_write_enabled:
                raise NoteError("模型写入已关闭；可在网页端或使用 /宝石匣 存 手动记录。")
            return
        if not settings.auto_write_enabled:
            raise NoteError("模型写入已关闭；可在网页端或使用 /宝石匣 存 手动记录。")
        if policy.get("mode") == "manual" and channel != "requested":
            raise NoteError("本会话只记录用户明确要求保存的内容。")

    def _quota(self, db: sqlite3.Connection, scope: str, kind: str, now: datetime, settings: Any, policy: dict) -> None:
        day = now.date().isoformat()
        quota_bucket = "diary" if kind == "diary" else "note"
        limit = policy.get(f"{quota_bucket}_limit", settings.auto_write_daily_limit)
        cooldown = policy.get(f"{quota_bucket}_cooldown", settings.auto_write_cooldown_seconds)
        if quota_bucket == "diary":
            kind_clause = "e.kind='diary'"
        else:
            kind_clause = "e.kind!='diary'"
        clauses = (
            f"FROM writes w JOIN entries e ON e.id=w.entry_id "
            f"WHERE w.scope=? AND w.automatic=1 AND {kind_clause} "
        )
        count = db.execute("SELECT COUNT(*) " + clauses + "AND w.day=?", (scope, day)).fetchone()[0]
        if count >= limit:
            raise NoteError("本会话今天此类记录的自主写入次数已达上限。")
        last = db.execute("SELECT MAX(w.timestamp) " + clauses, (scope,)).fetchone()[0]
        if last is not None and cooldown > 0:
            remaining = cooldown - (now.timestamp() - last)
            if remaining > 0:
                raise NoteError(f"自主写入冷却中，请在 {int(remaining) + 1} 秒后再试。")

    def check_write(self, scope: str, kind: str, entry_id: int, now: datetime, settings: Any, channel: str) -> None:
        with self.connect() as db:
            policy = self._policy(db, scope)
            self._allow_model(policy, channel, settings)
            if channel in ("chat", "wakeup"):
                if entry_id:
                    row = db.execute(
                        "SELECT kind FROM entries WHERE scope=? AND id=? AND locked=0",
                        (scope, entry_id),
                    ).fetchone()
                    if row:
                        kind = row["kind"]
                self._quota(db, scope, kind, now, settings, policy)

    # ------------------------------------------------------------------ #
    # 自定义小本子（books）
    # ------------------------------------------------------------------ #

    @staticmethod
    def _slugify(name: str) -> str:
        clean = re.sub(r"[\s/\\:?#*\"<>|]+", "-", str(name or "").strip().lower()).strip("-")
        if not clean:
            clean = hashlib.sha1(str(name).encode("utf-8")).hexdigest()[:10]
        return clean[:64]

    @staticmethod
    def _book_row(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["fields_schema"] = json.loads(d.pop("fields_schema_json", "[]") or "[]")
        d["archived"] = bool(d.get("archived"))
        return d

    def list_books(self, scope: str, *, include_archived: bool = False) -> list[dict[str, Any]]:
        where = ["b.scope=?"]
        args: list[Any] = [scope]
        if not include_archived:
            where.append("b.archived=0")
        with self.connect() as db:
            rows = db.execute(
                f"SELECT b.*, "
                f"(SELECT COUNT(*) FROM entries e WHERE e.book_id=b.id AND e.locked=0 AND e.deleted_at IS NULL) AS entry_count "
                f"FROM books b WHERE {' AND '.join(where)} ORDER BY b.archived ASC, b.sort_order ASC, b.id ASC",
                args,
            ).fetchall()
        return [self._book_row(r) for r in rows]

    def get_book(self, scope: str, book_id: int) -> dict[str, Any]:
        with self.connect() as db:
            row = db.execute(
                "SELECT b.*, "
                "(SELECT COUNT(*) FROM entries e WHERE e.book_id=b.id AND e.locked=0 AND e.deleted_at IS NULL) AS entry_count "
                "FROM books b WHERE b.scope=? AND b.id=?",
                (scope, int(book_id)),
            ).fetchone()
            if not row:
                raise NoteError("这个小本子不存在或不属于当前会话。")
            return self._book_row(row)

    def find_book_by_name(self, scope: str, name_or_slug: str) -> dict[str, Any] | None:
        key = str(name_or_slug or "").strip()
        if not key:
            return None
        comp = comparable(key)
        with self.connect() as db:
            rows = db.execute(
                "SELECT b.*, "
                "(SELECT COUNT(*) FROM entries e WHERE e.book_id=b.id AND e.locked=0 AND e.deleted_at IS NULL) AS entry_count "
                "FROM books b WHERE b.scope=? ORDER BY b.archived ASC, b.id ASC",
                (scope,),
            ).fetchall()
        for r in rows:
            if r["name"].casefold() == key.casefold() or r["slug"].casefold() == key.casefold() or comparable(r["name"]) == comp:
                return self._book_row(r)
        return None

    def create_book(
        self,
        scope: str,
        *,
        name: str,
        icon: str = "📘",
        template: str = "free",
        description: str = "",
        fields_schema: list[dict[str, Any]] | None = None,
        now: datetime,
        max_books: int = 30,
        origin_actor: str = "",
    ) -> tuple[dict[str, Any], bool]:
        if template not in BOOK_TEMPLATES:
            raise NoteError(f"本子模板无效，可选：{', '.join(sorted(BOOK_TEMPLATES))}。")
        existing = self.find_book_by_name(scope, name)
        if existing:
            if existing["archived"]:
                # 若存在同名已归档本子则直接激活复用
                return self.update_book(scope, existing["id"], archived=False, now=now), False
            return existing, False

        schema = fields_schema if fields_schema is not None else list(DEFAULT_TEMPLATE_SCHEMAS.get(template, []))
        stamp = now.isoformat(timespec="microseconds")
        base_slug = self._slugify(name)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            active_cnt = db.execute(
                "SELECT COUNT(*) FROM books WHERE scope=? AND archived=0", (scope,)
            ).fetchone()[0]
            if active_cnt >= max_books:
                raise NoteError(f"当前会话活跃小本子已达上限（{max_books} 个），请先归档旧本子或复用已有本子。")
            slug = base_slug
            suffix = 2
            while db.execute("SELECT 1 FROM books WHERE scope=? AND slug=?", (scope, slug)).fetchone():
                slug = f"{base_slug[:56]}-{suffix}"
                suffix += 1
            cur = db.execute(
                "INSERT INTO books(scope, slug, name, icon, template, description, fields_schema_json, "
                "archived, sort_order, sync_scope, origin_actor, created_at, updated_at) "
                "VALUES(?,?,?,?,?,?,?,0,?,'local',?,?,?)",
                (
                    scope,
                    slug,
                    name,
                    icon or "📘",
                    template,
                    description,
                    json.dumps(schema, ensure_ascii=False),
                    int(active_cnt),
                    origin_actor,
                    stamp,
                    stamp,
                ),
            )
            book_id = int(cur.lastrowid)
        return self.get_book(scope, book_id), True

    def update_book(
        self,
        scope: str,
        book_id: int,
        *,
        name: str | None = None,
        icon: str | None = None,
        description: str | None = None,
        fields_schema: list[dict[str, Any]] | None = None,
        archived: bool | None = None,
        now: datetime,
    ) -> dict[str, Any]:
        stamp = now.isoformat(timespec="microseconds")
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM books WHERE scope=? AND id=?", (scope, int(book_id))).fetchone()
            if not row:
                raise NoteError("这个小本子不存在或不属于当前会话。")
            new_name = name if name is not None else row["name"]
            new_icon = icon if icon is not None else row["icon"]
            new_desc = description if description is not None else row["description"]
            new_schema = (
                json.dumps(fields_schema, ensure_ascii=False)
                if fields_schema is not None
                else row["fields_schema_json"]
            )
            new_archived = int(archived) if archived is not None else int(row["archived"])
            db.execute(
                "UPDATE books SET name=?, icon=?, description=?, fields_schema_json=?, archived=?, updated_at=? "
                "WHERE scope=? AND id=?",
                (new_name, new_icon, new_desc, new_schema, new_archived, stamp, scope, int(book_id)),
            )
        return self.get_book(scope, int(book_id))

    def book_summary(self, scope: str, book_id: int, *, month: str = "") -> dict[str, Any]:
        """为自定义本子（特别是轻账本/收藏/打卡本）生成聚合摘要。"""
        book = self.get_book(scope, book_id)
        with self.connect() as db:
            rows = db.execute(
                "SELECT id, title, status, due_date, meta_json, created_at, updated_at "
                "FROM entries WHERE scope=? AND book_id=? AND locked=0 AND deleted_at IS NULL "
                "ORDER BY updated_at DESC, id DESC",
                (scope, int(book_id)),
            ).fetchall()

        total = len(rows)
        summary: dict[str, Any] = {"book": book, "total": total}
        tpl = book["template"]
        if tpl == "ledger":
            expense = 0.0
            income = 0.0
            by_cat: dict[str, float] = {}
            matched = 0
            for r in rows:
                d_str = str(r["due_date"] or r["created_at"] or "")[:7]
                if month and d_str != month:
                    continue
                matched += 1
                fields = (json.loads(r["meta_json"] or "{}")).get("fields") or {}
                try:
                    amt = float(fields.get("amount") or 0)
                except (TypeError, ValueError):
                    amt = 0.0
                direction = str(fields.get("direction") or "支出")
                cat = str(fields.get("category") or "其他")
                if direction == "收入":
                    income += amt
                else:
                    expense += amt
                    by_cat[cat] = round(by_cat.get(cat, 0.0) + amt, 2)
            summary["ledger"] = {
                "month": month,
                "count": matched,
                "expense": round(expense, 2),
                "income": round(income, 2),
                "net": round(income - expense, 2),
                "by_category": by_cat,
            }
        elif tpl == "collection":
            by_progress: dict[str, int] = {}
            ratings: list[float] = []
            for r in rows:
                fields = (json.loads(r["meta_json"] or "{}")).get("fields") or {}
                prog = str(fields.get("progress") or "未标进度")
                by_progress[prog] = by_progress.get(prog, 0) + 1
                try:
                    rt = float(fields.get("rating"))
                    if rt > 0:
                        ratings.append(rt)
                except (TypeError, ValueError):
                    pass
            summary["collection"] = {
                "by_progress": by_progress,
                "avg_rating": round(sum(ratings) / len(ratings), 2) if ratings else None,
            }
        elif tpl == "habit":
            done_days: set[str] = set()
            for r in rows:
                fields = (json.loads(r["meta_json"] or "{}")).get("fields") or {}
                if fields.get("done_flag", True):
                    done_days.add(str(r["due_date"] or r["created_at"] or "")[:10])
            summary["habit"] = {"checked_days": len(done_days), "recent_days": sorted(done_days, reverse=True)[:14]}
        return summary

    # ------------------------------------------------------------------ #
    # 修订留痕（entry_revisions）— 覆写自动快照、回滚、主人手动删除
    # ------------------------------------------------------------------ #

    def _record_revision(
        self,
        db: sqlite3.Connection,
        row: sqlite3.Row,
        *,
        editor: str,
        edit_summary: str,
        now: datetime,
        max_revisions: int = 50,
    ) -> int:
        entry_id = int(row["id"])
        locked = int(row["locked"])
        max_ver_row = db.execute(
            "SELECT COALESCE(MAX(version), 0) FROM entry_revisions WHERE entry_id=?",
            (entry_id,),
        ).fetchone()
        next_ver = int(max_ver_row[0]) + 1
        cur = db.execute(
            "INSERT INTO entry_revisions("
            "entry_id, scope, locked, version, title, body, reason, tags, links, "
            "status, due_date, meta_json, editor, edit_summary, created_at"
            ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                entry_id,
                row["scope"],
                locked,
                next_ver,
                row["title"],
                row["body"],
                row["reason"],
                row["tags"],
                row["links"],
                row["status"],
                row["due_date"],
                row["meta_json"],
                editor[:24],
                edit_summary[:200],
                now.isoformat(timespec="microseconds"),
            ),
        )
        rev_id = int(cur.lastrowid)
        # 裁剪超出上限的最旧留痕
        if max_revisions > 0:
            db.execute(
                "DELETE FROM entry_revisions WHERE entry_id=? AND id NOT IN ("
                "SELECT id FROM entry_revisions WHERE entry_id=? ORDER BY version DESC, id DESC LIMIT ?)",
                (entry_id, entry_id, int(max_revisions)),
            )
        return rev_id

    def list_revisions(self, scope: str, entry_id: int, *, limit: int = 50) -> list[dict[str, Any]]:
        """仅返回公开条目的修订留痕（硬编码 locked=0）。"""
        with self.connect() as db:
            exists = db.execute(
                "SELECT 1 FROM entries WHERE scope=? AND id=? AND locked=0",
                (scope, int(entry_id)),
            ).fetchone()
            if not exists:
                raise NoteError("这篇记录不存在或不属于当前会话。")
            rows = db.execute(
                "SELECT * FROM entry_revisions WHERE scope=? AND entry_id=? AND locked=0 "
                "ORDER BY version DESC, id DESC LIMIT ?",
                (scope, int(entry_id), max(1, min(200, int(limit)))),
            ).fetchall()
        return [
            {
                "id": int(r["id"]),
                "entry_id": int(r["entry_id"]),
                "version": int(r["version"]),
                "title": r["title"],
                "body": r["body"],
                "reason": r["reason"],
                "tags": json.loads(r["tags"] or "[]"),
                "links": json.loads(r["links"] or "[]"),
                "status": r["status"],
                "due_date": r["due_date"],
                "meta": json.loads(r["meta_json"] or "{}"),
                "editor": r["editor"],
                "edit_summary": r["edit_summary"],
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    def restore_revision(
        self,
        scope: str,
        entry_id: int,
        revision_id: int,
        *,
        now: datetime,
        max_revisions: int = 50,
    ) -> dict[str, Any]:
        """将公开条目回滚到指定修订版本（回滚前先为当前版本留痕）。"""
        stamp = now.isoformat(timespec="microseconds")
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute(
                "SELECT * FROM entries WHERE scope=? AND id=? AND locked=0 AND deleted_at IS NULL",
                (scope, int(entry_id)),
            ).fetchone()
            if not current:
                raise NoteError("这篇记录不存在、已删除或不可编辑。")
            rev = db.execute(
                "SELECT * FROM entry_revisions WHERE scope=? AND entry_id=? AND id=? AND locked=0",
                (scope, int(entry_id), int(revision_id)),
            ).fetchone()
            if not rev:
                raise NoteError("没有找到对应的修订留痕。")
            self._record_revision(
                db,
                current,
                editor="web",
                edit_summary=f"回滚至历史版本 v{rev['version']} 前自动备份",
                now=now,
                max_revisions=max_revisions,
            )
            db.execute(
                "UPDATE entries SET title=?, body=?, reason=?, tags=?, links=?, status=?, "
                "due_date=?, meta_json=?, updated_at=? WHERE scope=? AND id=? AND locked=0",
                (
                    rev["title"],
                    rev["body"],
                    rev["reason"],
                    rev["tags"],
                    rev["links"],
                    rev["status"],
                    rev["due_date"],
                    rev["meta_json"],
                    stamp,
                    scope,
                    int(entry_id),
                ),
            )
            meta_text = _extract_meta_search_text(json.loads(rev["meta_json"] or "{}"))
            self._fts_upsert(
                db, int(entry_id), rev["title"], rev["body"], rev["reason"], rev["tags"], rev["links"], meta_text
            )
            db.execute(
                "INSERT INTO writes(scope,entry_id,automatic,day,timestamp,channel) VALUES(?,?,0,?,?,'web_restore')",
                (scope, int(entry_id), now.date().isoformat(), now.timestamp()),
            )
        return self.get(scope, int(entry_id))

    def delete_revision(self, scope: str, entry_id: int, revision_id: int) -> bool:
        """主人手动删除单条公开修订留痕（硬编码 locked=0）。"""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            cur = db.execute(
                "DELETE FROM entry_revisions WHERE scope=? AND entry_id=? AND id=? AND locked=0",
                (scope, int(entry_id), int(revision_id)),
            )
            if cur.rowcount == 0:
                raise NoteError("没有找到可删除的修订记录。")
        return True

    def clear_revisions(self, scope: str, entry_id: int) -> int:
        """主人手动清空某条公开记录的全部修订留痕（硬编码 locked=0）。"""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            exists = db.execute(
                "SELECT 1 FROM entries WHERE scope=? AND id=? AND locked=0",
                (scope, int(entry_id)),
            ).fetchone()
            if not exists:
                raise NoteError("这篇记录不存在或不属于当前会话。")
            cur = db.execute(
                "DELETE FROM entry_revisions WHERE scope=? AND entry_id=? AND locked=0",
                (scope, int(entry_id)),
            )
            return int(cur.rowcount)

    # ------------------------------------------------------------------ #
    # 公开写入 / 续写 / 全能更新
    # ------------------------------------------------------------------ #

    def _existing_record(
        self,
        db: sqlite3.Connection,
        scope: str,
        old: sqlite3.Row | None,
        kind: str,
        title: str,
        body: str,
        tags: list[str],
        links: list[str],
        now: datetime,
        *,
        locked: int = 0,
    ) -> int | None:
        value = comparable(body)
        if old:
            rows = [old]
        elif kind in ("note", "task", "anchor", "custom"):
            rows = db.execute(
                "SELECT * FROM entries WHERE scope=? AND kind=? AND locked=? AND deleted_at IS NULL "
                "AND updated_at>=? ORDER BY updated_at DESC LIMIT 20",
                (scope, kind, locked, (now - timedelta(days=7)).isoformat()),
            ).fetchall()
        else:
            return None
        for row in rows:
            if kind in ("task", "anchor") and not value and comparable(title) == comparable(row["title"]):
                return int(row["id"])
            if not value:
                continue
            if not set(links) <= set(json.loads(row["links"])) or not set(tags) <= set(json.loads(row["tags"])):
                continue
            parts = re.split(r"\n\n(?:—— [^\n]+ 续记 ——|【主动醒来补记】)\n", row["body"])
            if any(value == comparable(part) for part in parts):
                return int(row["id"])
        return None

    def write(
        self,
        *,
        scope: str,
        owner: str,
        source: str,
        kind: str,
        subtype: str = "",
        book_id: int | None = None,
        owner_role: str = "self",
        status: str = "",
        title: str,
        body: str,
        reason: str,
        tags: list[str],
        links: list[str],
        diary_date: str | None = None,
        due_date: str | None = None,
        meta: dict[str, Any] | None = None,
        entry_id: int = 0,
        attachments: list[dict[str, Any]] | None = None,
        automatic: bool = True,
        channel: str = "chat",
        token: str | None = None,
        now: datetime,
        settings: Any,
        origin_actor: str = "",
    ) -> tuple[int, bool]:
        if kind not in KINDS:
            raise NoteError("记录类型无效。")
        if owner_role not in OWNER_ROLES:
            raise NoteError("归属视角无效。")
        final_status = status or ("open" if kind == "task" else "active")
        if final_status not in STATUSES:
            raise NoteError("记录状态无效。")
        attachments = list(attachments or [])
        meta_obj = dict(meta or {})
        stamp = now.isoformat(timespec="microseconds")

        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if token:
                previous = db.execute(
                    "SELECT entry_id FROM writes WHERE scope=? AND token=?",
                    (scope, token),
                ).fetchone()
                if previous:
                    return int(previous[0]), False
            policy = self._policy(db, scope)
            self._allow_model(policy, channel, settings)

            if book_id is not None:
                bk = db.execute("SELECT id FROM books WHERE scope=? AND id=?", (scope, int(book_id))).fetchone()
                if not bk:
                    raise NoteError("指定的自定义小本子不存在。")

            old = None
            if entry_id:
                old = db.execute(
                    "SELECT * FROM entries WHERE id=? AND scope=? AND locked=0 AND deleted_at IS NULL",
                    (int(entry_id), scope),
                ).fetchone()
                if not old:
                    raise NoteError("这条记录不存在或不属于当前会话。")
            elif kind == "diary":
                old = db.execute(
                    "SELECT * FROM entries WHERE scope=? AND kind='diary' "
                    "AND diary_date=? AND locked=0 AND deleted_at IS NULL",
                    (scope, diary_date),
                ).fetchone()

            if automatic and not attachments and channel not in ("web", "manual"):
                duplicate = self._existing_record(
                    db, scope, old, kind, title, body, tags, links, now, locked=0
                )
                if duplicate:
                    return duplicate, False

            if automatic and channel not in ("schedule", "organize", "memory_bridge", "ask_bridge", "migration", "web", "manual"):
                self._quota(db, scope, old["kind"] if old else kind, now, settings, policy)

            if old:
                updated_body = old["body"] + (f"\n\n—— {stamp} 续记 ——\n{body}" if body else "")
                if len(updated_body) > 60000:
                    raise NoteError("这条记录已达到 60000 字符上限，请另建一篇。")
                merged_tags = list(dict.fromkeys(json.loads(old["tags"]) + tags))
                merged_links = list(dict.fromkeys(json.loads(old["links"]) + links))
                if len(merged_tags) > 50 or len(merged_links) > 100:
                    raise NoteError("单条记录最多保存 50 个标签、100 个链接。")
                old_meta = json.loads(old["meta_json"] or "{}")
                if meta_obj:
                    old_meta.update(meta_obj)
                entry_id = int(old["id"])
                tags_json = json.dumps(merged_tags, ensure_ascii=False)
                links_json = json.dumps(merged_links, ensure_ascii=False)
                meta_json = json.dumps(old_meta, ensure_ascii=False)
                db.execute(
                    "UPDATE entries SET body=?, tags=?, links=?, meta_json=?, updated_at=? "
                    "WHERE id=? AND scope=? AND locked=0",
                    (updated_body, tags_json, links_json, meta_json, stamp, entry_id, scope),
                )
                self._fts_upsert(
                    db,
                    entry_id,
                    old["title"],
                    updated_body,
                    old["reason"],
                    tags_json,
                    links_json,
                    _extract_meta_search_text(old_meta),
                )
            else:
                tags_json = json.dumps(tags, ensure_ascii=False)
                links_json = json.dumps(links, ensure_ascii=False)
                meta_json = json.dumps(meta_obj, ensure_ascii=False)
                cursor = db.execute(
                    "INSERT INTO entries("
                    "scope, owner, source_message, kind, subtype, book_id, owner_role, status, "
                    "diary_date, due_date, title, body, reason, tags, links, meta_json, "
                    "sync_scope, origin_actor, created_at, updated_at, locked"
                    ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'local',?,?,?,0)",
                    (
                        scope,
                        owner,
                        source,
                        kind,
                        subtype,
                        book_id,
                        owner_role,
                        final_status,
                        diary_date,
                        due_date,
                        title,
                        body,
                        reason,
                        tags_json,
                        links_json,
                        meta_json,
                        origin_actor,
                        stamp,
                        stamp,
                    ),
                )
                entry_id = int(cursor.lastrowid)
                self._fts_upsert(
                    db,
                    entry_id,
                    title,
                    body,
                    reason,
                    tags_json,
                    links_json,
                    _extract_meta_search_text(meta_obj),
                )

            for item in attachments:
                db.execute(
                    "INSERT INTO attachments(entry_id,kind,name,stored_name,size,sha256) VALUES(?,?,?,?,?,?)",
                    (entry_id, item["kind"], item["name"], item["stored_name"], item["size"], item["sha256"]),
                )
            db.execute(
                "INSERT INTO writes(scope,entry_id,token,automatic,day,timestamp,channel) VALUES(?,?,?,?,?,?,?)",
                (scope, entry_id, token, int(automatic), now.date().isoformat(), now.timestamp(), channel),
            )
        return entry_id, True

    def add_attachments(
        self,
        scope: str,
        entry_id: int,
        attachments: list[dict[str, Any]],
        *,
        now: datetime,
        channel: str = "attach",
    ) -> list[dict[str, Any]]:
        """给已存在的公开记录追加附件（工作区文件或网页手动上传）。"""
        if not attachments:
            return []
        inserted: list[dict[str, Any]] = []
        with self.connect() as db:
            row = db.execute(
                "SELECT id FROM entries WHERE id=? AND scope=? AND locked=0 AND deleted_at IS NULL",
                (int(entry_id), scope),
            ).fetchone()
            if not row:
                raise NoteError("记录不存在，或不在当前会话。")
            for item in attachments:
                cur = db.execute(
                    "INSERT INTO attachments(entry_id,kind,name,stored_name,size,sha256) VALUES(?,?,?,?,?,?)",
                    (int(entry_id), item["kind"], item["name"], item["stored_name"], item["size"], item["sha256"]),
                )
                inserted.append(
                    {
                        "id": int(cur.lastrowid),
                        "kind": item["kind"],
                        "name": item["name"],
                        "stored_name": item["stored_name"],
                        "size": item["size"],
                        "sha256": item["sha256"],
                    }
                )
            db.execute(
                "UPDATE entries SET updated_at=? WHERE id=? AND scope=? AND locked=0",
                (now.isoformat(), int(entry_id), scope),
            )
            db.execute(
                "INSERT INTO writes(scope,entry_id,token,automatic,day,timestamp,channel) VALUES(?,?,?,?,?,?,?)",
                (scope, int(entry_id), None, 0, now.date().isoformat(), now.timestamp(), channel),
            )
        return inserted

    def delete_attachment(
        self,
        scope: str,
        entry_id: int,
        attachment_id: int,
        *,
        now: datetime,
    ) -> dict[str, Any]:
        """删除某条公开记录下的指定附件，返回被删记录以便清理磁盘副本。"""
        with self.connect() as db:
            entry = db.execute(
                "SELECT id FROM entries WHERE id=? AND scope=? AND locked=0 AND deleted_at IS NULL",
                (int(entry_id), scope),
            ).fetchone()
            if not entry:
                raise NoteError("记录不存在，或已在回收站中。")
            att = db.execute(
                "SELECT * FROM attachments WHERE id=? AND entry_id=?",
                (int(attachment_id), int(entry_id)),
            ).fetchone()
            if not att:
                raise NoteError("该附件不存在。")
            db.execute("DELETE FROM attachments WHERE id=? AND entry_id=?", (int(attachment_id), int(entry_id)))
            db.execute(
                "UPDATE entries SET updated_at=? WHERE id=? AND scope=? AND locked=0",
                (now.isoformat(), int(entry_id), scope),
            )
            return dict(att)

    def update_entry(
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
        clear_book: bool = False,
        owner_role: str | None = None,
        status: str | None = None,
        due_date: str | None = None,
        meta_patch: dict[str, Any] | None = None,
        expected_updated_at: str | None = None,
        editor: str = "model",
        edit_summary: str = "",
        now: datetime,
        max_revisions: int = 50,
        channel: str = "update",
    ) -> dict[str, Any]:
        """全能编辑单条公开记录：支持改标签、改标题、打勾/状态、改字段、挪本子及覆写正文（自动生成修订留痕）。"""
        stamp = now.isoformat(timespec="microseconds")
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM entries WHERE scope=? AND id=? AND locked=0 AND deleted_at IS NULL",
                (scope, int(entry_id)),
            ).fetchone()
            if not row:
                raise NoteError("这条记录不存在、已删除或不属于当前会话。")
            if expected_updated_at and row["updated_at"] != expected_updated_at:
                raise NoteError("这条记录刚被其他人或后台更新过，请刷新后再编辑。")

            new_kind = kind if kind is not None else row["kind"]
            if new_kind not in KINDS:
                raise NoteError("目标记录类型无效。")
            new_subtype = subtype if subtype is not None else row["subtype"]
            new_owner_role = owner_role if owner_role is not None else row["owner_role"]
            if new_owner_role not in OWNER_ROLES:
                raise NoteError("归属视角无效。")
            new_status = status if status is not None else row["status"]
            if new_status not in STATUSES:
                raise NoteError("记录状态无效。")

            if clear_book:
                new_book_id = None
            elif book_id is not None:
                bk = db.execute("SELECT id FROM books WHERE scope=? AND id=?", (scope, int(book_id))).fetchone()
                if not bk:
                    raise NoteError("目标小本子不存在。")
                new_book_id = int(book_id)
                if kind is None and row["kind"] == "note":
                    new_kind = "custom"
            else:
                new_book_id = row["book_id"]

            new_title = title if title is not None else row["title"]
            new_body = body if body is not None else row["body"]
            if len(new_body) > 60000:
                raise NoteError("正文最多 60000 字符。")
            new_reason = reason if reason is not None else row["reason"]
            new_due_date = due_date if due_date is not None else row["due_date"]
            if new_due_date == "":
                new_due_date = None

            old_tags = json.loads(row["tags"] or "[]")
            if set_tags is not None:
                merged_tags = list(dict.fromkeys(set_tags))
            else:
                merged_tags = list(old_tags)
                if remove_tags:
                    rm_set = {t.casefold() for t in remove_tags}
                    merged_tags = [t for t in merged_tags if t.casefold() not in rm_set]
                if add_tags:
                    existing_lower = {t.casefold() for t in merged_tags}
                    for t in add_tags:
                        if t.casefold() not in existing_lower:
                            merged_tags.append(t)
                            existing_lower.add(t.casefold())
            if len(merged_tags) > 50:
                raise NoteError("单条记录最多保存 50 个标签。")

            new_links = list(dict.fromkeys(links)) if links is not None else json.loads(row["links"] or "[]")
            if len(new_links) > 100:
                raise NoteError("单条记录最多保存 100 个链接。")

            new_meta = json.loads(row["meta_json"] or "{}")
            if meta_patch:
                for k, v in meta_patch.items():
                    if k == "fields" and isinstance(v, dict) and isinstance(new_meta.get("fields"), dict):
                        new_meta["fields"] = {**new_meta["fields"], **v}
                    elif v is None:
                        new_meta.pop(k, None)
                    else:
                        new_meta[k] = v
            if status == "done" and row["status"] != "done":
                new_meta["completed_at"] = stamp

            tags_json = json.dumps(merged_tags, ensure_ascii=False)
            links_json = json.dumps(new_links, ensure_ascii=False)
            meta_json = json.dumps(new_meta, ensure_ascii=False)

            changed_fields: list[str] = []
            if new_title != row["title"]:
                changed_fields.append("标题")
            if new_body != row["body"]:
                changed_fields.append("正文")
            if new_reason != row["reason"]:
                changed_fields.append("原因")
            if tags_json != row["tags"]:
                changed_fields.append("标签")
            if links_json != row["links"]:
                changed_fields.append("链接")
            if new_kind != row["kind"] or new_subtype != row["subtype"]:
                changed_fields.append("分类")
            if new_book_id != row["book_id"]:
                changed_fields.append("本子")
            if new_owner_role != row["owner_role"]:
                changed_fields.append("归属")
            if new_status != row["status"]:
                changed_fields.append("状态")
            if new_due_date != row["due_date"]:
                changed_fields.append("日期")
            if meta_json != row["meta_json"]:
                changed_fields.append("详情")

            if not changed_fields:
                return {"changed": False, "revision_id": 0, "entry": self.get(scope, int(entry_id))}

            summary = edit_summary.strip() if edit_summary else f"修改了{'、'.join(changed_fields)}"
            rev_id = self._record_revision(
                db,
                row,
                editor=editor,
                edit_summary=summary,
                now=now,
                max_revisions=max_revisions,
            )

            db.execute(
                "UPDATE entries SET kind=?, subtype=?, book_id=?, owner_role=?, status=?, due_date=?, "
                "title=?, body=?, reason=?, tags=?, links=?, meta_json=?, updated_at=? "
                "WHERE scope=? AND id=? AND locked=0",
                (
                    new_kind,
                    new_subtype,
                    new_book_id,
                    new_owner_role,
                    new_status,
                    new_due_date,
                    new_title,
                    new_body,
                    new_reason,
                    tags_json,
                    links_json,
                    meta_json,
                    stamp,
                    scope,
                    int(entry_id),
                ),
            )
            self._fts_upsert(
                db,
                int(entry_id),
                new_title,
                new_body,
                new_reason,
                tags_json,
                links_json,
                _extract_meta_search_text(new_meta),
            )
            db.execute(
                "INSERT INTO writes(scope,entry_id,automatic,day,timestamp,channel) VALUES(?,?,?,?,?,?)",
                (scope, int(entry_id), 0 if editor == "web" else 1, now.date().isoformat(), now.timestamp(), channel),
            )
        return {"changed": True, "revision_id": rev_id, "changed_fields": changed_fields, "entry": self.get(scope, int(entry_id))}

    # ------------------------------------------------------------------ #
    # 带锁暗格（locked=1 严格隐私隔离；locked=2 角色主动原地解锁分享）
    # ------------------------------------------------------------------ #

    def write_locked(
        self,
        *,
        locked_scope: str,
        owner: str,
        source: str,
        kind: str = "note",
        subtype: str = "",
        title: str,
        body: str,
        mood: str = "",
        tags: list[str] | None = None,
        due_date: str | None = None,
        meta: dict[str, Any] | None = None,
        token: str | None = None,
        now: datetime,
        settings: Any,
        channel: str = "secret",
    ) -> tuple[int, bool]:
        if not getattr(settings, "locked_notebook_enabled", True):
            raise NoteError("带锁暗格功能当前未启用。")
        if not settings.auto_write_enabled:
            raise NoteError("模型写入已关闭。")
        if kind not in ("note", "task", "anchor"):
            kind = "note"
        tags = list(tags or [])
        meta_obj = dict(meta or {})
        if kind == "anchor":
            meta_obj["sync_to_schedule"] = False  # 带锁倒数日严禁外泄至公开日程
        status = "open" if kind == "task" else "active"
        stamp = now.isoformat(timespec="microseconds")

        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if token:
                previous = db.execute(
                    "SELECT entry_id FROM writes WHERE scope=? AND token=?",
                    (locked_scope, token),
                ).fetchone()
                if previous:
                    return int(previous[0]), False
            duplicate = self._existing_record(
                db, locked_scope, None, kind, title, body, tags, [], now, locked=1
            )
            if duplicate:
                return duplicate, False
            tags_json = json.dumps(tags, ensure_ascii=False)
            meta_json = json.dumps(meta_obj, ensure_ascii=False)
            cursor = db.execute(
                "INSERT INTO entries("
                "scope, owner, source_message, kind, subtype, book_id, owner_role, status, "
                "diary_date, due_date, title, body, reason, tags, links, meta_json, "
                "sync_scope, origin_actor, created_at, updated_at, locked"
                ") VALUES(?,?,?,?,?,NULL,'self',?,NULL,?,?,?,?,?,'[]',?,'local','',?,?,1)",
                (
                    locked_scope,
                    owner,
                    source,
                    kind,
                    subtype,
                    status,
                    due_date,
                    title,
                    body,
                    mood,
                    tags_json,
                    meta_json,
                    stamp,
                    stamp,
                ),
            )
            entry_id = int(cursor.lastrowid)
            db.execute(
                "INSERT INTO writes(scope,entry_id,token,automatic,day,timestamp,channel) VALUES(?,?,?,1,?,?,?)",
                (locked_scope, entry_id, token, now.date().isoformat(), now.timestamp(), channel),
            )
        return entry_id, True

    def update_locked(
        self,
        locked_scope: str,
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
        meta_patch: dict[str, Any] | None = None,
        edit_summary: str = "",
        now: datetime,
        max_revisions: int = 50,
    ) -> dict[str, Any]:
        """角色本人编辑自己的带锁暗格条目（追加、改标签、改状态、覆写正文并带锁留痕）。"""
        stamp = now.isoformat(timespec="microseconds")
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM entries WHERE scope=? AND id=? AND locked IN (1, 2) AND deleted_at IS NULL",
                (locked_scope, int(entry_id)),
            ).fetchone()
            if not row:
                raise NoteError("带锁暗格里没有找到这篇记录。")
            new_title = title if title is not None else row["title"]
            if body is not None:
                new_body = body
            elif append_body:
                new_body = row["body"] + f"\n\n—— {stamp} 续记 ——\n{append_body}"
            else:
                new_body = row["body"]
            if len(new_body) > 60000:
                raise NoteError("正文已达到 60000 字符上限。")
            new_mood = mood if mood is not None else row["reason"]
            new_status = status if status is not None else row["status"]
            if new_status not in STATUSES:
                raise NoteError("状态无效。")
            new_due = due_date if due_date is not None else row["due_date"]
            if new_due == "":
                new_due = None

            old_tags = json.loads(row["tags"] or "[]")
            if set_tags is not None:
                merged_tags = list(dict.fromkeys(set_tags))
            else:
                merged_tags = list(old_tags)
                if remove_tags:
                    rm_set = {t.casefold() for t in remove_tags}
                    merged_tags = [t for t in merged_tags if t.casefold() not in rm_set]
                if add_tags:
                    existing_lower = {t.casefold() for t in merged_tags}
                    for t in add_tags:
                        if t.casefold() not in existing_lower:
                            merged_tags.append(t)
                            existing_lower.add(t.casefold())
            if len(merged_tags) > 50:
                raise NoteError("单条记录最多保存 50 个标签。")

            new_meta = json.loads(row["meta_json"] or "{}")
            if meta_patch:
                for k, v in meta_patch.items():
                    if v is None:
                        new_meta.pop(k, None)
                    else:
                        new_meta[k] = v
            if row["kind"] == "anchor":
                new_meta["sync_to_schedule"] = False

            tags_json = json.dumps(merged_tags, ensure_ascii=False)
            meta_json = json.dumps(new_meta, ensure_ascii=False)
            if (
                new_title == row["title"]
                and new_body == row["body"]
                and new_mood == row["reason"]
                and tags_json == row["tags"]
                and new_status == row["status"]
                and new_due == row["due_date"]
                and meta_json == row["meta_json"]
            ):
                return {"changed": False, "id": int(entry_id)}

            rev_id = self._record_revision(
                db,
                row,
                editor="model",
                edit_summary=edit_summary.strip() or "更新带锁记录",
                now=now,
                max_revisions=max_revisions,
            )
            db.execute(
                "UPDATE entries SET title=?, body=?, reason=?, tags=?, status=?, due_date=?, meta_json=?, updated_at=? "
                "WHERE scope=? AND id=? AND locked IN (1, 2)",
                (new_title, new_body, new_mood, tags_json, new_status, new_due, meta_json, stamp, locked_scope, int(entry_id)),
            )
            db.execute(
                "INSERT INTO writes(scope,entry_id,token,automatic,day,timestamp,channel) VALUES(?,?,NULL,1,?,?,'secret_update')",
                (locked_scope, int(entry_id), now.date().isoformat(), now.timestamp()),
            )
        return {"changed": True, "id": int(entry_id), "revision_id": rev_id, "tags": merged_tags, "status": new_status}

    def search_locked(self, locked_scope: str, query: str = "", page: int = 1, limit: int = 10) -> dict[str, Any]:
        if not 1 <= page <= 100000 or not 1 <= limit <= 20:
            raise NoteError("页码必须为正整数，每页最多 20 条。")
        where = ["scope=?", "locked IN (1, 2)", "deleted_at IS NULL"]
        args: list[Any] = [locked_scope]
        if query:
            escaped = _escape_like(query)
            where.append(
                "(title LIKE ? ESCAPE '\\' OR body LIKE ? ESCAPE '\\' "
                "OR reason LIKE ? ESCAPE '\\' OR tags LIKE ? ESCAPE '\\')"
            )
            args.extend([f"%{escaped}%"] * 4)
        clause = " AND ".join(where)
        with self.connect() as db:
            total = db.execute(f"SELECT COUNT(*) FROM entries WHERE {clause}", args).fetchone()[0]
            rows = db.execute(
                f"SELECT id, kind, subtype, status, due_date, title, substr(body,1,160) AS preview, "
                f"reason AS mood, tags, updated_at, locked "
                f"FROM entries WHERE {clause} ORDER BY updated_at DESC,id DESC LIMIT ? OFFSET ?",
                args + [limit, (page - 1) * limit],
            ).fetchall()
        return {
            "total": int(total),
            "page": page,
            "items": [
                {
                    "id": int(r["id"]),
                    "kind": r["kind"],
                    "subtype": r["subtype"],
                    "status": r["status"],
                    "due_date": r["due_date"],
                    "title": r["title"],
                    "preview": r["preview"],
                    "mood": r["mood"],
                    "tags": json.loads(r["tags"] or "[]"),
                    "updated_at": r["updated_at"],
                    "unlocked_for_master": bool(int(r["locked"]) == 2),
                }
                for r in rows
            ],
        }

    def get_locked(self, locked_scope: str, entry_id: int) -> dict[str, Any]:
        with self.connect() as db:
            row = db.execute(
                "SELECT * FROM entries WHERE scope=? AND id=? AND locked IN (1, 2) AND deleted_at IS NULL",
                (locked_scope, int(entry_id)),
            ).fetchone()
            if not row:
                raise NoteError("带锁暗格里没有找到这篇记录。")
            entry = self._entry(row)
            entry["unlocked_for_master"] = bool(int(row["locked"]) == 2)
            return entry

    def locked_summary(self, locked_scope: str = "") -> dict[str, Any]:
        """仅供后台展示上锁篇数与已主动解锁篇数；绝不返回任何 locked=1 内容。"""
        with self.connect() as db:
            if locked_scope:
                row_locked = db.execute(
                    "SELECT COUNT(*) AS cnt, MAX(updated_at) AS latest FROM entries "
                    "WHERE scope=? AND locked=1 AND deleted_at IS NULL",
                    (locked_scope,),
                ).fetchone()
                row_unlocked = db.execute(
                    "SELECT COUNT(*) AS cnt FROM entries WHERE scope=? AND locked=2 AND deleted_at IS NULL",
                    (locked_scope,),
                ).fetchone()
            else:
                row_locked = db.execute(
                    "SELECT COUNT(*) AS cnt, MAX(updated_at) AS latest FROM entries "
                    "WHERE locked=1 AND deleted_at IS NULL"
                ).fetchone()
                row_unlocked = db.execute(
                    "SELECT COUNT(*) AS cnt FROM entries WHERE locked=2 AND deleted_at IS NULL"
                ).fetchone()
        locked_cnt = int(row_locked["cnt"] or 0)
        unlocked_cnt = int(row_unlocked["cnt"] or 0)
        return {
            "count": locked_cnt,
            "unlocked_count": unlocked_cnt,
            "total_count": locked_cnt + unlocked_cnt,
            "last_updated_at": str(row_locked["latest"] or ""),
        }

    def list_unlocked_secrets(self, page: int = 1, limit: int = 20) -> dict[str, Any]:
        if not 1 <= page <= 100000 or not 1 <= limit <= 50:
            raise NoteError("页码必须为正整数。")
        with self.connect() as db:
            total = db.execute("SELECT COUNT(*) FROM entries WHERE locked=2 AND deleted_at IS NULL").fetchone()[0]
            rows = db.execute(
                "SELECT id, kind, subtype, title, substr(body,1,160) AS preview, reason AS mood, tags, created_at, updated_at "
                "FROM entries WHERE locked=2 AND deleted_at IS NULL ORDER BY updated_at DESC,id DESC LIMIT ? OFFSET ?",
                (limit, (page - 1) * limit),
            ).fetchall()
        return {
            "total": int(total),
            "page": page,
            "items": [
                {
                    "id": int(r["id"]),
                    "kind": r["kind"],
                    "subtype": r["subtype"],
                    "title": r["title"],
                    "preview": r["preview"],
                    "mood": r["mood"],
                    "tags": json.loads(r["tags"] or "[]"),
                    "created_at": r["created_at"],
                    "updated_at": r["updated_at"],
                }
                for r in rows
            ],
        }

    def get_unlocked_secret(self, entry_id: int) -> dict[str, Any]:
        with self.connect() as db:
            row = db.execute(
                "SELECT * FROM entries WHERE id=? AND locked=2 AND deleted_at IS NULL",
                (int(entry_id),),
            ).fetchone()
            if not row:
                raise NoteError("这篇记录仍在锁中，或不存在。")
            entry = self._entry(row)
            entry["unlocked_for_master"] = True
            return entry

    def unlock_locked_entry(
        self,
        *,
        locked_scope: str,
        entry_id: int,
        now: datetime,
        reason: str = "",
    ) -> dict[str, Any]:
        stamp = now.isoformat(timespec="microseconds")
        day_str = now.date().isoformat()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM entries WHERE scope=? AND id=? AND locked=1 AND deleted_at IS NULL",
                (locked_scope, int(entry_id)),
            ).fetchone()
            if not row:
                raise NoteError("带锁暗格里没有找到这篇记录，或它已经被解锁了。")
            body = str(row["body"] or "")
            clean_reason = str(reason or "").strip()[:400]
            if clean_reason:
                body = body + f"\n\n—— {day_str} 主动解锁给你看 ——\n{clean_reason}"
            old_tags = json.loads(row["tags"] or "[]")
            merged_tags = list(dict.fromkeys([*old_tags, "已解锁悄悄话"]))[:50]
            tags_json = json.dumps(merged_tags, ensure_ascii=False)
            db.execute(
                "UPDATE entries SET locked=2, body=?, tags=?, updated_at=? WHERE id=? AND scope=? AND locked=1",
                (body, tags_json, stamp, int(entry_id), locked_scope),
            )
            db.execute(
                "INSERT INTO writes(scope,entry_id,token,automatic,day,timestamp,channel) VALUES(?,?,NULL,1,?,?,'secret_unlocked')",
                (locked_scope, int(entry_id), day_str, now.timestamp()),
            )
            return {
                "id": int(entry_id),
                "title": row["title"],
                "tags": merged_tags,
                "stays_in_locked_vault": True,
                "unlocked_for_master": True,
            }

    # ------------------------------------------------------------------ #
    # 整理、清单/待问/纪念日专用查询与跨插件去重写入
    # ------------------------------------------------------------------ #

    def add_tags_only(self, scope: str, entry_id: int, new_tags: list[str], now: datetime, channel: str = "organize") -> list[str]:
        clean_new = [str(t).strip()[:40] for t in (new_tags or []) if str(t).strip()]
        if not clean_new:
            return []
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM entries WHERE scope=? AND id=? AND locked=0 AND deleted_at IS NULL",
                (scope, int(entry_id)),
            ).fetchone()
            if not row:
                return []
            old_tags = json.loads(row["tags"] or "[]")
            merged = list(dict.fromkeys(old_tags + clean_new))[:50]
            if merged == old_tags:
                return []
            tags_json = json.dumps(merged, ensure_ascii=False)
            db.execute("UPDATE entries SET tags=? WHERE scope=? AND id=? AND locked=0", (tags_json, scope, int(entry_id)))
            self._fts_upsert(
                db,
                int(entry_id),
                row["title"],
                row["body"],
                row["reason"],
                tags_json,
                row["links"],
                _extract_meta_search_text(json.loads(row["meta_json"] or "{}")),
            )
            db.execute(
                "INSERT INTO writes(scope,entry_id,token,automatic,day,timestamp,channel) VALUES(?,?,NULL,1,?,?,?)",
                (scope, int(entry_id), now.date().isoformat(), now.timestamp(), channel),
            )
            return [t for t in merged if t not in old_tags]

    def recent_entries(
        self,
        scope: str,
        *,
        kind: str = "",
        days: int = 7,
        limit: int = 10,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        ref = now or datetime.now()
        cutoff = (ref - timedelta(days=max(1, days))).date().isoformat()
        where = [
            "scope=?",
            "locked=0",
            "deleted_at IS NULL",
            "COALESCE(NULLIF(diary_date, ''), substr(updated_at, 1, 10)) >= ?",
        ]
        args: list[Any] = [scope, cutoff]
        if kind in KINDS:
            where.append("kind=?")
            args.append(kind)
        with self.connect() as db:
            rows = db.execute(
                f"SELECT id, kind, subtype, owner_role, status, due_date, title, substr(body,1,500) AS preview, "
                f"reason, tags, meta_json, diary_date, updated_at "
                f"FROM entries WHERE {' AND '.join(where)} ORDER BY updated_at DESC,id DESC LIMIT ?",
                args + [limit],
            ).fetchall()
        return [
            {**dict(r), "tags": json.loads(r["tags"] or "[]"), "meta": json.loads(r["meta_json"] or "{}")}
            for r in rows
        ]

    def list_open_tasks(
        self,
        scope: str,
        *,
        subtypes: tuple[str, ...] | None = None,
        owner_roles: tuple[str, ...] | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        where = ["scope=?", "locked=0", "deleted_at IS NULL", "kind='task'", "status='open'"]
        args: list[Any] = [scope]
        if subtypes:
            placeholders = ",".join("?" for _ in subtypes)
            where.append(f"subtype IN ({placeholders})")
            args.extend(subtypes)
        if owner_roles:
            placeholders = ",".join("?" for _ in owner_roles)
            where.append(f"owner_role IN ({placeholders})")
            args.extend(owner_roles)
        with self.connect() as db:
            rows = db.execute(
                f"SELECT * FROM entries WHERE {' AND '.join(where)} "
                "ORDER BY CASE WHEN due_date IS NULL OR due_date='' THEN 1 ELSE 0 END ASC, due_date ASC, updated_at DESC, id DESC LIMIT ?",
                args + [limit],
            ).fetchall()
        return [self._entry(r) for r in rows]

    def pending_wish_notes(
        self,
        scope: str,
        *,
        days: int = 14,
        limit: int = 8,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """优先返回结构化 open 清单（todo/wish/ask/checklist，排除仅属于 master 的私事时由调用方筛选），再兜底扫描旧普通小记。"""
        tasks = self.list_open_tasks(scope, owner_roles=("self", "shared"), limit=limit)
        results: list[dict[str, Any]] = []
        seen_ids: set[int] = set()
        for t in tasks:
            seen_ids.add(int(t["id"]))
            results.append(
                {
                    "id": int(t["id"]),
                    "kind": "task",
                    "subtype": t["subtype"] or "todo",
                    "owner_role": t["owner_role"],
                    "title": t["title"],
                    "preview": str(t["body"] or "")[:240],
                    "reason": t["reason"],
                    "tags": t["tags"],
                    "due_date": t["due_date"],
                    "meta": t["meta"],
                    "updated_at": t["updated_at"],
                }
            )
            if len(results) >= limit:
                return results
        recent = self.recent_entries(scope, kind="note", days=days, limit=24, now=now)
        for item in recent:
            if int(item["id"]) in seen_ids:
                continue
            tags_lower = {str(t).strip().casefold() for t in (item.get("tags") or [])}
            blob = f"{item.get('title', '')} {item.get('preview', '')} {item.get('reason', '')}"
            if (tags_lower & WISH_TAGS) or WISH_HINT_RE.search(blob):
                results.append(item)
                if len(results) >= limit:
                    break
        return results

    def upcoming_anchors(
        self,
        scope: str,
        *,
        today: date,
        horizon_days: int = 45,
        include_past_days: int = 0,
        only_schedule_sync: bool = False,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """列出即将到来（或刚刚过去）的公开纪念日/倒数日/重要锚点，按临近程度排序（严禁触碰 locked=1）。"""
        with self.connect() as db:
            rows = db.execute(
                "SELECT * FROM entries WHERE scope=? AND locked=0 AND deleted_at IS NULL "
                "AND kind='anchor' AND status!='archived' ORDER BY id DESC",
                (scope,),
            ).fetchall()
        matched: list[dict[str, Any]] = []
        for r in rows:
            entry = self._entry(r)
            meta = entry["meta"]
            if only_schedule_sync and not meta.get("sync_to_schedule", True):
                continue
            repeat = str(meta.get("repeat") or ("yearly" if entry["subtype"] == "anniversary" else "none"))
            calc = compute_anchor_state(str(entry["due_date"] or ""), repeat, today)
            du = calc["days_until"]
            if du is None:
                continue
            if -abs(include_past_days) <= du <= horizon_days:
                entry["anchor_calc"] = calc
                matched.append(entry)
        matched.sort(key=lambda x: (x["anchor_calc"]["days_until"], x["id"]))
        return matched[:limit]

    def upsert_external_task(
        self,
        *,
        scope: str,
        owner: str,
        subtype: str,
        title: str,
        body: str = "",
        owner_role: str = "shared",
        due_date: str | None = None,
        tags: list[str] | None = None,
        meta: dict[str, Any] | None = None,
        source_ref: str = "",
        channel: str = "ask_bridge",
        now: datetime,
        settings: Any,
    ) -> tuple[int, bool]:
        """接收来自 life_schedule 规划器、2D 小世界或 life_memory 反刍的待问/约定，智能去重后入库。"""
        clean_title = str(title or "").strip()[:120]
        if not clean_title:
            raise NoteError("标题不能为空。")
        sub = subtype if subtype in TASK_SUBTYPES else "todo"
        open_tasks = self.list_open_tasks(scope, limit=60)
        for existing in open_tasks:
            ex_ref = str((existing.get("meta") or {}).get("source_ref") or "")
            if (source_ref and ex_ref == source_ref) or titles_similar(clean_title, existing["title"]):
                # 已有同主题未完成项，合并缺失信息而不重复刷条
                patch: dict[str, Any] = {}
                if meta:
                    for k, v in meta.items():
                        if v and not (existing.get("meta") or {}).get(k):
                            patch[k] = v
                if patch or (due_date and not existing.get("due_date")):
                    self.update_entry(
                        scope,
                        int(existing["id"]),
                        due_date=due_date if (due_date and not existing.get("due_date")) else None,
                        meta_patch=patch or None,
                        editor="system",
                        edit_summary="合并来自生命中枢的补充信息",
                        now=now,
                        max_revisions=getattr(settings, "max_revisions_per_entry", 50),
                        channel=channel,
                    )
                return int(existing["id"]), False

        merged_meta = dict(meta or {})
        if source_ref:
            merged_meta["source_ref"] = source_ref
        return self.write(
            scope=scope,
            owner=owner,
            source=source_ref or f"{channel}:{clean_title[:24]}",
            kind="task",
            subtype=sub,
            owner_role=owner_role if owner_role in OWNER_ROLES else "shared",
            status="open",
            title=clean_title,
            body=str(body or "").strip()[:2000],
            reason=str(merged_meta.get("prefer_hint") or merged_meta.get("evidence") or "")[:400],
            tags=list(dict.fromkeys([*(tags or []), sub])),
            links=[],
            due_date=due_date,
            meta=merged_meta,
            automatic=True,
            channel=channel,
            token=None,
            now=now,
            settings=settings,
        )

    def upsert_external_anchor(
        self,
        *,
        scope: str,
        owner: str,
        subtype: str = "anniversary",
        title: str,
        due_date: str | None = None,
        body: str = "",
        owner_role: str = "shared",
        repeat: str = "yearly",
        tags: list[str] | None = None,
        source_ref: str = "",
        channel: str = "memory_bridge",
        now: datetime,
        settings: Any,
    ) -> tuple[int, bool]:
        clean_title = str(title or "").strip()[:120]
        if not clean_title:
            raise NoteError("纪念日标题不能为空。")
        sub = subtype if subtype in ANCHOR_SUBTYPES else "anniversary"
        with self.connect() as db:
            rows = db.execute(
                "SELECT id, title, due_date, meta_json FROM entries "
                "WHERE scope=? AND locked=0 AND deleted_at IS NULL AND kind='anchor'",
                (scope,),
            ).fetchall()
        for r in rows:
            ex_meta = json.loads(r["meta_json"] or "{}")
            if (source_ref and ex_meta.get("source_ref") == source_ref) or titles_similar(clean_title, r["title"]):
                return int(r["id"]), False
        meta = {
            "repeat": repeat if repeat in ANCHOR_REPEATS else "yearly",
            "remind_days": 7,
            "sync_to_schedule": True,
        }
        if source_ref:
            meta["source_ref"] = source_ref
        return self.write(
            scope=scope,
            owner=owner,
            source=source_ref or f"{channel}:{clean_title[:24]}",
            kind="anchor",
            subtype=sub,
            owner_role=owner_role if owner_role in OWNER_ROLES else "shared",
            status="active",
            title=clean_title,
            body=str(body or "").strip()[:2000],
            reason="来自记忆反刍自动收纳的重要日子",
            tags=list(dict.fromkeys([*(tags or []), "纪念日"])),
            links=[],
            due_date=due_date,
            meta=meta,
            automatic=True,
            channel=channel,
            token=None,
            now=now,
            settings=settings,
        )

    def complete_matching_tasks(
        self,
        scope: str,
        *,
        title: str,
        subtypes: tuple[str, ...] | None = None,
        new_status: str = "done",
        done_note: str = "",
        now: datetime,
        max_revisions: int = 50,
    ) -> list[int]:
        """按主题匹配自动消单（如日程已确认或记忆反刍检测到已兑现）。"""
        if new_status not in ("done", "dropped"):
            new_status = "done"
        open_tasks = self.list_open_tasks(scope, subtypes=subtypes, limit=60)
        matched_ids: list[int] = []
        for task in open_tasks:
            if titles_similar(title, task["title"]) or (
                task.get("meta", {}).get("question") and titles_similar(title, task["meta"]["question"])
            ):
                patch = {"done_note": done_note[:200]} if done_note else None
                self.update_entry(
                    scope,
                    int(task["id"]),
                    status=new_status,
                    meta_patch=patch,
                    editor="system",
                    edit_summary=done_note or "关联事件已自动消单",
                    now=now,
                    max_revisions=max_revisions,
                    channel="auto_resolve",
                )
                matched_ids.append(int(task["id"]))
        return matched_ids

    # ------------------------------------------------------------------ #
    # 读、查、总览、日历、删、恢复
    # ------------------------------------------------------------------ #

    @staticmethod
    def _entry(row: sqlite3.Row) -> dict[str, Any]:
        result = dict(row)
        result["tags"] = json.loads(result.get("tags") or "[]")
        result["links"] = json.loads(result.get("links") or "[]")
        result["meta"] = json.loads(result.pop("meta_json", "{}") or "{}")
        return result

    def scopes(self) -> list[dict[str, Any]]:
        with self.connect() as db:
            return [
                dict(row)
                for row in db.execute(
                    "SELECT scope, SUM(total) AS total, SUM(deleted) AS deleted FROM ("
                    "SELECT scope, COUNT(*) AS total, COUNT(deleted_at) AS deleted "
                    "FROM entries WHERE locked=0 AND scope NOT LIKE '%:self:locked' GROUP BY scope "
                    "UNION ALL SELECT scope, 0, 0 FROM session_settings WHERE scope NOT LIKE '%:self:locked' "
                    "UNION ALL SELECT scope, 0, 0 FROM books WHERE scope NOT LIKE '%:self:locked' "
                    "UNION ALL SELECT scope, 0, 0 FROM albums WHERE scope NOT LIKE '%:self:locked' "
                    "UNION ALL SELECT scope, 0, 0 FROM album_photos WHERE scope NOT LIKE '%:self:locked'"
                    ") GROUP BY scope ORDER BY total DESC, scope"
                )
            ]

    def get(self, scope: str, entry_id: int, *, deleted: bool = False) -> dict[str, Any]:
        visibility = "IS NOT NULL" if deleted else "IS NULL"
        with self.connect() as db:
            row = db.execute(
                f"SELECT * FROM entries WHERE scope=? AND id=? AND locked=0 AND deleted_at {visibility}",
                (scope, int(entry_id)),
            ).fetchone()
            if not row:
                raise NoteError("这条记录不存在或不属于当前会话。")
            result = self._entry(row)
            if result.get("book_id"):
                bk = db.execute("SELECT id, name, icon, template, fields_schema_json FROM books WHERE id=?", (result["book_id"],)).fetchone()
                if bk:
                    result["book"] = {
                        "id": int(bk["id"]),
                        "name": bk["name"],
                        "icon": bk["icon"],
                        "template": bk["template"],
                        "fields_schema": json.loads(bk["fields_schema_json"] or "[]"),
                    }
            result["attachments"] = [
                dict(r)
                for r in db.execute("SELECT * FROM attachments WHERE entry_id=? ORDER BY id", (int(entry_id),))
            ]
            result["sources"] = [
                dict(r)
                for r in db.execute(
                    "SELECT COALESCE(channel,CASE WHEN automatic=0 THEN 'manual' ELSE 'legacy' END) AS channel, "
                    "COUNT(*) AS count, MAX(timestamp) AS latest FROM writes "
                    "WHERE scope=? AND entry_id=? GROUP BY 1 ORDER BY latest DESC",
                    (scope, int(entry_id)),
                )
            ]
            rev_cnt = db.execute(
                "SELECT COUNT(*) FROM entry_revisions WHERE scope=? AND entry_id=? AND locked=0",
                (scope, int(entry_id)),
            ).fetchone()[0]
            result["revision_count"] = int(rev_cnt)
        return result

    def overview(self, scope: str, *, today: date) -> dict[str, Any]:
        """总览看板数据：各分区计数、未完成清单/待问、临近纪念日/倒数日、近期日记与小本子。"""
        with self.connect() as db:
            counts_rows = db.execute(
                "SELECT kind, COUNT(*) AS cnt FROM entries "
                "WHERE scope=? AND locked=0 AND deleted_at IS NULL GROUP BY kind",
                (scope,),
            ).fetchall()
            counts = {k: 0 for k in KINDS}
            for r in counts_rows:
                counts[r["kind"]] = int(r["cnt"])
            open_task_cnt = db.execute(
                "SELECT COUNT(*) FROM entries WHERE scope=? AND locked=0 AND deleted_at IS NULL AND kind='task' AND status='open'",
                (scope,),
            ).fetchone()[0]
            trash_cnt = db.execute(
                "SELECT COUNT(*) FROM entries WHERE scope=? AND locked=0 AND deleted_at IS NOT NULL",
                (scope,),
            ).fetchone()[0]
            album_photo_cnt = db.execute(
                "SELECT COUNT(*) FROM album_photos WHERE scope=?",
                (scope,),
            ).fetchone()[0]
            album_cnt = db.execute(
                "SELECT COUNT(*) FROM albums WHERE scope=?",
                (scope,),
            ).fetchone()[0]
            recent_diaries = db.execute(
                "SELECT id, title, substr(body,1,140) AS preview, diary_date, tags, updated_at "
                "FROM entries WHERE scope=? AND locked=0 AND deleted_at IS NULL AND kind='diary' "
                "ORDER BY diary_date DESC, id DESC LIMIT 4",
                (scope,),
            ).fetchall()
            recent_notes = db.execute(
                "SELECT id, kind, subtype, owner_role, status, title, substr(body,1,120) AS preview, tags, updated_at "
                "FROM entries WHERE scope=? AND locked=0 AND deleted_at IS NULL AND kind IN ('note','custom') "
                "ORDER BY updated_at DESC, id DESC LIMIT 6",
                (scope,),
            ).fetchall()

        open_tasks = self.list_open_tasks(scope, limit=12)
        anchors = self.upcoming_anchors(scope, today=today, horizon_days=90, include_past_days=3, limit=10)
        books = self.list_books(scope, include_archived=False)
        return {
            "today": today.isoformat(),
            "counts": {
                **counts,
                "open_tasks": int(open_task_cnt),
                "books": len(books),
                "albums": int(album_cnt),
                "album_photos": int(album_photo_cnt),
                "trash": int(trash_cnt),
                "total": sum(counts.values()),
            },
            "open_tasks": open_tasks,
            "upcoming_anchors": anchors,
            "recent_diaries": [{**dict(r), "tags": json.loads(r["tags"] or "[]")} for r in recent_diaries],
            "recent_notes": [{**dict(r), "tags": json.loads(r["tags"] or "[]")} for r in recent_notes],
            "books": books,
        }

    def diary_days(self, scope: str, month: str, deleted: bool = False) -> list[str]:
        visibility = "IS NOT NULL" if deleted else "IS NULL"
        with self.connect() as db:
            return [
                r[0]
                for r in db.execute(
                    "SELECT DISTINCT diary_date FROM entries WHERE scope=? AND kind='diary' "
                    f"AND locked=0 AND diary_date BETWEEN ? AND ? AND deleted_at {visibility} ORDER BY diary_date",
                    (scope, month + "-01", month + "-31"),
                )
            ]

    def _term_clause(self, term: str, *, use_fts: bool) -> tuple[str, list[Any]]:
        if use_fts and len(term) >= 3:
            fts_q = '"' + term.replace('"', '""') + '"'
            return "id IN (SELECT rowid FROM entries_fts WHERE entries_fts MATCH ?)", [fts_q]
        escaped = _escape_like(term)
        like = f"%{escaped}%"
        return (
            "(title LIKE ? ESCAPE '\\' OR body LIKE ? ESCAPE '\\' "
            "OR reason LIKE ? ESCAPE '\\' OR tags LIKE ? ESCAPE '\\' "
            "OR links LIKE ? ESCAPE '\\' OR meta_json LIKE ? ESCAPE '\\')",
            [like] * 6,
        )

    def search(
        self,
        scope: str,
        query: str = "",
        kind: str = "",
        day: str = "",
        page: int = 1,
        limit: int = 15,
        *,
        deleted: bool = False,
        date_from: str = "",
        date_to: str = "",
        tag: str = "",
        subtype: str = "",
        book_id: int = 0,
        status: str = "",
        owner_role: str = "",
        today: date | None = None,
    ) -> dict[str, Any]:
        if kind and kind not in KINDS:
            raise NoteError("记录类型无效。")
        if owner_role and owner_role not in OWNER_ROLES:
            raise NoteError("归属视角无效。")
        if status and status not in STATUSES:
            raise NoteError("记录状态无效。")
        if not 1 <= page <= 100000 or not 1 <= limit <= 50:
            raise NoteError("页码必须为正整数，每页最多 50 条。")

        base_where = ["scope=?", "locked=0", "deleted_at IS NOT NULL" if deleted else "deleted_at IS NULL"]
        base_args: list[Any] = [scope]
        if kind:
            base_where.append("kind=?")
            base_args.append(kind)
        if subtype:
            base_where.append("subtype=?")
            base_args.append(subtype)
        if book_id:
            base_where.append("book_id=?")
            base_args.append(int(book_id))
        if status:
            base_where.append("status=?")
            base_args.append(status)
        if owner_role:
            base_where.append("owner_role=?")
            base_args.append(owner_role)
        if day:
            base_where.append("diary_date=?")
            base_args.append(day)
        if date_from:
            base_where.append("COALESCE(NULLIF(diary_date, ''), substr(updated_at, 1, 10)) >= ?")
            base_args.append(date_from)
        if date_to:
            base_where.append("COALESCE(NULLIF(diary_date, ''), substr(updated_at, 1, 10)) <= ?")
            base_args.append(date_to)
        if tag:
            clean_tag = tag.strip().lstrip("#")
            if clean_tag:
                base_where.append("tags LIKE ? ESCAPE '\\'")
                base_args.append(f'%"{_escape_like(clean_tag)}"%')

        terms = [t for t in re.split(r"\s+", (query or "").strip()) if t][:6]
        use_fts = self.fts_enabled and not deleted

        order_sql = (
            "CASE WHEN status='open' THEN 0 ELSE 1 END ASC, "
            "CASE WHEN due_date IS NULL OR due_date='' THEN 1 ELSE 0 END ASC, due_date ASC, updated_at DESC, id DESC"
            if kind == "task"
            else "updated_at DESC, id DESC"
        )

        def run_query(joiner: str) -> tuple[int, list[sqlite3.Row]]:
            where = list(base_where)
            args = list(base_args)
            if terms:
                sub_clauses = []
                for term in terms:
                    sc, sa = self._term_clause(term, use_fts=use_fts)
                    sub_clauses.append(sc)
                    args.extend(sa)
                where.append("(" + f" {joiner} ".join(sub_clauses) + ")")
            clause = " AND ".join(where)
            with self.connect() as db:
                total = db.execute(f"SELECT COUNT(*) FROM entries WHERE {clause}", args).fetchone()[0]
                rows = db.execute(
                    "SELECT id, kind, subtype, book_id, owner_role, status, due_date, title, "
                    "substr(body,1,160) AS preview, reason, tags, meta_json, diary_date, created_at, updated_at, "
                    "(SELECT COALESCE(w.channel, CASE WHEN w.automatic=0 THEN 'manual' ELSE 'legacy' END) "
                    " FROM writes w WHERE w.entry_id=entries.id ORDER BY w.id DESC LIMIT 1) AS source_channel, "
                    "(SELECT COUNT(*) FROM entry_revisions r WHERE r.entry_id=entries.id AND r.locked=0) AS revision_count "
                    f"FROM entries WHERE {clause} ORDER BY {order_sql} LIMIT ? OFFSET ?",
                    args + [limit, (page - 1) * limit],
                ).fetchall()
            return int(total), rows

        total, rows = run_query("AND")
        if total == 0 and len(terms) > 1:
            total, rows = run_query("OR")

        ref_day = today or date.today()
        items: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            item["tags"] = json.loads(item["tags"] or "[]")
            meta = json.loads(item.pop("meta_json", "{}") or "{}")
            item["meta"] = meta
            if item["kind"] == "anchor":
                rep = str(meta.get("repeat") or ("yearly" if item["subtype"] == "anniversary" else "none"))
                item["anchor_calc"] = compute_anchor_state(str(item.get("due_date") or ""), rep, ref_day)
            items.append(item)

        if kind == "anchor" and not query and not deleted:
            items.sort(
                key=lambda x: (
                    999999 if (x.get("anchor_calc") or {}).get("days_until") is None else x["anchor_calc"]["days_until"],
                    x["id"],
                )
            )

        return {"total": total, "page": page, "items": items}

    def delete(self, scope: str, entry_id: int, actor: str, admin: bool, now: datetime) -> None:
        with self.connect() as db:
            row = db.execute(
                "SELECT owner FROM entries WHERE scope=? AND id=? AND locked=0 AND deleted_at IS NULL",
                (scope, int(entry_id)),
            ).fetchone()
            if not row:
                raise NoteError("这条记录不存在或不属于当前会话。")
            if not admin and row["owner"] != actor:
                raise NoteError("只有这条记录的创建者或 AstrBot 管理员可以删除。")
            db.execute(
                "UPDATE entries SET deleted_at=? WHERE scope=? AND id=? AND locked=0",
                (now.isoformat(), scope, int(entry_id)),
            )
            self._fts_delete(db, int(entry_id))

    def restore(self, scope: str, entry_id: int, actor: str, admin: bool) -> None:
        with self.connect() as db:
            row = db.execute(
                "SELECT * FROM entries WHERE scope=? AND id=? AND locked=0 AND deleted_at IS NOT NULL",
                (scope, int(entry_id)),
            ).fetchone()
            if not row:
                raise NoteError("没有找到这条已删除的记录。")
            if not admin and row["owner"] != actor:
                raise NoteError("只有创建者或 AstrBot 管理员可以恢复。")
            try:
                db.execute(
                    "UPDATE entries SET deleted_at=NULL WHERE scope=? AND id=? AND locked=0",
                    (scope, int(entry_id)),
                )
                self._fts_upsert(
                    db,
                    int(entry_id),
                    row["title"],
                    row["body"],
                    row["reason"],
                    row["tags"],
                    row["links"],
                    _extract_meta_search_text(json.loads(row["meta_json"] or "{}")),
                )
            except sqlite3.IntegrityError as exc:
                raise NoteError("当天已有新日记，请先处理冲突后再恢复旧日记。") from exc

    # ------------------------------------------------------------------ #
    # 独立相册与子相册（仅放专门存进相册的图片，不与小记/日记附图混杂）
    # ------------------------------------------------------------------ #

    def list_albums(self, scope: str) -> list[dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute(
                "SELECT a.*, "
                "(SELECT COUNT(*) FROM album_photos p WHERE p.album_id=a.id AND p.scope=a.scope) AS photo_count, "
                "(SELECT p.id FROM album_photos p WHERE p.album_id=a.id AND p.scope=a.scope "
                " ORDER BY p.taken_date DESC, p.created_at DESC, p.id DESC LIMIT 1) AS cover_photo_id "
                "FROM albums a WHERE a.scope=? ORDER BY a.sort_order ASC, a.id ASC",
                (scope,),
            ).fetchall()
            return [
                {
                    "id": int(r["id"]),
                    "scope": r["scope"],
                    "slug": r["slug"],
                    "name": r["name"],
                    "icon": r["icon"],
                    "description": r["description"],
                    "sort_order": int(r["sort_order"] or 0),
                    "photo_count": int(r["photo_count"] or 0),
                    "cover_photo_id": int(r["cover_photo_id"]) if r["cover_photo_id"] else 0,
                    "created_at": r["created_at"],
                    "updated_at": r["updated_at"],
                }
                for r in rows
            ]

    def get_album(self, scope: str, album_id: int) -> dict[str, Any]:
        with self.connect() as db:
            row = db.execute(
                "SELECT a.*, "
                "(SELECT COUNT(*) FROM album_photos p WHERE p.album_id=a.id AND p.scope=a.scope) AS photo_count "
                "FROM albums a WHERE a.scope=? AND a.id=?",
                (scope, int(album_id)),
            ).fetchone()
            if not row:
                raise NoteError("这个子相册不存在，或不属于当前会话。")
            return {
                "id": int(row["id"]),
                "scope": row["scope"],
                "slug": row["slug"],
                "name": row["name"],
                "icon": row["icon"],
                "description": row["description"],
                "photo_count": int(row["photo_count"] or 0),
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }

    def find_album_by_name(self, scope: str, name_or_slug: str) -> dict[str, Any] | None:
        raw = str(name_or_slug or "").strip()
        if not raw:
            return None
        slug = self._slugify(raw)
        with self.connect() as db:
            row = db.execute(
                "SELECT a.*, "
                "(SELECT COUNT(*) FROM album_photos p WHERE p.album_id=a.id AND p.scope=a.scope) AS photo_count "
                "FROM albums a WHERE a.scope=? AND (a.slug=? OR lower(a.name)=lower(?)) LIMIT 1",
                (scope, slug, raw),
            ).fetchone()
            if not row:
                return None
            return {
                "id": int(row["id"]),
                "scope": row["scope"],
                "slug": row["slug"],
                "name": row["name"],
                "icon": row["icon"],
                "description": row["description"],
                "photo_count": int(row["photo_count"] or 0),
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }

    def create_album(
        self,
        scope: str,
        *,
        name: str,
        icon: str = "🖼️",
        description: str = "",
        now: datetime,
        max_albums: int = 50,
    ) -> tuple[dict[str, Any], bool]:
        clean_name = str(name or "").strip()[:40]
        if not clean_name:
            raise NoteError("子相册名称不能为空。")
        existing = self.find_album_by_name(scope, clean_name)
        if existing:
            return existing, False
        slug = self._slugify(clean_name)
        ts = now.isoformat()
        with self.connect() as db:
            cnt = int(db.execute("SELECT COUNT(*) FROM albums WHERE scope=?", (scope,)).fetchone()[0])
            if cnt >= max_albums:
                raise NoteError(f"当前会话最多创建 {max_albums} 个子相册，请复用或整理已有相册。")
            cur = db.execute(
                "INSERT INTO albums(scope,slug,name,icon,description,sort_order,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (scope, slug, clean_name, (icon or "🖼️")[:8], str(description or "")[:200], cnt, ts, ts),
            )
            aid = int(cur.lastrowid)
        return self.get_album(scope, aid), True

    def update_album(
        self,
        scope: str,
        album_id: int,
        *,
        name: str | None = None,
        icon: str | None = None,
        description: str | None = None,
        now: datetime,
    ) -> dict[str, Any]:
        cur = self.get_album(scope, album_id)
        new_name = str(name).strip()[:40] if name is not None else cur["name"]
        if not new_name:
            raise NoteError("子相册名称不能为空。")
        new_slug = self._slugify(new_name)
        new_icon = (str(icon).strip()[:8] or "🖼️") if icon is not None else cur["icon"]
        new_desc = str(description).strip()[:200] if description is not None else cur["description"]
        with self.connect() as db:
            dup = db.execute(
                "SELECT id FROM albums WHERE scope=? AND slug=? AND id!=?",
                (scope, new_slug, int(album_id)),
            ).fetchone()
            if dup:
                raise NoteError(f"已存在名为「{new_name}」的子相册。")
            db.execute(
                "UPDATE albums SET slug=?, name=?, icon=?, description=?, updated_at=? WHERE scope=? AND id=?",
                (new_slug, new_name, new_icon, new_desc, now.isoformat(), scope, int(album_id)),
            )
        return self.get_album(scope, album_id)

    def delete_album(self, scope: str, album_id: int) -> dict[str, Any]:
        """删除子相册，内部照片安全保留并自动归入「未分类」。"""
        album = self.get_album(scope, album_id)
        with self.connect() as db:
            moved = int(
                db.execute(
                    "UPDATE album_photos SET album_id=NULL WHERE scope=? AND album_id=?",
                    (scope, int(album_id)),
                ).rowcount
                or 0
            )
            db.execute("DELETE FROM albums WHERE scope=? AND id=?", (scope, int(album_id)))
        return {"deleted": True, "id": int(album_id), "name": album["name"], "moved_photos": moved}

    def add_album_photo(
        self,
        scope: str,
        *,
        album_id: int | None = None,
        owner: str = "",
        owner_role: str = "self",
        title: str = "",
        caption: str = "",
        tags: list[str] | None = None,
        taken_date: str = "",
        item: dict[str, Any],
        channel: str = "web",
        now: datetime,
    ) -> dict[str, Any]:
        clean_role = owner_role if owner_role in OWNER_ROLES else "self"
        clean_album_id = int(album_id) if album_id else None
        if clean_album_id is not None:
            self.get_album(scope, clean_album_id)
        ts = now.isoformat()
        day = str(taken_date or "").strip()[:10] or now.date().isoformat()
        clean_tags = list(dict.fromkeys(str(t).strip()[:40] for t in (tags or ()) if str(t).strip()))[:20]
        clean_title = str(title or "").strip()[:120] or Path(str(item.get("name") or "照片")).stem[:80] or "照片"
        clean_caption = str(caption or "").strip()[:2000]
        with self.connect() as db:
            cur = db.execute(
                "INSERT INTO album_photos(scope,album_id,owner,owner_role,title,caption,tags,taken_date,"
                "name,stored_name,size,sha256,channel,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    scope,
                    clean_album_id,
                    str(owner or ""),
                    clean_role,
                    clean_title,
                    clean_caption,
                    json.dumps(clean_tags, ensure_ascii=False),
                    day,
                    item["name"],
                    item["stored_name"],
                    int(item["size"]),
                    item["sha256"],
                    str(channel or "web")[:24],
                    ts,
                    ts,
                ),
            )
            pid = int(cur.lastrowid)
            if clean_album_id is not None:
                db.execute("UPDATE albums SET updated_at=? WHERE id=?", (ts, clean_album_id))
        return self.get_album_photo(scope, pid)

    @staticmethod
    def _photo_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "scope": row["scope"],
            "album_id": int(row["album_id"]) if row["album_id"] is not None else 0,
            "album_name": str(row["album_name"] or ""),
            "album_icon": str(row["album_icon"] or ""),
            "owner": row["owner"],
            "owner_role": row["owner_role"],
            "title": row["title"],
            "caption": row["caption"],
            "tags": json.loads(row["tags"] or "[]"),
            "taken_date": row["taken_date"],
            "name": row["name"],
            "stored_name": row["stored_name"],
            "size": int(row["size"]),
            "channel": row["channel"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def get_album_photo(self, scope: str, photo_id: int) -> dict[str, Any]:
        with self.connect() as db:
            row = db.execute(
                "SELECT p.*, a.name AS album_name, a.icon AS album_icon "
                "FROM album_photos p LEFT JOIN albums a ON p.album_id=a.id "
                "WHERE p.scope=? AND p.id=?",
                (scope, int(photo_id)),
            ).fetchone()
            if not row:
                raise NoteError("这张相册照片不存在，或不属于当前会话。")
            return self._photo_row(row)

    def list_album_photos(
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
        page = max(1, int(page or 1))
        limit = max(1, min(60, int(limit or 36)))
        clauses = ["p.scope=?"]
        params: list[Any] = [scope]
        if uncategorized:
            clauses.append("p.album_id IS NULL")
        elif album_id:
            clauses.append("p.album_id=?")
            params.append(int(album_id))
        if owner_role in OWNER_ROLES:
            clauses.append("p.owner_role=?")
            params.append(owner_role)
        if tag:
            like = f'%"{_escape_like(tag)}"%'
            clauses.append("p.tags LIKE ? ESCAPE '\\'")
            params.append(like)
        if query:
            for term in [t for t in str(query).strip().split() if t][:6]:
                like = f"%{_escape_like(term)}%"
                clauses.append(
                    "(p.title LIKE ? ESCAPE '\\' OR p.caption LIKE ? ESCAPE '\\' "
                    "OR p.tags LIKE ? ESCAPE '\\' OR p.name LIKE ? ESCAPE '\\')"
                )
                params.extend([like, like, like, like])
        where_sql = " AND ".join(clauses)
        with self.connect() as db:
            total = int(db.execute(f"SELECT COUNT(*) FROM album_photos p WHERE {where_sql}", params).fetchone()[0])
            uncat_cnt = int(
                db.execute("SELECT COUNT(*) FROM album_photos WHERE scope=? AND album_id IS NULL", (scope,)).fetchone()[0]
            )
            all_cnt = int(db.execute("SELECT COUNT(*) FROM album_photos WHERE scope=?", (scope,)).fetchone()[0])
            rows = db.execute(
                "SELECT p.*, a.name AS album_name, a.icon AS album_icon "
                f"FROM album_photos p LEFT JOIN albums a ON p.album_id=a.id WHERE {where_sql} "
                "ORDER BY p.taken_date DESC, p.created_at DESC, p.id DESC LIMIT ? OFFSET ?",
                [*params, limit, (page - 1) * limit],
            ).fetchall()
        return {
            "total": total,
            "all_count": all_cnt,
            "uncategorized_count": uncat_cnt,
            "page": page,
            "limit": limit,
            "items": [self._photo_row(r) for r in rows],
        }

    def update_album_photo(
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
        now: datetime,
    ) -> dict[str, Any]:
        cur = self.get_album_photo(scope, photo_id)
        new_album_id = cur["album_id"] or None
        if album_id is not _UNSET:
            if album_id in (None, 0, ""):
                new_album_id = None
            else:
                self.get_album(scope, int(album_id))
                new_album_id = int(album_id)
        new_title = str(title).strip()[:120] if title is not None else cur["title"]
        new_caption = str(caption).strip()[:2000] if caption is not None else cur["caption"]
        new_tags = (
            list(dict.fromkeys(str(t).strip()[:40] for t in tags if str(t).strip()))[:20]
            if tags is not None
            else cur["tags"]
        )
        new_role = owner_role if (owner_role in OWNER_ROLES) else cur["owner_role"]
        new_date = str(taken_date).strip()[:10] if taken_date is not None else cur["taken_date"]
        with self.connect() as db:
            db.execute(
                "UPDATE album_photos SET album_id=?, title=?, caption=?, tags=?, owner_role=?, taken_date=?, updated_at=? "
                "WHERE scope=? AND id=?",
                (
                    new_album_id,
                    new_title,
                    new_caption,
                    json.dumps(new_tags, ensure_ascii=False),
                    new_role,
                    new_date or cur["taken_date"],
                    now.isoformat(),
                    scope,
                    int(photo_id),
                ),
            )
        return self.get_album_photo(scope, photo_id)

    def delete_album_photo(self, scope: str, photo_id: int) -> dict[str, Any]:
        photo = self.get_album_photo(scope, photo_id)
        with self.connect() as db:
            db.execute("DELETE FROM album_photos WHERE scope=? AND id=?", (scope, int(photo_id)))
        return photo

    # ------------------------------------------------------------------ #
    # 数据格式化（仅管理后台与管理员命令调用，绝不开放给模型工具）
    # ------------------------------------------------------------------ #

    def format_scope(self, scope: str) -> dict[str, Any]:
        """彻底清空指定会话的全部公开记录、回收站、自定义本子、相册与照片、修订留痕、附件索引与会话策略。"""
        clean_scope = str(scope or "").strip()
        if not clean_scope:
            raise NoteError("请指定要清空的会话。")
        stored_names: list[str] = []
        with self.connect() as db:
            entry_ids = [
                int(r[0])
                for r in db.execute(
                    "SELECT id FROM entries WHERE scope=? AND locked=0",
                    (clean_scope,),
                ).fetchall()
            ]
            if entry_ids:
                stored_names.extend(
                    str(r[0])
                    for r in db.execute(
                        "SELECT stored_name FROM attachments "
                        "WHERE entry_id IN (SELECT id FROM entries WHERE scope=? AND locked=0)",
                        (clean_scope,),
                    ).fetchall()
                )
                if self.fts_enabled:
                    db.execute(
                        "DELETE FROM entries_fts "
                        "WHERE rowid IN (SELECT id FROM entries WHERE scope=? AND locked=0)",
                        (clean_scope,),
                    )
                db.execute(
                    "DELETE FROM attachments "
                    "WHERE entry_id IN (SELECT id FROM entries WHERE scope=? AND locked=0)",
                    (clean_scope,),
                )
                db.execute(
                    "DELETE FROM writes "
                    "WHERE entry_id IN (SELECT id FROM entries WHERE scope=? AND locked=0)",
                    (clean_scope,),
                )
                rev_cur = db.execute(
                    "DELETE FROM entry_revisions "
                    "WHERE entry_id IN (SELECT id FROM entries WHERE scope=? AND locked=0) "
                    "OR (scope=? AND locked=0)",
                    (clean_scope, clean_scope),
                )
            else:
                rev_cur = db.execute(
                    "DELETE FROM entry_revisions WHERE scope=? AND locked=0",
                    (clean_scope,),
                )
            revisions_deleted = int(rev_cur.rowcount or 0)
            db.execute("DELETE FROM entries WHERE scope=? AND locked=0", (clean_scope,))
            books_deleted = int(db.execute("DELETE FROM books WHERE scope=?", (clean_scope,)).rowcount or 0)

            photo_names = [
                str(r[0])
                for r in db.execute(
                    "SELECT stored_name FROM album_photos WHERE scope=?",
                    (clean_scope,),
                ).fetchall()
            ]
            stored_names.extend(photo_names)
            photos_deleted = int(db.execute("DELETE FROM album_photos WHERE scope=?", (clean_scope,)).rowcount or 0)
            albums_deleted = int(db.execute("DELETE FROM albums WHERE scope=?", (clean_scope,)).rowcount or 0)
            db.execute("DELETE FROM session_settings WHERE scope=?", (clean_scope,))
        return {
            "mode": "scope",
            "scope": clean_scope,
            "entries_deleted": len(entry_ids),
            "books_deleted": books_deleted,
            "albums_deleted": albums_deleted,
            "photos_deleted": photos_deleted,
            "revisions_deleted": revisions_deleted,
            "attachments_deleted": len(stored_names),
            "stored_names": stored_names,
        }

    def format_all(self) -> dict[str, Any]:
        """彻底格式化整个生活宝石匣（全部会话、本子、相册与照片、附件、修订留痕、会话策略与悄悄话带锁暗格）。

        保留 kv_meta 中的历史迁移标记（migrated_*），防止重载后旧版跨插件历史数据复活。
        返回值不暴露任何带锁条目数量。
        """
        with self.connect() as db:
            entries_deleted = int(db.execute("SELECT COUNT(*) FROM entries WHERE locked=0").fetchone()[0])
            books_deleted = int(db.execute("SELECT COUNT(*) FROM books").fetchone()[0])
            albums_deleted = int(db.execute("SELECT COUNT(*) FROM albums").fetchone()[0])
            photos_deleted = int(db.execute("SELECT COUNT(*) FROM album_photos").fetchone()[0])
            revisions_deleted = int(db.execute("SELECT COUNT(*) FROM entry_revisions WHERE locked=0").fetchone()[0])
            attachments_deleted = int(db.execute("SELECT COUNT(*) FROM attachments").fetchone()[0])

            db.execute("DELETE FROM attachments")
            db.execute("DELETE FROM entry_revisions")
            db.execute("DELETE FROM writes")
            db.execute("DELETE FROM entries")
            db.execute("DELETE FROM books")
            db.execute("DELETE FROM album_photos")
            db.execute("DELETE FROM albums")
            db.execute("DELETE FROM session_settings")
            if self.fts_enabled:
                db.execute("DELETE FROM entries_fts")
            db.execute("DELETE FROM kv_meta WHERE key NOT LIKE 'migrated_%'")
            has_seq = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sqlite_sequence'"
            ).fetchone()
            if has_seq:
                db.execute(
                    "DELETE FROM sqlite_sequence WHERE name IN ('entries','books','albums','album_photos','attachments','writes','entry_revisions')"
                )

        # 在事务外执行 VACUUM 回收磁盘空间
        conn = sqlite3.connect(self.db_path, timeout=15, isolation_level=None)
        try:
            conn.execute("PRAGMA busy_timeout=15000")
            conn.execute("VACUUM")
        except sqlite3.Error:
            pass
        finally:
            conn.close()

        return {
            "mode": "all",
            "entries_deleted": entries_deleted,
            "books_deleted": books_deleted,
            "albums_deleted": albums_deleted,
            "photos_deleted": photos_deleted,
            "revisions_deleted": revisions_deleted,
            "attachments_deleted": attachments_deleted,
            "locked_cleared": True,
        }
