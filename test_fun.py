"""验证模型工具注册、点赞对象核对和频率限制。"""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from astrbot.api.message_components import At, Plain, Reply
from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot.core.provider.register import llm_tools

from .group_admin import DELIVERED_REPLY_KEY
from .main import (
    ExplicitLikeTrigger,
    JUDGE_DONE_KEY,
    LIKE_RESULT_KEY,
    LIKE_SUMMARY_KEY,
    LIKE_TOOL,
    ModelReplyTrigger,
    PRE_EXECUTED_LIKE_KEY,
    QQGroupFunPlugin,
    _action_failed,
    _explicit_like_request,
    _remove_unverified_like_claims,
    _resolve_like_target,
)


OWNER = "100000001"
BOT = "100000009"


def make_event(parts, sender="123456789", group="987654321", with_send=False):
    """构造不会连接真实群聊的最小 QQ 事件。"""
    extras = {}
    results = {}
    raw = {
        "post_type": "message",
        "message_type": "group" if group else "private",
        "user_id": int(sender),
        "sender": {"user_id": int(sender), "role": "member"},
        "group_id": int(group) if group else None,
        "message": [],
    }
    ev = SimpleNamespace(
        unified_msg_origin=f"default:GroupMessage:{group or sender}",
        message_obj=SimpleNamespace(raw_message=raw),
        get_messages=lambda: parts,
        get_sender_id=lambda: sender,
        get_group_id=lambda: group,
        get_self_id=lambda: BOT,
        get_platform_name=lambda: "aiocqhttp",
        get_extra=lambda key, default=None: extras.get(key, default),
        set_extra=lambda key, value: extras.__setitem__(key, value),
        plain_result=lambda text: SimpleNamespace(text=text),
        set_result=lambda value: results.__setitem__("result", value),
        get_result=lambda: results.get("result"),
        clear_result=lambda: results.pop("result", None),
    )
    if with_send:
        ev.send = AsyncMock()
    return ev


