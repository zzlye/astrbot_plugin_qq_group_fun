"""群聊总结模块：轻量模型提炼、正则美化、本地日报长图渲染、独立生图 API 与身份联动权限。"""

import asyncio
import base64
from collections import Counter
from datetime import datetime
import json
import os
from pathlib import Path
import re
import tempfile
import time

from astrbot.api import logger
from astrbot.api.message_components import Image, Plain

from .identity import Identity, normalize_qq
from .qq_faces import describe_qq_face_id

try:
    import aiohttp
except Exception:  # pragma: no cover - 环境缺失时降级
    aiohttp = None

try:
    from PIL import Image as PILImage
    from PIL import ImageDraw, ImageFont
except Exception:  # pragma: no cover - 环境缺失时降级纯文字
    PILImage = None
    ImageDraw = None
    ImageFont = None


SUMMARY_TOOL = "summarize_qq_group_chat"

# 常见中文字体路径（兼容 Linux 容器、Windows 与 macOS）。
_CJK_FONT_CANDIDATES_BOLD = (
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/opentype/noto/NotoSerifCJK-Bold.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Bold.ttc",
    "/AstrBot/data/steam_status_monitor/fonts/NotoSansHans-Medium.otf",
    "C:/Windows/Fonts/msyhbd.ttc",
    "C:/Windows/Fonts/simhei.ttf",
    "/System/Library/Fonts/PingFang.ttc",
)
_CJK_FONT_CANDIDATES_REGULAR = (
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
    "/AstrBot/data/steam_status_monitor/fonts/NotoSansHans-Regular.otf",
    "/AstrBot/data/steam_status_monitor/fonts/MiSans-Light.ttf",
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/simsun.ttc",
    "/System/Library/Fonts/PingFang.ttc",
)


def _bounded_int(value, minimum: int, maximum: int, fallback: int) -> int:
    """把数值限制在合法闭区间内。"""
    try:
        return max(minimum, min(maximum, int(value)))
    except (TypeError, ValueError):
        return fallback


def has_summary_permission(identity: Identity, mode: str) -> bool:
    """按配置的权限模式核验谁可以触发群聊总结（严格禁止普通群成员触发；私聊仅限固定主人）。"""
    if not identity.verified:
        return False
    if identity.scene == "private":
        return identity.is_owner
    if identity.scene != "group":
        return False
    m = str(mode or "admin").strip().lower()
    if m == "owner_only":
        return identity.is_owner
    # 其余情况统一按 admin 处理：仅固定主人、本群群主和群管理员可用，普通成员严禁触发。
    return identity.is_owner or identity.group_role in ("owner", "admin")


def _parse_cn_number(token: str) -> float | None:
    """把常见中文数字或阿拉伯数字（如“半”“两”“1.5”“十二”）转成浮点数。"""
    s = str(token or "").strip()
    if not s:
        return None
    if s == "半":
        return 0.5
    try:
        return float(s)
    except ValueError:
        pass
    digits = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
              "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
    if s == "十":
        return 10.0
    if s.startswith("十"):
        tail = digits.get(s[1:])
        return float(10 + tail) if tail is not None else None
    if s.endswith("十") and len(s) == 2 and s[0] in digits:
        return float(digits[s[0]] * 10)
    if "十" in s and len(s) == 3 and s[0] in digits and s[2] in digits:
        return float(digits[s[0]] * 10 + digits[s[2]])
    if s in digits:
        return float(digits[s])
    return None


