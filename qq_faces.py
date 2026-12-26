"""QQ 原生小黄脸表情映射与解析工具（基于 NTQQ / NapCat 官方系统表情 ID）。"""

import re

from astrbot.api.message_components import Face, Plain


# 面向主模型提示词的精选常用自然表情（克制易选，覆盖绝大多数群聊与私聊情绪）。
CURATED_PROMPT_FACES: tuple[tuple[str, int], ...] = (
    ("微笑", 14),
    ("呲牙", 13),
    ("偷笑", 20),
    ("可爱", 21),
    ("调皮", 12),
    ("害羞", 6),
    ("憨笑", 28),
    ("卖萌", 175),
    ("眨眼睛", 172),
    ("敲开心", 290),
    ("大笑", 193),
    ("笑哭", 182),
    ("斜眼笑", 178),
    ("doge", 179),
    ("吃瓜", 271),
    ("暗中观察", 269),
    ("捂脸", 264),
    ("流汗", 27),
    ("冷汗", 96),
    ("无奈", 174),
    ("委屈", 106),
    ("可怜", 111),
    ("泪奔", 173),
    ("惊讶", 0),
    ("问号脸", 268),
    ("发呆", 3),
    ("小纠结", 176),
    ("emm", 270),
    ("面无表情", 284),
    ("摸鱼", 285),
    ("菜狗", 317),
    ("喵喵", 307),
    ("汪汪", 277),
    ("赞", 76),
    ("比心", 319),
    ("爱心", 66),
    ("送花", 205),
    ("抱抱", 222),
    ("加油", 315),
    ("打call", 311),
    ("打招呼", 341),
    ("敬礼", 282),
    ("OK", 124),
    ("敲打", 38),
    ("期待", 294),
)

