"""验证主动回复抽样、模型判断、自定义称呼唤醒、桥接和异常处理。"""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from astrbot.api.message_components import Plain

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


class JudgmentParserTests(unittest.TestCase):
    def test_only_exact_decisions_are_accepted(self):
        self.assertTrue(_parse_reply_judgment("回复。"))
        self.assertTrue(_parse_reply_judgment("reply"))
        self.assertFalse(_parse_reply_judgment("跳过"))
        self.assertFalse(_parse_reply_judgment("回复，因为他提问了"))
        self.assertFalse(_parse_reply_judgment(""))


if __name__ == "__main__":
    unittest.main()