def parse_summary_time_window(
    time_range: str, *, now_ts: float | None = None
) -> tuple[int, int, str] | None:
    """解析自然语言时间段为 (start_ts, end_ts, 可读标签)，支持今天/昨天/最近N小时/分钟/点到点。"""
    raw = str(time_range or "").strip()
    if not raw:
        return None
    now = float(now_ts) if now_ts is not None else time.time()
    now_dt = datetime.fromtimestamp(now)
    day_start = now_dt.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    low = raw.lower()

    # 1. 明确时钟区间，如「18:00-20:30」「14点到18点」「18点半到20点」「9:30至11:00」
    m_clock = re.search(
        r"(\d{1,2})\s*(?:[:：点时]\s*(\d{1,2}|半)?)?\s*(?:到|至|-|~|—)\s*(\d{1,2})\s*(?:[:：点时]\s*(\d{1,2}|半)?)?",
        raw,
    )
    if m_clock and (":" in raw or "：" in raw or "点" in raw or "时" in raw or "-" in raw or "~" in raw or "到" in raw or "至" in raw):
        h1 = int(m_clock.group(1))
        min1 = 30 if m_clock.group(2) == "半" else int(m_clock.group(2) or 0)
        h2 = int(m_clock.group(3))
        min2 = 30 if m_clock.group(4) == "半" else int(m_clock.group(4) or 0)
        if 0 <= h1 <= 23 and 0 <= min1 <= 59 and 0 <= h2 <= 24 and 0 <= min2 <= 59:
            base_day = day_start - 86400 if "昨" in raw else day_start
            s_ts = int(base_day + h1 * 3600 + min1 * 60)
            e_ts = int(base_day + (86400 if h2 == 24 else h2 * 3600 + min2 * 60))
            if e_ts <= s_ts:
                e_ts = int(now)
            prefix = "昨天 " if "昨" in raw else "今天 "
            label = f"{prefix}{h1:02d}:{min1:02d}~{h2:02d}:{min2:02d}"
            return s_ts, min(e_ts, int(now) if "昨" not in raw else e_ts), label

    # 2. 相对时长，如「最近2小时」「近30分钟」「半小时」「过去1天」「2h」「45m」
    m_rel = re.search(
        r"(?:最近|近|过去|前)?\s*(半|\d+(?:\.\d+)?|[一二两三四五六七八九十]{1,3})\s*(?:个)?\s*(分钟|分|小时|时|天|(?:mins|min|hours|hour|hrs|hr|days|day|m|h|d)(?![a-z]))",
        low,
    )
    if m_rel:
        val = _parse_cn_number(m_rel.group(1))
        unit = m_rel.group(2)
        if val is not None and val > 0:
            if unit in ("分钟", "分", "min", "mins", "m"):
                delta = int(val * 60)
                unit_cn = "分钟"
            elif unit in ("天", "day", "days", "d"):
                delta = int(val * 86400)
                unit_cn = "天"
            else:
                delta = int(val * 3600)
                unit_cn = "小时"
            # 安全钳制在 5 分钟到 72 小时之间，防止无界翻页。
            delta = max(300, min(72 * 3600, delta))
            num_str = str(int(val)) if float(val).is_integer() else str(val)
            return int(now - delta), int(now), f"最近{num_str}{unit_cn}"

    # 3. 常见自然日期/时段词
    if any(k in low for k in ("昨晚", "昨天晚上")):
        return int(day_start - 6 * 3600), int(day_start), "昨晚"
    if any(k in low for k in ("昨天", "昨日", "yesterday")):
        return int(day_start - 86400), int(day_start), "昨天"
    if any(k in low for k in ("今晚", "今天晚上", "晚上", "tonight")):
        s_ts = int(day_start + 18 * 3600)
        if s_ts >= int(now):
            s_ts = int(day_start)
        return s_ts, int(now), "今晚"
    if any(k in low for k in ("下午", "afternoon")):
        s_ts = int(day_start + 12 * 3600)
        e_ts = min(int(now), int(day_start + 18.5 * 3600))
        if s_ts >= int(now):
            s_ts = int(day_start)
            e_ts = int(now)
        return s_ts, e_ts, "今天下午"
    if any(k in low for k in ("上午", "今早", "早上", "早晨", "morning")):
        return int(day_start), min(int(now), int(day_start + 12.5 * 3600)), "今天上午"
    if any(k in low for k in ("今天", "今日", "当天", "today")):
        return int(day_start), int(now), "今天"
    return None


def summary_group_allowed(group_id: str, config: dict) -> bool:
    """检查群聊总结白名单；留空时所有群可用，填写后仅限指定群。"""
    gid = normalize_qq(group_id)
    if not gid:
        return False
    raw = config.get("summary_group_whitelist", [])
    if not isinstance(raw, list):
        return True
    allowed = {normalize_qq(x) for x in raw}
    allowed.discard("")
    return not allowed or gid in allowed


def clean_markdown_noise(text: str) -> str:
    """用正则清理多余的 Markdown 符号、HTML 标签和凌乱空行，让总结版面整洁清晰。"""
    s = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    # 去掉代码块围栏和行内反引号。
    s = re.sub(r"```[a-zA-Z0-9_-]*\n?", "", s)
    s = re.sub(r"`([^`\n]+)`", r"\1", s)
    # 去掉标题井号、加粗/斜体星号和下划线。
    s = re.sub(r"(?m)^\s*#{1,6}\s*", "", s)
    s = re.sub(r"\*\*([^\n*]+?)\*\*", r"\1", s)
    s = re.sub(r"__([^\n_]+?)__", r"\1", s)
    s = re.sub(r"(?<!\w)\*([^\n*]+?)\*(?!\w)", r"\1", s)
    # 去掉无意义装饰分割线并规范列表符号。
    s = re.sub(r"(?m)^\s*[-*_]{3,}\s*$", "", s)
    s = re.sub(r"(?m)^\s*[-*•·]\s+", "• ", s)
    # 清理残余 HTML 标签并折叠多余空白。
    s = re.sub(r"<[^>]{1,40}>", "", s)
    s = re.sub(r"[ \t]{2,}", " ", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def _clean_inline(text: str, limit: int = 120) -> str:
    """清洗单行标题或摘要字段。"""
    cleaned = clean_markdown_noise(text)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:limit]


