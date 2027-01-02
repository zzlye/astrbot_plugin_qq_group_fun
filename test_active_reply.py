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

        # 纯空 @ 无文本无媒体时仍不触发空聊天请求。
        empty_at = FakeEvent("", wake=True)
        await plugin.judge_active_reply(empty_at)
        self.assertTrue(empty_at.call_llm)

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

        # 3. 热聊窗口内小花发纯 QQ 表情（无正文）也不被空文本逻辑一刀切丢弃，且回填 message_str 防止主流程静默吞掉。
        provider.text_chat.reset_mock()
        face_ev = FakeEvent("", wake=False, sender="123456789")
        face_ev.get_messages = lambda: [Face(id=106)]
        await plugin.judge_active_reply(face_ev)
        provider.text_chat.assert_awaited_once()
        self.assertIn("[QQ表情:委屈]", provider.text_chat.await_args.kwargs["prompt"])
        self.assertTrue(face_ev.is_at_or_wake_command)
        self.assertIn("[QQ表情:委屈]", face_ev.message_str)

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


class JudgmentParserTests(unittest.TestCase):
    def test_only_exact_decisions_are_accepted(self):
        self.assertTrue(_parse_reply_judgment("回复。"))
        self.assertTrue(_parse_reply_judgment("reply"))
        self.assertFalse(_parse_reply_judgment("跳过"))
        self.assertFalse(_parse_reply_judgment("回复，因为他提问了"))
        self.assertFalse(_parse_reply_judgment(""))


if __name__ == "__main__":
    unittest.main()
