"""多音源自然点歌与查歌词模块：多平台精准搜歌、严格音频校验、ffmpeg 规范转码与 base64 稳定发语音/文件。"""

import ast
import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor, wait as cf_wait
from dataclasses import dataclass
from difflib import SequenceMatcher
import html
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
import urllib.parse
import urllib.request

from astrbot.api import logger
from astrbot.api.message_components import Record

from .identity import normalize_qq


MUSIC_PLAY_TOOL = "play_qq_music"
MUSIC_LYRICS_TOOL = "query_qq_song_lyrics"

# 严格音频体积边界：低于 16KB 一律视为无效错误页（彻底杜绝 8 字节假 MP3 文件），上限 35MB 防止内存暴涨。
MIN_VALID_AUDIO_BYTES = 16 * 1024
# 低于 750KB 的有效 MP3 可能是 30 秒试听片段，优先继续尝试其他音源拿完整版，全部没有再回退播放。
FULL_TRACK_MIN_BYTES = 750 * 1024
MAX_DOWNLOAD_AUDIO_BYTES = 35 * 1024 * 1024
MAX_FILE_UPLOAD_BYTES = 15 * 1024 * 1024

# 音源/镜像临时熔断冷却表：上游挂起或超时后跳过 5 分钟，彻底避免单源拖死整个点歌流程。
_SOURCE_COOLDOWN_UNTIL: dict[str, float] = {}
_SOURCE_COOLDOWN_SECONDS = 300.0


def _is_source_cooled_down(key: str) -> bool:
    """检查指定音源或镜像当前是否处于熔断冷却期。"""
    until = _SOURCE_COOLDOWN_UNTIL.get(key, 0.0)
    return until > time.monotonic()


def _mark_source_failed(key: str, seconds: float = _SOURCE_COOLDOWN_SECONDS) -> None:
    """记录音源超时或故障并进入短暂熔断冷却，避免连续请求反复卡死。"""
    _SOURCE_COOLDOWN_UNTIL[key] = time.monotonic() + max(10.0, float(seconds))


def _mark_source_ok(key: str) -> None:
    """音源恢复正常时立即解除冷却标记。"""
    _SOURCE_COOLDOWN_UNTIL.pop(key, None)


def _reset_source_cooldowns() -> None:
    """清空音源熔断缓存（供单元测试或手动重置使用）。"""
    _SOURCE_COOLDOWN_UNTIL.clear()

_HTTP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0.0.0 Safari/537.36",
    "Accept": "*/*",
}

_NOISE_VERSION_WORDS = (
    "伴奏",
    "ktv",
    "纯音乐",
    "铃声",
    "片段",
    "dj版",
    "dj ",
    "翻唱",
    "live",
    "现场",
    "演唱会",
    "串烧",
    "变速",
    "升调",
    "降调",
    "原唱",
)


@dataclass
class SongCandidate:
    """封装单个音源返回的歌曲候选信息。"""

    source: str          # "vkeys_qq" | "vkeys_wy" | "netease_direct" | "kuwo"
    source_label: str    # 音源中文名
    song_id: str         # 歌曲 ID / RID
    title: str           # 歌名
    artist: str          # 歌手名
    album: str = ""
    mid: str = ""        # QQ 音乐 mid
    choose_index: int = 1
    query_word: str = ""
    audio_url: str = ""
    score: float = 0.0


def _bounded_int(value, minimum: int, maximum: int, fallback: int) -> int:
    """将配置项整数约束在安全闭区间内。"""
    try:
        return max(minimum, min(maximum, int(value)))
    except (TypeError, ValueError):
        return fallback


def _clean_text(value: str) -> str:
    """反转义 HTML 实体并压缩多余空白，兼容酷我等接口返回的 &nbsp; 脏字符。"""
    raw = html.unescape(str(value or ""))
    raw = raw.replace("\xa0", " ").replace("\\u0026", "&")
    return re.sub(r"\s+", " ", raw).strip()


def _norm_key(value: str) -> str:
    """规范化歌名/歌手名以便跨大小写、标点与空白做稳健比对。"""
    s = _clean_text(value).casefold()
    # 去掉标点符号但保留中英文与数字。
    s = re.sub(r"[\s\-_.,!?;:'\"()\[\]{}（）【】《》·、/\\&+~]+", " ", s)
    return s.strip()


def _compact_key(value: str) -> str:
    """去空格后的紧凑比对键。"""
    return re.sub(r"\s+", "", _norm_key(value))


