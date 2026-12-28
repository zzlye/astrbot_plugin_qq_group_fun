"""群撤回消息图文留存与权限查询模块：静默缓存、撤回后本地短期归档、滚动清理及多模态查图。"""

import asyncio
import base64
from collections import deque
from dataclasses import dataclass, field
import io
import json
import os
from pathlib import Path
import re
import time
from urllib.parse import unquote, urlparse
import urllib.request

try:
    from PIL import Image as PILImage
except Exception:
    PILImage = None

from astrbot.api import logger
from astrbot.api.message_components import Image

from .identity import normalize_qq


RECALL_QUERY_TOOL = "query_qq_recalled_messages"

# 撤回前内存暂存区限制：仅用于捕获刚发出不久便被撤回的消息，未撤回消息不落盘。
STAGING_MAX_PER_GROUP = 200
STAGING_MAX_IMAGE_BYTES_TOTAL = 16 * 1024 * 1024  # 全局内存暂存图片总上限 16MB
STAGING_MAX_IMAGES_PER_MSG = 4
ARCHIVE_MAX_SINGLE_IMAGE_BYTES = 8 * 1024 * 1024
ARCHIVE_IMAGE_MAX_SIDE = 1024


def _bounded_int(value, minimum: int, maximum: int, fallback: int) -> int:
    """把配置数值安全约束在合法闭区间内。"""
    try:
        return max(minimum, min(maximum, int(value)))
    except (TypeError, ValueError):
        return fallback


def _normalize_qq_set(values) -> set[str]:
    """把配置中的群号或 QQ 列表规范为数字字符串集合。"""
    if not isinstance(values, list):
        return set()
    out = {normalize_qq(item) for item in values}
    out.discard("")
    return out


def recall_archive_group_allowed(group_id: str, config: dict) -> bool:
    """撤回留存使用完全独立的开关与群白名单；开关关闭或白名单留空时不对任何群启用。"""
    if not isinstance(config, dict) or not config.get("recall_archive_enabled", False):
        return False
    gid = normalize_qq(group_id)
    if not gid:
        return False
    allowed = _normalize_qq_set(config.get("recall_archive_group_whitelist", []))
    return gid in allowed


def _sniff_mime(raw_bytes: bytes) -> str:
    """按图片文件头魔数识别 MIME 类型，拒绝非图片响应。"""
    if len(raw_bytes) >= 12 and raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WEBP":
        return "image/webp"
    if raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw_bytes.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw_bytes.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    return ""


def _mime_to_ext(mime: str) -> str:
    """将 MIME 类型映射为标准文件后缀。"""
    return {
        "image/jpeg": ".jpg",
        "image/png": ".png",
        "image/webp": ".webp",
        "image/gif": ".gif",
    }.get(mime, ".jpg")


def _normalize_archive_image_bytes(raw_bytes: bytes) -> tuple[bytes, str]:
    """校验并适度压缩归档图片（限制最长边 1024px），兼顾识图清晰度与磁盘占用。"""
    if not raw_bytes or len(raw_bytes) < 64 or len(raw_bytes) > ARCHIVE_MAX_SINGLE_IMAGE_BYTES:
        return b"", ""
    mime = _sniff_mime(raw_bytes)
    if not mime:
        return b"", ""
    # 动图保留首帧清晰静态图（兼容多模态模型识图且大幅降体积）；大图统一缩放到 1024px 以内。
    if PILImage is not None and (
        len(raw_bytes) > 280 * 1024 or mime not in ("image/jpeg", "image/png")
    ):
        try:
            with PILImage.open(io.BytesIO(raw_bytes)) as im:
                if im.mode in ("RGBA", "LA", "P"):
                    bg = PILImage.new("RGB", im.size, (255, 255, 255))
                    rgba = im.convert("RGBA")
                    bg.paste(rgba, mask=rgba.split()[-1])
                    rgb = bg
                else:
                    rgb = im.convert("RGB")
                if max(rgb.size) > ARCHIVE_IMAGE_MAX_SIDE:
                    rgb.thumbnail((ARCHIVE_IMAGE_MAX_SIDE, ARCHIVE_IMAGE_MAX_SIDE))
                out = io.BytesIO()
                rgb.save(out, format="JPEG", quality=85, optimize=True)
                encoded = out.getvalue()
                if encoded:
                    return encoded, "image/jpeg"
        except Exception:
            pass
    return raw_bytes, mime