class FunTests(unittest.TestCase):
    def test_like_is_registered_as_a_model_tool(self):
        tool = llm_tools.get_func(LIKE_TOOL)
        self.assertIsNotNone(tool)
        self.assertEqual(tool.name, LIKE_TOOL)

    def test_target_comes_only_from_current_sender_mention_or_reply(self):
        own = make_event([At(qq=BOT), Plain("小助手给我点赞9个呗")])
        self.assertEqual(_resolve_like_target(own, own.get_messages(), "self"), "123456789")
        self.assertEqual(_resolve_like_target(own, own.get_messages(), "9"), "")
        # 模型不能把没有“给我/给自己”的第三方请求误判成给发言者点赞。
        self.assertEqual(
            _resolve_like_target(
                make_event([Plain("给六花花点两个赞")]),
                [Plain("给六花花点两个赞")],
                "self",
            ),
            "",
        )

        mentioned = make_event([At(qq="234567890"), Plain("给对方点个赞")])
        self.assertEqual(
            _resolve_like_target(mentioned, mentioned.get_messages(), "234567890"),
            "234567890",
        )
        self.assertEqual(
            _resolve_like_target(mentioned, mentioned.get_messages(), "345678901"),
            "",
        )
        self.assertEqual(
            _resolve_like_target(
                make_event([At(qq="all"), Reply(id=1, sender_id="234567890")]),
                [At(qq="all"), Reply(id=1, sender_id="234567890")],
                "234567890",
            ),
            "234567890",
        )
        self.assertFalse(_action_failed({"status": "ok", "retcode": 0}))
        self.assertTrue(_action_failed({"status": "failed", "retcode": 100}))

    def test_explicit_like_request_is_recognized_without_guessing_target(self):
        event = make_event(
            [At(qq="234567890"), Plain("小助手给他点两个赞")],
            sender=OWNER,
        )
        self.assertEqual(_explicit_like_request(event, aliases=("小助手",)), ("234567890", 2))

        self_request = make_event(
            [At(qq=BOT), Plain("给我点3个赞")],
            sender=OWNER,
        )
        self.assertEqual(_explicit_like_request(self_request), ("self", 3))

        ambiguous = make_event([Plain("给那个人点两个赞")])
        self.assertIsNone(_explicit_like_request(ambiguous))
        quoted = make_event(
            [At(qq="234567890"), Plain("有人说：给他点两个赞")],
            sender=OWNER,
        )
        self.assertIsNone(_explicit_like_request(quoted))
        discussion = make_event([Plain("点赞功能怎么坏了")])
        self.assertIsNone(_explicit_like_request(discussion))

    def test_explicit_like_trigger_obeys_group_allowlist_and_feature_switch(self):
        trigger = ExplicitLikeTrigger()
        trigger.config = {"homepage_like_enabled": True, "group_whitelist": []}
        event = make_event(
            [At(qq="234567890"), Plain("给他点两个赞")],
            sender=OWNER,
        )
        self.assertTrue(trigger.filter(event, {}))
        trigger.config = {
            "homepage_like_enabled": True,
            "group_whitelist": ["555555555"],
        }
        self.assertFalse(trigger.filter(event, {}))
        trigger.config = {"homepage_like_enabled": False, "group_whitelist": []}
        self.assertFalse(trigger.filter(event, {}))

    def test_unverified_like_claims_are_removed_but_real_chat_is_kept(self):
        text = (
            "我这轮步数用完啦，给 群友甲 点赞还没来得及弄，想继续的话再喊我一声就行；"
            "群里的事我会看着分寸来的。"
        )
        cleaned, changed = _remove_unverified_like_claims(text)
        self.assertTrue(changed)
        self.assertNotIn("步数用完", cleaned)
        self.assertNotIn("群友甲", cleaned)
        self.assertIn("群里的事我会看着分寸", cleaned)
        self.assertIn("没有实际执行点赞", cleaned)
        self.assertEqual(_remove_unverified_like_claims(cleaned), (cleaned, False))

        discussion = "这轮群聊在讨论主页点赞额度，先看 QQ 的实际显示。"
        self.assertEqual(_remove_unverified_like_claims(discussion), (discussion, False))

    def test_like_claim_is_replaced_with_actual_interface_result(self):
        cleaned, changed = _remove_unverified_like_claims(
            "刚才给群友甲点赞没来得及弄。", "success"
        )
        self.assertTrue(changed)
        self.assertIn("点赞请求已提交", cleaned)
        self.assertNotIn("没来得及", cleaned)

        # 点赞成功后，自然口吻的问候与成功回复必须原样保留。
        natural_ok = "早安呀！已经给你点了两个赞啦，今天也要元气满满哦~"
        self.assertEqual(
            _remove_unverified_like_claims(natural_ok, "success"),
            (natural_ok, False),
        )

        # 点赞失败时，自然解释“没点上”应保留，但虚构“已点上”或“次数用完”必须拦截。
        natural_fail = "早安呀，不过 QQ 这次没收下点赞请求，暂时没点上呢。"
        self.assertEqual(
            _remove_unverified_like_claims(natural_fail, "failed"),
            (natural_fail, False),
        )
        fake_success = "早安呀！已经给你点上两个赞啦。"
        cleaned_fail, changed_fail = _remove_unverified_like_claims(
            fake_success, "failed"
        )
        self.assertTrue(changed_fail)
        self.assertIn("早安呀！", cleaned_fail)
        self.assertIn("没有接收点赞请求", cleaned_fail)

        # 冷却期内，自然提醒“刚才已经点过”应保留。
        natural_cd = "早安！刚才已经给你点过赞啦，等一会儿冷却结束再点吧。"
        self.assertEqual(
            _remove_unverified_like_claims(natural_cd, "cooldown"),
            (natural_cd, False),
        )

        # QQ 明确返回今日已达上限时，允许自然说明已达上限，但仍拦截虚构成功。
        natural_limit = "今天给你的点赞已经到上限啦，明天再来找我点吧～"
        self.assertEqual(
            _remove_unverified_like_claims(natural_limit, "daily_limit"),
            (natural_limit, False),
        )
        fake_ok_on_limit, changed_limit = _remove_unverified_like_claims(
            "已经给你点上两个赞啦。", "daily_limit"
        )
        self.assertTrue(changed_limit)
        self.assertIn("已达到 QQ 上限", fake_ok_on_limit)

        # 对方权限限制时，保留权限提示，拦截编造次数用完。
        natural_priv = "对方好像关了点赞权限，暂时点不了呢。"
        self.assertEqual(
            _remove_unverified_like_claims(natural_priv, "target_privacy"),
            (natural_priv, False),
        )
        fake_quota_on_priv, changed_priv = _remove_unverified_like_claims(
            "今天点赞次数用完啦。", "target_privacy"
        )
        self.assertTrue(changed_priv)
        self.assertIn("对方权限设置", fake_quota_on_priv)


