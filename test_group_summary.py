"""验证群聊总结（身份权限、冷却、正则美化、日报长图、独立生图 API 与三模式全链路）。"""

import base64
import os
from pathlib import Path
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from astrbot.api.message_components import Image, Plain
from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot.core.provider.register import llm_tools

from .group_admin import ADMIN_RESULT_KEY, GroupAdminService
from .group_summary import (
    SUMMARY_TOOL,
    _resolve_image_endpoint,
    clean_markdown_noise,
    collect_group_history,
    format_beautified_text_summary,
    generate_summary_image_via_api,
    has_summary_permission,
    parse_summary_payload,
    parse_summary_time_window,
    render_summary_card_image,
)
from .identity import Identity
from .main import QQGroupFunPlugin
from .test_group_admin import ADMIN, BOT, GROUP, MEMBER, OWNER, make_group_event


# 合法的 1x1 最小 PNG 字节，用于隔离测试自填生图 API 解析。
TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def make_plugin(config=None, context=None):
    """创建隔离插件实例，不触发真实网络与群聊操作。"""
    plugin = object.__new__(QQGroupFunPlugin)
    defaults = {
        "owner_qq": OWNER,
        "qq_face_enabled": True,
        "qq_face_max_per_reply": 2,
        "summary_enabled": True,
        "summary_provider_id": "deepseek-summary",
        "summary_permission_mode": "admin",
        "summary_group_whitelist": [],
        "summary_default_count": 50,
        "summary_max_count": 200,
        "summary_cooldown_seconds": 180,
        "summary_output_mode": "card",
        "summary_image_api_url": "",
        "summary_image_api_key": "",
        "summary_image_model": "",
        "summary_image_api_style": "auto",
        "summary_image_size": "1024x1024",
        "active_reply_timeout_seconds": 20,
    }
    defaults.update(config or {})
    plugin.config = defaults
    plugin.context = context
    plugin._like_cooldowns = {}
    plugin._restore_astrna = None
    plugin._active_reply_bridge = None
    plugin._group_chat_context = None
    plugin.group_admin = GroupAdminService(context, plugin.config)
    return plugin


def sample_history_payload():
    """构造多人群聊历史消息样例。"""
    return {
        "messages": [
            {
                "message_id": 1001,
                "time": 1766740000,
                "sender": {"user_id": int(MEMBER), "nickname": "玩家A", "card": "阿明"},
                "message": [{"type": "text", "data": {"text": "今晚谁一起联机打副本呀"}}],
            },
            {
                "message_id": 1002,
                "time": 1766740060,
                "sender": {"user_id": int(ADMIN), "nickname": "管理B", "card": ""},
                "message": [
                    {"type": "text", "data": {"text": "我八点半上线"}},
                    {"type": "face", "data": {"id": 179}},
                ],
            },
            {
                "message_id": 1003,
                "time": 1766740120,
                "sender": {"user_id": int(MEMBER), "nickname": "玩家A", "card": "阿明"},
                "message": [{"type": "text", "data": {"text": "太好了，顺便聊聊新版本更新内容"}}],
            },
            {
                "message_id": 1004,
                "time": 1766740180,
                "sender": {"user_id": int(BOT), "nickname": "机器人", "card": ""},
                "message": [{"type": "text", "data": {"text": "机器人自己的消息应被过滤"}}],
            },
            {
                "message_id": 1005,
                "time": 1766740240,
                "sender": {"user_id": int(OWNER), "nickname": "群主C", "card": ""},
                "message": [{"type": "text", "data": {"text": "新版本今晚十点推送，记得提前更新"}}],
            },
        ]
    }