def parse_summary_payload(raw_text: str) -> dict:
    """从总结模型的回复中提取结构化日报数据；非 JSON 时自动正则兜底拆段美化。"""
    raw = str(raw_text or "").strip()
    data = None
    if raw:
        fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", raw, re.S | re.I)
        candidate = fenced.group(1) if fenced else raw
        start = candidate.find("{")
        end = candidate.rfind("}")
        if 0 <= start < end:
            try:
                parsed = json.loads(candidate[start : end + 1])
                if isinstance(parsed, dict):
                    data = parsed
            except Exception:
                data = None

    if isinstance(data, dict):
        title = _clean_inline(data.get("title") or "群聊速览日报", 24) or "群聊速览日报"
        overview = clean_markdown_noise(data.get("overview") or "")[:360]
        raw_topics = data.get("topics") if isinstance(data.get("topics"), list) else []
        topics = []
        for item in raw_topics[:6]:
            if not isinstance(item, dict):
                continue
            name = _clean_inline(item.get("name") or "", 24)
            summary = clean_markdown_noise(item.get("summary") or "")[:240]
            parts_raw = item.get("participants")
            participants = []
            if isinstance(parts_raw, list):
                participants = [_clean_inline(p, 16) for p in parts_raw if _clean_inline(p, 16)][:5]
            if name or summary:
                topics.append(
                    {
                        "name": name or "讨论话题",
                        "summary": summary or name,
                        "participants": participants,
                    }
                )
        raw_hl = data.get("highlights") if isinstance(data.get("highlights"), list) else []
        highlights = [
            _clean_inline(h, 120)
            for h in raw_hl[:4]
            if _clean_inline(h, 120)
        ]
        image_prompt = _clean_inline(data.get("image_prompt") or "", 320)
        if overview or topics:
            return {
                "title": title,
                "overview": overview or (topics[0]["summary"] if topics else ""),
                "topics": topics,
                "highlights": highlights,
                "image_prompt": image_prompt,
            }

    # 非 JSON 兜底：用正则把自由文本清洗拆段为整齐结构，保证不会出错或乱码。
    cleaned = clean_markdown_noise(raw)
    lines = [line.strip() for line in cleaned.splitlines() if line.strip()]
    overview = " ".join(lines[:2])[:300] if lines else "这段时间群里比较安静，暂无明显核心话题。"
    topics = []
    for line in lines[2:7]:
        stripped = re.sub(r"^(?:\d+[.、)）]|•)\s*", "", line).strip()
        if not stripped:
            continue
        if "：" in stripped[:18]:
            name, body = stripped.split("：", 1)
            topics.append({"name": name.strip()[:20], "summary": body.strip()[:220], "participants": []})
        else:
            topics.append({"name": f"要点 {len(topics) + 1}", "summary": stripped[:220], "participants": []})
    return {
        "title": "群聊速览日报",
        "overview": overview,
        "topics": topics,
        "highlights": [],
        "image_prompt": "",
    }


def format_beautified_text_summary(summary_data: dict, stats: dict) -> str:
    """用整齐清爽的中文排版渲染纯文字美化版群聊日报。"""
    title = summary_data.get("title") or "群聊速览日报"
    overview = summary_data.get("overview") or ""
    topics = summary_data.get("topics") or []
    highlights = summary_data.get("highlights") or []

    lines = [
        f"【群聊日报｜{title}】",
        f"统计范围：{stats.get('time_range', '近期')} · 共 {stats.get('total_messages', 0)} 条发言 · {stats.get('active_users', 0)} 人参与",
    ]
    top_speakers = stats.get("top_speakers") or []
    if top_speakers:
        rank_str = " / ".join(f"{name}({cnt}条)" for name, cnt in top_speakers[:3])
        lines.append(f"活跃发言：{rank_str}")

    if overview:
        lines.append("")
        lines.append("▍整体速览")
        lines.append(overview)

    if topics:
        lines.append("")
        lines.append("▍热门话题")
        for idx, topic in enumerate(topics, 1):
            parts = topic.get("participants") or []
            part_note = f"（参与：{'、'.join(parts)}）" if parts else ""
            lines.append(f"{idx}. {topic.get('name', '讨论话题')}{part_note}")
            lines.append(f"   {topic.get('summary', '')}")

    if highlights:
        lines.append("")
        lines.append("▍趣味瞬间")
        for h in highlights:
            lines.append(f"• {h}")

    return "\n".join(lines).strip()


def _extract_history_message_text(msg: dict, known_names: dict[str, str]) -> str:
    """把 OneBot 群历史消息里的各类消息段转成紧凑可读的纯文本。"""
    segments = msg.get("message")
    if isinstance(segments, list):
        chunks = []
        for seg in segments:
            if not isinstance(seg, dict):
                continue
            stype = str(seg.get("type") or "").lower()
            sdata = seg.get("data") if isinstance(seg.get("data"), dict) else {}
            if stype == "text":
                t = str(sdata.get("text") or "").strip()
                if t:
                    chunks.append(t)
            elif stype == "at":
                qq = normalize_qq(sdata.get("qq"))
                if qq:
                    chunks.append(f"@{known_names.get(qq) or qq}")
            elif stype == "face":
                chunks.append(describe_qq_face_id(sdata.get("id")))
            elif stype == "image":
                chunks.append("[图片]")
            elif stype == "reply":
                chunks.append("[引用]")
            elif stype == "record":
                chunks.append("[语音]")
            elif stype == "video":
                chunks.append("[视频]")
            elif stype == "file":
                chunks.append("[文件]")
            elif stype == "forward":
                chunks.append("[合并转发]")
        text = " ".join(chunks).strip()
    else:
        raw = str(msg.get("raw_message") or segments or "").strip()
        # 清理 CQ 码，避免把原始链接或图片哈希塞进总结上下文浪费 token。
        raw = re.sub(r"\[CQ:image,[^\]]*\]", "[图片]", raw)
        raw = re.sub(r"\[CQ:face,id=(\d+)[^\]]*\]", lambda m: describe_qq_face_id(m.group(1)), raw)
        raw = re.sub(r"\[CQ:at,qq=(\d+)[^\]]*\]", lambda m: f"@{known_names.get(m.group(1)) or m.group(1)}", raw)
        raw = re.sub(r"\[CQ:[a-z_]+,[^\]]*\]", "", raw)
        text = raw.strip()
    text = re.sub(r"[\r\n\t]+", " ", text).strip()
    return text[:180]


def _safe_int(value, default: int = 0) -> int:
    """安全解析整数（兼容负数短 ID 与字符串数字）。"""
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