# 官方 QQ 系统表情全表（ID -> 标准名称），兼顾收消息转可读标签与发消息解析。
OFFICIAL_QQ_FACE_ID_TO_NAME: dict[int, str] = {
    0: "惊讶", 1: "撇嘴", 2: "色", 3: "发呆", 4: "得意", 5: "流泪",
    6: "害羞", 7: "闭嘴", 8: "睡", 9: "大哭", 10: "尴尬", 11: "发怒",
    12: "调皮", 13: "呲牙", 14: "微笑", 15: "难过", 16: "酷", 18: "抓狂",
    19: "吐", 20: "偷笑", 21: "可爱", 22: "白眼", 23: "傲慢", 24: "饥饿",
    25: "困", 26: "惊恐", 27: "流汗", 28: "憨笑", 29: "悠闲", 30: "奋斗",
    31: "咒骂", 32: "疑问", 33: "嘘", 34: "晕", 35: "折磨", 36: "衰",
    37: "骷髅", 38: "敲打", 39: "再见", 41: "发抖", 42: "爱情", 43: "跳跳",
    46: "猪头", 49: "拥抱", 53: "蛋糕", 54: "闪电", 55: "炸弹", 56: "刀",
    57: "足球", 59: "便便", 60: "咖啡", 61: "饭", 63: "玫瑰", 64: "凋谢",
    66: "爱心", 67: "心碎", 69: "礼物", 74: "太阳", 75: "月亮", 76: "赞",
    77: "踩", 78: "握手", 79: "胜利", 85: "飞吻", 86: "怄火", 89: "西瓜",
    96: "冷汗", 97: "擦汗", 98: "抠鼻", 99: "鼓掌", 100: "糗大了", 101: "坏笑",
    102: "左哼哼", 103: "右哼哼", 104: "哈欠", 105: "鄙视", 106: "委屈",
    107: "快哭了", 108: "阴险", 109: "左亲亲", 110: "吓", 111: "可怜",
    112: "菜刀", 113: "啤酒", 114: "篮球", 115: "乒乓", 116: "示爱",
    117: "瓢虫", 118: "抱拳", 119: "勾引", 120: "拳头", 121: "差劲",
    122: "爱你", 123: "NO", 124: "OK", 125: "转圈", 126: "磕头", 127: "回头",
    128: "跳绳", 129: "挥手", 130: "激动", 131: "街舞", 132: "献吻",
    133: "左太极", 134: "右太极", 136: "双喜", 137: "鞭炮", 138: "灯笼",
    140: "K歌", 144: "喝彩", 145: "祈祷", 146: "爆筋", 147: "棒棒糖",
    148: "喝奶", 151: "飞机", 158: "钞票", 168: "药", 169: "手枪", 171: "茶",
    172: "眨眼睛", 173: "泪奔", 174: "无奈", 175: "卖萌", 176: "小纠结",
    177: "喷血", 178: "斜眼笑", 179: "doge", 180: "惊喜", 181: "骚扰",
    182: "笑哭", 183: "我最美", 184: "河蟹", 185: "羊驼", 187: "幽灵",
    188: "蛋", 190: "菊花", 192: "红包", 193: "大笑", 194: "不开心",
    197: "冷漠", 198: "呃", 199: "好棒", 200: "拜托", 201: "点赞",
    202: "无聊", 203: "托脸", 204: "吃", 205: "送花", 206: "害怕",
    207: "花痴", 208: "小样儿", 210: "飙泪", 211: "我不看", 212: "托腮",
    214: "啵啵", 215: "糊脸", 216: "拍头", 217: "扯一扯", 218: "舔一舔",
    219: "蹭一蹭", 220: "拽炸天", 221: "顶呱呱", 222: "抱抱", 223: "暴击",
    224: "开枪", 225: "撩一撩", 226: "拍桌", 227: "拍手", 228: "恭喜",
    229: "干杯", 230: "嘲讽", 231: "哼", 232: "佛系", 233: "掐一掐",
    234: "惊呆", 235: "颤抖", 236: "啃头", 237: "偷看", 238: "扇脸",
    239: "原谅", 240: "喷脸", 241: "生日快乐", 242: "头撞击", 243: "甩头",
    244: "扔狗", 245: "加油必胜", 246: "加油抱抱", 247: "口罩护体",
    260: "搬砖中", 261: "忙到飞起", 262: "脑阔疼", 263: "沧桑", 264: "捂脸",
    265: "辣眼睛", 266: "哦哟", 267: "头秃", 268: "问号脸", 269: "暗中观察",
    270: "emm", 271: "吃瓜", 272: "呵呵哒", 273: "我酸了", 274: "太南了",
    276: "辣椒酱", 277: "汪汪", 278: "汗", 279: "打脸", 280: "击掌",
    281: "无眼笑", 282: "敬礼", 283: "狂笑", 284: "面无表情", 285: "摸鱼",
    286: "魔鬼笑", 287: "哦", 288: "请", 289: "睁眼", 290: "敲开心",
    291: "震惊", 292: "让我康康", 293: "摸锦鲤", 294: "期待", 295: "拿到红包",
    296: "真好", 297: "拜谢", 298: "元宝", 299: "牛啊", 300: "胖三斤",
    301: "好闪", 302: "左拜年", 303: "右拜年", 304: "红包包", 305: "右亲亲",
    306: "牛气冲天", 307: "喵喵", 308: "求红包", 309: "谢红包", 310: "新年烟花",
    311: "打call", 312: "变形", 313: "嗑到了", 314: "仔细分析", 315: "加油",
    316: "我没事", 317: "菜狗", 318: "崇拜", 319: "比心", 320: "庆祝",
    321: "老色痞", 322: "拒绝", 323: "嫌弃", 324: "吃糖", 325: "惊吓",
    326: "生气", 327: "加一", 328: "错号", 329: "对号", 330: "完成",
    331: "明白", 332: "举牌牌", 333: "烟花", 334: "虎虎生威", 336: "豹富",
    337: "花朵脸", 338: "我想开了", 339: "舔屏", 340: "热化了", 341: "打招呼",
    342: "酸Q", 343: "我方了", 344: "大怨种", 345: "红包多多", 346: "你真棒棒",
    347: "大展宏兔", 348: "福萝卜",
}

# 常用口语同义别名，容错模型习惯写法，避免因别名微差导致表情丢失。
FACE_NAME_ALIASES: dict[str, int] = {
    "狗头": 179,
    "滑稽": 178,
    "摸头": 216,
    "摸摸头": 216,
    "思考": 314,
    "开心": 290,
    "哈哈": 193,
    "大拇指": 76,
    "棒": 199,
    "强": 76,
    "谢谢": 297,
    "感谢": 297,
    "亲亲": 109,
    "哭": 9,
    "哭哭": 173,
    "叹气": 174,
    "破涕为笑": 182,
    "问号": 268,
    "观察": 269,
    "晚安": 75,
    "早安": 74,
    "鼓掌": 99,
    "花": 63,
    "鲜花": 63,
    "心": 66,
    "心心": 66,
    "害羞脸": 6,
    "晕倒": 34,
    "睡觉": 8,
    "拜拜": 39,
    "溜了": 39,
    "怒": 11,
    "好耶": 290,
    "贴贴": 219,
}

# 统一小写索引：同时涵盖全部官方表情名与口语同义别名。
QQ_FACE_NAME_TO_ID: dict[str, int] = {
    name.casefold(): fid for fid, name in OFFICIAL_QQ_FACE_ID_TO_NAME.items()
}
for _alias, _fid in FACE_NAME_ALIASES.items():
    QQ_FACE_NAME_TO_ID.setdefault(_alias.casefold(), _fid)