class GroupSummaryStaticTests(unittest.TestCase):
    def test_summary_tool_registered(self):
        tool = llm_tools.get_func(SUMMARY_TOOL)
        self.assertIsNotNone(tool)
        self.assertEqual(tool.name, SUMMARY_TOOL)

    def test_permission_modes_match_identity(self):
        owner_id = Identity(OWNER, GROUP, True, True, "member", "group")
        admin_id = Identity(ADMIN, GROUP, False, True, "admin", "group")
        member_id = Identity(MEMBER, GROUP, False, True, "member", "group")
        unverified = Identity("", GROUP, False, False, "unknown", "unverified")

        self.assertTrue(has_summary_permission(owner_id, "admin"))
        self.assertTrue(has_summary_permission(admin_id, "admin"))
        self.assertFalse(has_summary_permission(member_id, "admin"))

        self.assertTrue(has_summary_permission(owner_id, "owner_only"))
        self.assertFalse(has_summary_permission(admin_id, "owner_only"))

        # 即使误填其他模式名，也严格禁止普通群成员触发
        self.assertFalse(has_summary_permission(member_id, "all_members"))
        self.assertFalse(has_summary_permission(unverified, "admin"))

    def test_parse_summary_time_window_variants(self):
        # 固定基准时间：2026-12-26 21:00:00 本地时间
        from datetime import datetime
        now_dt = datetime(2026, 12, 26, 21, 0, 0)
        now_ts = now_dt.timestamp()

        s_today, e_today, lbl_today = parse_summary_time_window("今天", now_ts=now_ts)
        self.assertEqual(lbl_today, "今天")
        self.assertEqual(e_today - s_today, 21 * 3600)

        s_2h, e_2h, lbl_2h = parse_summary_time_window("最近2小时", now_ts=now_ts)
        self.assertEqual(lbl_2h, "最近2小时")
        self.assertEqual(e_2h - s_2h, 7200)

        s_30m, e_30m, lbl_30m = parse_summary_time_window("30分钟", now_ts=now_ts)
        self.assertEqual(lbl_30m, "最近30分钟")
        self.assertEqual(e_30m - s_30m, 1800)

        s_half, e_half, _ = parse_summary_time_window("半小时", now_ts=now_ts)
        self.assertEqual(e_half - s_half, 1800)

        s_clk, e_clk, lbl_clk = parse_summary_time_window("18:00-20:00", now_ts=now_ts)
        self.assertIn("18:00~20:00", lbl_clk)
        self.assertEqual(e_clk - s_clk, 7200)

        s_yest, e_yest, lbl_yest = parse_summary_time_window("昨天", now_ts=now_ts)
        self.assertEqual(lbl_yest, "昨天")
        self.assertEqual(e_yest - s_yest, 86400)

        self.assertIsNone(parse_summary_time_window("", now_ts=now_ts))

    def test_markdown_regex_beautify_and_payload_parsing(self):
        noisy = "### **今日总结**\n- **联机约战**：今晚`8点半`开打\n---\n• 记得更新"
        cleaned = clean_markdown_noise(noisy)
        self.assertNotIn("**", cleaned)
        self.assertNotIn("###", cleaned)
        self.assertNotIn("`", cleaned)
        self.assertIn("• 联机约战：今晚8点半开打", cleaned)

        # JSON 模式清洗并格式化
        raw_json = (
            '```json\n{"title": "**今晚开黑日报**", "overview": "大家约了**联机副本**并同步了更新。", '
            '"topics": [{"name": "联机约战", "summary": "阿明与管理B约好八点半开黑。", "participants": ["阿明", "管理B"]}], '
            '"highlights": ["群主提醒十点更新"], "image_prompt": "anime friends gaming"}\n```'
        )
        parsed = parse_summary_payload(raw_json)
        self.assertEqual(parsed["title"], "今晚开黑日报")
        self.assertNotIn("**", parsed["overview"])
        text = format_beautified_text_summary(
            parsed,
            {
                "time_range": "12-26 19:00 ~ 20:00",
                "total_messages": 4,
                "active_users": 3,
                "top_speakers": [("阿明", 2), ("管理B", 1)],
            },
        )
        self.assertIn("【群聊日报｜今晚开黑日报】", text)
        self.assertIn("阿明(2条)", text)
        self.assertIn("1. 联机约战（参与：阿明、管理B）", text)
        self.assertIn("• 群主提醒十点更新", text)

        # 自由文本兜底也不崩溃
        fallback_parsed = parse_summary_payload("### 刚才大家聊了游戏\n1. 联机：晚上开黑")
        self.assertTrue(fallback_parsed["overview"])

    def test_card_image_renders_valid_png_with_cjk(self):
        data = {
            "title": "游戏开黑与更新速览",
            "overview": "今晚群里气氛很热闹，主要约好了副本联机并确认了版本更新时间。",
            "topics": [
                {"name": "副本联机", "summary": "阿明发起组队，管理B确认八点半准时上线。", "participants": ["阿明", "管理B"]},
                {"name": "版本更新", "summary": "群主通知今晚十点推送新版本，提醒提前更新。", "participants": ["群主C"]},
            ],
            "highlights": ["阿明连发两条催开黑，管理B秒回 doge 表情"],
        }
        stats = {
            "time_range": "12-26 19:00 ~ 20:30",
            "total_messages": 42,
            "active_users": 8,
            "top_speakers": [("阿明", 15), ("管理B", 9), ("群主C", 6)],
        }
        png_path = render_summary_card_image(data, stats, group_label="测试群")
        self.assertIsNotNone(png_path)
        try:
            raw = Path(png_path).read_bytes()
            self.assertTrue(raw.startswith(b"\x89PNG\r\n\x1a\n"))
            self.assertGreater(len(raw), 5000)
        finally:
            if png_path and os.path.isfile(png_path):
                os.remove(png_path)

    def test_image_endpoint_resolution(self):
        self.assertEqual(
            _resolve_image_endpoint("https://api.example.com/v1", "auto"),
            ("https://api.example.com/v1/images/generations", "openai_images"),
        )
        self.assertEqual(
            _resolve_image_endpoint("https://api.example.com/v1/chat/completions", "auto"),
            ("https://api.example.com/v1/chat/completions", "openai_chat"),
        )


class GroupSummaryFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_collect_history_filters_bot_and_computes_real_stats(self):
        bot = SimpleNamespace(call_action=AsyncMock(return_value=sample_history_payload()))
        entries, stats = await collect_group_history(bot, GROUP, bot_id=BOT, count=50)
        self.assertEqual(stats["total_messages"], 4)
        self.assertEqual(stats["active_users"], 3)
        self.assertEqual(stats["top_speakers"][0], ("阿明", 2))
        self.assertTrue(any("[QQ表情:doge]" in e["text"] for e in entries))
        self.assertFalse(any(e["sender_qq"] == BOT for e in entries))

    async def test_independent_image_api_supports_images_and_chat_protocols(self):
        # 未配置密钥时安全返回错误，不发网络请求
        path, err = await generate_summary_image_via_api("test", api_url="", api_key="", model="m")
        self.assertIsNone(path)
        self.assertIn("尚未配置", err)

        class FakeResp:
            def __init__(self, payload):
                self.status = 200
                self.headers = {"Content-Type": "application/json"}
                self._payload = payload
            async def json(self, content_type=None):
                return self._payload
            async def __aenter__(self):
                return self
            async def __aexit__(self, *a):
                return False

        class FakeSession:
            def __init__(self, payload):
                self._payload = payload
            def post(self, url, headers=None, json=None):
                return FakeResp(self._payload)
            async def __aenter__(self):
                return self
            async def __aexit__(self, *a):
                return False

        b64_png = base64.b64encode(TINY_PNG).decode("ascii")

        # 1. 标准 OpenAI Images API (b64_json)
        with patch(
            "astrbot_plugin_qq_group_fun.group_summary.aiohttp.ClientSession",
            return_value=FakeSession({"data": [{"b64_json": b64_png}]}),
        ):
            p1, e1 = await generate_summary_image_via_api(
                "cute group scene",
                api_url="https://api.example.com/v1",
                api_key="sk-test",
                model="gpt-image-1",
            )
            self.assertEqual(e1, "")
            self.assertTrue(p1 and Path(p1).read_bytes().startswith(b"\x89PNG"))
            os.remove(p1)

        # 2. Chat Completions 多模态出图 (data:image/png;base64,...)
        chat_payload = {
            "choices": [
                {"message": {"content": f"已生成配图：![img](data:image/png;base64,{b64_png})"}}
            ]
        }
        with patch(
            "astrbot_plugin_qq_group_fun.group_summary.aiohttp.ClientSession",
            return_value=FakeSession(chat_payload),
        ):
            p2, e2 = await generate_summary_image_via_api(
                "cute group scene",
                api_url="https://api.example.com/v1/chat/completions",
                api_key="sk-test",
                model="gemini-image",
            )
            self.assertEqual(e2, "")
            self.assertTrue(p2 and Path(p2).read_bytes().startswith(b"\x89PNG"))
            os.remove(p2)

    async def test_summary_permissions_cooldown_and_three_output_modes(self):
        deepseek_resp = SimpleNamespace(
            completion_text=(
                '{"title": "今晚副本开黑日报", "overview": "大家约好了八点半打本，群主还提醒今晚十点更新。",'
                ' "topics": [{"name": "副本组队", "summary": "阿明喊人，管理B准时参战。", "participants": ["阿明", "管理B"]}],'
                ' "highlights": ["群主提醒记得提前更新"], "image_prompt": "anime friends gaming together"}'
            )
        )
        summary_provider = SimpleNamespace(text_chat=AsyncMock(return_value=deepseek_resp))
        main_provider = SimpleNamespace(
            text_chat=AsyncMock(
                return_value=SimpleNamespace(
                    completion_text="刚把今晚的群聊日报发出来啦，大家别忘了十点更新哦！"
                )
            )
        )
        ctx = SimpleNamespace(
            get_provider_by_id=lambda pid: summary_provider if pid == "deepseek-summary" else None,
            get_using_provider_async=AsyncMock(return_value=main_provider),
            persona_mgr=SimpleNamespace(get_default_persona_v3=AsyncMock(return_value={"prompt": "你是活泼小助手"})),
        )
        bot = SimpleNamespace(call_action=AsyncMock(return_value=sample_history_payload()))

        # 1. 默认 admin 模式下普通成员被拒，0 次调用总结模型
        plugin = make_plugin({"summary_output_mode": "card"}, context=ctx)
        ev_member = make_group_event([Plain("总结下群里聊了啥")], sender=MEMBER, role="member", bot=bot, with_send=True)
        await plugin.summarize_qq_group_chat(ev_member)
        self.assertEqual(ev_member.get_extra(ADMIN_RESULT_KEY), ("summary", "permission_denied"))
        summary_provider.text_chat.assert_not_awaited()

        # 2. 群管理员触发 card 模式：DeepSeek 总结 -> 发日报长图 -> 主模型只收简短摘要并点评 1 句 -> 结束循环
        ev_admin = make_group_event([Plain("总结下刚才聊了啥")], sender=ADMIN, role="admin", bot=bot, with_send=True)
        ev_admin.chain_result = lambda segs: SimpleNamespace(chain=list(segs))
        res = await plugin.summarize_qq_group_chat(ev_admin, count=50)
        self.assertIsNone(res)
        self.assertEqual(ev_admin.get_extra(ADMIN_RESULT_KEY), ("summary", "success"))
        summary_provider.text_chat.assert_awaited_once()
        # 验证主模型收到的只是极短摘要，不包含原始群历史
        main_prompt = main_provider.text_chat.await_args.kwargs["prompt"]
        self.assertIn("今晚副本开黑日报", main_prompt)
        self.assertNotIn("顺便聊聊新版本更新内容", main_prompt)
        # 一共发了 2 次：第 1 次是日报长图，第 2 次是主模型自然点评
        self.assertEqual(ev_admin.send.await_count, 2)
        first_chain = ev_admin.send.await_args_list[0].args[0].chain
        self.assertTrue(any(isinstance(s, Image) for s in first_chain))
        self.assertEqual(ev_admin.get_extra("_qqfun_summary_output")["mode"], "card")

        # 3. 冷却期内管理员再次触发被拦；但固定主人豁免冷却可立即测试 text 模式
        ev_admin2 = make_group_event([Plain("再总结一次")], sender=ADMIN, role="admin", bot=bot, with_send=True)
        await plugin.summarize_qq_group_chat(ev_admin2)
        self.assertEqual(ev_admin2.get_extra(ADMIN_RESULT_KEY), ("summary", "cooldown"))

        plugin.config["summary_output_mode"] = "text"
        ev_owner_text = make_group_event([Plain("文字总结一下")], sender=OWNER, role="owner", bot=bot, with_send=True)
        await plugin.summarize_qq_group_chat(ev_owner_text)
        self.assertEqual(ev_owner_text.get_extra(ADMIN_RESULT_KEY), ("summary", "success"))
        self.assertEqual(ev_owner_text.get_extra("_qqfun_summary_output")["mode"], "text")
        self.assertIn("【群聊日报｜今晚副本开黑日报】", ev_owner_text.send.await_args_list[0].args[0].text)

        # 4. api_image 模式：未填 API 时优雅降级为 card；填好 API 并返回图时发出 Image + 美化文字
        plugin.config["summary_output_mode"] = "api_image"
        ev_owner_fallback = make_group_event([Plain("画图总结")], sender=OWNER, role="owner", bot=bot, with_send=True)
        ev_owner_fallback.chain_result = lambda segs: SimpleNamespace(chain=list(segs))
        await plugin.summarize_qq_group_chat(ev_owner_fallback)
        self.assertEqual(ev_owner_fallback.get_extra("_qqfun_summary_output")["mode"], "card")
        self.assertIn("尚未配置", ev_owner_fallback.get_extra("_qqfun_summary_output")["downgrade"])

        tmp_ai = Path("/tmp/test_fake_ai_img.png")
        tmp_ai.write_bytes(TINY_PNG)
        ev_owner_ai = make_group_event([Plain("画图总结")], sender=OWNER, role="owner", bot=bot, with_send=True)
        ev_owner_ai.chain_result = lambda segs: SimpleNamespace(chain=list(segs))
        with patch(
            "astrbot_plugin_qq_group_fun.group_admin.generate_summary_image_via_api",
            AsyncMock(return_value=(str(tmp_ai), "")),
        ):
            await plugin.summarize_qq_group_chat(ev_owner_ai)
        self.assertEqual(ev_owner_ai.get_extra("_qqfun_summary_output")["mode"], "api_image")
        ai_chain = ev_owner_ai.send.await_args_list[0].args[0].chain
        self.assertTrue(any(isinstance(s, Image) for s in ai_chain))
        self.assertTrue(any(isinstance(s, Plain) and "今晚副本开黑日报" in s.text for s in ai_chain))

        # 5. 关闭开关或不在群白名单时，工具会被 prepare_fun_tools 动态裁剪
        plugin.config["summary_group_whitelist"] = ["999999999"]
        shared = ToolSet(tools=[FunctionTool(name=SUMMARY_TOOL, description="总结", parameters={})])
        req = SimpleNamespace(system_prompt="原人设", func_tool=shared)
        await plugin.prepare_fun_tools(ev_member, req)
        self.assertIsNone(req.func_tool.get_tool(SUMMARY_TOOL))

    async def test_time_window_filtering_and_owner_only_full_member_list(self):
        # 1. 按时间段过滤：只保留窗口内的 3 条消息，过滤掉早于起始时间的消息
        now_ts = int(__import__("time").time())
        timed_history = {
            "messages": [
                {"message_id": 3001, "time": now_ts - 10 * 3600, "sender": {"user_id": int(MEMBER), "nickname": "早班甲"}, "message": [{"type": "text", "data": {"text": "十小时前的旧消息不应入榜"}}]},
                {"message_id": 3002, "time": now_ts - 1800, "sender": {"user_id": int(MEMBER), "nickname": "阿明"}, "message": [{"type": "text", "data": {"text": "半小时前聊了超分"}}]},
                {"message_id": 3003, "time": now_ts - 900, "sender": {"user_id": int(ADMIN), "nickname": "管理B"}, "message": [{"type": "text", "data": {"text": "十五分钟前约打游戏"}}]},
                {"message_id": 3004, "time": now_ts - 300, "sender": {"user_id": int(OWNER), "nickname": "群主"}, "message": [{"type": "text", "data": {"text": "五分钟前通知更新"}}]},
            ]
        }
        members = [
            {"user_id": int(OWNER), "nickname": "群主大大", "card": "本群主人", "role": "owner"},
            {"user_id": int(ADMIN), "nickname": "管理员A", "card": "", "role": "admin"},
        ] + [
            {"user_id": 200010000 + i, "nickname": f"群友_{i}", "card": "", "role": "member"}
            for i in range(1, 26)
        ]

        def fake_action(action, **kw):
            if action == "get_group_msg_history":
                return timed_history
            if action == "get_group_member_list":
                return members
            return {"status": "ok"}

        bot = SimpleNamespace(call_action=AsyncMock(side_effect=fake_action))
        summary_provider = SimpleNamespace(
            text_chat=AsyncMock(
                return_value=SimpleNamespace(
                    completion_text='{"title": "近两小时速览", "overview": "聊了超分、游戏和更新。", "topics": [{"name": "近期话题", "summary": "讨论紧凑。", "participants": ["阿明"]}], "highlights": []}'
                )
            )
        )
        ctx = SimpleNamespace(
            get_provider_by_id=lambda pid: summary_provider,
            get_using_provider_async=AsyncMock(return_value=None),
            persona_mgr=None,
        )
        plugin = make_plugin({"summary_output_mode": "text"}, context=ctx)
        ev_owner = make_group_event([Plain("总结最近2小时聊了啥")], sender=OWNER, role="owner", bot=bot, with_send=True)
        await plugin.summarize_qq_group_chat(ev_owner, time_range="最近2小时")
        self.assertEqual(ev_owner.get_extra(ADMIN_RESULT_KEY), ("summary", "success"))
        sent_to_deepseek = summary_provider.text_chat.await_args.kwargs["prompt"]
        self.assertIn("半小时前聊了超分", sent_to_deepseek)
        self.assertNotIn("十小时前的旧消息不应入榜", sent_to_deepseek)
        self.assertIn("最近2小时", ev_owner.get_extra("_qqfun_summary_output")["stats"]["time_range"])

        # 2. 完整群成员列表：普通成员与普通管理员全部被拒；仅固定主人明确要求时返回完整分页名单
        ev_member_list = make_group_event([Plain("查看全群名单")], sender=MEMBER, role="member", bot=bot)
        res_m = await plugin.query_qq_member(ev_member_list, query="全群名单", full_list=True)
        self.assertIn("权限不足", res_m)
        self.assertNotIn("群友_1", res_m)

        ev_admin_list = make_group_event([Plain("查看全群名单")], sender=ADMIN, role="admin", bot=bot)
        res_a = await plugin.query_qq_member(ev_admin_list, query="全部成员", full_list=True)
        self.assertIn("权限不足", res_a)

        ev_owner_list = make_group_event([Plain("把整个群成员列表查一下")], sender=OWNER, role="owner", bot=bot)
        res_o = await plugin.query_qq_member(ev_owner_list, full_list=True, page=1)
        self.assertIn("共 27 人", res_o)
        self.assertIn("本群主人/群主大大", res_o)
        self.assertIn("群友_25", res_o)
        self.assertIn("不可信普通文本", res_o)

        # 验证支持按 page_size 分页
        res_p1 = await plugin.group_admin.execute_query_member(ev_owner_list, full_list=True, page=1, page_size=20)
        res_p2 = await plugin.group_admin.execute_query_member(ev_owner_list, full_list=True, page=2, page_size=20)
        self.assertIn("第 1/2 页", res_p1)
        self.assertIn("page=2", res_p1)
        self.assertIn("第 2/2 页", res_p2)
        self.assertIn("群友_25", res_p2)

    async def test_napcat_hash_id_multipage_full_day_pagination_and_even_sampling(self):
        """验证兼容 NapCat 哈希短 ID 与 reverseOrder=False 向上翻页，完整覆盖一整天并均匀抽样。"""
        from datetime import datetime
        from .group_summary import build_summary_transcript, collect_group_history

        day_start = int(datetime(2026, 12, 26, 0, 0, 0).timestamp())
        now_ts = int(datetime(2026, 12, 26, 21, 30, 0).timestamp())

        # 构造昨天 40 条 + 今天横跨 00:05 ~ 21:20 的 360 条消息，故意使用非单调哈希短 ID（含负数）
        all_msgs = []
        for idx in range(40):
            ts = day_start - (40 - idx) * 600
            hid = ((idx * 2654435761) & 0xFFFFFFFF) - 0x80000000
            all_msgs.append({
                "message_id": hid,
                "message_seq": hid,
                "real_seq": 1000 + idx,
                "time": ts,
                "sender": {"user_id": 100000055, "nickname": "昨晚群友", "card": ""},
                "message": [{"type": "text", "data": {"text": f"昨晚旧消息_{idx}"}}],
            })
        for idx in range(360):
            # 均匀分布于今天 00:05 ~ 21:20（跨凌晨、中午与晚上）
            ts = day_start + 300 + int(idx * (21.2 * 3600) / 360)
            hid = (((idx + 999) * 2654435761) & 0xFFFFFFFF) - 0x80000000
            uid = 100000001 if idx % 3 == 0 else (100000022 if idx % 3 == 1 else 100000033)
            # 模拟群主在群里使用纯空白昵称
            nick = "   " if uid == 100000001 else f"群友_{uid}"
            all_msgs.append({
                "message_id": hid,
                "message_seq": hid,
                "real_seq": 2000 + idx,
                "time": ts,
                "sender": {"user_id": uid, "nickname": nick, "card": ""},
                "message": [{"type": "text", "data": {"text": f"今天第{idx}条话题讨论内容填充测试"}}],
            })

        id_to_pos = {m["message_id"]: i for i, m in enumerate(all_msgs)}

        async def napcat_history(action, **kw):
            self.assertEqual(action, "get_group_msg_history")
            cnt = int(kw.get("count", 100))
            seq = int(kw.get("message_seq", 0))
            rev = bool(kw.get("reverseOrder", False))
            if seq == 0:
                return {"messages": all_msgs[-cnt:]}
            pos = id_to_pos.get(seq)
            if pos is None:
                raise RuntimeError(f"消息{seq}不存在")
            if not rev:
                # NapCat 真实行为：reverseOrder=False 往更早翻页且包含锚点本身
                start = max(0, pos - cnt + 1)
                return {"messages": all_msgs[start : pos + 1]}
            # reverseOrder=True 往更新翻页
            return {"messages": all_msgs[pos : pos + cnt]}

        bot = SimpleNamespace(call_action=AsyncMock(side_effect=napcat_history))
        entries, stats = await collect_group_history(
            bot,
            GROUP,
            bot_id="999999999",
            count=0,
            start_ts=day_start,
            end_ts=now_ts,
            window_label="今天",
            owner_qq="100000001",
        )
        # 必须完整拉回今天全部 360 条（不被 250 截断，也不漏掉 00 点消息），且排除昨天消息
        self.assertEqual(stats["total_messages"], 360)
        self.assertIn("00:05", stats["time_range"])
        self.assertIn("21:", stats["time_range"])
        self.assertNotIn("昨晚旧消息_0", " ".join(e["text"] for e in entries))
        # 空白昵称保持中立显示为「群友(尾号)」，不附带“群主/主人”等身份标签，也不受跨群缓存污染
        self.assertEqual(stats["top_speakers"][0][0], "群友(0001)")
        self.assertNotIn("群主", [name for name, _ in stats["top_speakers"]])

        # 均匀抽样覆盖全天（00点、中午与21点均保留）
        balanced_text = build_summary_transcript(entries, max_chars=2600, balanced=True)
        self.assertIn("均匀抽样", balanced_text)
        self.assertIn("[00:", balanced_text)
        self.assertIn("[12:", balanced_text)
        self.assertIn("[21:", balanced_text)


if __name__ == "__main__":
    unittest.main()
