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
    """按配置的权限模式核验谁可以触发群聊总结。"""
    if not identity.verified or identity.scene != "group":
        return False
    m = str(mode or "admin").strip().lower()
    if m == "owner_only":
        return identity.is_owner
    if m == "all_members":
        return True
    # 默认 admin 模式：固定主人、本群群主、本群管理员。
    return identity.is_owner or identity.group_role in ("owner", "admin")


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


async def collect_group_history(
    bot,
    group_id: str,
    *,
    bot_id: str,
    count: int,
    fallback_recent: list | None = None,
    known_names: dict[str, str] | None = None,
) -> tuple[list[dict], dict]:
    """拉取近期群聊历史并做本地统计（支持分页拉取，失败时平滑回退本地缓存）。"""
    gid = normalize_qq(group_id)
    names = known_names if known_names is not None else {}
    target_count = _bounded_int(count, 10, 500, 100)
    raw_messages: list[dict] = []
    seen_ids: set[str] = set()

    if bot is not None and gid:
        seq = 0
        for _ in range(3):
            need = target_count - len(raw_messages)
            if need <= 0:
                break
            batch_size = min(need + 10, 150)
            try:
                resp = await asyncio.wait_for(
                    bot.call_action(
                        action="get_group_msg_history",
                        group_id=int(gid),
                        message_seq=seq,
                        count=batch_size,
                        reverseOrder=True,
                    ),
                    timeout=5.0,
                )
            except asyncio.CancelledError:
                raise
            except Exception as error:
                logger.debug("[Q群趣味插件] 拉取群聊历史失败：%s", type(error).__name__)
                break

            batch = resp.get("messages", []) if isinstance(resp, dict) else (resp if isinstance(resp, list) else [])
            if not batch:
                break

            added_this_page = 0
            oldest_seq = None
            for msg in batch:
                if not isinstance(msg, dict):
                    continue
                mid = str(msg.get("message_id") or "")
                mseq = msg.get("message_seq") or msg.get("message_id")
                try:
                    mseq_int = int(mseq)
                    if oldest_seq is None or mseq_int < oldest_seq:
                        oldest_seq = mseq_int
                except (TypeError, ValueError):
                    pass
                if mid and mid in seen_ids:
                    continue
                if mid:
                    seen_ids.add(mid)
                raw_messages.append(msg)
                added_this_page += 1
            if added_this_page == 0 or oldest_seq is None or oldest_seq == seq or len(batch) < 15:
                break
            seq = oldest_seq

    entries: list[dict] = []
    if raw_messages:
        # 按时间正序整理，剔除机器人自身发言和空消息。
        raw_messages.sort(key=lambda m: (int(m.get("time") or 0), int(m.get("message_id") or 0) if str(m.get("message_id") or "").isdigit() else 0))
        for msg in raw_messages[-target_count:]:
            sender = msg.get("sender") if isinstance(msg.get("sender"), dict) else {}
            uid = normalize_qq(sender.get("user_id") or msg.get("user_id"))
            if not uid or (bot_id and uid == bot_id):
                continue
            disp = str(sender.get("card") or sender.get("nickname") or names.get(uid) or uid).strip()
            disp = re.sub(r"[\r\n\t]+", " ", disp)[:24] or uid
            names[uid] = disp
            text = _extract_history_message_text(msg, names)
            if not text:
                continue
            try:
                ts = int(msg.get("time") or 0)
            except (TypeError, ValueError):
                ts = 0
            tstr = datetime.fromtimestamp(ts).strftime("%H:%M") if ts > 0 else ""
            entries.append({"sender_qq": uid, "sender_name": disp, "text": text, "time": ts, "time_str": tstr})
    elif fallback_recent:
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
        time_range = f"{start_s} ~ {end_s}"
    else:
        time_range = f"最近 {len(entries)} 条消息"

    stats = {
        "total_messages": len(entries),
        "active_users": len(counter),
        "top_speakers": counter.most_common(3),
        "time_range": time_range,
    }
    return entries, stats


def build_summary_transcript(entries: list[dict], max_chars: int = 12000) -> str:
    """把群聊消息拼成紧凑对话文本，超长时优先保留最新的消息。"""
    lines = []
    for e in entries:
        prefix = f"[{e['time_str']}] " if e.get("time_str") else ""
        lines.append(f"{prefix}{e['sender_name']}: {e['text']}")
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


def _wrap_text_pixels(text: str, font, max_width: int) -> list[str]:
    """按像素宽度精确折行，完美适配中英文混排且不超出卡片边界。"""
    lines: list[str] = []
    for paragraph in str(text or "").split("\n"):
        para = paragraph.strip()
        if not para:
            continue
        cur = ""
        for ch in para:
            trial = cur + ch
            if cur and font.getlength(trial) > max_width:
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