def _extract_local_path(ref: str) -> str:
    """把本地文件路径或 file:// URI 转为存在的本地路径。"""
    s = str(ref or "").strip()
    if not s or s.startswith(("http://", "https://", "data:", "base64://")):
        return ""
    if s.lower().startswith("file://"):
        parsed = urlparse(s)
        cand = unquote(parsed.path or "")
        if os.name == "nt" and cand.startswith("/") and len(cand) > 2 and cand[2] == ":":
            cand = cand[1:]
        s = cand
    try:
        return s if s and os.path.isfile(s) else ""
    except OSError:
        return ""


def _read_sync_image_from_component(img_comp, fallback_url: str = "") -> tuple[bytes, str, str]:
    """同步优先提取本地文件或 base64 图片字节；若仅剩远程 URL 则返回空字节和待异步抓取的 URL。"""
    if isinstance(img_comp, str):
        s = img_comp.strip()
        if s.startswith("data:image/") and ";base64," in s:
            try:
                raw = base64.b64decode(s.split(";base64,", 1)[1])
                norm, mime = _normalize_archive_image_bytes(raw)
                if norm:
                    return norm, mime, ""
            except Exception:
                pass
        if s.startswith("base64://"):
            try:
                raw = base64.b64decode(s[len("base64://") :])
                norm, mime = _normalize_archive_image_bytes(raw)
                if norm:
                    return norm, mime, ""
            except Exception:
                pass
        lp = _extract_local_path(s)
        if lp:
            try:
                norm, mime = _normalize_archive_image_bytes(Path(lp).read_bytes())
                if norm:
                    return norm, mime, ""
            except OSError:
                pass
        if s.startswith(("http://", "https://")):
            return b"", "", s
        return b"", "", fallback_url if fallback_url.startswith(("http://", "https://")) else ""

    remote_url = ""
    candidates = [
        getattr(img_comp, "path", None),
        getattr(img_comp, "file", None),
        getattr(img_comp, "url", None),
        fallback_url,
    ]
    for cand in candidates:
        s = str(cand or "").strip()
        if not s:
            continue
        if s.startswith("data:image/") and ";base64," in s:
            try:
                raw = base64.b64decode(s.split(";base64,", 1)[1])
                norm, mime = _normalize_archive_image_bytes(raw)
                if norm:
                    return norm, mime, ""
            except Exception:
                continue
        if s.startswith("base64://"):
            try:
                raw = base64.b64decode(s[len("base64://") :])
                norm, mime = _normalize_archive_image_bytes(raw)
                if norm:
                    return norm, mime, ""
            except Exception:
                continue
        lp = _extract_local_path(s)
        if lp:
            try:
                norm, mime = _normalize_archive_image_bytes(Path(lp).read_bytes())
                if norm:
                    return norm, mime, ""
            except OSError:
                continue
        if not remote_url and s.startswith(("http://", "https://")):
            remote_url = s
    return b"", "", remote_url


def _download_image_url_sync(url: str, timeout: float = 8.0) -> tuple[bytes, str]:
    """同步拉取 QQ 图片远程地址并做格式校验和压缩，仅供后台线程调用。"""
    if not url or not url.startswith(("http://", "https://")):
        return b"", ""
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (compatible; QQGroupFun/1.3)"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if getattr(resp, "status", 200) != 200:
                return b"", ""
            raw = resp.read(ARCHIVE_MAX_SINGLE_IMAGE_BYTES + 1)
            return _normalize_archive_image_bytes(raw)
    except Exception:
        return b"", ""