# 仅匹配专用标记 [QQ表情:表情名]（兼容全角冒号与少量空格），绝不误伤普通中括号内容。
QQ_FACE_TAG_RE = re.compile(r"\[\s*qq表情\s*[:：]\s*([^\]\[\r\n]{1,20}?)\s*\]", re.I)


def describe_qq_face_id(face_id) -> str:
    """把收到的 QQ Face ID 转为人类可读标签，供上下文和巡检理解群友表情。"""
    try:
        fid = int(face_id)
    except (TypeError, ValueError):
        return "[QQ表情]"
    name = OFFICIAL_QQ_FACE_ID_TO_NAME.get(fid)
    return f"[QQ表情:{name}]" if name else f"[QQ表情:{fid}]"


def resolve_qq_face_id(token: str) -> int | None:
    """把表情名（或合法官方数字 ID）解析为 QQ 系统表情 ID。"""
    cleaned = str(token or "").strip().lstrip("/")
    if not cleaned:
        return None
    if cleaned.isdigit():
        fid = int(cleaned)
        return fid if fid in OFFICIAL_QQ_FACE_ID_TO_NAME else None
    return QQ_FACE_NAME_TO_ID.get(cleaned.casefold())


def build_qq_face_prompt(max_faces: int = 2) -> str:
    """生成自然克制的 QQ 原生表情使用指引（静态文本，不破坏提示词缓存）。"""
    cap = max(1, min(5, int(max_faces)))
    names = "、".join(name for name, _ in CURATED_PROMPT_FACES)
    return (
        "\nQQ 原生表情使用习惯：在 QQ 聊天中，聊到开心、吐槽、调侃、安慰或打招呼等应景时刻，"
        "可以偶尔穿插使用 QQ 原生小黄脸表情，格式固定为 [QQ表情:表情名]（例如 [QQ表情:doge]、[QQ表情:捂脸]、[QQ表情:可爱]）。"
        f"请保持自然克制：平时偶尔带 1 个应景即可，单条回复最多使用 {cap} 个，不要每句话都硬塞或连续堆砌；"
        "简短回答、严肃说明或纯信息查询时可以不用。"
        f"推荐可用表情：{names}（也支持其他常见 QQ 表情名，不要自造不存在的名字）。"
    )


def has_qq_face_tag(text: str) -> bool:
    """快速判断文本中是否包含 [QQ表情:...] 标记。"""
    return bool(text and QQ_FACE_TAG_RE.search(text))


def strip_qq_face_tags(text: str) -> str:
    """剥离所有 [QQ表情:...] 标记，用于关闭表情开关或非 QQ 平台时的兜底清理。"""
    if not text:
        return ""
    cleaned = QQ_FACE_TAG_RE.sub("", str(text))
    return re.sub(r"[ \t]{2,}", " ", cleaned).strip()


def parse_qq_face_segments(
    text: str, *, max_faces: int = 2, existing_faces: int = 0
) -> tuple[list, int]:
    """把文本中的 [QQ表情:名称] 转为 Plain 与 QQ 原生 Face 组件列表，超限或未知标签自动清理。

    Returns:
        (segments, added_face_count)
    """
    raw = str(text or "")
    if not raw:
        return [], 0
    cap = max(0, int(max_faces) - max(0, int(existing_faces)))
    segments = []
    added = 0
    cursor = 0

    for match in QQ_FACE_TAG_RE.finditer(raw):
        before = raw[cursor : match.start()]
        if before:
            segments.append(Plain(before))
        cursor = match.end()
        if added < cap:
            fid = resolve_qq_face_id(match.group(1))
            if fid is not None:
                segments.append(Face(id=fid))
                added += 1
        # 未知表情名或超出单条上限的标签直接省略，不把生硬标记发到群里。

    tail = raw[cursor:]
    if tail:
        segments.append(Plain(tail))

    # 合并相邻 Plain，并清理被删标签后留下的多余连续空格。
    merged = []
    for seg in segments:
        if isinstance(seg, Plain):
            val = re.sub(r"[ \t]{2,}", " ", seg.text)
            if not val:
                continue
            if merged and isinstance(merged[-1], Plain):
                merged[-1] = Plain(merged[-1].text + val)
            else:
                merged.append(Plain(val))
        else:
            merged.append(seg)
    return merged, added


def segments_to_onebot_message(segments: list) -> str | list[dict]:
    """把 Plain/Face 组件列表转为 OneBot send_group_msg 可直接发送的文本或消息段数组。"""
    has_non_plain = any(not isinstance(seg, Plain) for seg in segments)
    if not has_non_plain:
        return "".join(seg.text for seg in segments if isinstance(seg, Plain))
    payload = []
    for seg in segments:
        if isinstance(seg, Plain):
            if seg.text:
                payload.append({"type": "text", "data": {"text": seg.text}})
        elif isinstance(seg, Face):
            payload.append({"type": "face", "data": {"id": int(seg.id)}})
    return payload
