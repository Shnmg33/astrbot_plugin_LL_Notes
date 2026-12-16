"""附件存取引擎：支持消息内附件、安全白名单工作区文件与网页端手动上传，绝不放开任意系统路径。"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import ipaddress
import os
import re
import socket
import uuid
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from .config import NoteError

SENSITIVE_DIR_NAMES = frozenset(
    {".git", ".ssh", ".gnupg", ".aws", ".venv", "venv", "__pycache__", "node_modules"}
)
SENSITIVE_EXACT_NAMES = frozenset(
    {
        ".env",
        "cmd_config.json",
        "plugins.json",
        "mcp_server.json",
        "id_rsa",
        "id_rsa.pub",
        "id_ed25519",
        "id_ed25519.pub",
        "authorized_keys",
        "known_hosts",
    }
)
SENSITIVE_SUFFIXES = (
    ".sqlite",
    ".sqlite3",
    ".sqlite3-wal",
    ".sqlite3-shm",
    ".db",
    ".db-wal",
    ".db-shm",
    ".key",
    ".pem",
    ".p12",
    ".pfx",
    ".kdbx",
)
SENSITIVE_CONFIG_EXTS = frozenset({".json", ".yaml", ".yml", ".toml", ".ini", ".conf", ".cfg", ".env"})


def normalize_umo_for_workspace(umo: str) -> str:
    """与 AstrBot 内置工作区目录命名保持一致。"""
    try:
        from astrbot.core.workspace import normalize_umo_for_workspace as _astr_norm

        return str(_astr_norm(umo))
    except Exception:
        normalized = re.sub(r"[^A-Za-z0-9._-]+", "_", str(umo or "").strip())
        return normalized or "unknown"


def _astrbot_workspaces_root(data_root: Path) -> Path:
    try:
        from astrbot.core.utils.astrbot_path import get_astrbot_workspaces_path

        p = Path(get_astrbot_workspaces_path())
        if p.is_dir():
            return p.resolve()
    except Exception:
        pass
    return (Path(data_root).parent.parent / "workspaces").resolve(strict=False)


def is_sensitive_local_file(path: Path, rel_parts: tuple[str, ...], *, forbid_private: bool = False) -> bool:
    """拦截配置文件、密钥、数据库、隐藏敏感目录以及工作站 private/ 秘密抽屉。"""
    for seg in rel_parts[:-1]:
        low = seg.lower()
        if low in SENSITIVE_DIR_NAMES:
            return True
        if forbid_private and low == "private":
            return True
    name = path.name.lower()
    if name in SENSITIVE_EXACT_NAMES or name.startswith(".env."):
        return True
    if name.endswith("_config.json") or any(name.endswith(sfx) for sfx in SENSITIVE_SUFFIXES):
        return True
    if path.suffix.lower() in SENSITIVE_CONFIG_EXTS and any(
        tok in name for tok in ("secret", "credential", "private_key", "token")
    ):
        return True
    return False


def resolve_allowed_attachment_roots(
    data_root: Path,
    settings: Any,
    *,
    event: Any = None,
    actor_id: str = "",
) -> list[dict[str, Any]]:
    """构建允许作为附件来源的本地目录白名单（按匹配优先级排列）。"""
    data_root = Path(data_root).resolve(strict=False)
    plugins_data_root = data_root.parent
    astrbot_data_root = plugins_data_root.parent

    roots: list[dict[str, Any]] = []
    seen: set[Path] = set()

    def _add(path: Path, label: str, *, forbid_private: bool = False) -> None:
        try:
            resolved = path.resolve(strict=True)
        except OSError:
            return
        if not resolved.is_dir():
            return
        # 禁止误将整个根目录或整个 AstrBot data 目录直接加入白名单
        if resolved == resolved.parent or resolved == astrbot_data_root or resolved == plugins_data_root:
            return
        if resolved in seen:
            return
        seen.add(resolved)
        roots.append({"label": label, "root": resolved, "forbid_private": forbid_private})

    if getattr(settings, "auto_detect_workspace_attachments", True):
        ws_root = _astrbot_workspaces_root(data_root)
        umo = str(getattr(event, "unified_msg_origin", "") or "").strip() if event is not None else ""
        if umo and ws_root.is_dir():
            _add(ws_root / normalize_umo_for_workspace(umo), "astrbot_session_workspace")
            if ":" in umo:
                suffix_umo = ":" + umo.split(":", 1)[1]
                _add(ws_root / normalize_umo_for_workspace(suffix_umo), "astrbot_session_workspace")
        if ws_root.is_dir():
            _add(ws_root, "astrbot_workspaces")

        lw_spaces = plugins_data_root / "astrbot_plugin_life_workspace" / "spaces"
        if lw_spaces.is_dir():
            clean_actor = str(actor_id or "").strip()
            if clean_actor and (lw_spaces / clean_actor).is_dir():
                _add(lw_spaces / clean_actor, "life_workspace", forbid_private=True)
            else:
                for sub in sorted(lw_spaces.iterdir()):
                    if sub.is_dir() and not sub.name.startswith("."):
                        _add(sub, f"life_workspace:{sub.name}", forbid_private=True)

        aiimg_dir = plugins_data_root / "astrbot_plugin_gitee_aiimg" / "images"
        if aiimg_dir.is_dir():
            _add(aiimg_dir, "aiimg_images")

    for raw in getattr(settings, "allowed_attachment_dirs", ()) or ():
        clean = str(raw or "").strip()
        if not clean:
            continue
        p = Path(clean)
        if not p.is_absolute():
            p = astrbot_data_root / p
        _add(p, f"custom:{p.name or clean}")

    return roots


def _has_symlink_component(candidate: Path, stop_at: Path) -> bool:
    cur = candidate
    while True:
        if cur.is_symlink():
            return True
        if cur == stop_at or cur == cur.parent:
            return False
        cur = cur.parent


def resolve_local_attachment_path(raw_path: str, roots: list[dict[str, Any]]) -> Path:
    """在白名单目录内解析并校验本地文件，拦截路径穿越、软链接逃逸与敏感文件。"""
    if not isinstance(raw_path, str):
        raise NoteError("本地文件路径必须是字符串。")
    text = raw_path.strip()
    if not text or "\x00" in text:
        raise NoteError("本地文件路径无效。")
    if text.startswith(("http://", "https://", "base64://", "data:")):
        raise NoteError("local_files 仅接受工作区本地路径，不能传网络链接。")
    if text.startswith("file:"):
        parts = urlsplit(text)
        if parts.netloc not in ("", "localhost"):
            raise NoteError("不支持远程 file URI。")
        text = unquote(parts.path)
        if os.name == "nt" and re.match(r"^/[A-Za-z]:", text):
            text = text[1:]
    if not roots:
        raise NoteError("当前未检测到可用的工作区目录，请在插件配置 allowed_attachment_dirs 中添加目录。")

    req = Path(text)
    matched: tuple[Path, dict[str, Any]] | None = None

    if req.is_absolute():
        for entry in roots:
            root = entry["root"]
            try:
                resolved = req.resolve(strict=True)
            except OSError:
                break
            if resolved.is_relative_to(root):
                if _has_symlink_component(req, root):
                    raise NoteError("不允许附带符号链接文件。")
                matched = (resolved, entry)
                break
        if matched is None:
            raise NoteError(f"文件「{req.name or text}」不在允许的工作区白名单目录内或不存在。")
    else:
        norm_rel = text.replace("\\", "/").lstrip("/")
        if not norm_rel or ".." in Path(norm_rel).parts:
            raise NoteError("工作区相对路径不能包含上级目录穿越（..）。")
        for entry in roots:
            root = entry["root"]
            cand = root / norm_rel
            try:
                if not cand.exists():
                    continue
                if _has_symlink_component(cand, root):
                    raise NoteError("不允许附带符号链接文件。")
                resolved = cand.resolve(strict=True)
            except NoteError:
                raise
            except OSError:
                continue
            if resolved.is_relative_to(root) and resolved.is_file():
                matched = (resolved, entry)
                break
        if matched is None:
            raise NoteError(f"未在允许的工作区目录中找到文件「{norm_rel}」。")

    resolved, entry = matched
    if not resolved.is_file():
        raise NoteError("目标路径不是普通文件。")
    rel_parts = resolved.relative_to(entry["root"]).parts
    if entry.get("forbid_private") and any(seg.lower() == "private" for seg in rel_parts[:-1]):
        raise NoteError("工作站秘密抽屉 private/ 中的文件不能直接附到公开记录，请先发布到 outbox/。")
    if is_sensitive_local_file(resolved, rel_parts, forbid_private=bool(entry.get("forbid_private"))):
        raise NoteError("出于安全保护，不能将配置文件、密钥或数据库作为附件保存。")
    return resolved


def list_recent_workspace_files(roots: list[dict[str, Any]], *, limit: int = 20) -> list[dict[str, Any]]:
    """列出白名单工作区中最近修改的可附带文件（浅层遍历，跳过敏感目录和秘密抽屉）。"""
    found: list[tuple[float, dict[str, Any]]] = []
    seen_files: set[Path] = set()
    budget = 600

    for entry in roots:
        root: Path = entry["root"]
        label: str = entry["label"]
        forbid_private = bool(entry.get("forbid_private"))
        stack: list[tuple[Path, int]] = [(root, 0)]
        while stack and budget > 0:
            cur, depth = stack.pop()
            if depth > 4:
                continue
            try:
                children = list(cur.iterdir())
            except OSError:
                continue
            for child in children:
                if budget <= 0:
                    break
                budget -= 1
                try:
                    if child.is_symlink():
                        continue
                    rel_parts = child.relative_to(root).parts
                    if child.is_dir():
                        low = child.name.lower()
                        if low in SENSITIVE_DIR_NAMES or (forbid_private and low == "private"):
                            continue
                        if depth < 4:
                            stack.append((child, depth + 1))
                    elif child.is_file():
                        resolved = child.resolve()
                        if resolved in seen_files:
                            continue
                        if is_sensitive_local_file(resolved, rel_parts, forbid_private=forbid_private):
                            continue
                        st = resolved.stat()
                        if st.st_size <= 0:
                            continue
                        seen_files.add(resolved)
                        found.append(
                            (
                                st.st_mtime,
                                {
                                    "root": label,
                                    "path": Path(*rel_parts).as_posix(),
                                    "name": resolved.name,
                                    "size": st.st_size,
                                },
                            )
                        )
                except OSError:
                    continue

    found.sort(key=lambda pair: pair[0], reverse=True)
    return [item for _, item in found[: max(1, min(50, int(limit)))]]


def component_type(component):
    value = getattr(component, "type", "")
    return str(getattr(value, "value", value)).lower()


def collect_attachments(event):
    """当前消息优先，再读取一层引用消息，不扫描历史记录。"""
    messages = event.get_messages() or []
    found = []
    seen = set()

    def visit(chain, origin):
        for component in chain:
            if component_type(component) not in ("image", "file") or id(component) in seen:
                continue
            seen.add(id(component))
            found.append(
                {
                    "id": len(found) + 1,
                    "origin": origin,
                    "kind": component_type(component),
                    "name": safe_name(
                        getattr(component, "name", "")
                        or ("图片" if component_type(component) == "image" else "文件")
                    ),
                    "component": component,
                }
            )
            if len(found) >= 32:
                return

    visit(messages, "当前消息")
    for component in messages:
        if len(found) >= 32:
            break
        if component_type(component) == "reply":
            visit(getattr(component, "chain", None) or [], "引用消息")
    return found[:32]


def safe_name(name):
    name = str(name).replace("\\", "/").rsplit("/", 1)[-1]
    name = re.sub(r"[\x00-\x1f\x7f<>:\"|?*]", "_", name).strip(" .")
    return name[:120] or "attachment"


def local_file_exists(value):
    if not value or value.startswith(("http://", "https://", "base64://", "data:")):
        return False
    try:
        return Path(value).is_file()
    except OSError:
        return False


def validate_url(url):
    try:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError
        if parts.username or parts.password or parts.port == 0:
            raise ValueError
    except ValueError as exc:
        raise NoteError("附件地址必须是有效的 HTTP(S) 地址。") from exc
    return parts


def check_address(host):
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return
    if not address.is_global:
        raise NoteError("默认不下载内网、回环或保留地址的附件。")


def _make_public_resolver():
    from aiohttp.resolver import DefaultResolver

    class PublicResolver(DefaultResolver):
        async def resolve(self, host, port=0, family=socket.AF_INET):
            addresses = await super().resolve(host, port, family)
            for address in addresses:
                check_address(address["host"])
            return addresses

    return PublicResolver()


def image_suffix(header):
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if header.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if header.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if header.startswith(b"RIFF") and header[8:12] == b"WEBP":
        return ".webp"
    if header.startswith(b"BM"):
        return ".bmp"
    return ""


def mime_for_image_header(header: bytes) -> str:
    sfx = image_suffix(header)
    return {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".gif": "image/gif",
        ".webp": "image/webp",
        ".bmp": "image/bmp",
    }.get(sfx, "application/octet-stream")


def make_image_thumbnail(path: Path, *, max_side: int = 480) -> tuple[bytes, str]:
    """为相册网格生成轻量缩略图（优先用 Pillow + EXIF 校正；缺失或小图则平滑回退原图）。"""
    raw = path.read_bytes()
    header = raw[:16]
    orig_mime = mime_for_image_header(header)
    # 小图或小于 1.2 MiB 的动图直接返回，兼顾速度与动图展示
    if len(raw) <= 100 * 1024 or (orig_mime == "image/gif" and len(raw) <= 1200 * 1024):
        return raw, orig_mime
    try:
        from io import BytesIO
        from PIL import Image, ImageOps

        with Image.open(BytesIO(raw)) as im:
            im = ImageOps.exif_transpose(im)
            if im.width <= max_side and im.height <= max_side and len(raw) <= 350 * 1024:
                return raw, orig_mime
            im.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
            out = BytesIO()
            if im.mode not in ("RGB", "RGBA"):
                im = im.convert("RGBA" if "A" in im.getbands() else "RGB")
            im.save(out, format="WEBP", quality=82, method=4)
            return out.getvalue(), "image/webp"
    except Exception:
        return raw, orig_mime


class AttachmentStore:
    def __init__(self, root, settings):
        self.root = Path(root) / "attachments"
        self.root.mkdir(parents=True, exist_ok=True)
        self.settings = settings
        self.max_bytes = settings.max_attachment_mb * 1024 * 1024

    def path(self, stored_name):
        if Path(stored_name).name != stored_name:
            raise NoteError("附件索引无效。")
        path = self.root / stored_name
        if path.is_symlink():
            raise NoteError("附件索引不能指向符号链接。")
        return path

    def remove(self, items):
        for item in items:
            self.path(item["stored_name"]).unlink(missing_ok=True)

    def remove_all(self) -> int:
        """清空附件目录下的全部普通文件（不跟随符号链接）。"""
        removed = 0
        if not self.root.is_dir():
            return 0
        for p in list(self.root.iterdir()):
            if p.is_symlink() or not p.is_file():
                continue
            try:
                p.unlink(missing_ok=True)
                removed += 1
            except OSError:
                continue
        return removed

    def _usage(self):
        return sum(p.stat().st_size for p in self.root.iterdir() if p.is_file())

    def _write_chunk(self, output, data, size, remaining):
        size += len(data)
        if size > min(self.max_bytes, remaining):
            raise NoteError("附件超过单文件限制或宝石匣附件总容量限制。")
        output.write(data)
        return size

    def _copy_local(self, source, target, remaining):
        path = Path(source)
        if not path.is_file():
            raise NoteError("平台尚未提供可读取的本地附件。")
        size = 0
        with path.open("rb") as stream, target.open("xb") as output:
            while data := stream.read(64 * 1024):
                size = self._write_chunk(output, data, size, remaining)

    def _copy_base64(self, source, target, remaining):
        encoded = source[9:] if source.startswith("base64://") else source.split(",", 1)[1]
        if len(encoded) > ((min(self.max_bytes, remaining) + 2) // 3) * 4 + 4:
            raise NoteError("附件超过大小限制。")
        try:
            data = base64.b64decode(encoded, validate=True)
        except (ValueError, base64.binascii.Error) as exc:
            raise NoteError("附件的 Base64 内容无效。") from exc
        with target.open("xb") as output:
            self._write_chunk(output, data, 0, remaining)

    async def _download(self, source, target, remaining):
        import aiohttp

        resolver = None if self.settings.allow_private_attachment_urls else _make_public_resolver()
        connector = aiohttp.TCPConnector(resolver=resolver)
        timeout = aiohttp.ClientTimeout(total=30, connect=10)
        async with AsyncExitStack() as stack:
            if resolver is not None:
                stack.push_async_callback(resolver.close)
            session = await stack.enter_async_context(
                aiohttp.ClientSession(connector=connector, timeout=timeout, trust_env=False)
            )
            url = source
            for _ in range(6):
                parts = validate_url(url)
                if not self.settings.allow_private_attachment_urls:
                    check_address(parts.hostname)
                async with session.get(url, allow_redirects=False) as response:
                    if response.status in (301, 302, 303, 307, 308):
                        location = response.headers.get("Location")
                        if not location:
                            raise NoteError("附件下载重定向缺少目标地址。")
                        url = str(response.url.join(aiohttp.client_reqrep.URL(location)))
                        continue
                    if response.status != 200:
                        raise NoteError(f"附件服务器返回 HTTP {response.status}。")
                    length = response.content_length
                    if length is not None and length > min(self.max_bytes, remaining):
                        raise NoteError("附件超过大小限制。")
                    size = 0
                    with target.open("xb") as output:
                        async for data in response.content.iter_chunked(64 * 1024):
                            size = self._write_chunk(output, data, size, remaining)
                    return
            raise NoteError("附件下载重定向次数过多。")

    async def save(self, candidate):
        usage = await asyncio.to_thread(self._usage)
        remaining = self.settings.total_attachment_mb * 1024 * 1024 - usage
        if remaining <= 0:
            raise NoteError("宝石匣附件总容量已满。")
        component = candidate["component"]
        if candidate["kind"] == "file":
            local = getattr(component, "file_", "") or ""
            url = getattr(component, "url", "") or ""
            exists = await asyncio.to_thread(local_file_exists, local)
            source = local if exists else (url or local)
            if not source and hasattr(component, "get_file"):
                source = await component.get_file(allow_return_url=True)
        else:
            source = (
                getattr(component, "url", "")
                or getattr(component, "file", "")
                or getattr(component, "path", "")
            )
        if not isinstance(source, str) or not source:
            raise NoteError("平台没有提供附件下载地址或本地文件。")
        token = uuid.uuid4().hex
        target = self.root / f"{token}.part"
        try:
            if source.startswith(("http://", "https://")):
                await self._download(source, target, remaining)
            elif source.startswith("base64://") or (
                source.startswith("data:") and ";base64," in source
            ):
                await asyncio.to_thread(self._copy_base64, source, target, remaining)
            else:
                if source.startswith("file:"):
                    parts = urlsplit(source)
                    if parts.netloc not in ("", "localhost"):
                        raise NoteError("不支持远程 file URI。")
                    source = unquote(parts.path)
                    if os.name == "nt" and re.match(r"^/[A-Za-z]:", source):
                        source = source[1:]
                await asyncio.to_thread(self._copy_local, source, target, remaining)
            return await asyncio.to_thread(self._finish, candidate, target, token)
        except BaseException:
            target.unlink(missing_ok=True)
            raise

    async def save_local_file(self, source_path: Path, display_name: str = "") -> dict[str, Any]:
        """将已通过白名单校验的工作区本地文件拷贝存为宝石匣附件副本。"""
        usage = await asyncio.to_thread(self._usage)
        remaining = self.settings.total_attachment_mb * 1024 * 1024 - usage
        if remaining <= 0:
            raise NoteError("宝石匣附件总容量已满。")
        src = Path(source_path)
        if not src.is_file():
            raise NoteError("目标本地文件不存在。")
        token = uuid.uuid4().hex
        target = self.root / f"{token}.part"
        name = safe_name(display_name or src.name)
        try:
            await asyncio.to_thread(self._copy_local, str(src), target, remaining)
            return await asyncio.to_thread(self._finish_generic, name, target, token)
        except BaseException:
            target.unlink(missing_ok=True)
            raise

    async def save_bytes(self, raw_bytes: bytes, filename: str) -> dict[str, Any]:
        """将网页端上传的原始字节写入宝石匣附件目录。"""
        if not isinstance(raw_bytes, (bytes, bytearray)) or len(raw_bytes) == 0:
            raise NoteError("上传的文件内容为空。")
        usage = await asyncio.to_thread(self._usage)
        remaining = self.settings.total_attachment_mb * 1024 * 1024 - usage
        if remaining <= 0:
            raise NoteError("宝石匣附件总容量已满。")
        if len(raw_bytes) > min(self.max_bytes, remaining):
            raise NoteError(f"附件超过单文件限制（{self.settings.max_attachment_mb} MiB）或宝石匣总容量限制。")
        token = uuid.uuid4().hex
        target = self.root / f"{token}.part"
        name = safe_name(filename or "attachment")

        def _write() -> dict[str, Any]:
            with target.open("xb") as output:
                output.write(raw_bytes)
            return self._finish_generic(name, target, token)

        try:
            return await asyncio.to_thread(_write)
        except BaseException:
            target.unlink(missing_ok=True)
            raise

    def _finish_generic(self, name: str, target: Path, token: str) -> dict[str, Any]:
        size = target.stat().st_size
        if size == 0:
            raise NoteError("附件内容为空。")
        digest = hashlib.sha256()
        with target.open("rb") as stream:
            header = stream.read(16)
            digest.update(header)
            while data := stream.read(64 * 1024):
                digest.update(data)
        suffix = image_suffix(header)
        kind = "image" if suffix else "file"
        extension = suffix or Path(name).suffix[:12]
        extension = extension if re.fullmatch(r"\.[A-Za-z0-9]+", extension) else ".bin"
        stored_name = token + extension
        target.rename(self.root / stored_name)
        return {
            "kind": kind,
            "name": name,
            "stored_name": stored_name,
            "size": size,
            "sha256": digest.hexdigest(),
        }

    def _finish(self, candidate, target, token):
        size = target.stat().st_size
        if size == 0:
            raise NoteError("附件内容为空。")
        digest = hashlib.sha256()
        with target.open("rb") as stream:
            header = stream.read(16)
            digest.update(header)
            while data := stream.read(64 * 1024):
                digest.update(data)
        suffix = image_suffix(header) if candidate["kind"] == "image" else ""
        kind = "image" if suffix else "file"
        name = safe_name(candidate["name"])
        if suffix and name == "图片":
            name = f"图片{suffix}"
        elif candidate["kind"] == "image" and not suffix:
            name = "图片原文件.bin"
        extension = suffix or Path(name).suffix[:12]
        extension = extension if re.fullmatch(r"\.[A-Za-z0-9]+", extension) else ".bin"
        stored_name = token + extension
        target.rename(self.root / stored_name)
        return {
            "kind": kind,
            "name": name,
            "stored_name": stored_name,
            "size": size,
            "sha256": digest.hexdigest(),
        }