def score_song_candidate(
    song_name: str,
    artist_hint: str,
    cand_title: str,
    cand_artist: str,
) -> float:
    """计算候选歌曲与用户目标歌名、歌手的匹配分（0~1.5），自动压低未要求的伴奏/翻唱/KTV噪声版本。"""
    q_title = _norm_key(song_name)
    q_title_c = _compact_key(song_name)
    q_artist = _norm_key(artist_hint)
    q_artist_c = _compact_key(artist_hint)

    c_title = _norm_key(cand_title)
    c_title_c = _compact_key(cand_title)
    c_artist = _norm_key(cand_artist)
    c_artist_c = _compact_key(cand_artist)

    if not q_title_c or not c_title_c:
        return 0.0

    # 1. 歌名匹配得分（0 ~ 1.0）
    if c_title_c == q_title_c:
        title_score = 1.0
    elif q_title_c in c_title_c:
        # 例如用户搜 "Represent"，命中 "Represent feat. Kimbara Chieko"
        ratio = len(q_title_c) / max(len(c_title_c), 1)
        title_score = 0.78 + 0.18 * ratio
    elif c_title_c in q_title_c:
        # 例如用户搜 "周杰伦 晴天" 或 "Represent feat. Kimbara Chieko"，命中 "晴天" / "Represent"
        ratio = len(c_title_c) / max(len(q_title_c), 1)
        title_score = 0.65 + 0.25 * ratio
    else:
        q_tokens = [t for t in q_title.split() if len(t) >= 2]
        c_full_c = c_title_c + c_artist_c
        token_hits = sum(1 for t in q_tokens if t in c_full_c) if q_tokens else 0
        seq_ratio = SequenceMatcher(None, q_title_c, c_title_c).ratio()
        token_ratio = (token_hits / len(q_tokens)) if q_tokens else 0.0
        title_score = max(seq_ratio, 0.72 * token_ratio)

    # 2. 歌手匹配加减分（若用户指定了歌手，则强校验歌手匹配，避免错发同名野歌）
    artist_bonus = 0.0
    if q_artist_c:
        if q_artist_c in c_artist_c or c_artist_c in q_artist_c:
            artist_bonus = 0.35
        elif SequenceMatcher(None, q_artist_c, c_artist_c).ratio() >= 0.72:
            artist_bonus = 0.22
        elif q_artist_c in c_title_c:
            artist_bonus = 0.12
        else:
            artist_bonus = -0.32
    else:
        # 未单独传 artist 但歌名参数里本身夹带了歌手名（如 "周杰伦 晴天"）
        if c_artist_c and len(c_artist_c) >= 2 and c_artist_c in q_title_c:
            artist_bonus = 0.25

    # 3. 若用户没要求伴奏/KTV/翻唱/DJ/现场版，则压低这些噪声版本优先级
    combined_q = (song_name + " " + artist_hint).casefold()
    combined_c = (cand_title + " " + cand_artist).casefold()
    penalty = 0.0
    for noise in _NOISE_VERSION_WORDS:
        if noise in combined_c and noise not in combined_q:
            penalty += 0.22

    return round(max(0.0, title_score + artist_bonus - penalty), 4)


def detect_audio_format(raw_bytes: bytes, content_type: str = "") -> str:
    """按文件头魔数校验是否为真实音频数据，严禁把 8 字节错误页或 HTML/JSON 当音频。"""
    if not raw_bytes or len(raw_bytes) < MIN_VALID_AUDIO_BYTES:
        return ""
    head = raw_bytes[:64]
    head_l = head.lstrip().lower()
    if head_l.startswith((b"<!doctype", b"<html", b"<?xml", b"{", b"[", b"error", b"not found")):
        return ""
    if head.startswith(b"ID3"):
        return "mp3"
    # 原始 MPEG audio frame sync（无 ID3 头）
    if len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0:
        return "mp3"
    if head.startswith(b"fLaC"):
        return "flac"
    if head.startswith(b"OggS"):
        return "ogg"
    if head.startswith(b"RIFF") and head[8:12] == b"WAVE":
        return "wav"
    if len(head) >= 12 and head[4:8] == b"ftyp":
        return "m4a"
    # 兜底：少数 MP3 开头有少量零填充，扫描前 2KB 是否含有效音频头且响应头确认为 audio/*
    if "audio/" in str(content_type or "").lower():
        if b"ID3" in raw_bytes[:2048] or b"fLaC" in raw_bytes[:2048] or b"ftyp" in raw_bytes[:2048]:
            return "mp3"
    return ""


def _http_get_sync(url: str, *, headers: dict | None = None, timeout: float = 10.0, max_bytes: int = 512 * 1024) -> tuple[int, str, bytes]:
    """同步发起 HTTP GET 请求并返回 (status, content_type, bytes)。"""
    h = dict(_HTTP_HEADERS)
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        status = int(getattr(resp, "status", 200) or 200)
        ct = str(resp.headers.get("Content-Type") or "")
        data = resp.read(max_bytes + 1)
        return status, ct, data


def _http_get_json_sync(url: str, *, headers: dict | None = None, timeout: float = 8.0) -> dict | list | None:
    """同步请求 JSON 接口，异常或非 JSON 安全返回 None。"""
    try:
        status, _, raw = _http_get_sync(url, headers=headers, timeout=timeout, max_bytes=512 * 1024)
        if status != 200 or not raw:
            return None
        return json.loads(raw.decode("utf-8", errors="ignore"))
    except Exception:
        return None


def _search_vkeys_sync(platform: str, query: str, artist_hint: str, limit: int = 6) -> list[SongCandidate]:
    """检索 vkeys 聚合曲库（支持 tencent QQ音乐 与 netease 网易云音乐）。"""
    src_code = "vkeys_qq" if platform == "tencent" else "vkeys_wy"
    src_label = "QQ音乐" if platform == "tencent" else "网易云音乐"
    url = f"https://api.vkeys.cn/v2/music/{platform}?word={urllib.parse.quote(query)}&num={limit}"
    payload = _http_get_json_sync(url, timeout=5.0)
    if not isinstance(payload, dict) or payload.get("code") != 200:
        return []
    _mark_source_ok("vkeys")
    items = payload.get("data")
    if isinstance(items, dict):
        items = [items]
    if not isinstance(items, list):
        return []
    out: list[SongCandidate] = []
    for idx, entry in enumerate(items[:limit], 1):
        if not isinstance(entry, dict):
            continue
        title = _clean_text(entry.get("song") or entry.get("name") or "")
        singer = _clean_text(entry.get("singer") or "")
        sid = str(entry.get("id") or "").strip()
        mid = str(entry.get("mid") or "").strip()
        if not title or (not sid and not mid):
            continue
        sc = score_song_candidate(query, artist_hint, title, singer)
        out.append(
            SongCandidate(
                source=src_code,
                source_label=src_label,
                song_id=sid,
                mid=mid,
                title=title,
                artist=singer,
                album=_clean_text(entry.get("album") or ""),
                choose_index=idx,
                query_word=query,
                score=sc,
            )
        )
    return out