async def collect_group_history(
    bot,
    group_id: str,
    *,
    bot_id: str,
    count: int,
    start_ts: int = 0,
    end_ts: int = 0,
    window_label: str = "",
    fallback_recent: list | None = None,
    known_names: dict[str, str] | None = None,
    member_names: dict[str, str] | None = None,
    owner_qq: str = "",
) -> tuple[list[dict], dict]:
    """拉取近期或指定时间段的群聊历史并做本地统计（兼容 NapCat 短 ID 翻页与自适应方向）。"""
    gid = normalize_qq(group_id)
    names = known_names if known_names is not None else {}
    members_map = member_names if isinstance(member_names, dict) else {}
    owner_norm = normalize_qq(owner_qq)
    has_window = bool(start_ts > 0 and end_ts >= start_ts)
    # 指定时间段且未显式限定条数（count <= 0）时，拉满整个时间段（安全上限 2000 条 / 25 页）。
    full_window_mode = has_window and int(count or 0) <= 0
    target_count = 2000 if full_window_mode else _bounded_int(count, 10, 500, 100)
    max_pages = 25 if full_window_mode else (10 if has_window else 4)
    raw_messages: list[dict] = []
    seen_ids: set[str] = set()

    if bot is not None and gid:
        cursor = 0
        # NapCat 的 get_group_msg_history 底层调用 getMsgsIncludeSelf(..., reverseOrder)，
        # 默认 False 为向更早消息翻页；若遇方向相反的其他 OneBot 实现会自动反转一次兜底。
        reverse_order = False
        tried_flip = False
        prev_oldest_time: int | None = None
        reached_cap = False

        for _ in range(max_pages):
            if len(raw_messages) >= target_count:
                reached_cap = True
                break
            batch_size = 100 if has_window else min(target_count - len(raw_messages) + 15, 120)
            try:
                resp = await asyncio.wait_for(
                    bot.call_action(
                        action="get_group_msg_history",
                        group_id=int(gid),
                        message_seq=cursor,
                        count=batch_size,
                        reverseOrder=reverse_order,
                    ),
                    timeout=6.0,
                )
            except asyncio.CancelledError:
                raise
            except Exception as error:
                logger.warning("[Q群趣味插件] 拉取群聊历史分页失败（cursor=%s）：%s", cursor, type(error).__name__)
                break

            batch = resp.get("messages", []) if isinstance(resp, dict) else (resp if isinstance(resp, list) else [])
            if not batch:
                break

            added_this_page = 0
            oldest_msg: dict | None = None
            oldest_key: tuple[int, int, int] | None = None
            page_oldest_time: int | None = None
            for idx_in_batch, msg in enumerate(batch):
                if not isinstance(msg, dict):
                    continue
                mts = _safe_int(msg.get("time"), 0)
                rseq = _safe_int(msg.get("real_seq"), 0)
                if mts > 0 and (page_oldest_time is None or mts < page_oldest_time):
                    page_oldest_time = mts
                # 按真实时间戳（其次 real_seq、批次顺序）找本页最早消息，绝不拿哈希短 ID 做 min 比较。
                order_key = (mts if mts > 0 else 10**18, rseq, idx_in_batch)
                if oldest_key is None or order_key < oldest_key:
                    oldest_key = order_key
                    oldest_msg = msg

                mid = str(msg.get("message_id") or msg.get("message_seq") or "").strip()
                if mid and mid in seen_ids:
                    continue
                if mid:
                    seen_ids.add(mid)
                raw_messages.append(msg)
                added_this_page += 1

            # 若第 2 页起未能往更早时间推进，自动反转一次 reverseOrder 兼容不同 OneBot 后端。
            if (
                cursor != 0
                and not tried_flip
                and (
                    added_this_page == 0
                    or (
                        prev_oldest_time is not None
                        and page_oldest_time is not None
                        and page_oldest_time >= prev_oldest_time
                    )
                )
            ):
                tried_flip = True
                reverse_order = not reverse_order
                continue

            if added_this_page == 0 or oldest_msg is None:
                break

            # 优先使用 OneBot 短消息 message_id（NapCat 通过 getMsgIdAndPeerByShortId 反查 NTQQ MsgId）。
            next_cursor_raw = oldest_msg.get("message_id")
            if next_cursor_raw is None or str(next_cursor_raw).strip() == "":
                next_cursor_raw = oldest_msg.get("message_seq")
            next_cursor = _safe_int(next_cursor_raw, 0)

            # 按时间段拉取时，只要已经翻到早于起始时间就立刻停止分页。
            if has_window and page_oldest_time is not None and page_oldest_time < start_ts:
                break
            if next_cursor == 0 or next_cursor == cursor:
                break
            # 批次明显不足（例如已翻到群历史最顶端）则停止；注意 NapCat 锚点包含自身，100 条可能返 15~100 条。
            if len(batch) < 5:
                break

            if page_oldest_time is not None:
                prev_oldest_time = (
                    page_oldest_time
                    if prev_oldest_time is None
                    else min(prev_oldest_time, page_oldest_time)
                )
            cursor = next_cursor
    else:
        reached_cap = False

    entries: list[dict] = []
    if raw_messages:
        # 按时间正序整理，剔除机器人自身发言、空消息及时间窗口外消息。
        raw_messages.sort(
            key=lambda m: (
                _safe_int(m.get("time"), 0),
                _safe_int(m.get("real_seq"), 0),
                _safe_int(m.get("message_id"), 0),
            )
        )
        filtered_raw = []
        for msg in raw_messages:
            ts = _safe_int(msg.get("time"), 0)
            if has_window and ts > 0 and (ts < start_ts or ts > end_ts):
                continue
            filtered_raw.append(msg)
        # 仅使用本群内的昵称/名片映射，绝不把其他群的群名片串进来，也不把回退称呼污染到全局缓存。
        group_names: dict[str, str] = {
            k: v for k, v in members_map.items() if k and str(v or "").strip() and str(v).strip() != k
        }
        selected_raw = filtered_raw if full_window_mode else filtered_raw[-target_count:]
        for msg in selected_raw:
            sender = msg.get("sender") if isinstance(msg.get("sender"), dict) else {}
            uid = normalize_qq(sender.get("user_id") or msg.get("user_id"))
            if not uid or (bot_id and uid == bot_id):
                continue
            raw_card = str(sender.get("card") or "").strip()
            raw_nick = str(sender.get("nickname") or "").strip()
            mem_name = str(members_map.get(uid) or "").strip()
            real_name = raw_card or raw_nick or mem_name
            if real_name:
                disp = re.sub(r"[\r\n\t]+", " ", real_name)[:24] or uid
                group_names[uid] = disp
            else:
                # 空白昵称保持中立显示，不赋予“群主/主人/管理员”等身份头衔，避免跨群错认身份。
                tail = uid[-4:] if len(uid) >= 4 else uid
                disp = f"群友({tail})"
            text = _extract_history_message_text(msg, group_names)
            if not text:
                continue
            ts = _safe_int(msg.get("time"), 0)
            tstr = datetime.fromtimestamp(ts).strftime("%H:%M") if ts > 0 else ""
            entries.append({"sender_qq": uid, "sender_name": disp, "text": text, "time": ts, "time_str": tstr})
    elif fallback_recent and not has_window:
        for item in list(fallback_recent)[-target_count:]:
            if not getattr(item, "text", ""):
                continue
            if bot_id and getattr(item, "sender_qq", "") == bot_id:
                continue
            entries.append(
                {
                    "sender_qq": item.sender_qq,
                    "sender_name": item.sender_name or item.sender_qq,
                    "text": item.text[:180],
                    "time": 0,
                    "time_str": "",
                }
            )

    counter: Counter = Counter()
    for e in entries:
        counter[e["sender_name"]] += 1

    valid_ts = [e["time"] for e in entries if e["time"] > 0]
    if valid_ts:
        start_s = datetime.fromtimestamp(min(valid_ts)).strftime("%m-%d %H:%M")
        end_s = datetime.fromtimestamp(max(valid_ts)).strftime("%H:%M")
        span = f"{start_s} ~ {end_s}"
        time_range = f"{window_label} ({span})" if window_label else span
    elif window_label:
        time_range = window_label
    else:
        time_range = f"最近 {len(entries)} 条消息"

    stats = {
        "total_messages": len(entries),
        "active_users": len(counter),
        "top_speakers": counter.most_common(3),
        "time_range": time_range,
        "truncated_by_cap": bool(reached_cap and full_window_mode),
    }
    return entries, stats