class LikeToolTests(unittest.IsolatedAsyncioTestCase):
    def make_plugin(self, config=None, context=None):
        plugin = object.__new__(QQGroupFunPlugin)
        defaults = {
            "homepage_like_enabled": True,
            "like_times": 1,
            "like_cooldown_seconds": 20,
            "group_whitelist": [],
            "owner_qq": OWNER,
            "bot_aliases": ["小助手"],
        }
        defaults.update(config or {})
        plugin.config = defaults
        plugin.context = context
        plugin._like_cooldowns = {}
        plugin._restore_astrna = None
        return plugin

    async def test_natural_self_request_generates_model_reply_and_prevents_double_send(self):
        main_provider = SimpleNamespace(
            text_chat=AsyncMock(
                return_value=SimpleNamespace(
                    completion_text="早安呀！刚给你点了 9 个赞啦，今天也要元气满满哦～"
                )
            )
        )
        context = SimpleNamespace(
            get_using_provider_async=AsyncMock(return_value=main_provider),
            persona_mgr=SimpleNamespace(
                get_default_persona_v3=AsyncMock(return_value={"prompt": "你是元气满满的小助手"})
            ),
        )
        plugin = self.make_plugin(context=context)
        event = make_event(
            [At(qq=BOT), Plain("小助手早安，给我点赞9个呗")],
            with_send=True,
        )
        event.bot = SimpleNamespace(
            call_action=AsyncMock(return_value={"status": "ok", "retcode": 0})
        )

        result = await plugin.like_qq_homepage(event, target_qq="self", times=9)

        event.bot.call_action.assert_awaited_once_with(
            action="send_like", user_id=123456789, times=9
        )
        # 动作完成后立即用无工具主模型生成自然回复、发送一次、清空残留 result 并返回 None 结束循环。
        self.assertIsNone(result)
        main_provider.text_chat.assert_awaited_once()
        self.assertIsNone(main_provider.text_chat.await_args.kwargs["func_tool"])
        self.assertIn("元气满满的小助手", main_provider.text_chat.await_args.kwargs["system_prompt"])
        self.assertIn("小助手早安，给我点赞9个呗", main_provider.text_chat.await_args.kwargs["prompt"])
        event.send.assert_awaited_once()
        self.assertEqual(
            event.send.await_args.args[0].text,
            "早安呀！刚给你点了 9 个赞啦，今天也要元气满满哦～",
        )
        self.assertIsNone(event.get_result())
        self.assertEqual(event.get_extra(LIKE_RESULT_KEY), "success")
        self.assertEqual(
            event.get_extra(DELIVERED_REPLY_KEY),
            "早安呀！刚给你点了 9 个赞啦，今天也要元气满满哦～",
        )

    async def test_explicit_command_pre_executes_then_hands_off_to_model_reply(self):
        plugin = self.make_plugin({"like_max_times": 20})
        event = make_event(
            [At(qq="234567890"), Plain("小助手给他点两个赞")],
            sender=OWNER,
        )
        flags = {"stopped": False, "call_llm": None}
        event.is_at_or_wake_command = False
        event.should_call_llm = lambda value: flags.__setitem__("call_llm", value)
        event.stop_event = lambda: flags.__setitem__("stopped", True)
        event.send = AsyncMock()
        event.bot = SimpleNamespace(
            call_action=AsyncMock(return_value={"status": "ok", "retcode": 0})
        )

        await plugin.handle_explicit_like(event)

        event.bot.call_action.assert_awaited_once_with(
            action="send_like", user_id=234567890, times=2
        )
        # 明确口令只先执行点赞，不再截断消息发死板模板，而是交给默认模型管线自然回复。
        self.assertFalse(flags["stopped"])
        self.assertFalse(flags["call_llm"])
        self.assertTrue(event.is_at_or_wake_command)
        self.assertTrue(event.get_extra(PRE_EXECUTED_LIKE_KEY))
        self.assertTrue(event.get_extra(JUDGE_DONE_KEY))
        event.send.assert_not_awaited()

        # 进入模型请求时移除点赞工具防重复调用，并把真实执行结果写入系统提示。
        shared = ToolSet(
            tools=[
                FunctionTool(name=LIKE_TOOL, description="测试工具", parameters={})
            ]
        )
        request = SimpleNamespace(system_prompt="原人设", func_tool=shared)
        await plugin.prepare_fun_tools(event, request)
        await plugin.attach_pre_executed_like_result(event, request)
        self.assertIsNone(request.func_tool.get_tool(LIKE_TOOL))
        self.assertIn("<qq_fun_like_execution_result>", request.system_prompt)
        self.assertIn("点赞 2 个", request.system_prompt)

        # 主动回复分类器会跳过明确点赞口令，避免多花一次判断模型调用。
        ModelReplyTrigger.config = {
            "active_reply_enabled": True,
            "active_reply_group_whitelist": [],
            "homepage_like_enabled": True,
            "group_whitelist": [],
            "bot_aliases": ["小助手"],
        }
        try:
            self.assertFalse(ModelReplyTrigger().filter(event, {}))
        finally:
            ModelReplyTrigger.config = None

    async def test_mentions_target_and_stops_on_duplicate_tool_call(self):
        plugin = self.make_plugin({"homepage_like_enabled": True, "like_times": 2})
        event = make_event(
            [At(qq="234567890"), Plain("点赞")], sender=OWNER, with_send=True
        )
        event.bot = SimpleNamespace(
            call_action=AsyncMock(return_value={"status": "ok", "retcode": 0})
        )

        result = await plugin.like_qq_homepage(
            event, target_qq="234567890", times=0
        )
        self.assertIsNone(result)
        self.assertIn("点赞 2 个", event.get_extra(LIKE_SUMMARY_KEY))
        event.send.assert_awaited_once()
        self.assertIn("2 个赞", event.send.await_args.args[0].text)
        event.bot.call_action.assert_awaited_once_with(
            action="send_like", user_id=234567890, times=2
        )

        # 若同一条消息里再次被调用，绝不重复调 QQ 接口也不重复发消息。
        second = await plugin.like_qq_homepage(
            event, target_qq="234567890", times=2
        )
        self.assertIsNone(second)
        event.send.assert_awaited_once()
        event.bot.call_action.assert_awaited_once()

        # 冷却期内，另一条新消息再次请求点赞不应重复打 QQ 接口。
        next_event = make_event(
            [At(qq="234567890"), Plain("点赞")], sender=OWNER
        )
        next_event.bot = event.bot
        cooldown_result = await plugin.like_qq_homepage(
            next_event, target_qq="234567890", times=2
        )
        self.assertIsNone(cooldown_result)
        self.assertIn("冷却时间", next_event.get_extra(LIKE_SUMMARY_KEY))
        self.assertEqual(next_event.get_extra(LIKE_RESULT_KEY), "cooldown")
        self.assertIn("等一会儿", next_event.get_result().text)
        event.bot.call_action.assert_awaited_once()

    async def test_failed_like_is_not_retried_in_the_same_llm_turn(self):
        plugin = self.make_plugin()
        event = make_event([At(qq=BOT), Plain("给我点两个赞")])
        event.bot = SimpleNamespace(
            call_action=AsyncMock(side_effect=RuntimeError("QQ暂时失败"))
        )

        failed = await plugin.like_qq_homepage(event, target_qq="self", times=2)
        self.assertIsNone(failed)
        self.assertIn("未返回明确确认结果", event.get_extra(LIKE_SUMMARY_KEY))
        self.assertIn("没确认点赞结果", event.get_result().text)
        self.assertEqual(event.get_extra(LIKE_RESULT_KEY), "unknown")

        retried = await plugin.like_qq_homepage(event, target_qq="self", times=2)
        self.assertIsNone(retried)
        event.bot.call_action.assert_awaited_once()

    async def test_qq_daily_limit_and_privacy_errors_are_recognized(self):
        class FakeActionFailed(Exception):
            def __init__(self, result):
                super().__init__(str(result))
                self.result = result

        plugin = self.make_plugin()
        limit_event = make_event([At(qq=BOT), Plain("给我点两个赞")])
        limit_event.bot = SimpleNamespace(
            call_action=AsyncMock(
                side_effect=FakeActionFailed(
                    {
                        "status": "failed",
                        "retcode": 1200,
                        "wording": "点赞失败 今日同一好友点赞数已达上限",
                    }
                )
            )
        )
        res_limit = await plugin.like_qq_homepage(
            limit_event, target_qq="self", times=2
        )
        self.assertIsNone(res_limit)
        self.assertIn("已达上限", limit_event.get_extra(LIKE_SUMMARY_KEY))
        self.assertIn("上限", limit_event.get_result().text)
        self.assertEqual(limit_event.get_extra(LIKE_RESULT_KEY), "daily_limit")

        priv_event = make_event(
            [At(qq="234567890"), Plain("给他点两个赞")], sender=OWNER
        )
        priv_event.bot = SimpleNamespace(
            call_action=AsyncMock(
                side_effect=FakeActionFailed(
                    {
                        "status": "failed",
                        "retcode": 1200,
                        "message": "点赞失败 由于对方权限设置，点赞失败",
                    }
                )
            )
        )
        res_priv = await plugin.like_qq_homepage(
            priv_event, target_qq="234567890", times=2
        )
        self.assertIsNone(res_priv)
        self.assertIn("对方权限设置", priv_event.get_extra(LIKE_SUMMARY_KEY))
        self.assertIn("点赞权限", priv_event.get_result().text)
        self.assertEqual(priv_event.get_extra(LIKE_RESULT_KEY), "target_privacy")

    async def test_like_max_times_can_be_configured_up_to_50(self):
        plugin = self.make_plugin({"like_max_times": 50})
        event = make_event([At(qq=BOT), Plain("给我点50个赞")])
        event.bot = SimpleNamespace(
            call_action=AsyncMock(return_value={"status": "ok", "retcode": 0})
        )
        res = await plugin.like_qq_homepage(event, target_qq="self", times=80)
        self.assertIsNone(res)
        self.assertIn("点赞 50 个", event.get_extra(LIKE_SUMMARY_KEY))
        event.bot.call_action.assert_awaited_once_with(
            action="send_like", user_id=123456789, times=50
        )

    async def test_only_owner_can_like_another_member_and_maximum_is_configurable(self):
        plugin = self.make_plugin({
            "homepage_like_enabled": True,
            "group_whitelist": [],
            "owner_qq": OWNER,
            "like_max_times": 20,
            "like_cooldown_seconds": 20,
        })
        owner_event = make_event(
            [At(qq="234567890"), Plain("给他点20个")], sender=OWNER
        )
        owner_event.bot = SimpleNamespace(
            call_action=AsyncMock(return_value={"status": "ok", "retcode": 0})
        )
        result = await plugin.like_qq_homepage(
            owner_event, target_qq="234567890", times=20
        )
        self.assertIsNone(result)
        self.assertIn("点赞 20 个", owner_event.get_extra(LIKE_SUMMARY_KEY))
        owner_event.bot.call_action.assert_awaited_once_with(
            action="send_like", user_id=234567890, times=20
        )

        member_event = make_event([At(qq="234567890"), Plain("给他点一个")])
        member_event.bot = SimpleNamespace(call_action=AsyncMock())
        denied = await plugin.like_qq_homepage(
            member_event, target_qq="234567890", times=1
        )
        self.assertIsNone(denied)
        self.assertIn("无权给其他群友点赞", member_event.get_extra(LIKE_SUMMARY_KEY))
        self.assertEqual(member_event.get_extra(LIKE_RESULT_KEY), "permission_denied")
        member_event.bot.call_action.assert_not_awaited()

    async def test_like_count_is_clamped_to_configured_maximum(self):
        plugin = self.make_plugin({
            "homepage_like_enabled": True,
            "group_whitelist": [],
            "owner_qq": OWNER,
            "like_max_times": 7,
            "like_cooldown_seconds": 20,
        })
        event = make_event(
            [At(qq="234567890"), Plain("给他点多一点")], sender=OWNER
        )
        event.bot = SimpleNamespace(
            call_action=AsyncMock(return_value={"status": "ok", "retcode": 0})
        )
        result = await plugin.like_qq_homepage(event, target_qq="234567890", times=99)
        self.assertIsNone(result)
        self.assertIn("点赞 7 个", event.get_extra(LIKE_SUMMARY_KEY))
        event.bot.call_action.assert_awaited_once_with(
            action="send_like", user_id=234567890, times=7
        )

    async def test_wrong_target_disabled_feature_and_group_are_rejected(self):
        event = make_event([At(qq="234567890")])
        event.bot = SimpleNamespace(call_action=AsyncMock())
        plugin = self.make_plugin()
        result = await plugin.like_qq_homepage(event, target_qq="345678901", times=1)
        self.assertIsNone(result)
        self.assertIn("识别出唯一明确的点赞对象", event.get_extra(LIKE_SUMMARY_KEY))
        self.assertEqual(event.get_extra(LIKE_RESULT_KEY), "invalid_target")
        event.bot.call_action.assert_not_awaited()

        disabled = self.make_plugin({"homepage_like_enabled": False})
        disabled_event = make_event([At(qq="234567890")])
        result = await disabled.like_qq_homepage(
            disabled_event, target_qq="234567890", times=1
        )
        self.assertIsNone(result)
        self.assertIn("关闭", disabled_event.get_extra(LIKE_SUMMARY_KEY))
        self.assertEqual(disabled_event.get_extra(LIKE_RESULT_KEY), "disabled")

        denied = self.make_plugin(
            {"homepage_like_enabled": True, "group_whitelist": ["555555555"]}
        )
        denied_event = make_event([At(qq="234567890")])
        result = await denied.like_qq_homepage(
            denied_event, target_qq="234567890", times=1
        )
        self.assertIsNone(result)
        self.assertIn("没有开放", denied_event.get_extra(LIKE_SUMMARY_KEY))
        self.assertEqual(denied_event.get_extra(LIKE_RESULT_KEY), "group_denied")

    async def test_owner_can_like_by_nickname_without_at_and_ambiguous_name_is_rejected(self):
        members = [
            {"user_id": 234567890, "nickname": "六花花", "card": "可爱六花花"},
            {"user_id": 234567891, "nickname": "小明一号", "card": ""},
            {"user_id": 234567892, "nickname": "小明二号", "card": ""},
        ]
        bot = SimpleNamespace(
            call_action=AsyncMock(
                side_effect=lambda action, **kw: (
                    members
                    if action == "get_group_member_list"
                    else {"status": "ok", "retcode": 0}
                )
            )
        )
        plugin = self.make_plugin({"like_max_times": 20})

        # 主人不 @ 直接说群友昵称，自动查群成员列表唯一命中并点赞
        owner_ev = make_event([Plain("小助手给六花花点两个赞")], sender=OWNER)
        owner_ev.bot = bot
        res = await plugin.like_qq_homepage(
            owner_ev, target_qq="六花花", times=2
        )
        self.assertIsNone(res)
        self.assertEqual(owner_ev.get_extra(LIKE_RESULT_KEY), "success")
        self.assertIn("可爱六花花", owner_ev.get_extra(LIKE_SUMMARY_KEY))
        bot.call_action.assert_any_await(
            action="send_like", user_id=234567890, times=2
        )

        # 普通群友即使说出对方昵称，依然被权限拦截，不会点给别人
        bot.call_action.reset_mock()
        member_ev = make_event([Plain("小助手给六花花点两个赞")], sender="123456789")
        member_ev.bot = bot
        await plugin.like_qq_homepage(member_ev, target_name="六花花", times=2)
        self.assertEqual(member_ev.get_extra(LIKE_RESULT_KEY), "permission_denied")
        send_like_calls = [
            c for c in bot.call_action.await_args_list if c.kwargs.get("action") == "send_like"
        ]
        self.assertEqual(len(send_like_calls), 0)

        # 重名/相近昵称绝不乱猜，返回 ambiguous_target 并列出候选名
        plugin._like_cooldowns.clear()
        amb_ev = make_event([Plain("小助手给小明点两个赞")], sender=OWNER)
        amb_ev.bot = bot
        await plugin.like_qq_homepage(amb_ev, target_name="小明", times=2)
        self.assertEqual(amb_ev.get_extra(LIKE_RESULT_KEY), "ambiguous_target")
        self.assertIn("小明一号", amb_ev.get_result().text)
        self.assertIn("小明二号", amb_ev.get_result().text)

    async def test_model_tool_is_removed_when_not_available(self):
        plugin = self.make_plugin(
            {"homepage_like_enabled": True, "group_whitelist": ["555555555"]}
        )
        shared = ToolSet(
            tools=[
                FunctionTool(name=LIKE_TOOL, description="测试工具", parameters={})
            ]
        )
        event = make_event([Plain("普通聊天")])
        request = SimpleNamespace(system_prompt="原人设", func_tool=shared)

        await plugin.prepare_fun_tools(event, request)

        self.assertIsNot(request.func_tool, shared)
        self.assertIsNone(request.func_tool.get_tool(LIKE_TOOL))
        self.assertIsNotNone(shared.get_tool(LIKE_TOOL))
        self.assertEqual(request.system_prompt, "原人设")


if __name__ == "__main__":
    unittest.main()