def _resolve_vkeys_audio_url_sync(cand: SongCandidate) -> str:
    """为 vkeys 候选歌曲换取真实音频直链（优先标准 MP3 音质提速省流，失败再回退默认音质）。"""
    if _is_source_cooled_down("vkeys"):
        return ""
    platform = "tencent" if cand.source == "vkeys_qq" else "netease"
    # QQ/网易云优先通过精准 id/mid 拉取，若未命中再通过 word+choose 拉取。
    urls_to_try: list[str] = []
    if platform == "tencent" and cand.mid:
        urls_to_try.append(f"https://api.vkeys.cn/v2/music/tencent?mid={urllib.parse.quote(cand.mid)}&quality=4")
        urls_to_try.append(f"https://api.vkeys.cn/v2/music/tencent?mid={urllib.parse.quote(cand.mid)}")
    elif cand.song_id:
        urls_to_try.append(f"https://api.vkeys.cn/v2/music/{platform}?id={urllib.parse.quote(cand.song_id)}&quality=4")
        urls_to_try.append(f"https://api.vkeys.cn/v2/music/{platform}?id={urllib.parse.quote(cand.song_id)}")
    if cand.query_word:
        q = urllib.parse.quote(cand.query_word)
        urls_to_try.append(f"https://api.vkeys.cn/v2/music/{platform}?word={q}&choose={cand.choose_index}&quality=4")

    for u in urls_to_try[:3]:
        payload = _http_get_json_sync(u, timeout=5.0)
        if not isinstance(payload, dict) or payload.get("code") != 200:
            continue
        data = payload.get("data")
        if isinstance(data, dict):
            aurl = str(data.get("url") or "").strip()
            if aurl.startswith(("http://", "https://")):
                return aurl
    return ""


def _search_netease_direct_sync(query: str, artist_hint: str, limit: int = 5) -> list[SongCandidate]:
    """直连网易云 cloudsearch 接口（毫秒级响应，配合多路 Meting 镜像与官方外链稳定播放）。"""
    url = f"https://music.163.com/api/cloudsearch/pc?s={urllib.parse.quote(query)}&type=1&limit={limit}"
    payload = _http_get_json_sync(url, headers={"Referer": "https://music.163.com/"}, timeout=5.0)
    if not isinstance(payload, dict):
        return []
    songs = (payload.get("result") or {}).get("songs") or []
    out: list[SongCandidate] = []
    for entry in songs[:limit]:
        if not isinstance(entry, dict):
            continue
        sid = str(entry.get("id") or "").strip()
        title = _clean_text(entry.get("name") or "")
        artists = " / ".join(
            _clean_text(a.get("name") or "")
            for a in (entry.get("ar") or [])
            if isinstance(a, dict) and a.get("name")
        )
        if not sid or not title:
            continue
        sc = score_song_candidate(query, artist_hint, title, artists)
        out.append(
            SongCandidate(
                source="netease_direct",
                source_label="网易云音乐",
                song_id=sid,
                title=title,
                artist=artists,
                album=_clean_text((entry.get("al") or {}).get("name") or ""),
                query_word=query,
                audio_url="",
                score=sc,
            )
        )
    return out


def _netease_audio_mirrors(song_id: str) -> list[tuple[str, str]]:
    """生成网易云歌曲 ID 的多路音频直链（优先高速 Meting 镜像，回退官方免费外链）。"""
    sid = urllib.parse.quote(str(song_id or "").strip())
    if not sid:
        return []
    mirrors = [
        ("meting_qijieya", f"https://api.qijieya.cn/meting/?type=url&id={sid}"),
        ("meting_injahow", f"https://api.injahow.cn/meting/?type=url&id={sid}"),
        ("netease_outer", f"https://music.163.com/song/media/outer/url?id={sid}.mp3"),
    ]
    active = [m for m in mirrors if not _is_source_cooled_down(m[0])]
    return active or mirrors


def _parse_kuwo_search_entries(txt: str, limit: int = 5) -> list[dict]:
    """安全解析酷我搜索返回的单引号类 JSON（修复含嵌套大括号导致正则漏匹配的问题）。"""
    if not txt:
        return []
    parsed = None
    try:
        parsed = json.loads(txt)
    except Exception:
        try:
            parsed = ast.literal_eval(txt)
        except Exception:
            parsed = None

    if isinstance(parsed, dict):
        abslist = parsed.get("abslist")
        if isinstance(abslist, list):
            return [x for x in abslist[:limit] if isinstance(x, dict)]

    # 兜底：若接口偶发非法转义导致字面量解析失败，按 MUSICRID 切片逐段提取核心字段。
    entries: list[dict] = []
    parts = re.split(r"(?='MUSICRID'\s*:\s*'MUSIC_\d+')", txt)
    for chunk in parts:
        m_id = re.search(r"'MUSICRID'\s*:\s*'MUSIC_(\d+)'", chunk)
        if not m_id:
            continue
        m_name = re.search(r"'SONGNAME'\s*:\s*'([^']*)'", chunk)
        m_art = re.search(r"'ARTIST'\s*:\s*'([^']*)'", chunk)
        m_alb = re.search(r"'ALBUM'\s*:\s*'([^']*)'", chunk)
        if not m_name:
            continue
        entries.append(
            {
                "MUSICRID": f"MUSIC_{m_id.group(1)}",
                "SONGNAME": m_name.group(1),
                "ARTIST": m_art.group(1) if m_art else "",
                "ALBUM": m_alb.group(1) if m_alb else "",
            }
        )
        if len(entries) >= limit:
            break
    return entries


def _search_kuwo_sync(query: str, artist_hint: str, limit: int = 5) -> list[SongCandidate]:
    """检索酷我曲库（支持嵌套字段完整解析与 antiserver 免费直链）。"""
    url = (
        f"http://search.kuwo.cn/r.s?all={urllib.parse.quote(query)}"
        f"&ft=music&rformat=json&encoding=utf8&rn={limit}&pn=0"
    )
    try:
        status, _, raw = _http_get_sync(url, timeout=5.0, max_bytes=256 * 1024)
        if status != 200 or not raw:
            return []
        txt = raw.decode("utf-8", errors="ignore")
    except Exception:
        return []

    out: list[SongCandidate] = []
    for entry in _parse_kuwo_search_entries(txt, limit=limit):
        rid_raw = str(entry.get("MUSICRID") or "").strip()
        rid = re.sub(r"^MUSIC_", "", rid_raw)
        title = _clean_text(entry.get("SONGNAME") or "")
        artist = _clean_text(entry.get("ARTIST") or "")
        if not rid or not title:
            continue
        sc = score_song_candidate(query, artist_hint, title, artist)
        out.append(
            SongCandidate(
                source="kuwo",
                source_label="酷我音乐",
                song_id=rid,
                title=title,
                artist=artist,
                album=_clean_text(entry.get("ALBUM") or ""),
                query_word=query,
                score=sc,
            )
        )
    return out