def build_summary_transcript(
    entries: list[dict], max_chars: int = 14000, *, balanced: bool = False
) -> str:
    """把群聊消息拼成紧凑对话文本；按时间段总结超长时均匀抽样覆盖全时段，按条数总结优先保留最新。"""
    lines = []
    for e in entries:
        prefix = f"[{e['time_str']}] " if e.get("time_str") else ""
        lines.append(f"{prefix}{e['sender_name']}: {e['text']}")

    full_text = "\n".join(lines)
    if len(full_text) <= max_chars or not lines:
        return full_text

    if balanced and len(lines) > 20:
        # 全时段均匀抽样：首尾对齐（覆盖最早到最晚消息），确保凌晨/上午/下午/晚上话题都被看到。
        n = len(lines)
        avg_len = max(12.0, (len(full_text) + n) / n)
        budget = max(400, max_chars - 140)
        target_lines = max(20, min(n, int(budget / avg_len)))
        indices = []
        used_idx: set[int] = set()
        for i in range(target_lines):
            idx = round(i * (n - 1) / max(1, target_lines - 1))
            if idx not in used_idx:
                used_idx.add(idx)
                indices.append(idx)
        # 严格控制在字符预算内，并确保最后一条（最新消息）尽量保留。
        sampled = []
        total = 0
        for idx in indices:
            line = lines[idx]
            if total + len(line) + 1 > budget and sampled:
                # 若超预算，替换最后一条为真正最晚消息以保持首尾完整
                if idx == n - 1 and sampled:
                    sampled[-1] = line
                continue
            sampled.append(line)
            total += len(line) + 1
        header = f"（本时段共 {n} 条有效消息，以下按时间均匀抽样 {len(sampled)} 条以覆盖全时段）"
        return header + "\n" + "\n".join(sampled)

    selected = []
    total = 0
    for line in reversed(lines):
        if total + len(line) + 1 > max_chars and selected:
            break
        selected.append(line)
        total += len(line) + 1
    selected.reverse()
    return "\n".join(selected)


def _load_cjk_font(size: int, *, bold: bool = False):
    """查找并加载系统中的清晰中文字体；未找到时返回 None 以便安全降级纯文字。"""
    if ImageFont is None:
        return None
    candidates = _CJK_FONT_CANDIDATES_BOLD if bold else _CJK_FONT_CANDIDATES_REGULAR
    fallback_candidates = _CJK_FONT_CANDIDATES_REGULAR if bold else _CJK_FONT_CANDIDATES_BOLD
    for path in (*candidates, *fallback_candidates):
        if os.path.isfile(path):
            try:
                return ImageFont.truetype(path, size=size)
            except Exception:
                continue
    return None


_NO_LINE_START_PUNCT = set("。，、！？；：）》】」』”’.,!?;:)]}")