def _resolve_default_storage_dir() -> Path:
    """获取插件独立持久数据目录（升级插件代码目录时不会丢失归档数据）。"""
    try:
        from astrbot.api.star import StarTools

        base = Path(StarTools.get_data_dir("astrbot_plugin_qq_group_fun"))
        return base / "recall_archive"
    except Exception:
        pass
    astrbot_data = Path("/AstrBot/data/plugin_data/astrbot_plugin_qq_group_fun")
    if astrbot_data.parent.parent.exists():
        return astrbot_data / "recall_archive"
    return Path.cwd() / "data" / "plugin_data" / "astrbot_plugin_qq_group_fun" / "recall_archive"


@dataclass
class StagedGroupMessage:
    """撤回前暂存在内存中的消息快照（未撤回时不落盘，避免无谓磁盘写入）。"""

    group_id: str
    message_id: str
    sender_qq: str
    sender_name: str
    text: str
    sent_ts: float
    # 已就绪的图片字节列表：[(bytes, mime_type), ...]
    images: list[tuple[bytes, str]] = field(default_factory=list)
    # 尚在后台抓取中的图片任务，若发送后立刻撤回会短时等待抓取完成。
    pending_tasks: list[asyncio.Task] = field(default_factory=list)
    has_image_component: bool = False