def _resolve_kuwo_audio_url_sync(cand: SongCandidate) -> str:
    """为酷我候选歌曲换取 MP3 音频直链。"""
    u = f"http://antiserver.kuwo.cn/anti.s?type=convert_url&rid=MUSIC_{cand.song_id}&format=mp3&response=url"
    try:
        status, _, raw = _http_get_sync(u, timeout=6.0, max_bytes=4096)
        if status != 200 or not raw:
            return ""
        aurl = raw.decode("utf-8", errors="ignore").strip()
        return aurl if aurl.startswith(("http://", "https://")) else ""
    except Exception:
        return ""


def _download_verified_audio_ex_sync(url: str, timeout: float = 14.0) -> tuple[bytes, str, bool]:
    """下载音频并严格校验体积与魔数，返回 (bytes, fmt, is_network_error)。"""
    if not url or not url.startswith(("http://", "https://")):
        return b"", "", False
    try:
        status, ct, raw = _http_get_sync(
            url,
            timeout=timeout,
            max_bytes=MAX_DOWNLOAD_AUDIO_BYTES,
        )
    except Exception:
        return b"", "", True
    if status != 200 or len(raw) > MAX_DOWNLOAD_AUDIO_BYTES:
        return b"", "", False
    fmt = detect_audio_format(raw, ct)
    if not fmt:
        return b"", "", False
    return raw, fmt, False


def _download_verified_audio_sync(url: str, timeout: float = 14.0) -> tuple[bytes, str]:
    """下载音频并严格核验文件大小（>=16KB）与魔数头，彻底拦截假链接和 8 字节错误文件。"""
    raw, fmt, _ = _download_verified_audio_ex_sync(url, timeout=timeout)
    return raw, fmt


def _run_parallel_sources_sync(
    runners: list[tuple[str, str, object]],
    *,
    max_wait_sec: float = 6.0,
    fast_wait_sec: float = 3.2,
) -> list[SongCandidate]:
    """并发请求多音源并带硬截止超时与非阻塞回收，防止单个挂死上游拖垮整体搜歌。"""
    if not runners:
        return []
    ex = ThreadPoolExecutor(max_workers=len(runners))
    fut_meta = {}
    all_candidates: list[SongCandidate] = []
    try:
        for src_name, cooldown_key, fn in runners:
            fut = ex.submit(fn)
            fut_meta[fut] = (src_name, cooldown_key)

        deadline = time.monotonic() + max_wait_sec
        pending = set(fut_meta.keys())

        # 第一阶段等待快源返回；若直连音源已拿到高匹配结果，再最多额外等 1.2 秒便直接进入下载。
        first_wait = min(fast_wait_sec, max(0.5, deadline - time.monotonic()))
        done, pending = cf_wait(pending, timeout=first_wait)
        for f in done:
            try:
                res = f.result()
                if isinstance(res, list):
                    all_candidates.extend(res)
            except Exception:
                pass

        if pending:
            has_strong_hit = any(c.score >= 0.72 for c in all_candidates)
            rem = deadline - time.monotonic()
            extra_wait = min(1.2 if has_strong_hit else rem, max(0.0, rem))
            if extra_wait > 0.05:
                done2, pending = cf_wait(pending, timeout=extra_wait)
                for f in done2:
                    try:
                        res = f.result()
                        if isinstance(res, list):
                            all_candidates.extend(res)
                    except Exception:
                        pass

        # 对超过截止时间仍卡死的音源立刻熔断冷却（例如多 IP 挂起导致 24s 超时的上游）。
        for slow_fut in pending:
            _, cd_key = fut_meta[slow_fut]
            if cd_key:
                _mark_source_failed(cd_key)
                logger.warning("[Q群趣味插件] 音源 %s 搜歌超时，已自动跳过并熔断冷却 %ss", cd_key, int(_SOURCE_COOLDOWN_SECONDS))
    finally:
        # 绝不能 wait=True，否则慢线程的底层 socket 超时会反向阻塞主流程。
        ex.shutdown(wait=False, cancel_futures=True)
    return all_candidates