def _wrap_text_pixels(text: str, font, max_width: int) -> list[str]:
    """按像素宽度精确折行并做中文避头点处理，防止单个句号或逗号孤立落到下一行。"""
    lines: list[str] = []
    for paragraph in str(text or "").split("\n"):
        para = paragraph.strip()
        if not para:
            continue
        cur = ""
        for ch in para:
            trial = cur + ch
            if cur and font.getlength(trial) > max_width:
                if ch in _NO_LINE_START_PUNCT and len(cur) >= 2 and font.getlength(trial) <= max_width + 24:
                    lines.append(trial)
                    cur = ""
                else:
                    lines.append(cur)
                    cur = ch
            else:
                cur = trial
        if cur:
            lines.append(cur)
    return lines or [""]


def render_summary_card_image(
    summary_data: dict, stats: dict, *, group_label: str = ""
) -> str | None:
    """用 Pillow 本地渲染高清“群聊日报”卡片长图，返回临时 PNG 路径；缺失字体或库时返回 None。"""
    if PILImage is None or ImageDraw is None or ImageFont is None:
        return None
    font_title = _load_cjk_font(36, bold=True)
    font_h2 = _load_cjk_font(24, bold=True)
    font_h3 = _load_cjk_font(22, bold=True)
    font_body = _load_cjk_font(20, bold=False)
    font_small = _load_cjk_font(17, bold=False)
    font_badge = _load_cjk_font(16, bold=True)
    if not all((font_title, font_h2, font_h3, font_body, font_small, font_badge)):
        return None

    width = 900
    outer_pad = 36
    card_pad = 28
    card_w = width - outer_pad * 2
    inner_w = card_w - card_pad * 2

    title = str(summary_data.get("title") or "群聊速览日报")
    overview = str(summary_data.get("overview") or "")
    topics = summary_data.get("topics") or []
    highlights = summary_data.get("highlights") or []
    top_speakers = stats.get("top_speakers") or []

    title_lines = _wrap_text_pixels(title, font_title, card_w - 64)
    overview_lines = _wrap_text_pixels(overview, font_body, inner_w) if overview else []

    topic_blocks = []
    for idx, t in enumerate(topics, 1):
        name = str(t.get("name") or f"话题 {idx}")
        parts = t.get("participants") or []
        part_line = f"参与：{'、'.join(parts)}" if parts else ""
        t_title_lines = _wrap_text_pixels(name, font_h3, inner_w - 46)
        t_body_lines = _wrap_text_pixels(str(t.get("summary") or ""), font_body, inner_w - 16)
        topic_blocks.append((idx, t_title_lines, part_line, t_body_lines))

    hl_blocks = [_wrap_text_pixels(h, font_body, inner_w - 28) for h in highlights]

    # 预先精确测量整张长图高度，杜绝文字截断或大块留白。
    header_h = 92 + len(title_lines) * 48 + 54
    y = header_h + 24

    rank_h = 0
    if top_speakers:
        rank_h = 22 + 34 + 14 + len(top_speakers[:3]) * 40 + 18
        y += rank_h + 20

    ov_h = 0
    if overview_lines:
        ov_h = 24 + 34 + 14 + len(overview_lines) * 32 + 22
        y += ov_h + 20

    topics_h = 0
    if topic_blocks:
        topics_h = 24 + 34 + 16
        for _, t_tl, p_line, t_bl in topic_blocks:
            topics_h += len(t_tl) * 32 + (26 if p_line else 0) + 6 + len(t_bl) * 31 + 22
        topics_h += 12
        y += topics_h + 20

    hl_h = 0
    if hl_blocks:
        hl_h = 24 + 34 + 16 + sum(len(b) * 31 + 14 for b in hl_blocks) + 18
        y += hl_h + 20

    total_h = max(y + 56, 360)

    img = PILImage.new("RGB", (width, total_h), "#F4F6FB")
    draw = ImageDraw.Draw(img)

    # 1. 顶部渐变横幅
    for row in range(header_h):
        ratio = row / max(1, header_h - 1)
        r = int(59 + (98 - 59) * ratio)
        g = int(91 + (125 - 91) * ratio)
        b = int(219 + (250 - 219) * ratio)
        draw.line([(0, row), (width, row)], fill=(r, g, b))

    # 标签胶囊
    badge_text = f"群聊日报 · {group_label}" if group_label else "群聊日报"
    badge_w = int(font_badge.getlength(badge_text)) + 28
    draw.rounded_rectangle([outer_pad, 28, outer_pad + badge_w, 60], radius=16, fill="#2B47B8")
    draw.text((outer_pad + 14, 34), badge_text, font=font_badge, fill="#FFFFFF")

    cur_y = 78
    for line in title_lines:
        draw.text((outer_pad, cur_y), line, font=font_title, fill="#FFFFFF")
        cur_y += 48

    meta_text = (
        f"{stats.get('time_range', '近期')}   |   "
        f"共 {stats.get('total_messages', 0)} 条消息   |   "
        f"{stats.get('active_users', 0)} 位群友参与"
    )
    draw.text((outer_pad, cur_y + 8), meta_text, font=font_small, fill="#E0E7FF")

    y = header_h + 24

    def _draw_card_box(top: int, height: int):
        draw.rounded_rectangle(
            [outer_pad, top, outer_pad + card_w, top + height],
            radius=18,
            fill="#FFFFFF",
            outline="#E2E8F0",
            width=2,
        )

    def _draw_section_title(top: int, label: str, color: str = "#3B5BDB"):
        draw.rounded_rectangle(
            [outer_pad + card_pad, top + 4, outer_pad + card_pad + 6, top + 28],
            radius=3,
            fill=color,
        )
        draw.text((outer_pad + card_pad + 16, top), label, font=font_h2, fill="#1E293B")

    # 2. 活跃发言榜
    if top_speakers:
        _draw_card_box(y, rank_h)
        _draw_section_title(y + 20, "活跃发言榜", "#F59E0B")
        ry = y + 66
        max_cnt = max(cnt for _, cnt in top_speakers[:3]) or 1
        medal_colors = ("#F59E0B", "#94A3B8", "#D97706")
        for idx, (name, cnt) in enumerate(top_speakers[:3]):
            cx = outer_pad + card_pad + 14
            draw.ellipse([cx - 12, ry + 2, cx + 12, ry + 26], fill=medal_colors[idx])
            draw.text((cx - 5, ry + 4), str(idx + 1), font=font_badge, fill="#FFFFFF")
            name_x = cx + 24
            draw.text((name_x, ry + 2), name[:18], font=font_body, fill="#334155")
            bar_x = outer_pad + card_pad + 290
            bar_max_w = inner_w - 390
            bar_w = max(24, int(bar_max_w * (cnt / max_cnt)))
            draw.rounded_rectangle([bar_x, ry + 8, bar_x + bar_max_w, ry + 22], radius=7, fill="#EEF2FF")
            draw.rounded_rectangle([bar_x, ry + 8, bar_x + bar_w, ry + 22], radius=7, fill="#5C7CFA")
            draw.text((bar_x + bar_max_w + 14, ry + 3), f"{cnt} 条", font=font_small, fill="#475569")
            ry += 40
        y += rank_h + 20

    # 3. 整体速览
    if overview_lines:
        _draw_card_box(y, ov_h)
        _draw_section_title(y + 22, "整体速览", "#3B5BDB")
        oy = y + 68
        for line in overview_lines:
            draw.text((outer_pad + card_pad, oy), line, font=font_body, fill="#334155")
            oy += 32
        y += ov_h + 20

    # 4. 热门话题
    if topic_blocks:
        _draw_card_box(y, topics_h)
        _draw_section_title(y + 22, "热门话题", "#10B981")
        ty = y + 70
        for pos, (idx, t_tl, p_line, t_bl) in enumerate(topic_blocks):
            if pos > 0:
                draw.line(
                    [(outer_pad + card_pad, ty - 10), (outer_pad + card_w - card_pad, ty - 10)],
                    fill="#F1F5F9",
                    width=2,
                )
            bx = outer_pad + card_pad
            draw.rounded_rectangle([bx, ty + 2, bx + 32, ty + 30], radius=8, fill="#EEF2FF")
            draw.text((bx + 10, ty + 5), str(idx), font=font_badge, fill="#3B5BDB")
            for li, tl in enumerate(t_tl):
                draw.text((bx + 42, ty + li * 32), tl, font=font_h3, fill="#0F172A")
            ty += len(t_tl) * 32
            if p_line:
                draw.text((bx + 42, ty + 2), p_line, font=font_small, fill="#64748B")
                ty += 26
            ty += 6
            for bl in t_bl:
                draw.text((bx + 12, ty), bl, font=font_body, fill="#334155")
                ty += 31
            ty += 22
        y += topics_h + 20

    # 5. 趣味瞬间
    if hl_blocks:
        _draw_card_box(y, hl_h)
        _draw_section_title(y + 22, "趣味瞬间", "#EC4899")
        hy = y + 70
        for b_lines in hl_blocks:
            block_h = len(b_lines) * 31 + 6
            draw.rounded_rectangle(
                [outer_pad + card_pad, hy - 2, outer_pad + card_pad + 4, hy + block_h - 6],
                radius=2,
                fill="#F472B6",
            )
            for bl in b_lines:
                draw.text((outer_pad + card_pad + 18, hy), bl, font=font_body, fill="#334155")
                hy += 31
            hy += 14
        y += hl_h + 20

    # 底部水印
    footer = f"生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M')} · Q群趣味插件"
    fw = font_small.getlength(footer)
    draw.text(((width - fw) / 2, total_h - 38), footer, font=font_small, fill="#94A3B8")

    fd, tmp_path = tempfile.mkstemp(prefix="qqfun_summary_", suffix=".png")
    os.close(fd)
    img.save(tmp_path, format="PNG", optimize=True)
    return tmp_path