class RecallArchiveService:
    """管理撤回前短期内存暂存、撤回后本地图文归档、按保留时长与磁盘上限自动滚动清理及检索。"""

    def __init__(self, config: dict, *, storage_dir: str | Path | None = None):
        self.config = config if isinstance(config, dict) else {}
        self._custom_storage_dir = Path(storage_dir) if storage_dir else None
        self._storage_dir: Path | None = None
        # 按群号保存最近消息暂存映射：gid -> {msg_id: StagedGroupMessage}
        self._staged_by_group: dict[str, dict[str, StagedGroupMessage]] = {}
        self._staged_order: dict[str, deque[str]] = {}
        # 全局图片内存占用追踪队列：[(gid, msg_id, byte_size), ...]
        self._staged_img_fifo: deque[tuple[str, str]] = deque()
        self._staged_img_bytes: int = 0
        self._bg_tasks: set[asyncio.Task] = set()
        self._last_prune_ts: float = 0.0

    @property
    def storage_dir(self) -> Path:
        """延迟解析归档目录，未开启撤回留存时不主动建目录。"""
        if self._storage_dir is None:
            self._storage_dir = self._custom_storage_dir or _resolve_default_storage_dir()
        return self._storage_dir

    def _index_path(self, group_id: str) -> Path:
        """返回指定 QQ 群的撤回索引 JSONL 文件路径。"""
        return self.storage_dir / normalize_qq(group_id) / "recalls.jsonl"

    def _evict_staged_images_if_needed(self) -> None:
        """当内存暂存图片总大小超过上限时，按先进先出顺序释放最早的图片字节。"""
        while self._staged_img_bytes > STAGING_MAX_IMAGE_BYTES_TOTAL and self._staged_img_fifo:
            old_gid, old_mid = self._staged_img_fifo.popleft()
            gmap = self._staged_by_group.get(old_gid)
            if not gmap:
                continue
            item = gmap.get(old_mid)
            if item is None or not item.images:
                continue
            freed = sum(len(b) for b, _ in item.images)
            item.images.clear()
            self._staged_img_bytes = max(0, self._staged_img_bytes - freed)

    def _drop_staged_message(self, gid: str, mid: str) -> None:
        """移除单条暂存消息并归还图片内存计数。"""
        gmap = self._staged_by_group.get(gid)
        if not gmap:
            return
        item = gmap.pop(mid, None)
        if item is None:
            return
        if item.images:
            freed = sum(len(b) for b, _ in item.images)
            self._staged_img_bytes = max(0, self._staged_img_bytes - freed)
            item.images.clear()
        for task in item.pending_tasks:
            if not task.done():
                task.cancel()
        item.pending_tasks.clear()

    def stage_group_message(
        self,
        *,
        group_id: str,
        message_id: str,
        sender_qq: str,
        sender_name: str,
        text: str,
        image_components: list,
        raw_image_urls: list[str] | None = None,
    ) -> StagedGroupMessage | None:
        """在群消息到达瞬间同步抓取本地/内存图片并异步抓取远程图，防止后续临时文件清理或秒撤丢图。"""
        gid = normalize_qq(group_id)
        mid = str(message_id or "").strip()
        if not gid or not mid or not recall_archive_group_allowed(gid, self.config):
            return None

        raw_urls = list(raw_image_urls or [])
        img_parts = list(image_components or [])[:STAGING_MAX_IMAGES_PER_MSG]
        # 若消息组件未解析出 Image 但原始报文里有 image 段 URL，也补齐抓取。
        extra_urls = [
            u for u in raw_urls[len(img_parts) : STAGING_MAX_IMAGES_PER_MSG] if u
        ]

        staged = StagedGroupMessage(
            group_id=gid,
            message_id=mid,
            sender_qq=normalize_qq(sender_qq),
            sender_name=str(sender_name or sender_qq or "未知群友").strip()[:40],
            text=str(text or "").strip()[:500],
            sent_ts=time.time(),
            has_image_component=bool(img_parts or raw_urls),
        )

        pending_urls: list[str] = []
        for idx, comp in enumerate(img_parts):
            fallback_url = raw_urls[idx] if idx < len(raw_urls) else ""
            img_bytes, mime, remote_url = _read_sync_image_from_component(comp, fallback_url)
            if img_bytes and mime:
                staged.images.append((img_bytes, mime))
                self._staged_img_bytes += len(img_bytes)
            elif remote_url:
                pending_urls.append(remote_url)
        for u in extra_urls:
            if u.startswith(("http://", "https://")) and len(staged.images) + len(pending_urls) < STAGING_MAX_IMAGES_PER_MSG:
                pending_urls.append(u)

        gmap = self._staged_by_group.setdefault(gid, {})
        order = self._staged_order.setdefault(gid, deque())
        if mid in gmap:
            self._drop_staged_message(gid, mid)
        gmap[mid] = staged
        order.append(mid)
        if staged.images:
            self._staged_img_fifo.append((gid, mid))
            self._evict_staged_images_if_needed()

        while len(order) > STAGING_MAX_PER_GROUP:
            evict_mid = order.popleft()
            if evict_mid in gmap:
                self._drop_staged_message(gid, evict_mid)

        # 对只有远程 URL 的图片发起轻量后台抓取，确保秒撤也能抓到原图。
        if pending_urls:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            if loop is not None:
                for url in pending_urls:
                    task = loop.create_task(self._fetch_staged_image(staged, url))
                    staged.pending_tasks.append(task)
                    self._bg_tasks.add(task)
                    task.add_done_callback(self._bg_tasks.discard)

        return staged

    async def _fetch_staged_image(self, staged: StagedGroupMessage, url: str) -> None:
        """后台线程拉取远程图片并回填到暂存快照中。"""
        try:
            img_bytes, mime = await asyncio.wait_for(
                asyncio.to_thread(_download_image_url_sync, url, 8.0),
                timeout=10.0,
            )
            if not img_bytes or not mime:
                return
            # 若消息已被清理出暂存区则放弃写入，避免内存泄漏。
            gmap = self._staged_by_group.get(staged.group_id)
            if gmap is None or gmap.get(staged.message_id) is not staged:
                return
            if len(staged.images) < STAGING_MAX_IMAGES_PER_MSG:
                staged.images.append((img_bytes, mime))
                self._staged_img_bytes += len(img_bytes)
                self._staged_img_fifo.append((staged.group_id, staged.message_id))
                self._evict_staged_images_if_needed()
        except asyncio.CancelledError:
            raise
        except Exception:
            return

    async def archive_recalled_message(
        self,
        *,
        group_id: str,
        message_id: str,
        sender_qq: str,
        sender_name: str = "",
        operator_qq: str = "",
        operator_name: str = "",
        fallback_text: str = "",
    ) -> dict | None:
        """收到群撤回通知时，将暂存消息（含图片）持久化到本地短期归档目录并触发滚动清理。"""
        gid = normalize_qq(group_id)
        mid = str(message_id or "").strip()
        if not gid or not mid or not recall_archive_group_allowed(gid, self.config):
            return None

        gmap = self._staged_by_group.get(gid, {})
        staged = gmap.get(mid)

        # 若消息刚发出不到 1 秒就被秒撤，最多等 3 秒让后台图片抓取任务完成。
        if staged is not None and staged.pending_tasks:
            alive = [t for t in staged.pending_tasks if not t.done()]
            if alive:
                try:
                    await asyncio.wait_for(
                        asyncio.gather(*alive, return_exceptions=True),
                        timeout=3.0,
                    )
                except asyncio.TimeoutError:
                    pass
            staged.pending_tasks.clear()

        now = time.time()
        final_sender_qq = normalize_qq(sender_qq) or (staged.sender_qq if staged else "")
        final_sender_name = (
            (staged.sender_name if staged and staged.sender_name else "")
            or str(sender_name or "").strip()
            or final_sender_qq
            or "未知群友"
        )[:40]
        final_op_qq = normalize_qq(operator_qq) or final_sender_qq
        final_op_name = (
            str(operator_name or "").strip()
            or (final_sender_name if final_op_qq == final_sender_qq else final_op_qq)
        )[:40]
        final_text = (staged.text if staged and staged.text else str(fallback_text or "").strip())[:500]
        if not final_text and (staged is None or not staged.images):
            final_text = "[未捕获到撤回前正文（可能发生在机器人重启前或超出暂存窗口）]"

        # 持久化归档撤回图片（仅撤回消息落盘）。
        group_dir = self.storage_dir / gid
        group_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime(now))
        safe_mid = re.sub(r"[^0-9A-Za-z_-]", "", mid)[:32] or "msg"
        saved_rel_files: list[str] = []
        if staged is not None and staged.images:
            for idx, (img_bytes, mime) in enumerate(staged.images[:STAGING_MAX_IMAGES_PER_MSG], 1):
                ext = _mime_to_ext(mime)
                fname = f"{stamp}_{safe_mid}_{idx}{ext}"
                fpath = group_dir / fname
                try:
                    fpath.write_bytes(img_bytes)
                    saved_rel_files.append(f"{gid}/{fname}")
                except OSError as error:
                    logger.warning("[Q群趣味插件] 写入撤回图片归档失败：%s", type(error).__name__)

        # 落盘后释放内存暂存条目，避免重复占内存。
        if staged is not None:
            self._drop_staged_message(gid, mid)

        record = {
            "group_id": gid,
            "message_id": mid,
            "sender_qq": final_sender_qq,
            "sender_name": final_sender_name,
            "operator_qq": final_op_qq,
            "operator_name": final_op_name,
            "is_self_recall": bool(final_sender_qq and final_op_qq == final_sender_qq),
            "sent_ts": staged.sent_ts if staged else now,
            "recalled_ts": now,
            "time_str": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
            "text": final_text,
            "has_image": bool(saved_rel_files or (staged and staged.has_image_component)),
            "image_files": saved_rel_files,
        }

        idx_file = self._index_path(gid)
        try:
            with idx_file.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError as error:
            logger.warning("[Q群趣味插件] 写入撤回索引日志失败：%s", type(error).__name__)

        logger.info(
            "[Q群趣味插件] 已归档群撤回消息：group=%s sender=%s(%s) operator=%s msg_id=%s images=%s text=%s",
            gid,
            final_sender_name,
            final_sender_qq,
            final_op_qq,
            mid,
            len(saved_rel_files),
            final_text[:80],
        )

        # 每次归档后按保留时长与磁盘上限执行滚动清理，绝不撑爆服务器硬盘。
        self.prune_archives(force=True)
        return record

    def _load_group_records(self, group_id: str) -> list[dict]:
        """读取指定群当前未过期的撤回索引记录（从旧到新）。"""
        idx_file = self._index_path(group_id)
        if not idx_file.is_file():
            return []
        records: list[dict] = []
        try:
            for line in idx_file.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                    if isinstance(item, dict):
                        records.append(item)
                except Exception:
                    continue
        except OSError:
            return []
        return records

    def _save_group_records(self, group_id: str, records: list[dict]) -> None:
        """原子重写单个群的撤回索引文件；记录为空时删除索引文件。"""
        idx_file = self._index_path(group_id)
        if not records:
            try:
                if idx_file.exists():
                    idx_file.unlink()
            except OSError:
                pass
            return
        idx_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = idx_file.with_suffix(".jsonl.tmp")
        try:
            content = "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n"
            tmp.write_text(content, encoding="utf-8")
            tmp.replace(idx_file)
        except OSError:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass

    def _safe_archive_path(self, rel_path: str) -> Path | None:
        """安全解析相对归档路径，防止路径穿越越界删除或读取。"""
        raw = str(rel_path or "").strip()
        if not raw:
            return None
        try:
            root = self.storage_dir.resolve()
            target = (root / raw).resolve()
            target.relative_to(root)
            return target
        except Exception:
            return None

    def prune_archives(self, *, force: bool = False) -> dict:
        """按配置的保留小时数与总磁盘上限（MB）自动滚动清理过期撤回记录和图片文件。"""
        now = time.time()
        if not force and now - self._last_prune_ts < 300.0:
            return {"expired_records": 0, "evicted_files": 0}
        self._last_prune_ts = now

        root = self.storage_dir
        if not root.exists():
            return {"expired_records": 0, "evicted_files": 0}

        retention_hours = _bounded_int(
            self.config.get("recall_archive_retention_hours", 24), 1, 720, 24
        )
        max_disk_mb = _bounded_int(
            self.config.get("recall_archive_max_disk_mb", 100), 10, 2048, 100
        )
        max_bytes = max_disk_mb * 1024 * 1024
        cutoff_ts = now - retention_hours * 3600.0

        expired_records = 0
        evicted_files = 0
        referenced_files: set[Path] = set()
        all_records_by_group: dict[str, list[dict]] = {}

        # 1. 先按保留时长清理每个群的过期记录与对应图片
        for gdir in sorted(root.iterdir()):
            if not gdir.is_dir():
                continue
            gid = gdir.name
            records = self._load_group_records(gid)
            kept: list[dict] = []
            changed = False
            for rec in records:
                rts = float(rec.get("recalled_ts") or 0.0)
                if rts < cutoff_ts:
                    expired_records += 1
                    changed = True
                    for rel in rec.get("image_files") or []:
                        p = self._safe_archive_path(rel)
                        if p and p.is_file():
                            try:
                                p.unlink()
                                evicted_files += 1
                            except OSError:
                                pass
                else:
                    valid_imgs = []
                    for rel in rec.get("image_files") or []:
                        p = self._safe_archive_path(rel)
                        if p and p.is_file():
                            valid_imgs.append(rel)
                            referenced_files.add(p)
                        else:
                            changed = True
                    rec["image_files"] = valid_imgs
                    kept.append(rec)
            if changed:
                self._save_group_records(gid, kept)
            all_records_by_group[gid] = kept

        # 2. 清理孤立无索引引用的旧图片文件（超期或残留）
        all_files: list[tuple[float, int, Path]] = []
        total_bytes = 0
        for fpath in root.rglob("*"):
            if not fpath.is_file():
                continue
            try:
                st = fpath.stat()
            except OSError:
                continue
            resolved = fpath.resolve()
            if fpath.name != "recalls.jsonl" and resolved not in referenced_files:
                try:
                    fpath.unlink()
                    evicted_files += 1
                except OSError:
                    pass
                continue
            total_bytes += st.st_size
            if fpath.name != "recalls.jsonl":
                all_files.append((st.st_mtime, st.st_size, resolved))

        # 3. 若总占用仍超磁盘上限，按时间从旧到新滚动删除图片并更新索引
        if total_bytes > max_bytes and all_files:
            all_files.sort(key=lambda item: item[0])
            removed_paths: set[Path] = set()
            for _, fsize, resolved in all_files:
                if total_bytes <= max_bytes:
                    break
                try:
                    resolved.unlink()
                    total_bytes -= fsize
                    evicted_files += 1
                    removed_paths.add(resolved)
                except OSError:
                    continue
            if removed_paths:
                for gid, records in all_records_by_group.items():
                    changed = False
                    for rec in records:
                        before = rec.get("image_files") or []
                        after = [
                            rel
                            for rel in before
                            if (self._safe_archive_path(rel) not in removed_paths)
                        ]
                        if len(after) != len(before):
                            rec["image_files"] = after
                            changed = True
                    if changed:
                        self._save_group_records(gid, records)

        return {"expired_records": expired_records, "evicted_files": evicted_files}

    def query_records(
        self,
        group_id: str,
        *,
        sender_qq: str = "",
        limit: int = 5,
    ) -> list[dict]:
        """按群号（及可选发送者 QQ）检索最新的未过期撤回记录（从新到旧）。"""
        gid = normalize_qq(group_id)
        if not gid:
            return []
        self.prune_archives(force=False)
        records = self._load_group_records(gid)
        if not records:
            return []
        target = normalize_qq(sender_qq)
        retention_hours = _bounded_int(
            self.config.get("recall_archive_retention_hours", 24), 1, 720, 24
        )
        cutoff = time.time() - retention_hours * 3600.0
        matched = []
        for rec in reversed(records):
            if float(rec.get("recalled_ts") or 0.0) < cutoff:
                continue
            if target and normalize_qq(rec.get("sender_qq")) != target:
                continue
            matched.append(rec)
            if len(matched) >= _bounded_int(limit, 1, 10, 5):
                break
        return matched

    def load_record_images(self, records: list[dict], *, max_images: int = 3) -> list[tuple[str, bytes, str]]:
        """加载检索到的撤回记录中的本地留存图片，返回 [(label, bytes, mime), ...]。"""
        loaded: list[tuple[str, bytes, str]] = []
        cap = _bounded_int(max_images, 1, 6, 3)
        for rec_idx, rec in enumerate(records, 1):
            for img_idx, rel in enumerate(rec.get("image_files") or [], 1):
                if len(loaded) >= cap:
                    return loaded
                fpath = self._safe_archive_path(rel)
                if not fpath or not fpath.is_file():
                    continue
                try:
                    raw = fpath.read_bytes()
                except OSError:
                    continue
                mime = _sniff_mime(raw) or "image/jpeg"
                label = f"第{rec_idx}条撤回的图{img_idx}（{rec.get('sender_name', '未知')}）"
                loaded.append((label, raw, mime))
        return loaded

    async def close(self) -> None:
        """插件卸载时取消后台图片暂存任务并清理内存引用。"""
        for task in list(self._bg_tasks):
            task.cancel()
        self._bg_tasks.clear()
        self._staged_by_group.clear()
        self._staged_order.clear()
        self._staged_img_fifo.clear()
        self._staged_img_bytes = 0