def _search_and_download_best_song_sync(
    song_name: str, artist: str = ""
) -> tuple[SongCandidate | None, bytes, str, str]:
    """真正并发多音源搜歌、带熔断防卡死并优先下载完整版真实音频。

    Returns:
        (matched_candidate, audio_bytes, audio_format, error_reason)
    """
    t_start = time.monotonic()
    clean_song = _clean_text(song_name)
    clean_artist = _clean_text(artist)
    if not clean_song:
        return None, b"", "", "歌名不能为空"

    # 若单独传了歌手名且歌名里未包含该歌手，同时拼接查询串提高命中率。
    search_query = (
        f"{clean_artist} {clean_song}".strip()
        if (clean_artist and _compact_key(clean_artist) not in _compact_key(clean_song))
        else clean_song
    )

    def _score_list(cands: list[SongCandidate]) -> list[SongCandidate]:
        for c in cands:
            s1 = score_song_candidate(clean_song, clean_artist, c.title, c.artist)
            s2 = score_song_candidate(search_query, clean_artist, c.title, c.artist)
            c.score = max(s1, s2)
        return cands

    # 快源（网易云直连 + 酷我）始终并发执行；vkeys 未熔断时一并并发，超时自动跳过不拖后腿。
    runners: list[tuple[str, str, object]] = [
        ("netease_direct", "", lambda: _score_list(_search_netease_direct_sync(search_query, clean_artist, limit=5))),
        ("kuwo", "", lambda: _score_list(_search_kuwo_sync(search_query, clean_artist, limit=5))),
    ]
    if not _is_source_cooled_down("vkeys"):
        runners.append(("vkeys_qq", "vkeys", lambda: _score_list(_search_vkeys_sync("tencent", search_query, clean_artist, limit=5))))
        runners.append(("vkeys_wy", "vkeys", lambda: _score_list(_search_vkeys_sync("netease", search_query, clean_artist, limit=5))))

    all_candidates = _run_parallel_sources_sync(runners, max_wait_sec=6.0, fast_wait_sec=3.0)

    # 过滤掉明显不相关的低分候选（绝不乱发毫不相干的野歌）。
    min_score = 0.48
    qualified = [c for c in all_candidates if c.score >= min_score]
    if not qualified:
        return (
            None,
            b"",
            "",
            f"在多个音源里没有找到与「{search_query}」可靠匹配的歌曲（避免乱放不相关曲目）。",
        )

    # 优先高匹配分，同分优先正版/高清曲库。
    source_rank = {"vkeys_qq": 0, "vkeys_wy": 1, "netease_direct": 2, "kuwo": 3}
    qualified.sort(key=lambda c: (-c.score, source_rank.get(c.source, 9)))

    # 逐个尝试前 6 个最匹配候选（总预算控制在 28 秒内），优先拿到完整版音频（>=750KB），短试听片段作为兜底。
    seen_keys: set[tuple[str, str]] = set()
    tried_count = 0
    short_fallback: tuple[SongCandidate, bytes, str] | None = None

    for cand in qualified:
        if time.monotonic() - t_start > 28.0:
            break
        key = (cand.source, cand.song_id or cand.mid)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        tried_count += 1
        if tried_count > 6:
            break

        # 收集当前候选的音频直链尝试列表（网易云支持多路 Meting 镜像 + 官方外链）。
        url_attempts: list[tuple[str, str]] = []
        if cand.audio_url:
            url_attempts.append(("", cand.audio_url))
        if cand.source == "netease_direct":
            for m_key, m_url in _netease_audio_mirrors(cand.song_id):
                if m_url != cand.audio_url:
                    url_attempts.append((m_key, m_url))
        elif cand.source in ("vkeys_qq", "vkeys_wy"):
            u = _resolve_vkeys_audio_url_sync(cand)
            if u:
                url_attempts.append(("vkeys", u))
        elif cand.source == "kuwo":
            u = _resolve_kuwo_audio_url_sync(cand)
            if u:
                url_attempts.append(("", u))

        for m_key, aurl in url_attempts:
            if time.monotonic() - t_start > 28.0:
                break
            audio_bytes, fmt, net_err = _download_verified_audio_ex_sync(aurl, timeout=12.0)
            if net_err and m_key:
                _mark_source_failed(m_key, seconds=180.0)
            if audio_bytes and fmt:
                if m_key:
                    _mark_source_ok(m_key)
                cand.audio_url = aurl
                # 确认完整曲目直接返回；若偏小疑似试听片段先暂存，再多看 1~2 个其他音源有无完整版。
                if len(audio_bytes) >= FULL_TRACK_MIN_BYTES:
                    return cand, audio_bytes, fmt, ""
                if short_fallback is None or len(audio_bytes) > len(short_fallback[1]):
                    short_fallback = (cand, audio_bytes, fmt)
                break

    if short_fallback is not None:
        return short_fallback[0], short_fallback[1], short_fallback[2], ""

    best = qualified[0]
    return (
        best,
        b"",
        "",
        f"找到了《{best.title} - {best.artist or '未知歌手'}》，但各音源当前均无法获取有效可播放音频（可能是版权或付费受限）。",
    )


