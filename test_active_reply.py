"""验证主动回复抽样、模型判断、自定义称呼唤醒、桥接和异常处理。"""

import sys
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from astrbot.api.message_components import Face, Plain, Reply

from .main import (
    JUDGE_DONE_KEY,
    JUDGE_REPLY_KEY,
    ModelReplyTrigger,
    QQGroupFunPlugin,
    _parse_reply_judgment,
)


class FakeEvent:
    """构造不连接真实 QQ 群的事件。"""

    def __init__(self, text="群友说话", *, wake=False, sender="123456789"):
        self.message_str = text
        self.unified_msg_origin = "qq:group:987654321"
        self.is_at_or_wake_command = wake
        self._extras = {}
        self.call_llm = False
        self._sender = sender

    def get_extra(self, key, default=None):
        return self._extras.get(key, default)

    def set_extra(self, key, value):
        self._extras[key] = value

    def should_call_llm(self, value):
        self.call_llm = value

    def get_platform_name(self):
        return "aiocqhttp"

    def get_group_id(self):
        return "987654321"

    def get_sender_id(self):
        return self._sender

    def get_self_id(self):
        return "100000009"

    def get_messages(self):
        return [Plain(self.message_str)] if self.message_str else []


def make_plugin(*, probability=50, enabled=True, provider=None, groups=None, aliases=None):
    """创建不经过 AstrBot 插件启动流程的隔离实例。"""
    plugin = object.__new__(QQGroupFunPlugin)
    plugin.config = {
        "active_reply_enabled": enabled,
        "active_reply_probability": probability,
        "active_reply_provider_id": "judge-provider",
        "active_reply_group_whitelist": groups or [],
        "active_reply_timeout_seconds": 20,
        "dog_voice_enabled": False,
        "group_whitelist": [],
        "bot_aliases": aliases or [],
    }
    plugin._active_reply_bridge = None
    provider = provider or SimpleNamespace(
        text_chat=AsyncMock(return_value=SimpleNamespace(completion_text="回复"))
    )
    plugin.context = SimpleNamespace(
        get_provider_by_id=Mock(return_value=provider),
        get_current_chat_provider_id=AsyncMock(return_value="bound-provider"),
        get_registered_star=Mock(return_value=None),
    )
    return plugin, provider


class ActiveReplyTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_configured_groups_enter_reply_judgment(self):
        config = {
            "active_reply_enabled": True,
            "active_reply_group_whitelist": ["200000001", "200000002", "200000003"],
        }
        ModelReplyTrigger.config = config
        try:
            event = FakeEvent()
            event.get_group_id = lambda: "200000001"
            self.assertTrue(ModelReplyTrigger().filter(event, {}))
            event.get_group_id = lambda: "987654321"
            self.assertFalse(ModelReplyTrigger().filter(event, {}))
        finally:
            ModelReplyTrigger.config = None

    async def test_configured_alias_in_middle_of_message_always_judges(self):
        plugin, provider = make_plugin(probability=0, aliases=["小助手"])
        event = FakeEvent("我觉得小助手可以来接一句", wake=False)
        await plugin.judge_active_reply(event)
        provider.text_chat.assert_awaited_once()
        self.assertTrue(event.get_extra(JUDGE_REPLY_KEY))
        self.assertTrue(event.is_at_or_wake_command)

        # 未配置称呼时，普通消息按 0% 抽样不额外触发判断
        plugin_empty, provider_empty = make_plugin(probability=0, aliases=[])
        event2 = FakeEvent("我觉得小助手可以来接一句", wake=False)
        await plugin_empty.judge_active_reply(event2)
        provider_empty.text_chat.assert_not_awaited()

    async def test_judgment_receives_alias_hint_and_recent_group_context(self):
        plugin, provider = make_plugin(probability=0, aliases=["小助手"])
        plugin._group_chat_context = SimpleNamespace(
            raw_records={
                "qq:group:987654321": [
                    "[群友A]: 这边刚在聊新开的游戏群",
                    "[群友B]: 你要不要也进来看看",
                ]
            }
        )
        # 未直接 @ 但在句中提到称呼时，携带近期上下文交给裁判模型判断。
        event = FakeEvent("小助手给这个群友点个赞", wake=False)

        await plugin.judge_active_reply(event)

        provider.text_chat.assert_awaited_once()
        prompt = provider.text_chat.await_args.kwargs["prompt"]
        self.assertIn("提到了机器人称呼", prompt)
        self.assertIn("这边刚在聊新开的游戏群", prompt)
        self.assertIn("小助手给这个群友点个赞", prompt)
        self.assertTrue(event.is_at_or_wake_command)

    async def test_direct_platform_at_always_passes_through_without_judge_veto(self):
        # 平台明确 @ 机器人且有实质内容时，绝不再交给裁判模型一票否决（彻底杜绝 @ 漏回）。
        plugin, provider = make_plugin(probability=0)
        provider.text_chat.return_value = SimpleNamespace(completion_text="跳过")
        event = FakeEvent("那行情价是如何的？哪些厂商提供GPU租赁", wake=True)

        await plugin.judge_active_reply(event)

        provider.text_chat.assert_not_awaited()
        self.assertFalse(event.call_llm)
        self.assertTrue(event.get_extra(JUDGE_REPLY_KEY))

        # 纯空 @机器人同样直接放行主流程并登记本群最新唤醒时间戳（由 on_llm_request 自动补全上下文与刚发的图/文字）。
        empty_at = FakeEvent("", wake=True)
        await plugin.judge_active_reply(empty_at)
        self.assertFalse(empty_at.call_llm)
        self.assertTrue(empty_at.get_extra(JUDGE_REPLY_KEY))
        self.assertIn("987654321", plugin._last_group_wake_ts)

    async def test_reply_prompt_asks_for_natural_group_chat_not_tool_jargon(self):
        plugin, _ = make_plugin()
        event = FakeEvent("正在聊群里话题")
        request = SimpleNamespace(system_prompt="原有人设")

        await plugin.keep_group_chat_natural(event, request)

        self.assertIn("结合最近群友发言回应正在聊的话题", request.system_prompt)
        self.assertIn("不要主动谈工具", request.system_prompt)
        self.assertIn("不要反复用“我没坏/没问题”自我辩解", request.system_prompt)
        self.assertTrue(request.system_prompt.startswith("原有人设"))

    async def test_probability_zero_skips_model_and_one_hundred_always_judges(self):
        plugin, provider = make_plugin(probability=0)
        event = FakeEvent()
        await plugin.judge_active_reply(event)
        provider.text_chat.assert_not_awaited()
        self.assertFalse(event.get_extra(JUDGE_REPLY_KEY))

        plugin, provider = make_plugin(probability=100)
        event = FakeEvent()
        with patch(
            "astrbot_plugin_qq_group_fun.main.random.random",
            return_value=0.999999,
        ):
            await plugin.judge_active_reply(event)
        provider.text_chat.assert_awaited_once()
        self.assertTrue(event.get_extra(JUDGE_REPLY_KEY))
        self.assertTrue(event.is_at_or_wake_command)

    async def test_alias_hit_judges_even_when_probability_is_zero_and_can_skip(self):
        plugin, provider = make_plugin(probability=0, aliases=["小助手"])
        provider.text_chat.return_value = SimpleNamespace(completion_text="跳过")
        event = FakeEvent("旁人顺口提起小助手而已", wake=False)
        await plugin.judge_active_reply(event)
        provider.text_chat.assert_awaited_once()
        self.assertFalse(event.is_at_or_wake_command)
        self.assertFalse(event.get_extra(JUDGE_REPLY_KEY))

    async def test_judge_call_has_no_history_or_tools_and_runs_only_once(self):
        plugin, provider = make_plugin(probability=100)
        event = FakeEvent("这条消息要判断")
        await plugin.judge_active_reply(event)
        await plugin.judge_active_reply(event)
        provider.text_chat.assert_awaited_once()
        kwargs = provider.text_chat.await_args.kwargs
        self.assertEqual(kwargs["contexts"], [])
        self.assertIsNone(kwargs["func_tool"])
        self.assertEqual(kwargs["request_max_retries"], 1)
        self.assertTrue(event.get_extra(JUDGE_DONE_KEY))

    async def test_model_failure_skips_ordinary_message_but_keeps_wake_fallback(self):
        plugin, provider = make_plugin(probability=100)
        provider.text_chat.side_effect = RuntimeError("upstream unavailable")
        ordinary = FakeEvent()
        await plugin.judge_active_reply(ordinary)
        self.assertFalse(ordinary.get_extra(JUDGE_REPLY_KEY))
        self.assertFalse(ordinary.call_llm)

        wake = FakeEvent("你好", wake=True)
        await plugin.judge_active_reply(wake)
        self.assertFalse(wake.call_llm)

    async def test_bridge_uses_one_default_reply_instead_of_active_reply_duplicate(self):
        plugin, _ = make_plugin(probability=100)
        group_context = SimpleNamespace(
            need_active_reply=AsyncMock(return_value=False)
        )
        original_need_active_reply = group_context.need_active_reply
        core_star = SimpleNamespace(
            group_chat_context=group_context,
            group_context_enabled=Mock(return_value=False),
        )
        plugin.context.get_registered_star.return_value = SimpleNamespace(
            star_cls=core_star
        )

        self.assertTrue(plugin._ensure_active_reply_bridge())
        event = FakeEvent()
        self.assertTrue(core_star.group_context_enabled(event))
        event.set_extra(JUDGE_REPLY_KEY, True)
        self.assertFalse(await group_context.need_active_reply(event))
        original_need_active_reply.assert_not_awaited()

        plugin._active_reply_bridge()
        self.assertFalse(core_star.group_context_enabled(event))
        self.assertFalse(await group_context.need_active_reply(event))

    async def test_followup_window_reply_to_bot_and_bot_reply_visible_when_raw_records_cleared(self):
        """验证热聊粘性窗口、引用机器人消息免抽样，以及 raw_records 清空后裁判仍能看到机器人刚说的话。"""
        plugin, provider = make_plugin(probability=0, aliases=["团子"])
        plugin.config["active_reply_followup_seconds"] = 90
        plugin.config["_ad_patrol_offense_storage_path"] = ":memory:"
        # 模拟 AstrBot 在 on_req_llm 后已将 raw_records 清空。
        plugin._group_chat_context = SimpleNamespace(raw_records={"qq:group:987654321": []})

        admin = plugin._get_group_admin()
        admin._known_names["123456789"] = "小花"
        admin._known_names["222333444"] = "小星"

        # 1. 先记录主模型刚发出的群聊回复（对应对象为小花）。
        bot_reply_ev = FakeEvent("团子是一个人嘛", wake=True, sender="123456789")
        bot_reply_ev.get_result = lambda: SimpleNamespace(
            is_llm_result=lambda: True,
            chain=[Plain("团子才不是一个人呢，这不一堆人在群里吵着嘛。")],
        )
        await plugin.record_bot_group_reply(bot_reply_ev)

        # 2. 小花紧接着不带 @ 追问“原来吵嘛”，即使抽样概率为 0% 也跳过随机丢弃直接进裁判，且裁判看到团子刚说的话。
        followup_ev = FakeEvent("原来吵嘛", wake=False, sender="123456789")
        await plugin.judge_active_reply(followup_ev)
        provider.text_chat.assert_awaited_once()
        prompt = provider.text_chat.await_args.kwargs["prompt"]
        self.assertIn("当前发言者：小花", prompt)
        self.assertIn("热聊延续", prompt)
        self.assertIn("团子才不是一个人呢，这不一堆人在群里吵着嘛。", prompt)
        self.assertIn("原来吵嘛", prompt)
        self.assertTrue(followup_ev.is_at_or_wake_command)

        # 3. 热聊窗口内小花稍后发纯 QQ 表情（无正文）也不被空文本逻辑一刀切丢弃，且回填 message_str 防止主流程静默吞掉。
        provider.text_chat.reset_mock()
        plugin._last_group_wake_ts["987654321"] = (time.monotonic() - 5.0, "123456789")
        face_ev = FakeEvent("", wake=False, sender="123456789")
        face_ev.get_messages = lambda: [Face(id=106)]
        await plugin.judge_active_reply(face_ev)
        provider.text_chat.assert_awaited_once()
        self.assertIn("[QQ表情:委屈]", provider.text_chat.await_args.kwargs["prompt"])
        self.assertTrue(face_ev.is_at_or_wake_command)
        self.assertIn("[QQ表情:委屈]", face_ev.message_str)

        # 3.5 热聊窗口内小花未 @ 且未引用机器人随手发纯图片/梗图 -> 不应自动免抽样（防止随手发图刷屏）。
        from astrbot.api.message_components import Image as _Img
        provider.text_chat.reset_mock()
        plugin._last_group_wake_ts["987654321"] = (time.monotonic() - 5.0, "123456789")
        img_ev = FakeEvent("", wake=False, sender="123456789")
        img_ev.get_messages = lambda: [_Img(file="https://example.invalid/meme.jpg")]
        await plugin.judge_active_reply(img_ev)
        provider.text_chat.assert_not_awaited()
        self.assertFalse(img_ev.is_at_or_wake_command)

        # 4. 无关路人小星发言，抽样概率为 0% 时不会被热聊窗口误触发，绝不滥耗模型。
        provider.text_chat.reset_mock()
        bystander_ev = FakeEvent("今晚吃什么", wake=False, sender="222333444")
        await plugin.judge_active_reply(bystander_ev)
        provider.text_chat.assert_not_awaited()
        self.assertFalse(bystander_ev.is_at_or_wake_command)

        # 5. 群友直接引用机器人消息回“对”，同样免抽样进入裁判。
        provider.text_chat.reset_mock()
        reply_ev = FakeEvent("对", wake=False, sender="222333444")
        reply_ev.get_messages = lambda: [
            Reply(id="9001", sender_id="100000009", sender_nickname="团子", message_str="还在想早上的事吗"),
            Plain("对"),
        ]
        await plugin.judge_active_reply(reply_ev)
        provider.text_chat.assert_awaited_once()
        reply_prompt = provider.text_chat.await_args.kwargs["prompt"]
        self.assertIn("直接引用回复了机器人", reply_prompt)
        self.assertIn("还在想早上的事吗", reply_prompt)

        # 6. 超出热聊窗口或关闭热聊窗口后，恢复严格走抽样概率。
        provider.text_chat.reset_mock()
        admin._last_bot_interaction["987654321"]["ts"] = time.monotonic() - 120.0
        expired_ev = FakeEvent("原来吵嘛", wake=False, sender="123456789")
        await plugin.judge_active_reply(expired_ev)
        provider.text_chat.assert_not_awaited()

    async def test_judge_priority_runs_after_group_context_and_excludes_current_record(self):
        """验证 judge_active_reply 注册优先级低于内建 group_chat_context(maxsize-2)，且上下文不重复包含当前消息。"""
        from astrbot.core.star.star_handler import star_handlers_registry

        judge_priorities = [
            h.extras_configs.get("priority")
            for h in star_handlers_registry
            if str(getattr(h, "handler_name", "")).endswith("judge_active_reply")
            and isinstance(getattr(h, "extras_configs", None), dict)
        ]
        monitor_priorities = [
            h.extras_configs.get("priority")
            for h in star_handlers_registry
            if str(getattr(h, "handler_name", "")).endswith("monitor_group_admin_events")
            and isinstance(getattr(h, "extras_configs", None), dict)
        ]
        self.assertTrue(judge_priorities)
        self.assertTrue(monitor_priorities)
        self.assertEqual(monitor_priorities[-1], sys.maxsize - 1)
        self.assertEqual(judge_priorities[-1], sys.maxsize - 3)
        self.assertLess(judge_priorities[-1], sys.maxsize - 2)

        plugin, _ = make_plugin(probability=100)
        plugin._group_chat_context = SimpleNamespace(
            raw_records={"qq:group:987654321": ["[小花/13:01:00]:  上一句", "[小花/13:02:31]:  当前这一句"]},
            _record_ids={"qq:group:987654321": ["id_prev", "id_curr"]},
        )
        ev = FakeEvent("当前这一句", wake=False, sender="123456789")
        ev.set_extra("_group_context_record_id", "id_curr")
        ctx_text = plugin._recent_group_context(ev)
        self.assertIn("上一句", ctx_text)
        self.assertNotIn("当前这一句", ctx_text)

    async def test_bare_at_restores_recent_text_and_image_context_and_prevents_double_wake(self):
        """验证“先发文字/图片 → 紧跟空 @机器人”完整恢复上下文与原图画面，且并发突发不双重回复。"""
        import asyncio
        from collections import deque
        from astrbot.api.message_components import At, Image as _Img
        from astrbot.core.agent.tool import ToolSet

        plugin, provider = make_plugin(probability=100, aliases=["团子"])
        plugin.config["active_reply_followup_seconds"] = 45
        plugin.config["_ad_patrol_offense_storage_path"] = ":memory:"
        gid = "987654321"
        umo = f"qq:group:{gid}"
        raw_q = deque(["[小花/19:35:46]:  在干嘛"])
        id_q = deque(["rid_1"])
        gcc = SimpleNamespace(
            raw_records={umo: raw_q},
            _record_ids={umo: id_q},
            _get_lock=lambda _u: asyncio.Lock(),
        )
        plugin._group_chat_context = gcc
        admin = plugin._get_group_admin()
        admin.bind_group_chat_context(gcc)

        # 1. 小花先发一条文字“在干嘛”并进入本地时间线
        txt_ev = FakeEvent("在干嘛", wake=False, sender="123456789")
        txt_ev.message_obj = SimpleNamespace(
            message_id="m_txt_1",
            raw_message={
                "post_type": "message",
                "message_type": "group",
                "group_id": int(gid),
                "user_id": 123456789,
                "sender": {"user_id": 123456789, "nickname": "小花", "role": "owner"},
                "message_id": "m_txt_1",
            },
        )
        admin.record_group_message(txt_ev)

        # 2. 小花 1 秒后紧接着发纯空 @机器人（无 _group_context_record_id，模拟 AstrBot 核心跳过）
        bare_at_ev = FakeEvent("", wake=True, sender="123456789")
        bare_at_ev.get_messages = lambda: [At(qq="100000009")]
        bare_at_ev.message_obj = SimpleNamespace(message_id="m_at_2", raw_message={})
        await plugin.judge_active_reply(bare_at_ev)
        self.assertTrue(bare_at_ev.get_extra(JUDGE_REPLY_KEY))

        req = SimpleNamespace(
            prompt="",
            system_prompt="",
            func_tool=ToolSet(tools=[]),
            extra_user_content_parts=[],
            image_urls=[],
        )
        await plugin.prepare_fun_tools(bare_at_ev, req)
        # 验证已从 raw_records 取出并注入 BEGIN CONTEXT，且 prompt 明确指向“在干嘛”而非空串
        self.assertEqual(len(raw_q), 0)
        self.assertEqual(len(id_q), 0)
        joined_extra = "\n".join(getattr(p, "text", "") for p in req.extra_user_content_parts)
        self.assertIn("在干嘛", joined_extra)
        self.assertIn("在干嘛", req.prompt)

        # 3. 验证“发图 → 空 @机器人”也能把 60 秒内最新图片自动附入 request.image_urls
        admin._recent_group_sender_images[(gid, "123456789")] = (
            time.monotonic(),
            "https://example.invalid/chart.jpg",
            "[图片]",
        )
        bare_at_img_ev = FakeEvent("", wake=True, sender="123456789")
        bare_at_img_ev.get_messages = lambda: [At(qq="100000009")]
        bare_at_img_ev.message_obj = SimpleNamespace(message_id="m_at_3", raw_message={})
        req2 = SimpleNamespace(
            prompt="",
            system_prompt="",
            func_tool=ToolSet(tools=[]),
            extra_user_content_parts=[],
            image_urls=[],
        )
        from unittest.mock import patch
        with patch(
            "astrbot_plugin_qq_group_fun.group_admin._resolve_patrol_image_path",
            new=AsyncMock(return_value="data:image/jpeg;base64,AAAA"),
        ):
            await plugin.prepare_fun_tools(bare_at_img_ev, req2)
        self.assertEqual(req2.image_urls, ["data:image/jpeg;base64,AAAA"])

        # 4. 突发防双回：前一条文字正在等裁判时，同一人紧接着 @机器人 -> 旧裁判即使返回“回复”也必须放弃不双回
        plugin._last_group_wake_ts.clear()
        slow_done = asyncio.Event()

        async def _slow_judge(**_kw):
            await slow_done.wait()
            return SimpleNamespace(completion_text="回复")

        provider.text_chat = AsyncMock(side_effect=_slow_judge)
        early_ev = FakeEvent("在干嘛", wake=False, sender="123456789")
        judge_task = asyncio.create_task(plugin.judge_active_reply(early_ev))
        await asyncio.sleep(0.02)
        # 0.02s 后同一人发了 @机器人（direct_wake）
        later_at_ev = FakeEvent("", wake=True, sender="123456789")
        later_at_ev.get_messages = lambda: [At(qq="100000009")]
        await plugin.judge_active_reply(later_at_ev)
        # 放行慢裁判返回“回复”
        slow_done.set()
        await judge_task
        self.assertFalse(early_ev.is_at_or_wake_command)
        self.assertFalse(early_ev.get_extra(JUDGE_REPLY_KEY))

        # 5. 验证“刚发图 → 20秒内接文字提问（绷住了吗）”自动带图，但机器人已回复后不再重复带旧图
        admin._recent_group_sender_images[(gid, "123456789")] = (
            time.monotonic(),
            "https://example.invalid/meme_new.jpg",
            "[图片]",
        )
        followup_txt_ev = FakeEvent("绷住了吗", wake=False, sender="123456789")
        followup_txt_ev.message_obj = SimpleNamespace(message_id="m_txt_9", raw_message={})
        req3 = SimpleNamespace(
            prompt="绷住了吗",
            system_prompt="",
            func_tool=ToolSet(tools=[]),
            extra_user_content_parts=[],
            image_urls=[],
        )
        with patch(
            "astrbot_plugin_qq_group_fun.group_admin._resolve_patrol_image_path",
            new=AsyncMock(return_value="data:image/jpeg;base64,BBBB"),
        ):
            await plugin.prepare_fun_tools(followup_txt_ev, req3)
        self.assertEqual(req3.image_urls, ["data:image/jpeg;base64,BBBB"])

        # 机器人回复之后再发普通文字，不应再重复带旧图；但明确说“看图”仍可回看 60 秒内旧图
        await admin.record_bot_group_activity(
            group_id=gid,
            text="绷着呢",
            event_kind="message",
            target_qq="123456789",
            sync_group_context=False,
            sync_conversation=False,
            update_interaction=True,
        )
        req4 = SimpleNamespace(
            prompt="那行吧",
            system_prompt="",
            func_tool=ToolSet(tools=[]),
            extra_user_content_parts=[],
            image_urls=[],
        )
        with patch(
            "astrbot_plugin_qq_group_fun.group_admin._resolve_patrol_image_path",
            new=AsyncMock(return_value="data:image/jpeg;base64,BBBB"),
        ):
            await plugin.prepare_fun_tools(FakeEvent("那行吧", wake=False, sender="123456789"), req4)
        self.assertEqual(req4.image_urls, [])

        req5 = SimpleNamespace(
            prompt="看图",
            system_prompt="",
            func_tool=ToolSet(tools=[]),
            extra_user_content_parts=[],
            image_urls=[],
        )
        with patch(
            "astrbot_plugin_qq_group_fun.group_admin._resolve_patrol_image_path",
            new=AsyncMock(return_value="data:image/jpeg;base64,BBBB"),
        ):
            await plugin.prepare_fun_tools(FakeEvent("看图", wake=True, sender="123456789"), req5)
        self.assertEqual(req5.image_urls, ["data:image/jpeg;base64,BBBB"])

    async def test_skips_pure_emoji_and_other_directed_messages_and_overrides_empty_mention_waiter(self):
        """验证单发 🤣 不插话、@他人/引用他人不强行插嘴，以及桥接彻底接管内建 handle_empty_mention 杜绝跨群友劫持。"""
        from astrbot.api.message_components import At
        from astrbot.core.star.star_handler import star_handlers_registry

        plugin, provider = make_plugin(probability=100, aliases=["团子"])
        plugin.config["active_reply_followup_seconds"] = 45
        plugin.config["_ad_patrol_offense_storage_path"] = ":memory:"
        admin = plugin._get_group_admin()
        admin._last_bot_interaction["987654321"] = {
            "ts": time.monotonic(),
            "target_qq": "123456789",
            "target_name": "小花",
            "text": "团子刚查了目录",
            "kind": "message",
        }

        # 1. 热聊窗口内单发纯 Unicode 笑哭 emoji -> 直接跳过不调裁判
        emoji_ev = FakeEvent("🤣", wake=False, sender="123456789")
        await plugin.judge_active_reply(emoji_ev)
        provider.text_chat.assert_not_awaited()
        self.assertFalse(emoji_ev.is_at_or_wake_command)

        # 2. 群友引用别人并 @ 别人问“何价格” -> 属于他人之间的定向对话，直接跳过不插嘴
        other_ev = FakeEvent("何价格", wake=False, sender="123456789")
        other_ev.get_messages = lambda: [
            Reply(id="8801", sender_id="222333444", sender_nickname="群主", message_str="有没有吃grok5的"),
            At(qq="222333444"),
            Plain("何价格"),
        ]
        await plugin.judge_active_reply(other_ev)
        provider.text_chat.assert_not_awaited()
        self.assertFalse(other_ev.is_at_or_wake_command)

        # 3. 桥接接管 AstrBot 内建 handle_empty_mention：QQ 群空 @ 直接放行主流程并回填 message_str，不触发原 60s waiter
        orig_called = []

        async def _fake_orig_empty_mention(ev):
            orig_called.append(ev)
            yield "should-not-run-for-qq-group"

        fake_meta = SimpleNamespace(
            handler_module_path="astrbot.builtin_stars.astrbot.main",
            handler_name="handle_empty_mention",
            handler=_fake_orig_empty_mention,
        )
        group_context = SimpleNamespace(need_active_reply=AsyncMock(return_value=False))
        core_star = SimpleNamespace(
            group_chat_context=group_context,
            group_context_enabled=Mock(return_value=False),
        )
        plugin.context.get_registered_star.return_value = SimpleNamespace(star_cls=core_star)

        orig_list = list(star_handlers_registry._handlers)
        star_handlers_registry._handlers.append(fake_meta)
        try:
            self.assertTrue(plugin._ensure_active_reply_bridge())
            self.assertIsNot(fake_meta.handler, _fake_orig_empty_mention)

            bare_qq_ev = FakeEvent("", wake=True, sender="123456789")
            bare_qq_ev.get_messages = lambda: [At(qq="100000009")]
            yielded = []
            async for item in fake_meta.handler(bare_qq_ev):
                yielded.append(item)
            self.assertEqual(yielded, [])
            self.assertEqual(orig_called, [])
            self.assertTrue(bare_qq_ev.is_at_or_wake_command)
            self.assertTrue(bool(bare_qq_ev.message_str.strip()))
            self.assertIn("987654321", plugin._last_group_wake_ts)

            # 非 QQ 平台或私聊仍保留原生 handle_empty_mention 行为
            priv_ev = FakeEvent("", wake=True, sender="123456789")
            priv_ev.get_group_id = lambda: ""
            priv_yielded = []
            async for item in fake_meta.handler(priv_ev):
                priv_yielded.append(item)
            self.assertEqual(priv_yielded, ["should-not-run-for-qq-group"])
            self.assertEqual(len(orig_called), 1)
        finally:
            if plugin._active_reply_bridge:
                plugin._active_reply_bridge()
            self.assertIs(fake_meta.handler, _fake_orig_empty_mention)
            star_handlers_registry._handlers[:] = orig_list

    async def test_judge_injects_live_persona_and_supports_wake_silent_ignore_for_regular_members(self):
        """验证主动回复判断模型自动注入当前人设，且开启已读不回后可按人设前置拦截普通群友的纠缠 @（绝不拦截主人且异常故障放行）。"""
        from .main import SILENT_SUPPRESSED_KEY

        plugin, provider = make_plugin(probability=100, aliases=["阳乃"])
        plugin.config["silent_ignore_enabled"] = True
        plugin.config["owner_qq"] = "88888888"
        plugin.config["_ad_patrol_offense_storage_path"] = ":memory:"
        persona_text = (
            "姓名: 测试大姐姐\n性格: 表面笑眯眯，读空气满分。\n"
            + ("背景设定内容。" * 180)
            + "\n如果不爽很烦，可以不回复某些人甚至让他们闭嘴一会。"
        )
        plugin.context.persona_mgr = SimpleNamespace(
            get_default_persona_v3=AsyncMock(return_value={"prompt": persona_text})
        )

        # 1. 普通群友直接 @ 纠缠 -> 判断模型收到当前人设首尾片段，返回“跳过”时前置彻底已读不回
        provider.text_chat = AsyncMock(return_value=SimpleNamespace(completion_text="跳过"))
        stopped = []
        annoy_ev = FakeEvent("四遍呢?再放四遍嘛", wake=True, sender="123456789")
        annoy_ev.stop_event = lambda: stopped.append(True)
        annoy_ev.message_obj = SimpleNamespace(
            message_id="m_annoy_1",
            raw_message={
                "post_type": "message",
                "message_type": "group",
                "group_id": 987654321,
                "user_id": 123456789,
                "sender": {"user_id": 123456789, "nickname": "纠缠群友", "role": "member"},
            },
        )
        await plugin.judge_active_reply(annoy_ev)
        provider.text_chat.assert_awaited_once()
        sys_p = provider.text_chat.await_args.kwargs["system_prompt"]
        user_p = provider.text_chat.await_args.kwargs["prompt"]
        self.assertIn("测试大姐姐", sys_p)
        self.assertIn("可以不回复某些人", sys_p)
        self.assertIn("身份：普通群友", user_p)
        self.assertTrue(annoy_ev.get_extra(SILENT_SUPPRESSED_KEY))
        self.assertFalse(annoy_ev.is_at_or_wake_command)
        self.assertTrue(annoy_ev.call_llm)
        self.assertEqual(stopped, [True])

        # 1.5 验证普通非 @ 消息判断也与身份联动：固定主人发言会在判断提示中标注“身份：固定主人”
        provider.text_chat = AsyncMock(return_value=SimpleNamespace(completion_text="回复"))
        plugin._last_group_wake_ts = {}
        owner_chat_ev = FakeEvent("今天好累啊", wake=False, sender="88888888")
        owner_chat_ev.message_obj = SimpleNamespace(
            message_id="m_owner_chat_1",
            raw_message={
                "post_type": "message",
                "message_type": "group",
                "group_id": 987654321,
                "user_id": 88888888,
                "sender": {"user_id": 88888888, "nickname": "主人", "role": "owner"},
            },
        )
        await plugin.judge_active_reply(owner_chat_ev)
        provider.text_chat.assert_awaited_once()
        self.assertIn("身份：固定主人", provider.text_chat.await_args.kwargs["prompt"])

        # 2. 固定主人直接 @ -> 绝不进已读不回预判，零延迟直通主流程
        provider.text_chat.reset_mock()
        owner_ev = FakeEvent("在干嘛", wake=True, sender="88888888")
        owner_ev.message_obj = SimpleNamespace(
            message_id="m_owner_1",
            raw_message={
                "post_type": "message",
                "message_type": "group",
                "group_id": 987654321,
                "user_id": 88888888,
                "sender": {"user_id": 88888888, "nickname": "主人", "role": "owner"},
            },
        )
        await plugin.judge_active_reply(owner_ev)
        provider.text_chat.assert_not_awaited()
        self.assertTrue(owner_ev.get_extra(JUDGE_REPLY_KEY))
        self.assertFalse(owner_ev.call_llm)

        # 3. 普通群友正常 @ 但判断模型故障超时 -> 故障放行不误吞正常 @
        provider.text_chat = AsyncMock(side_effect=RuntimeError("timeout"))
        normal_ev = FakeEvent("今天天气真好", wake=True, sender="123456789")
        normal_ev.message_obj = SimpleNamespace(
            message_id="m_norm_1",
            raw_message={
                "post_type": "message",
                "message_type": "group",
                "group_id": 987654321,
                "user_id": 123456789,
                "sender": {"user_id": 123456789, "nickname": "普通群友", "role": "member"},
            },
        )
        await plugin.judge_active_reply(normal_ev)
        self.assertTrue(normal_ev.get_extra(JUDGE_REPLY_KEY))
        self.assertFalse(normal_ev.call_llm)


class JudgmentParserTests(unittest.TestCase):
    def test_only_exact_decisions_are_accepted(self):
        self.assertTrue(_parse_reply_judgment("回复。"))
        self.assertTrue(_parse_reply_judgment("reply"))
        self.assertFalse(_parse_reply_judgment("跳过"))
        self.assertFalse(_parse_reply_judgment("回复，因为他提问了"))
        self.assertFalse(_parse_reply_judgment(""))


if __name__ == "__main__":
    unittest.main()