def _detect_image_ext(data: bytes) -> str:
    """按文件头魔数验证并识别图片格式，防止把报错页面当成图片发出。"""
    if len(data) < 12:
        return ""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    return ""


def _resolve_image_endpoint(api_url: str, style: str) -> tuple[str, str]:
    """规范化用户填写的生图 API 地址与协议类型（openai_images 或 openai_chat）。"""
    url = str(api_url or "").strip().rstrip("/")
    mode = str(style or "auto").strip().lower()
    if mode == "openai_chat" or (mode == "auto" and url.endswith("/chat/completions")):
        if not url.endswith("/chat/completions"):
            url = url + "/chat/completions"
        return url, "openai_chat"
    if not url.endswith("/images/generations"):
        url = url + "/images/generations"
    return url, "openai_images"


async def generate_summary_image_via_api(
    prompt: str,
    *,
    api_url: str,
    api_key: str,
    model: str,
    style: str = "auto",
    size: str = "1024x1024",
    timeout_seconds: int = 45,
) -> tuple[str | None, str]:
    """调用用户自填的生图 API 生成群聊总结配图，完全独立不依赖第三方插件。

    Returns:
        (temp_image_path_or_None, error_reason)
    """
    if aiohttp is None:
        return None, "运行环境缺少 aiohttp"
    if not str(api_url or "").strip() or not str(api_key or "").strip():
        return None, "尚未配置生图 API 地址或密钥"

    endpoint, resolved_style = _resolve_image_endpoint(api_url, style)
    clean_model = str(model or "").strip() or ("gpt-image-1" if resolved_style == "openai_images" else "")
    if not clean_model:
        return None, "尚未配置生图模型名称"

    headers = {
        "Authorization": f"Bearer {str(api_key).strip()}",
        "Content-Type": "application/json",
    }
    if resolved_style == "openai_chat":
        payload = {
            "model": clean_model,
            "messages": [{"role": "user", "content": prompt}],
        }
    else:
        payload = {
            "model": clean_model,
            "prompt": prompt,
            "n": 1,
            "size": str(size or "1024x1024").strip() or "1024x1024",
        }

    timeout = aiohttp.ClientTimeout(total=_bounded_int(timeout_seconds, 10, 120, 45))
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(endpoint, headers=headers, json=payload) as resp:
                if resp.status >= 400:
                    return None, f"生图接口返回 HTTP {resp.status}"
                ct = (resp.headers.get("Content-Type") or "").lower()
                if ct.startswith("image/"):
                    img_bytes = await resp.read()
                else:
                    body = await resp.json(content_type=None)
                    img_bytes = await _extract_image_bytes_from_api_json(session, body)
    except asyncio.CancelledError:
        raise
    except Exception as error:
        logger.warning("[Q群趣味插件] 自填生图 API 请求失败：%s", type(error).__name__)
        return None, f"生图请求异常({type(error).__name__})"

    if not img_bytes:
        return None, "生图接口未返回有效图片数据"
    ext = _detect_image_ext(img_bytes)
    if not ext:
        return None, "返回内容不是有效图片格式"

    fd, tmp_path = tempfile.mkstemp(prefix="qqfun_ai_summary_", suffix=ext)
    os.close(fd)
    Path(tmp_path).write_bytes(img_bytes)
    return tmp_path, ""