def _probe_and_transcode_audio_sync(
    raw_bytes: bytes,
    src_fmt: str,
    *,
    for_voice: bool,
) -> tuple[bytes, float | None]:
    """借助容器内置 ffmpeg 检测真实音频时长并转码为标准 MP3（语音用轻巧单声道、文件用 128k 立体声）。"""
    ffmpeg_bin = shutil.which("ffmpeg")
    ffprobe_bin = shutil.which("ffprobe")
    if not ffmpeg_bin:
        return raw_bytes, None

    ext = src_fmt if src_fmt in ("mp3", "flac", "m4a", "ogg", "wav") else "mp3"
    with tempfile.TemporaryDirectory(prefix="qqfun_music_") as td:
        in_path = Path(td) / f"input.{ext}"
        out_path = Path(td) / "output.mp3"
        in_path.write_bytes(raw_bytes)

        # 1. 先探测真实音频时长（秒），便于判断是否超出 QQ 语音合理时长。
        duration: float | None = None
        if ffprobe_bin:
            try:
                pr = subprocess.run(
                    [
                        ffprobe_bin,
                        "-v",
                        "error",
                        "-show_entries",
                        "format=duration",
                        "-of",
                        "default=noprint_wrappers=1:nokey=1",
                        str(in_path),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                if pr.returncode == 0 and pr.stdout.strip():
                    val = float(pr.stdout.strip())
                    if val > 0:
                        duration = val
            except Exception:
                duration = None

        # 文件模式下若原本已是体积适中的标准 MP3，直接保留原音质不重复有损压缩。
        if not for_voice and src_fmt == "mp3" and len(raw_bytes) <= MAX_FILE_UPLOAD_BYTES:
            return raw_bytes, duration

        # 2. 用 ffmpeg 规范转码：语音模式转为 24kHz 单声道 48k MP3（体积极小且 NapCat 转 SILK 极稳）。
        if for_voice:
            cmd = [
                ffmpeg_bin,
                "-y",
                "-v",
                "error",
                "-i",
                str(in_path),
                "-vn",
                "-ac",
                "1",
                "-ar",
                "24000",
                "-b:a",
                "48k",
                "-f",
                "mp3",
                str(out_path),
            ]
        else:
            cmd = [
                ffmpeg_bin,
                "-y",
                "-v",
                "error",
                "-i",
                str(in_path),
                "-vn",
                "-ac",
                "2",
                "-ar",
                "44100",
                "-b:a",
                "128k",
                "-f",
                "mp3",
                str(out_path),
            ]
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=35)
            if proc.returncode == 0 and out_path.is_file():
                out_bytes = out_path.read_bytes()
                if len(out_bytes) >= MIN_VALID_AUDIO_BYTES:
                    return out_bytes, duration
        except Exception:
            pass

    return raw_bytes, duration


def _sanitize_mp3_filename(title: str, artist: str) -> str:
    """生成安全美观的 MP3 文件名，去掉系统非法路径字符。"""
    base = f"{title} - {artist}" if artist else title
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", _clean_text(base)).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)[:64].strip(" .")
    return f"{cleaned or 'music'}.mp3"


def _onebot_call_ok(res) -> bool:
    """判断 OneBot call_action 返回值是否成功。"""
    if res is None:
        return True
    if isinstance(res, dict):
        if res.get("status") == "failed":
            return False
        if res.get("retcode") is not None and res.get("retcode") != 0:
            return False
    return True


async def _send_voice_bytes(event, gid: str, sender_qq: str, mp3_bytes: bytes) -> tuple[bool, str]:
    """通过 OneBot base64:// 发送 QQ 语音条，彻底规避跨容器本地路径 ENOENT 问题。"""
    b64 = base64.b64encode(mp3_bytes).decode("ascii")
    bot = getattr(event, "bot", None)
    seg = [{"type": "record", "data": {"file": f"base64://{b64}"}}]
    last_err = ""
    if bot is not None:
        try:
            if gid:
                res = await asyncio.wait_for(
                    bot.call_action(action="send_group_msg", group_id=int(gid), message=seg),
                    timeout=30.0,
                )
            elif sender_qq:
                res = await asyncio.wait_for(
                    bot.call_action(action="send_private_msg", user_id=int(sender_qq), message=seg),
                    timeout=30.0,
                )
            else:
                return False, "缺少目标会话 ID"
            if _onebot_call_ok(res):
                return True, ""
            last_err = str(res)[:120]
        except asyncio.CancelledError:
            raise
        except Exception as error:
            last_err = str(error)[:120] or type(error).__name__
            logger.warning("[Q群趣味插件] 发送音乐语音失败：%s", last_err)

    sender = getattr(event, "send", None)
    chain_builder = getattr(event, "chain_result", None)
    if bot is None and callable(sender) and callable(chain_builder):
        try:
            from_b64 = getattr(Record, "fromBase64", None)
            rec = from_b64(b64) if callable(from_b64) else Record(file=f"base64://{b64}")
            await sender(chain_builder([rec]))
            return True, ""
        except asyncio.CancelledError:
            raise
        except Exception as error:
            last_err = str(error)[:120] or type(error).__name__
    return False, last_err or "语音发送失败"


async def _send_mp3_file(
    event,
    gid: str,
    sender_qq: str,
    mp3_bytes: bytes,
    filename: str,
    verified_mp3_url: str = "",
) -> tuple[bool, str]:
    """发送经严格校验的真实 MP3 音频文件（优先 base64 上传，失败时若原链是已校验 MP3 再回退 URL）。"""
    bot = getattr(event, "bot", None)
    if bot is None:
        return False, "当前 QQ 连接不可用，无法上传音频文件"

    b64 = base64.b64encode(mp3_bytes).decode("ascii")
    attempts = [f"base64://{b64}"]
    if verified_mp3_url and verified_mp3_url.startswith(("http://", "https://")):
        attempts.append(verified_mp3_url)

    last_err = ""
    for file_ref in attempts:
        try:
            if gid:
                res = await asyncio.wait_for(
                    bot.call_action(
                        action="upload_group_file",
                        group_id=int(gid),
                        file=file_ref,
                        name=filename,
                    ),
                    timeout=45.0,
                )
            elif sender_qq:
                res = await asyncio.wait_for(
                    bot.call_action(
                        action="upload_private_file",
                        user_id=int(sender_qq),
                        file=file_ref,
                        name=filename,
                    ),
                    timeout=45.0,
                )
            else:
                return False, "缺少目标会话 ID"
            if _onebot_call_ok(res):
                return True, ""
            last_err = str(res)[:120]
        except asyncio.CancelledError:
            raise
        except Exception as error:
            last_err = str(error)[:120] or type(error).__name__
            logger.warning("[Q群趣味插件] 上传音乐文件失败（尝试下一种方式）：%s", last_err)
    return False, last_err or "音频文件上传失败"


def clean_lrc_text(raw_lrc: str, *, max_chars: int = 1800) -> str:
    """去除 LRC 时间戳和空白重复行，整理成适合模型阅读与引用的纯文本歌词。"""
    text = str(raw_lrc or "").replace("\\n", "\n")
    if not text.strip():
        return ""
    lines: list[str] = []
    for raw_line in text.splitlines():
        cleaned = re.sub(r"\[[0-9:.]+\]", "", raw_line).strip()
        if not cleaned:
            continue
        # 跳过纯元信息占位行但保留作词作曲与歌词正文
        if cleaned.startswith("[") and cleaned.endswith("]"):
            continue
        if lines and lines[-1] == cleaned:
            continue
        lines.append(cleaned)
    joined = "\n".join(lines).strip()
    if len(joined) > max_chars:
        joined = joined[:max_chars].rstrip() + "\n……（后续歌词已略）"
    return joined


def _fetch_lyrics_sync(song_name: str, artist: str = "") -> tuple[SongCandidate | None, str]:
    """多源并发查找歌曲歌词（优先网易云官方与酷我直连，避免单源超时阻塞）。"""
    clean_song = _clean_text(song_name)
    clean_artist = _clean_text(artist)
    if not clean_song:
        return None, ""
    query = (
        f"{clean_artist} {clean_song}".strip()
        if (clean_artist and _compact_key(clean_artist) not in _compact_key(clean_song))
        else clean_song
    )

    def _score_list(found: list[SongCandidate]) -> list[SongCandidate]:
        for c in found:
            c.score = max(
                score_song_candidate(clean_song, clean_artist, c.title, c.artist),
                score_song_candidate(query, clean_artist, c.title, c.artist),
            )
        return found

    runners: list[tuple[str, str, object]] = [
        ("netease_direct", "", lambda: _score_list(_search_netease_direct_sync(query, clean_artist, limit=4))),
        ("kuwo", "", lambda: _score_list(_search_kuwo_sync(query, clean_artist, limit=4))),
    ]
    if not _is_source_cooled_down("vkeys"):
        runners.append(("vkeys_wy", "vkeys", lambda: _score_list(_search_vkeys_sync("netease", query, clean_artist, limit=4))))
        runners.append(("vkeys_qq", "vkeys", lambda: _score_list(_search_vkeys_sync("tencent", query, clean_artist, limit=4))))

    cands = _run_parallel_sources_sync(runners, max_wait_sec=4.5, fast_wait_sec=2.5)
    qualified = [c for c in cands if c.score >= 0.48]
    if not qualified:
        return None, ""
    qualified.sort(key=lambda c: -c.score)

    seen: set[tuple[str, str]] = set()
    for cand in qualified[:5]:
        key = (cand.source, cand.song_id or cand.mid)
        if key in seen:
            continue
        seen.add(key)

        raw_lrc = ""
        if cand.source in ("netease_direct", "vkeys_wy") and cand.song_id:
            # 1. 网易云官方歌词接口
            j1 = _http_get_json_sync(
                f"https://music.163.com/api/song/lyric?id={urllib.parse.quote(cand.song_id)}&lv=1&kv=1&tv=-1",
                headers={"Referer": "https://music.163.com/"},
                timeout=5.0,
            )
            if isinstance(j1, dict):
                raw_lrc = str((j1.get("lrc") or {}).get("lyric") or "")
            # 2. vkeys 未熔断时作为兜底
            if not raw_lrc.strip() and not _is_source_cooled_down("vkeys"):
                j2 = _http_get_json_sync(
                    f"https://api.vkeys.cn/v2/music/netease/lyric?id={urllib.parse.quote(cand.song_id)}",
                    timeout=5.0,
                )
                if isinstance(j2, dict) and j2.get("code") == 200:
                    raw_lrc = str((j2.get("data") or {}).get("lrc") or "")
        elif cand.source == "kuwo" and cand.song_id:
            jk = _http_get_json_sync(
                f"http://m.kuwo.cn/newh5/singles/songinfoandlrc?musicId={urllib.parse.quote(cand.song_id)}",
                timeout=5.0,
            )
            lrc_list = ((jk.get("data") or {}).get("lrclist") or []) if isinstance(jk, dict) else []
            if isinstance(lrc_list, list) and lrc_list:
                raw_lrc = "\n".join(
                    str(row.get("lineLyric") or "")
                    for row in lrc_list
                    if isinstance(row, dict) and row.get("lineLyric")
                )
        elif cand.source == "vkeys_qq" and not _is_source_cooled_down("vkeys"):
            param = f"mid={urllib.parse.quote(cand.mid)}" if cand.mid else f"id={urllib.parse.quote(cand.song_id)}"
            j3 = _http_get_json_sync(
                f"https://api.vkeys.cn/v2/music/tencent/lyric?{param}",
                timeout=5.0,
            )
            if isinstance(j3, dict) and j3.get("code") == 200:
                raw_lrc = str((j3.get("data") or {}).get("lrc") or "")

        cleaned = clean_lrc_text(raw_lrc)
        if cleaned:
            return cand, cleaned

    return qualified[0], ""


async def execute_play_music(
    event,
    config: dict,
    cooldown_store: dict[tuple[str, str], float],
    *,
    song_name: str,
    artist: str = "",
    send_mode: str = "auto",
) -> str:
    """执行自然聊天点歌：多音源精准匹配 -> 严格校验音频 -> ffmpeg 规范转码 -> 优先发 QQ 语音（过长/失败自动降级发真 MP3 文件）。"""
    if not config.get("music_enabled", True):
        return "点歌功能当前已关闭。"
    if event.get_platform_name() != "aiocqhttp":
        return "当前不是 QQ 平台，无法发送 QQ 语音或音频文件。"

    gid = normalize_qq(event.get_group_id())
    sender_qq = normalize_qq(event.get_sender_id())
    owner_qq = normalize_qq(config.get("owner_qq", ""))
    is_owner = bool(owner_qq and sender_qq == owner_qq)

    if gid:
        allowed_raw = config.get("group_whitelist", [])
        if isinstance(allowed_raw, list):
            allowed = {normalize_qq(x) for x in allowed_raw if normalize_qq(x)}
            if allowed and gid not in allowed:
                return "当前 QQ 群未开启趣味点歌功能。"

    # 普通群友防刷屏冷却，固定主人不受冷却限制。
    cooldown = _bounded_int(config.get("music_cooldown_seconds", 20), 0, 300, 20)
    ckey = (gid or "private", sender_qq or "unknown")
    import time

    now = time.monotonic()
    if not is_owner and cooldown > 0:
        remain = cooldown - (now - cooldown_store.get(ckey, 0.0))
        if remain > 0:
            return f"点歌太频繁啦，请过 {max(1, int(remain + 0.99))} 秒再点哦。"

    clean_song = _clean_text(song_name)
    clean_artist = _clean_text(artist)
    if not clean_song:
        return "请告诉我你想听的歌名哦。"

    try:
        cand, raw_audio, src_fmt, err_msg = await asyncio.wait_for(
            asyncio.to_thread(_search_and_download_best_song_sync, clean_song, clean_artist),
            timeout=45.0,
        )
    except asyncio.CancelledError:
        raise
    except asyncio.TimeoutError:
        return f"搜索或下载《{clean_song}》超时了，稍后再试一次吧。"
    except Exception as error:
        logger.warning("[Q群趣味插件] 点歌搜索下载异常：%s", type(error).__name__)
        return f"搜索《{clean_song}》时出现网络波动，暂时没拿到音频。"

    if cand is None or not raw_audio or not src_fmt:
        return err_msg or f"暂时没有找到《{clean_song}》的可播放音源。"

    req_mode = str(send_mode or "auto").strip().lower()
    if req_mode not in ("auto", "voice", "file"):
        req_mode = "auto"
    default_mode = str(config.get("music_default_send_mode", "voice") or "voice").strip().lower()
    prefer_voice = (req_mode == "voice") or (req_mode == "auto" and default_mode != "file")
    max_voice_sec = _bounded_int(config.get("music_max_voice_seconds", 360), 30, 600, 360)

    song_label = f"《{cand.title} - {cand.artist}》" if cand.artist else f"《{cand.title}》"
    filename = _sanitize_mp3_filename(cand.title, cand.artist)

    if prefer_voice:
        voice_bytes, duration = await asyncio.to_thread(
            _probe_and_transcode_audio_sync, raw_audio, src_fmt, for_voice=True
        )
        # 检查时长是否超过 QQ 语音上限；超限时自动降级发真实 MP3 文件。
        voice_ok = False
        voice_err = ""
        if duration is not None and duration > max_voice_sec:
            voice_err = f"歌曲时长约 {int(duration)} 秒，超过语音上限（{max_voice_sec} 秒）"
        else:
            voice_ok, voice_err = await _send_voice_bytes(event, gid, sender_qq, voice_bytes)

        if voice_ok:
            cooldown_store[ckey] = time.monotonic()
            if len(cooldown_store) > 2048:
                cutoff = time.monotonic() - 600.0
                for k in [k for k, v in cooldown_store.items() if v < cutoff]:
                    cooldown_store.pop(k, None)
            dur_note = f"（时长约 {int(duration // 60)}分{int(duration % 60)}秒）" if duration else ""
            logger.info(
                "[Q群趣味插件] 点歌语音发送成功：group=%s song=%s artist=%s source=%s bytes=%s",
                gid or "private",
                cand.title,
                cand.artist,
                cand.source,
                len(voice_bytes),
            )
            return f"已通过 QQ 语音发送 {song_label}{dur_note}（音源：{cand.source_label}）。请用平时口吻自然聊一句即可，不要重复发链接。"

        # 语音发送失败或超时长：自动降级转为 128k 真实 MP3 文件发送并如实说明。
        file_bytes, _ = await asyncio.to_thread(
            _probe_and_transcode_audio_sync, raw_audio, src_fmt, for_voice=False
        )
        verified_url = cand.audio_url if src_fmt == "mp3" else ""
        file_ok, file_err = await _send_mp3_file(
            event, gid, sender_qq, file_bytes, filename, verified_mp3_url=verified_url
        )
        if file_ok:
            cooldown_store[ckey] = time.monotonic()
            logger.info(
                "[Q群趣味插件] 点歌语音降级发文件成功：group=%s song=%s source=%s reason=%s bytes=%s",
                gid or "private",
                cand.title,
                cand.source,
                voice_err,
                len(file_bytes),
            )
            return (
                f"因为{voice_err or '语音发送受限'}，已自动改为发送真实 MP3 音频文件 {song_label}（音源：{cand.source_label}，约 {len(file_bytes) // 1024} KB）。"
                "请如实自然告知用户即可。"
            )
        return (
            f"找到了 {song_label}（音源：{cand.source_label}），但语音发送失败（{voice_err}）且降级发文件也未成功（{file_err}），请如实告知用户。"
        )

    # 明确要求发文件模式：转标准 128k MP3 并严格校验后上传。
    file_bytes, duration = await asyncio.to_thread(
        _probe_and_transcode_audio_sync, raw_audio, src_fmt, for_voice=False
    )
    verified_url = cand.audio_url if src_fmt == "mp3" else ""
    file_ok, file_err = await _send_mp3_file(
        event, gid, sender_qq, file_bytes, filename, verified_mp3_url=verified_url
    )
    if file_ok:
        cooldown_store[ckey] = time.monotonic()
        logger.info(
            "[Q群趣味插件] 点歌文件发送成功：group=%s song=%s source=%s bytes=%s",
            gid or "private",
            cand.title,
            cand.source,
            len(file_bytes),
        )
        return f"已发送真实 MP3 音频文件 {song_label}（音源：{cand.source_label}，约 {len(file_bytes) // 1024} KB）。请用平时口吻自然回复一句即可。"
    return f"找到了 {song_label}，但音频文件上传失败（{file_err}），请如实告知用户。"


async def execute_query_lyrics(
    event,
    config: dict,
    *,
    song_name: str,
    artist: str = "",
) -> str:
    """只读查询歌曲歌词，返回清洗后的歌词文本供主模型自然回答。"""
    if not config.get("music_enabled", True):
        return "点歌与查歌词功能当前已关闭。"
    clean_song = _clean_text(song_name)
    clean_artist = _clean_text(artist)
    if not clean_song:
        return "请提供要查歌词的歌名。"
    try:
        cand, lyrics = await asyncio.wait_for(
            asyncio.to_thread(_fetch_lyrics_sync, clean_song, clean_artist),
            timeout=20.0,
        )
    except asyncio.CancelledError:
        raise
    except asyncio.TimeoutError:
        return f"查询《{clean_song}》歌词超时了，请稍后再试。"
    except Exception:
        return f"查询《{clean_song}》歌词失败，请稍后再试。"

    if cand is None:
        return f"没有找到与《{clean_song}》匹配的歌曲歌词。"
    song_label = f"《{cand.title} - {cand.artist}》" if cand.artist else f"《{cand.title}》"
    if not lyrics:
        return f"找到了 {song_label}，但当前音源没有收录纯文本歌词（可能是纯音乐或暂无歌词）。"
    return f"已查到 {song_label} 的歌词（音源：{cand.source_label}）：\n{lyrics}"