async def _extract_image_bytes_from_api_json(session, body) -> bytes | None:
    """从标准 Images API 或多模态 Chat Completions JSON 中提取图片二进制数据。"""
    if not isinstance(body, dict):
        return None

    # 1. 标准 OpenAI Images 格式：{"data": [{"b64_json": "..."} 或 {"url": "..."}]}
    data_list = body.get("data")
    if isinstance(data_list, list) and data_list:
        first = data_list[0]
        if isinstance(first, dict):
            b64_val = first.get("b64_json") or first.get("base64")
            if isinstance(b64_val, str) and b64_val.strip():
                try:
                    return base64.b64decode(b64_val.strip())
                except Exception:
                    return None
            url_val = first.get("url")
            if isinstance(url_val, str) and url_val.startswith(("http://", "https://")):
                return await _download_image_bytes(session, url_val)

    # 2. Chat Completions 多模态出图格式：choices[0].message.content / images
    choices = body.get("choices")
    if isinstance(choices, list) and choices:
        msg = choices[0].get("message") if isinstance(choices[0], dict) else None
        if isinstance(msg, dict):
            # 部分中转站放在 message.images 数组里
            images = msg.get("images")
            if isinstance(images, list):
                for item in images:
                    raw_url = (
                        item.get("image_url", {}).get("url")
                        if isinstance(item, dict) and isinstance(item.get("image_url"), dict)
                        else (item.get("url") if isinstance(item, dict) else item)
                    )
                    got = await _decode_or_download_url(session, raw_url)
                    if got:
                        return got

            content = msg.get("content")
            if isinstance(content, list):
                for part in content:
                    if not isinstance(part, dict):
                        continue
                    img_obj = part.get("image_url")
                    raw_url = img_obj.get("url") if isinstance(img_obj, dict) else part.get("url")
                    got = await _decode_or_download_url(session, raw_url)
                    if got:
                        return got
            elif isinstance(content, str):
                m_b64 = re.search(r"data:image/[a-zA-Z0-9+.-]+;base64,([A-Za-z0-9+/=\s]+)", content)
                if m_b64:
                    try:
                        return base64.b64decode(re.sub(r"\s+", "", m_b64.group(1)))
                    except Exception:
                        pass
                m_url = re.search(r"!\[[^\]]*\]\((https?://[^\s)]+)\)", content)
                if m_url:
                    return await _download_image_bytes(session, m_url.group(1))
    return None


async def _decode_or_download_url(session, raw_url) -> bytes | None:
    """兼容 data:image Base64 URI 与普通 HTTP(S) 图片链接。"""
    if not isinstance(raw_url, str) or not raw_url.strip():
        return None
    val = raw_url.strip()
    if val.startswith("data:image/") and ";base64," in val:
        try:
            return base64.b64decode(val.split(";base64,", 1)[1])
        except Exception:
            return None
    if val.startswith(("http://", "https://")):
        return await _download_image_bytes(session, val)
    return None


async def _download_image_bytes(session, url: str) -> bytes | None:
    """下载接口返回的临时图片 URL，限制体积避免内存风险。"""
    try:
        async with session.get(url) as resp:
            if resp.status >= 400:
                return None
            data = await resp.read()
            if len(data) > 15 * 1024 * 1024:
                return None
            return data
    except asyncio.CancelledError:
        raise
    except Exception:
        return None
