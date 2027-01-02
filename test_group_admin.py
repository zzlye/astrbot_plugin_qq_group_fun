"""验证身份联动群管理（禁言/撤回/踢人/改群昵称）、入群审核、退群通知与智能广告巡检。"""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from astrbot.api.message_components import At, Face, Image, Plain, Reply
from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot.core.provider.register import llm_tools

from .group_admin import (
    ADMIN_RESULT_KEY,
    ADMIN_TOOLS,
    BAN_TOOL,
    DELIVERED_REPLY_KEY,
    KICK_TOOL,
    QUERY_MEMBER_TOOL,
    RECALL_TOOL,
    GroupAdminService,
    detect_external_urls,
    detect_instant_trigger_hits,
    evaluate_join_request,
    parse_ad_patrol_json,
)
from .main import ModelReplyTrigger, QQGroupFunPlugin


OWNER = "100000001"
ADMIN = "100000011"
MEMBER = "100000022"
TARGET = "100000033"
BOT = "100000009"
GROUP = "200000001"


def make_group_event(
    parts,
    *,
    sender=MEMBER,
    role="member",
    group=GROUP,
    msg_id="50001",
    post_type="message",
    raw_extra=None,
    bot=None,
    with_send=False,
):
    """构造隔离的 QQ 群消息/通知/请求事件，不触及真实群聊。"""
    extras = {}
    results = {}
    raw = {
        "post_type": post_type,
        "message_type": "group",
        "user_id": int(sender),
        "group_id": int(group),
        "message_id": int(msg_id) if str(msg_id).isdigit() else msg_id,
        "sender": {
            "user_id": int(sender),
            "role": role,
            "nickname": f"昵称_{sender}",
        },
        "message": [],
    }
    if raw_extra:
        raw.update(raw_extra)
    msg_parts = list(parts)
    ev = SimpleNamespace(
        unified_msg_origin=f"default:GroupMessage:{group}",
        message_obj=SimpleNamespace(raw_message=raw, message_id=msg_id, message=msg_parts),
        get_messages=lambda: msg_parts,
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
        bot=bot,
    )
    if with_send:
        ev.send = AsyncMock()
    return ev


def make_plugin(config=None, context=None):
    """创建不依赖外部网络的隔离插件实例。"""
    plugin = object.__new__(QQGroupFunPlugin)
    defaults = {
        "owner_qq": OWNER,
        "group_admin_enabled": True,
        "group_admin_whitelist": [GROUP],
        "ban_default_minutes": 10,
        "ban_max_minutes": 1440,
        "leave_notify_enabled": True,
        "join_review_enabled": True,
        "join_min_level": 5,
        "join_accept_words": ["口令通过"],
        "join_reject_words": ["广告黑词"],
        "join_block_qqs": ["999999999"],
        "join_no_match_reject": False,
        "join_notify_group": True,
        "ad_patrol_enabled": True,
        "ad_patrol_interval": 5,
        "ad_patrol_provider_id": "judge-model",
        "ad_patrol_max_ban_minutes": 1440,
        "ad_patrol_group_whitelist": [GROUP],
        "ad_patrol_exempt_qqs": ["888888888"],
        "ad_patrol_instant_trigger_keywords": [],
        "_ad_patrol_offense_storage_path": ":memory:",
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


class GroupAdminStaticTests(unittest.TestCase):
    def test_admin_tools_are_registered_on_astrbot(self):
        for name in (*ADMIN_TOOLS, QUERY_MEMBER_TOOL):
            tool = llm_tools.get_func(name)
            self.assertIsNotNone(tool, name)
            self.assertEqual(tool.name, name)

    def test_join_review_rules_priority(self):
        cfg = {
            "join_block_qqs": ["999999999"],
            "join_min_level": 5,
            "join_reject_words": ["代刷"],
            "join_accept_words": ["示例暗号"],
            "join_no_match_reject": False,
        }
        # 黑名单优先拒绝
        self.assertEqual(
            evaluate_join_request(cfg, "999999999", "答案：示例暗号", 50)[0], False
        )
        # 等级不足拒绝；隐藏等级（None）不因等级误拒
        self.assertEqual(
            evaluate_join_request(cfg, "123456", "答案：示例暗号", 2)[0], False
        )
        self.assertEqual(
            evaluate_join_request(cfg, "123456", "问题：暗号\n答案：示例暗号", None)[0],
            True,
        )
        # 黑词优先于白词
        self.assertEqual(
            evaluate_join_request(cfg, "123456", "答案：示例暗号 代刷", 20)[0], False
        )
        # 未命中白词默认转人工
        self.assertIsNone(
            evaluate_join_request(cfg, "123456", "答案：随便写点", 20)[0]
        )
        # 开启未命中白词自动驳回后拒绝
        cfg["join_no_match_reject"] = True
        self.assertEqual(
            evaluate_join_request(cfg, "123456", "答案：随便写点", 20)[0], False
        )

    def test_parse_ad_patrol_json_supports_fenced_and_plain(self):
        fenced = '```json\n{"action_needed": true, "targets": [{"msg_index": 2, "recall": true, "ban_minutes": 10}]}\n```'
        parsed = parse_ad_patrol_json(fenced)
        self.assertTrue(parsed["action_needed"])
        self.assertEqual(parsed["targets"][0]["msg_index"], 2)
        self.assertIsNone(parse_ad_patrol_json("不是JSON"))

    def test_detect_instant_trigger_keywords_and_regex(self):
        rules = ["点com", "点cn", "点ai", "re:加\\s*[微vV]", "re:[无效正则"]
        self.assertEqual(detect_instant_trigger_hits("今天一起打游戏吗", rules), [])
        self.assertEqual(detect_instant_trigger_hits("好玩的网站去 abc 点 COM", rules), ["点com"])
        self.assertEqual(detect_instant_trigger_hits("便宜中转用 xxx点ai 哈哈", rules), ["点ai"])
        self.assertEqual(detect_instant_trigger_hits("上官网 demo 点 cn 看看", rules), ["点cn"])
        self.assertEqual(
            detect_instant_trigger_hits("私聊 加 V 领免费额度", rules),
            ["re:加\\s*[微vV]"],
        )

    def test_active_reply_trigger_ignores_notice_and_request(self):
        ModelReplyTrigger.config = {
            "active_reply_enabled": True,
            "active_reply_group_whitelist": [],
        }
        try:
            notice_ev = make_group_event([], post_type="notice")
            req_ev = make_group_event([], post_type="request")
            msg_ev = make_group_event([Plain("正常聊天")], post_type="message")
            self.assertFalse(ModelReplyTrigger().filter(notice_ev, {}))
            self.assertFalse(ModelReplyTrigger().filter(req_ev, {}))
            self.assertTrue(ModelReplyTrigger().filter(msg_ev, {}))
        finally:
            ModelReplyTrigger.config = None


class GroupAdminActionTests(unittest.IsolatedAsyncioTestCase):
    async def test_tiered_permissions_and_natural_model_return(self):
        bot = SimpleNamespace(
            call_action=AsyncMock(
                side_effect=lambda action, **kw: (
                    {"user_id": int(TARGET), "group_id": int(GROUP), "role": "member", "nickname": "小广告"}
                    if action == "get_group_member_info"
                    else {"status": "ok", "retcode": 0}
                )
            )
        )
        main_provider = SimpleNamespace(
            text_chat=AsyncMock(
                return_value=SimpleNamespace(
                    completion_text="好的管理大大，已经把小广告禁言10分钟冷静一下啦！"
                )
            )
        )
        context = SimpleNamespace(
            get_using_provider_async=AsyncMock(return_value=main_provider),
            persona_mgr=SimpleNamespace(
                get_default_persona_v3=AsyncMock(return_value={"prompt": "你是可爱的小助手"})
            ),
        )
        plugin_offline = make_plugin()
        plugin_live = make_plugin(context=context)

        # 普通成员尝试禁言、撤回、踢人全部被强制拦截，绝不调用管理接口
        member_ban = make_group_event([At(qq=TARGET), Plain("禁言他")], sender=MEMBER, role="member", bot=bot)
        res = await plugin_offline.ban_qq_member(member_ban, target_qq=TARGET, duration_seconds=600)
        self.assertIsInstance(res, str)
        self.assertEqual(member_ban.get_extra(ADMIN_RESULT_KEY), ("ban", "permission_denied"))
        self.assertIn("无权要求禁言", res)
        bot.call_action.assert_not_awaited()

        member_kick = make_group_event([At(qq=TARGET), Plain("踢了他")], sender=MEMBER, role="member", bot=bot)
        res = await plugin_offline.kick_qq_member(member_kick, target_qq=TARGET)
        self.assertIsInstance(res, str)
        self.assertEqual(member_kick.get_extra(ADMIN_RESULT_KEY), ("kick", "permission_denied"))
        self.assertIn("仅固定主人", res)
        bot.call_action.assert_not_awaited()

        # 群管理员可以禁言，但不能踢人（分层权限）
        admin_kick = make_group_event([At(qq=TARGET), Plain("踢了他")], sender=ADMIN, role="admin", bot=bot)
        res = await plugin_offline.kick_qq_member(admin_kick, target_qq=TARGET)
        self.assertIsInstance(res, str)
        self.assertEqual(admin_kick.get_extra(ADMIN_RESULT_KEY), ("kick", "permission_denied"))
        bot.call_action.assert_not_awaited()

        # 禁言成功后直接返回事实文本给主模型继续多操作或统一自然回复（不再返回 None 截断工具循环）
        admin_ban = make_group_event(
            [At(qq=TARGET), Plain("禁言10分钟")],
            sender=ADMIN,
            role="admin",
            bot=bot,
            with_send=True,
        )
        res = await plugin_live.ban_qq_member(admin_ban, target_qq=TARGET, duration_seconds=600)
        self.assertIsInstance(res, str)
        self.assertEqual(admin_ban.get_extra(ADMIN_RESULT_KEY), ("ban", "success"))
        self.assertIn("禁言 10分钟", res)
        ban_calls = [c for c in bot.call_action.await_args_list if c.kwargs.get("action") == "set_group_ban"]
        self.assertEqual(len(ban_calls), 1)
        self.assertEqual(ban_calls[0].kwargs["duration"], 600)

        # 同轮对同一目标重复调禁言工具直接拦截，不再调 QQ 接口
        repeat = await plugin_live.ban_qq_member(admin_ban, target_qq=TARGET, duration_seconds=600)
        self.assertIn("切勿重复调用", repeat)
        ban_calls_after = [c for c in bot.call_action.await_args_list if c.kwargs.get("action") == "set_group_ban"]
        self.assertEqual(len(ban_calls_after), 1)

        # 固定主人踢人成功并返回事实结果；同轮对同一目标再调直接拦截（杜绝重复踢人）
        owner_kick = make_group_event([At(qq=TARGET), Plain("踢出去")], sender=OWNER, role="member", bot=bot)
        res = await plugin_offline.kick_qq_member(owner_kick, target_qq=TARGET)
        self.assertIsInstance(res, str)
        self.assertEqual(owner_kick.get_extra(ADMIN_RESULT_KEY), ("kick", "success"))
        self.assertIn("移出本群", res)
        repeat_kick = await plugin_offline.kick_qq_member(owner_kick, target_qq=TARGET)
        self.assertIn("切勿重复调用", repeat_kick)
        kick_calls = [c for c in bot.call_action.await_args_list if c.kwargs.get("action") == "set_group_kick"]
        self.assertEqual(len(kick_calls), 1)

    async def test_protected_targets_cannot_be_banned_or_kicked(self):
        bot = SimpleNamespace(
            call_action=AsyncMock(
                side_effect=lambda action, **kw: (
                    {"user_id": int(ADMIN), "group_id": int(GROUP), "role": "admin", "nickname": "管理A"}
                    if action == "get_group_member_info"
                    else {"status": "ok"}
                )
            )
        )
        plugin = make_plugin()
        ev = make_group_event([At(qq=ADMIN), Plain("禁言他")], sender=OWNER, role="member", bot=bot)
        res = await plugin.ban_qq_member(ev, target_qq=ADMIN, duration_seconds=600)
        self.assertIsInstance(res, str)
        self.assertEqual(ev.get_extra(ADMIN_RESULT_KEY), ("ban", "protected"))
        self.assertIn("不能对群管理员执行", res)
        ban_calls = [c for c in bot.call_action.await_args_list if c.kwargs.get("action") == "set_group_ban"]
        self.assertEqual(len(ban_calls), 0)

    async def test_recall_reply_message_and_member_history(self):
        bot = SimpleNamespace(
            call_action=AsyncMock(
                side_effect=lambda action, **kw: (
                    {
                        "messages": [
                            {"message_id": 9001, "sender": {"user_id": int(TARGET)}},
                            {"message_id": 9002, "sender": {"user_id": int(MEMBER)}},
                            {"message_id": 9003, "sender": {"user_id": int(TARGET)}},
                        ]
                    }
                    if action == "get_group_msg_history"
                    else {"status": "ok"}
                )
            )
        )
        plugin = make_plugin()

        # 引用单条撤回
        ev_reply = make_group_event(
            [Reply(id=8801, sender_id=TARGET), Plain("撤回这条")],
            sender=ADMIN,
            role="admin",
            bot=bot,
        )
        res = await plugin.recall_qq_message(ev_reply, count=1)
        self.assertIsInstance(res, str)
        self.assertEqual(ev_reply.get_extra(ADMIN_RESULT_KEY), ("recall", "success"))
        self.assertIn("已成功撤回这条被引用的消息", res)
        bot.call_action.assert_any_await(action="delete_msg", message_id=8801)

        # 按成员撤回最近 2 条
        ev_batch = make_group_event(
            [At(qq=TARGET), Plain("撤回他最近2条")],
            sender=OWNER,
            role="member",
            bot=bot,
        )
        res2 = await plugin.recall_qq_message(ev_batch, target_qq=TARGET, count=2)
        self.assertIsInstance(res2, str)
        self.assertEqual(ev_batch.get_extra(ADMIN_RESULT_KEY), ("recall", "success"))
        self.assertIn("2 条消息", res2)
        bot.call_action.assert_any_await(action="delete_msg", message_id=9003)
        bot.call_action.assert_any_await(action="delete_msg", message_id=9001)

    async def test_admin_tools_removed_outside_whitelist(self):
        plugin = make_plugin({"group_admin_whitelist": [GROUP]})
        shared = ToolSet(
            tools=[
                FunctionTool(name=name, description="测试", parameters={})
                for name in ADMIN_TOOLS
            ]
        )
        other_group_event = make_group_event([Plain("禁言他")], group="111222333")
        request = SimpleNamespace(system_prompt="原人设", func_tool=shared)
        await plugin.prepare_fun_tools(other_group_event, request)
        for name in ADMIN_TOOLS:
            self.assertIsNone(request.func_tool.get_tool(name))
            self.assertIsNotNone(shared.get_tool(name))

    async def test_no_at_resolution_by_nickname_card_context_and_ambiguity_guard(self):
        silent_qq = "100000044"
        xm1 = "100000051"
        xm2 = "100000052"
        members = [
            {"user_id": int(TARGET), "nickname": "路人甲", "card": "测试-小广告", "role": "member"},
            {"user_id": int(silent_qq), "nickname": "沉默群友小花", "card": "", "role": "member"},
            {"user_id": int(xm1), "nickname": "小明一号", "card": "", "role": "member"},
            {"user_id": int(xm2), "nickname": "小明二号", "card": "", "role": "member"},
        ]

        def fake_action(action, **kw):
            if action == "get_group_member_list":
                return members
            if action == "get_group_member_info":
                uid = int(kw["user_id"])
                for m in members:
                    if m["user_id"] == uid:
                        return {**m, "group_id": int(GROUP)}
            if action == "get_group_msg_history":
                return {"messages": [{"message_id": 9501, "sender": {"user_id": int(TARGET)}}]}
            return {"status": "ok", "retcode": 0}

        bot = SimpleNamespace(call_action=AsyncMock(side_effect=fake_action))
        plugin = make_plugin()

        # 先记录一条近期发言（带群名片和昵称），验证近期发言参考会进入 extra_user_content_parts 且不污染 system_prompt
        spam_ev = make_group_event(
            [Plain("刷单兼职日赚500")],
            sender=TARGET,
            role="member",
            msg_id="9501",
            raw_extra={
                "sender": {
                    "user_id": int(TARGET),
                    "role": "member",
                    "card": "测试-小广告",
                    "nickname": "路人甲",
                }
            },
            bot=bot,
        )
        plugin.group_admin.record_group_message(spam_ev)

        shared = ToolSet(
            tools=[FunctionTool(name=name, description="测试", parameters={}) for name in ADMIN_TOOLS]
        )
        req = SimpleNamespace(
            system_prompt="原人设",
            func_tool=shared,
            extra_user_content_parts=[],
        )
        probe_ev = make_group_event([Plain("把刚才发广告的禁言")], sender=ADMIN, role="admin", msg_id="9502", bot=bot)
        await plugin.prepare_fun_tools(probe_ev, req)
        self.assertEqual(len(req.extra_user_content_parts), 1)
        self.assertIn("测试-小广告", req.extra_user_content_parts[0].text)
        self.assertNotIn("测试-小广告", req.system_prompt)

        # 1. 群管不 @ 直接用昵称/群名片子串禁言近期发言者
        ev_ban_recent = make_group_event([Plain("把小广告禁言10分钟")], sender=ADMIN, role="admin", bot=bot)
        await plugin.ban_qq_member(ev_ban_recent, target_name="小广告", duration_seconds=600)
        self.assertEqual(ev_ban_recent.get_extra(ADMIN_RESULT_KEY), ("ban", "success"))
        bot.call_action.assert_any_await(
            action="set_group_ban", group_id=int(GROUP), user_id=int(TARGET), duration=600
        )

        # 2. 群管不 @ 禁言/解禁沉默群友（自动查群成员列表唯一子串命中）
        ev_unban_silent = make_group_event([Plain("给小花解禁")], sender=ADMIN, role="admin", bot=bot)
        await plugin.ban_qq_member(ev_unban_silent, target_qq="小花", duration_seconds=0)
        self.assertEqual(ev_unban_silent.get_extra(ADMIN_RESULT_KEY), ("ban", "success"))
        bot.call_action.assert_any_await(
            action="set_group_ban", group_id=int(GROUP), user_id=int(silent_qq), duration=0
        )

        # 3. 群内存在两位“小明”时绝不乱禁，返回 ambiguous_target 并提示候选名单
        bot.call_action.reset_mock()
        ev_amb = make_group_event([Plain("把小明禁言10分钟")], sender=ADMIN, role="admin", bot=bot)
        res_amb = await plugin.ban_qq_member(ev_amb, target_name="小明", duration_seconds=600)
        self.assertEqual(ev_amb.get_extra(ADMIN_RESULT_KEY), ("ban", "ambiguous_target"))
        self.assertIn("小明一号", res_amb)
        self.assertIn("小明二号", res_amb)
        self.assertEqual(
            [c for c in bot.call_action.await_args_list if c.kwargs.get("action") == "set_group_ban"],
            [],
        )

        # 4. 撤回不引用不 @，按昵称撤回目标近期消息
        ev_recall = make_group_event([Plain("撤回路人甲刚才那条")], sender=ADMIN, role="admin", bot=bot)
        await plugin.recall_qq_message(ev_recall, target_name="路人甲", count=1)
        self.assertEqual(ev_recall.get_extra(ADMIN_RESULT_KEY), ("recall", "success"))
        bot.call_action.assert_any_await(action="delete_msg", message_id=9501)

        # 5. 踢人高危严格策略：沉默成员模糊子串不允许乱踢；精确全名或活跃发言者唯一命中才允许
        ev_kick_fuzzy_silent = make_group_event([Plain("把小花踢了")], sender=OWNER, role="member", bot=bot)
        await plugin.kick_qq_member(ev_kick_fuzzy_silent, target_name="小花")
        self.assertEqual(ev_kick_fuzzy_silent.get_extra(ADMIN_RESULT_KEY), ("kick", "invalid_target"))

        ev_kick_exact_silent = make_group_event([Plain("把沉默群友小花踢了")], sender=OWNER, role="member", bot=bot)
        await plugin.kick_qq_member(ev_kick_exact_silent, target_name="沉默群友小花")
        self.assertEqual(ev_kick_exact_silent.get_extra(ADMIN_RESULT_KEY), ("kick", "success"))
        bot.call_action.assert_any_await(
            action="set_group_kick",
            group_id=int(GROUP),
            user_id=int(silent_qq),
            reject_add_request=False,
        )

        ev_kick_active = make_group_event([Plain("把小广告踢出去")], sender=OWNER, role="member", bot=bot)
        await plugin.kick_qq_member(ev_kick_active, target_name="小广告")
        self.assertEqual(ev_kick_active.get_extra(ADMIN_RESULT_KEY), ("kick", "success"))
        bot.call_action.assert_any_await(
            action="set_group_kick",
            group_id=int(GROUP),
            user_id=int(TARGET),
            reject_add_request=False,
        )

    async def test_join_request_and_leave_notice_handlers(self):
        bot = SimpleNamespace(
            call_action=AsyncMock(
                side_effect=lambda action, **kw: (
                    {"nickname": "新人小A", "qqLevel": 18}
                    if action == "get_stranger_info"
                    else {"status": "ok"}
                )
            )
        )
        plugin = make_plugin()

        # 命中白词自动同意 + 群内通知
        join_ev = make_group_event(
            [],
            sender="555555555",
            post_type="request",
            raw_extra={
                "request_type": "group",
                "sub_type": "add",
                "flag": "flag_123",
                "comment": "问题：入群口令\n答案：口令通过",
            },
            bot=bot,
        )
        await plugin.monitor_group_admin_events(join_ev)
        bot.call_action.assert_any_await(
            action="set_group_add_request",
            flag="flag_123",
            sub_type="add",
            approve=True,
            reason="",
        )
        send_calls = [c for c in bot.call_action.await_args_list if c.kwargs.get("action") == "send_group_msg"]
        self.assertEqual(len(send_calls), 1)
        self.assertIn("已自动同意", send_calls[0].kwargs["message"])

        # 退群发送简洁固定通知，不消耗模型
        bot.call_action.reset_mock()
        leave_ev = make_group_event(
            [],
            sender="666666666",
            post_type="notice",
            raw_extra={"notice_type": "group_decrease", "sub_type": "leave"},
            bot=bot,
        )
        await plugin.monitor_group_admin_events(leave_ev)
        bot.call_action.assert_any_await(
            action="send_group_msg",
            group_id=int(GROUP),
            message="新人小A(666666666) 主动退群了",
        )
        # 退群事件已同步记入近期群动态上下文，零额外模型消耗
        hint = plugin.group_admin.format_recent_speakers_hint(GROUP)
        self.assertIn("新人小A", hint)
        self.assertIn("主动退群了", hint)

    async def test_query_member_tool_zero_llm_search_and_owner_leave_tracking(self):
        members = [
            {"user_id": int(ADMIN), "nickname": "测试管理", "card": "群管理A", "role": "admin"},
            {"user_id": int(MEMBER), "nickname": "小花花～", "card": "", "role": "member"},
        ]
        bot = SimpleNamespace(
            call_action=AsyncMock(
                side_effect=lambda action, **kw: (
                    list(members)
                    if action == "get_group_member_list"
                    else {"nickname": "主人小号", "qqLevel": 50}
                    if action == "get_stranger_info"
                    else {"status": "ok"}
                )
            )
        )
        # context=None 证明纯本地/接口搜索完全不调用任何额外模型，也不单独发消息
        plugin = make_plugin(context=None)

        # 模拟固定主人主动退群
        leave_ev = make_group_event(
            [],
            sender=OWNER,
            post_type="notice",
            raw_extra={"notice_type": "group_decrease", "sub_type": "leave"},
            bot=bot,
        )
        await plugin.monitor_group_admin_events(leave_ev)

        q_ev = make_group_event([Plain("你主人呢")], sender=MEMBER, role="member", bot=bot, with_send=True)
        owner_res = await plugin.query_qq_member(q_ev, query="主人")
        self.assertIn("不在群", owner_res)
        self.assertIn("主动退群了", owner_res)
        q_ev.send.assert_not_awaited()

        # 按昵称找在群成员并看到群身份
        name_res = await plugin.query_qq_member(q_ev, query="小花花")
        self.assertIn("小花花～", name_res)
        self.assertIn("普通成员", name_res)

        # 按身份找群管理员
        admin_res = await plugin.query_qq_member(q_ev, query="管理员")
        self.assertIn("群管理A", admin_res)
        self.assertIn("管理员", admin_res)

        # 近期群动态上下文中也能直接看到固定主人已退群和发言者真实身份
        plugin.group_admin.record_group_message(
            make_group_event([Plain("我在")], sender=ADMIN, role="admin", msg_id="8101", bot=bot)
        )
        # 验证精简模式只输出去重后的发言人身份与 QQ，不重复携带发言正文（省 token）
        compact_hint = plugin.group_admin.format_recent_speakers_hint(
            GROUP, include_snippets=False
        )
        self.assertIn("管理员", compact_hint)
        self.assertIn("固定主人", compact_hint)
        self.assertNotIn("我在", compact_hint)

    async def test_set_group_card_permissions_protection_no_at_and_allowed_sites_prompt(self):
        members = [
            {"user_id": int(OWNER), "nickname": "主人", "card": "主人", "role": "owner"},
            {"user_id": int(ADMIN), "nickname": "测试管理", "card": "管理A", "role": "admin"},
            {"user_id": int(TARGET), "nickname": "路人甲", "card": "小花小号", "role": "member"},
        ]

        def fake_action(action, **kw):
            if action == "get_group_member_list":
                return list(members)
            if action == "get_group_member_info":
                uid = int(kw["user_id"])
                for m in members:
                    if m["user_id"] == uid:
                        return {**m, "group_id": int(GROUP)}
            return {"status": "ok", "retcode": 0}

        bot = SimpleNamespace(call_action=AsyncMock(side_effect=fake_action))
        plugin = make_plugin(
            {
                "ad_patrol_allowed_sites": [
                    "示例站.com",
                    "api.示例站.com",
                    "demo-site.xyz",
                    "https://demo-site.site",
                ]
            }
        )

        # 1. 普通成员无权修改他人群昵称
        ev_member = make_group_event([Plain("把小花小号群昵称改成测试")], sender=MEMBER, role="member", bot=bot)
        await plugin.set_qq_group_card(ev_member, target_name="小花小号", card="测试")
        self.assertEqual(ev_member.get_extra(ADMIN_RESULT_KEY), ("set_card", "permission_denied"))
        self.assertEqual(
            [c for c in bot.call_action.await_args_list if c.kwargs.get("action") == "set_group_card"],
            [],
        )

        # 2. 群管理员不能修改固定主人的群昵称，但可以免 @ 按名字修改普通成员群昵称
        ev_admin_owner = make_group_event([Plain("改主人群昵称")], sender=ADMIN, role="admin", bot=bot)
        await plugin.set_qq_group_card(ev_admin_owner, target_qq=OWNER, card="恶搞")
        self.assertEqual(ev_admin_owner.get_extra(ADMIN_RESULT_KEY), ("set_card", "protected"))

        ev_admin_ok = make_group_event([Plain("把小花小号群昵称改成萌新小花")], sender=ADMIN, role="admin", bot=bot)
        await plugin.set_qq_group_card(ev_admin_ok, target_name="小花小号", card="萌新小花")
        self.assertEqual(ev_admin_ok.get_extra(ADMIN_RESULT_KEY), ("set_card", "success"))
        bot.call_action.assert_any_await(
            action="set_group_card", group_id=int(GROUP), user_id=int(TARGET), card="萌新小花"
        )
        # 改名后已更新本地名称缓存
        self.assertEqual(plugin.group_admin._known_names[TARGET], "萌新小花")

        # 3. 固定主人清空群昵称（card=""）恢复默认
        ev_clear = make_group_event([Plain("清空小花小号群昵称")], sender=OWNER, role="owner", bot=bot)
        await plugin.set_qq_group_card(ev_clear, target_qq=TARGET, card="")
        self.assertEqual(ev_clear.get_extra(ADMIN_RESULT_KEY), ("set_card", "success"))
        bot.call_action.assert_any_await(
            action="set_group_card", group_id=int(GROUP), user_id=int(TARGET), card=""
        )

        # 4. 验证广告白名单网站已注入发给判断模型的提示词中
        judge = SimpleNamespace(
            text_chat=AsyncMock(return_value=SimpleNamespace(completion_text='{"action_needed": false, "targets": []}'))
        )
        plugin.context = SimpleNamespace(get_provider_by_id=lambda pid: judge)
        plugin.group_admin.context = plugin.context
        plugin.group_admin.record_group_message(
            make_group_event([Plain("访问官网 https://示例站.com")], sender=TARGET, role="member", msg_id="9901", bot=bot)
        )
        await plugin.group_admin.run_ad_patrol(GROUP, f"default:GroupMessage:{GROUP}", bot)
        sent_prompt = judge.text_chat.await_args.kwargs["prompt"]
        for site in ("示例站.com", "api.示例站.com", "demo-site.xyz", "https://demo-site.site"):
            self.assertIn(site, sent_prompt)

    async def test_fuzzy_search_ad_nickname_scan_instant_url_custom_triggers_and_image_audit(self):
        allowed = [
            "示例站.com",
            "api.示例站.com",
            "demo-site.xyz",
            "https://demo-site.site",
        ]
        custom_triggers = ["点com", "点cn", "点ai"]
        # 1. 外链网址检测：命中非白名单外链，忽略自家白名单及小数版本号
        self.assertEqual(detect_external_urls("使用 0.12 倍的 gpt6.3 怎么样", allowed), [])
        self.assertEqual(detect_external_urls("备用用 demo-site.xyz 和 https://示例站.com", allowed), [])
        self.assertEqual(detect_external_urls("中转站就用示例站.com", allowed), [])
        self.assertEqual(detect_external_urls("中转就用openrouter.ai", allowed), ["openrouter.ai"])

        # 2. 模糊找人与本地广告昵称筛查（含自定义触发词）
        members = [
            {"user_id": int(OWNER), "nickname": "AAA群主测试", "card": "", "role": "owner"},
            {"user_id": 230000001, "nickname": "AAA拯救世界记得带上我的早班", "card": "", "role": "member"},
            {"user_id": 230000002, "nickname": "小花花～", "card": "", "role": "member"},
            {"user_id": 300000001, "nickname": "加vx刷单日赚500", "card": "低价发卡网spam.xyz", "role": "member"},
            {"user_id": 300000002, "nickname": "示例站.com粉丝", "card": "", "role": "member"},
            {"user_id": 300000003, "nickname": "便宜API看我主页点ai", "card": "", "role": "member"},
        ]
        bot = SimpleNamespace(
            call_action=AsyncMock(
                side_effect=lambda action, **kw: (
                    list(members) if action == "get_group_member_list" else {"status": "ok"}
                )
            )
        )
        plugin = make_plugin(
            {
                "ad_patrol_allowed_sites": allowed,
                "ad_patrol_instant_trigger_keywords": custom_triggers,
                "ad_patrol_interval": 5,
            }
        )
        q_ev = make_group_event([Plain("查")], sender=OWNER, role="owner", bot=bot)

        # aaaa（4个a）模糊命中 AAA拯救世界...（3个A）
        res_aaa = await plugin.query_qq_member(q_ev, query="aaaa")
        self.assertIn("AAA拯救世界记得带上我的早班", res_aaa)
        self.assertIn("模糊匹配", res_aaa)

        # 错别字「小话花」模糊命中「小花花～」
        res_typo = await plugin.query_qq_member(q_ev, query="小话花")
        self.assertIn("小花花～", res_typo)

        # 「广告昵称」本地扫描全群：命中 AAA、外部发卡网与自定义触发词点ai，跳过群主及白名单网站粉丝
        res_ad_scan = await plugin.query_qq_member(q_ev, query="广告昵称")
        self.assertIn("AAA拯救世界记得带上我的早班", res_ad_scan)
        self.assertIn("加vx刷单日赚500", res_ad_scan)
        self.assertIn("便宜API看我主页点ai", res_ad_scan)
        self.assertNotIn("AAA群主测试", res_ad_scan)
        self.assertNotIn("示例站.com粉丝", res_ad_scan)

        # 3. 非白名单外链或自定义触发词（点com/点cn/点ai）第 1 条消息即立刻触发巡检（不等 5 条）
        plugin.group_admin.run_ad_patrol = AsyncMock(return_value=[])
        ev_safe_url = make_group_event([Plain("地址是 https://示例站.com")], sender=TARGET, role="member", msg_id="9701", bot=bot)
        rec_safe = plugin.group_admin.record_group_message(ev_safe_url)
        self.assertFalse(plugin.group_admin.maybe_schedule_ad_patrol(ev_safe_url, rec_safe))

        ev_ext_url = make_group_event([Plain("中转就用openrouter.ai")], sender=TARGET, role="member", msg_id="9702", bot=bot)
        rec_ext = plugin.group_admin.record_group_message(ev_ext_url)
        self.assertTrue(plugin.group_admin.maybe_schedule_ad_patrol(ev_ext_url, rec_ext))
        for t in list(plugin.group_admin._patrol_tasks):
            await t
        plugin.group_admin.run_ad_patrol.assert_awaited_once()
        self.assertTrue(plugin.group_admin.run_ad_patrol.await_args.kwargs["urgent"])

        # 自定义触发词「点 com」（带空格+大写）同样秒触发；但豁免成员（群主/主人/管理）不触发
        plugin.group_admin.run_ad_patrol.reset_mock()
        ev_exempt_kw = make_group_event([Plain("测试一下 点com")], sender=OWNER, role="owner", msg_id="97021", bot=bot)
        rec_exempt = plugin.group_admin.record_group_message(ev_exempt_kw)
        self.assertFalse(plugin.group_admin.maybe_schedule_ad_patrol(ev_exempt_kw, rec_exempt))

        ev_custom_kw = make_group_event([Plain("好用网站上 xxx 点 COM")], sender=TARGET, role="member", msg_id="97022", bot=bot)
        rec_kw = plugin.group_admin.record_group_message(ev_custom_kw)
        self.assertTrue(plugin.group_admin.maybe_schedule_ad_patrol(ev_custom_kw, rec_kw))
        for t in list(plugin.group_admin._patrol_tasks):
            await t
        plugin.group_admin.run_ad_patrol.assert_awaited_once()
        self.assertTrue(plugin.group_admin.run_ad_patrol.await_args.kwargs["urgent"])

        # 4. 图片消息 + 命中自定义触发词同步传入 judge_provider.text_chat 并标注图1与触发词提示
        judge = SimpleNamespace(
            text_chat=AsyncMock(
                return_value=SimpleNamespace(
                    completion_text='{"action_needed": true, "targets": [{"msg_index": 1, "recall": true, "ban_minutes": 15, "reason": "图片内含广告与变体网址"}]}'
                )
            )
        )
        main_p = SimpleNamespace(
            text_chat=AsyncMock(return_value=SimpleNamespace(completion_text="把那张广告图撤掉并禁言15分钟啦！"))
        )
        ctx = SimpleNamespace(
            get_provider_by_id=lambda pid: judge,
            get_using_provider_async=AsyncMock(return_value=main_p),
            persona_mgr=SimpleNamespace(get_default_persona_v3=AsyncMock(return_value={"prompt": "你是小助手"})),
        )
        plugin2 = make_plugin(
            {
                "ad_patrol_allowed_sites": allowed,
                "ad_patrol_instant_trigger_keywords": custom_triggers,
                "ad_patrol_first_offense_recall_only": False,
            },
            context=ctx,
        )
        fake_img = Image(file="/tmp/fake_ad_poster.png")
        ev_img = make_group_event([fake_img, Plain("看图去 abc 点ai")], sender=TARGET, role="member", msg_id="9703", bot=bot)
        plugin2.group_admin.record_group_message(ev_img)
        with patch.object(Image, "convert_to_file_path", AsyncMock(return_value="/tmp/fake_ad_poster.png")):
            actions = await plugin2.group_admin.run_ad_patrol(GROUP, f"default:GroupMessage:{GROUP}", bot, urgent=True)
        self.assertEqual(len(actions), 1)
        self.assertEqual(judge.text_chat.await_args.kwargs["image_urls"], ["/tmp/fake_ad_poster.png"])
        self.assertIn("[附带图片: 图1]", judge.text_chat.await_args.kwargs["prompt"])
        self.assertIn("点ai", judge.text_chat.await_args.kwargs["prompt"])
        bot.call_action.assert_any_await(action="delete_msg", message_id=9703)
        bot.call_action.assert_any_await(
            action="set_group_ban", group_id=int(GROUP), user_id=int(TARGET), duration=15 * 60
        )

    async def test_ad_patrol_uses_strictly_independent_group_whitelist(self):
        # 即使在群管理白名单内，广告巡检独立白名单留空或未包含该群时也绝不触发。
        plugin_empty = make_plugin(
            {"group_admin_whitelist": [GROUP], "ad_patrol_group_whitelist": []}
        )
        ev = make_group_event([Plain("刷单广告")], sender=TARGET, role="member", msg_id="7101")
        rec = plugin_empty.group_admin.record_group_message(ev)
        self.assertFalse(plugin_empty.group_admin.maybe_schedule_ad_patrol(ev, rec))

        # 广告巡检独立白名单可单独开启某个群，即使该群不在群管理白名单中。
        other_group = "998877665"
        plugin_only_other = make_plugin(
            {
                "group_admin_whitelist": [GROUP],
                "ad_patrol_group_whitelist": [other_group],
                "ad_patrol_interval": 1,
            }
        )
        ev_in_admin_only = make_group_event(
            [Plain("测试")], sender=TARGET, role="member", group=GROUP, msg_id="7102"
        )
        rec1 = plugin_only_other.group_admin.record_group_message(ev_in_admin_only)
        self.assertFalse(plugin_only_other.group_admin.maybe_schedule_ad_patrol(ev_in_admin_only, rec1))
        self.assertTrue(plugin_only_other.group_admin._ad_patrol_group_allowed(other_group))
        self.assertFalse(plugin_only_other.group_admin._ad_patrol_group_allowed(GROUP))

    async def test_ad_patrol_triggers_every_5_messages_recalls_bans_never_kicks_and_replies_naturally(self):
        judge_provider = SimpleNamespace(
            text_chat=AsyncMock(
                return_value=SimpleNamespace(
                    completion_text=(
                        '{"action_needed": true, "targets": ['
                        '{"msg_index": 1, "recall": true, "ban_minutes": 60, "reason": "豁免测试"},'
                        '{"msg_index": 4, "recall": true, "ban_minutes": 99999, "kick": true, "reason": "发兼职刷单广告"}'
                        ']}'
                    )
                )
            )
        )
        main_provider = SimpleNamespace(
            text_chat=AsyncMock(
                return_value=SimpleNamespace(
                    completion_text="刚把群里发刷单广告的消息撤啦，顺手禁言冷静一下，大家别发广告哦～"
                )
            )
        )
        context = SimpleNamespace(
            get_provider_by_id=lambda pid: judge_provider if pid == "judge-model" else None,
            get_using_provider_async=AsyncMock(return_value=main_provider),
            persona_mgr=SimpleNamespace(
                get_default_persona_v3=AsyncMock(return_value={"prompt": "你是活泼可爱的小助手"})
            ),
        )
        bot = SimpleNamespace(call_action=AsyncMock(return_value={"status": "ok"}))
        plugin = make_plugin({"ad_patrol_first_offense_recall_only": False}, context=context)

        # 依次发 5 条消息：1=主人(豁免)、2=白名单成员(豁免)、3=正常聊天、4=广告消息、5=正常聊天
        msgs = [
            make_group_event([Plain("今天天气不错")], sender=OWNER, role="member", msg_id="7001", bot=bot),
            make_group_event([Plain("群内正常公告")], sender="888888888", role="member", msg_id="7002", bot=bot),
            make_group_event([Plain("下午玩啥游戏")], sender=MEMBER, role="member", msg_id="7003", bot=bot),
            make_group_event([Plain("加V日赚500刷单兼职")], sender=TARGET, role="member", msg_id="7004", bot=bot),
            make_group_event([Plain("开黑去")], sender=MEMBER, role="member", msg_id="7005", bot=bot),
        ]
        for idx, ev in enumerate(msgs, 1):
            rec = plugin.group_admin.record_group_message(ev)
            if idx < 5:
                self.assertFalse(plugin.group_admin.maybe_schedule_ad_patrol(ev, rec))
            else:
                # 直接同步调用 run_ad_patrol 验证完整链路
                actions = await plugin.group_admin.run_ad_patrol(GROUP, ev.unified_msg_origin, bot)

        # 只处理了第 4 条广告消息；第 1 条主人消息被强制豁免；绝不会调用踢人；禁言时长被上限 1440 分钟钳制
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0]["sender_qq"], TARGET)
        self.assertTrue(actions[0]["recalled"])
        self.assertEqual(actions[0]["ban_seconds"], 1440 * 60)

        called_actions = [c.kwargs.get("action") for c in bot.call_action.await_args_list]
        self.assertNotIn("set_group_kick", called_actions)
        bot.call_action.assert_any_await(action="delete_msg", message_id=7004)
        bot.call_action.assert_any_await(
            action="set_group_ban",
            group_id=int(GROUP),
            user_id=int(TARGET),
            duration=1440 * 60,
        )
        # 主聊天模型带着当前人设生成了自然回复并发到了群里
        main_provider.text_chat.assert_awaited_once()
        self.assertIn("活泼可爱的小助手", main_provider.text_chat.await_args.kwargs["system_prompt"])
        bot.call_action.assert_any_await(
            action="send_group_msg",
            group_id=int(GROUP),
            message="刚把群里发刷单广告的消息撤啦，顺手禁言冷静一下，大家别发广告哦～",
        )

    async def test_whole_ban_permissions_owner_and_group_owner_only(self):
        """验证全员禁言开关仅限固定主人或本群群主，普通管理员与普通成员一律拒绝。"""
        bot = SimpleNamespace(call_action=AsyncMock(return_value={"status": "ok"}))
        plugin = make_plugin({"group_admin_whitelist": [GROUP]})

        # 普通成员被拒
        ev_member = make_group_event([Plain("开全员禁言")], sender=MEMBER, role="member", bot=bot)
        await plugin.set_qq_group_whole_ban(ev_member, enable=True)
        self.assertEqual(ev_member.get_extra(ADMIN_RESULT_KEY), ("whole_ban", "permission_denied"))
        bot.call_action.assert_not_awaited()

        # 普通管理员被拒（全员禁言限主人或群主）
        ev_admin = make_group_event([Plain("开全员禁言")], sender=ADMIN, role="admin", bot=bot)
        await plugin.set_qq_group_whole_ban(ev_admin, enable=True)
        self.assertEqual(ev_admin.get_extra(ADMIN_RESULT_KEY), ("whole_ban", "permission_denied"))
        bot.call_action.assert_not_awaited()

        # 本群群主允许开启
        ev_gowner = make_group_event([Plain("开启全员禁言")], sender="100000099", role="owner", bot=bot)
        await plugin.set_qq_group_whole_ban(ev_gowner, enable=True)
        self.assertEqual(ev_gowner.get_extra(ADMIN_RESULT_KEY), ("whole_ban", "success"))
        bot.call_action.assert_any_await(
            action="set_group_whole_ban", group_id=int(GROUP), enable=True
        )

        # 固定主人允许解除
        ev_owner = make_group_event([Plain("解除全员禁言")], sender=OWNER, role="member", bot=bot)
        await plugin.set_qq_group_whole_ban(ev_owner, enable=False)
        self.assertEqual(ev_owner.get_extra(ADMIN_RESULT_KEY), ("whole_ban", "success"))
        bot.call_action.assert_any_await(
            action="set_group_whole_ban", group_id=int(GROUP), enable=False
        )

    async def test_bidirectional_poke_active_tool_and_passive_poke_back(self):
        """验证双向戳一戳：主动免@戳群友+冷却，以及被戳时自动戳回去、按人设回应与防循环保护。"""
        members = [
            {"user_id": int(OWNER), "nickname": "大主人", "card": "群主", "role": "owner"},
            {"user_id": int(MEMBER), "nickname": "阿明", "card": "阿明同学", "role": "member"},
            {"user_id": int(TARGET), "nickname": "小橘", "card": "小橘猫", "role": "member"},
        ]

        async def fake_action(action, **kw):
            if action == "get_group_member_list":
                return members
            if action == "get_group_member_info":
                uid = int(kw.get("user_id", 0))
                for m in members:
                    if m["user_id"] == uid:
                        return m
                return {"user_id": uid, "nickname": str(uid), "card": "", "role": "member"}
            return {"status": "ok"}

        bot = SimpleNamespace(call_action=AsyncMock(side_effect=fake_action))
        reply_provider = SimpleNamespace(
            text_chat=AsyncMock(return_value=SimpleNamespace(completion_text="嘿嘿，别老戳我啦～我也戳回去！"))
        )
        ctx = SimpleNamespace(
            get_provider_by_id=lambda pid: None,
            get_using_provider_async=AsyncMock(return_value=reply_provider),
            persona_mgr=SimpleNamespace(
                get_default_persona_v3=AsyncMock(return_value={"prompt": "活泼俏皮人设"})
            ),
        )
        plugin = make_plugin(
            {
                "poke_interaction_enabled": True,
                "poke_back_probability": 100,
                "poke_reply_probability": 100,
                "poke_cooldown_seconds": 60,
            },
            context=ctx,
        )

        # 1. 主动免 @ 戳人（普通成员戳小橘）
        ev_active = make_group_event([Plain("帮我戳一下小橘")], sender=MEMBER, role="member", bot=bot)
        await plugin.poke_qq_member(ev_active, target_name="小橘")
        self.assertEqual(ev_active.get_extra(ADMIN_RESULT_KEY), ("poke", "success"))
        bot.call_action.assert_any_await(action="group_poke", group_id=int(GROUP), user_id=int(TARGET))

        # 普通成员冷却期内再次戳人被限频
        ev_active2 = make_group_event([Plain("再戳一下小橘")], sender=MEMBER, role="member", bot=bot)
        await plugin.poke_qq_member(ev_active2, target_name="小橘")
        self.assertEqual(ev_active2.get_extra(ADMIN_RESULT_KEY), ("poke", "cooldown"))

        # 固定主人不受冷却限制，且支持戳自己（self）
        ev_owner_poke = make_group_event([Plain("戳我一下")], sender=OWNER, role="owner", bot=bot)
        await plugin.poke_qq_member(ev_owner_poke, target_qq="self")
        self.assertEqual(ev_owner_poke.get_extra(ADMIN_RESULT_KEY), ("poke", "success"))
        bot.call_action.assert_any_await(action="group_poke", group_id=int(GROUP), user_id=int(OWNER))

        # 2. 被动收到群友戳一戳机器人 -> 自动戳回去 + 人设自然回应 + 阻止默认空聊
        bot.call_action.reset_mock()
        reply_provider.text_chat.reset_mock()
        poke_ev = make_group_event([], sender=TARGET, role="member", bot=bot)
        poke_ev.message_obj.raw_message = {
            "post_type": "notice",
            "notice_type": "notify",
            "sub_type": "poke",
            "group_id": int(GROUP),
            "user_id": int(TARGET),
            "target_id": int(BOT),
            "self_id": int(BOT),
        }
        poke_ev.stopped = False
        poke_ev.stop_event = lambda: setattr(poke_ev, "stopped", True)
        await plugin.monitor_group_admin_events(poke_ev)
        self.assertTrue(poke_ev.stopped)
        poke_res = poke_ev.get_extra("_qqfun_poke_notice_result")
        self.assertEqual(poke_res, {"from": TARGET, "poked_back": True, "replied": True})
        bot.call_action.assert_any_await(action="group_poke", group_id=int(GROUP), user_id=int(TARGET))
        reply_provider.text_chat.assert_awaited_once()

        # 冷却期内同人再次戳机器人静默忽略防刷屏
        bot.call_action.reset_mock()
        poke_ev_spam = make_group_event([], sender=TARGET, role="member", bot=bot)
        poke_ev_spam.message_obj.raw_message = dict(poke_ev.message_obj.raw_message)
        await plugin.monitor_group_admin_events(poke_ev_spam)
        bot.call_action.assert_not_awaited()

        # 群友互戳（target != bot）或机器人自己回显（user == bot）全部忽略防死循环
        other_poke = make_group_event([], sender=MEMBER, role="member", bot=bot)
        other_poke.message_obj.raw_message = {
            "post_type": "notice",
            "notice_type": "notify",
            "sub_type": "poke",
            "group_id": int(GROUP),
            "user_id": int(MEMBER),
            "target_id": int(TARGET),
            "self_id": int(BOT),
        }
        await plugin.monitor_group_admin_events(other_poke)
        bot.call_action.assert_not_awaited()

    async def test_patrol_image_snapshot_survives_temp_file_deletion_and_blocks_dead_paths(self):
        """验证巡检图片在消息到达时立即快照，即使临时文件被清理插件删除也能正常送审；失效死路径绝不传入模型。"""
        import os
        import tempfile
        from PIL import Image as PILImage
        from .group_admin import _resolve_patrol_image_path

        # 1. 创建真实临时 PNG 文件，模拟 AstrBot preprocess_stage 落盘后的本地路径
        fd, tmp_png = tempfile.mkstemp(suffix=".png")
        os.close(fd)
        try:
            PILImage.new("RGB", (64, 64), (240, 120, 60)).save(tmp_png, format="PNG")
            judge = SimpleNamespace(
                text_chat=AsyncMock(return_value=SimpleNamespace(completion_text='{"action_needed": false, "targets": []}'))
            )
            ctx = SimpleNamespace(
                get_provider_by_id=lambda pid: judge if pid == "judge-model" else None,
                get_using_provider_async=AsyncMock(return_value=None),
                persona_mgr=None,
            )
            bot = SimpleNamespace(call_action=AsyncMock(return_value={"group_name": "测试交流群"}))
            plugin = make_plugin({"ad_patrol_enabled": True, "ad_patrol_group_whitelist": [GROUP]}, context=ctx)
            img_comp = Image(file=tmp_png, url=tmp_png, path=tmp_png)
            ev = make_group_event([img_comp], sender=TARGET, role="member", msg_id="9801", bot=bot)
            rec = plugin.group_admin.record_group_message(ev)
        finally:
            # 模拟 native_video 钩子在消息管道结束后立刻删除临时图片文件
            if os.path.exists(tmp_png):
                os.remove(tmp_png)

        self.assertFalse(os.path.exists(tmp_png))
        await plugin.group_admin.run_ad_patrol(GROUP, f"default:GroupMessage:{GROUP}", bot, urgent=True)
        judge.text_chat.assert_awaited_once()
        sent_imgs = judge.text_chat.await_args.kwargs.get("image_urls") or []
        self.assertEqual(len(sent_imgs), 1)
        self.assertTrue(sent_imgs[0].startswith("data:image/"))
        self.assertIn("[附带图片: 图1]", judge.text_chat.await_args.kwargs["prompt"])
        # 审核完毕后立刻释放内存图片快照
        self.assertEqual(rec.image_items, [])

        # 2. 已失效死路径且 convert_to_file_path 抛错时，绝不传死路径，并在提示词禁止模型盲猜
        dead_img = Image(file="/tmp/does_not_exist_999999.jpg", url="/tmp/does_not_exist_999999.jpg")
        with patch.object(Image, "convert_to_file_path", AsyncMock(side_effect=FileNotFoundError("deleted"))):
            resolved_dead = await _resolve_patrol_image_path(dead_img)
        self.assertEqual(resolved_dead, "")

        judge.text_chat.reset_mock()
        ev_dead = make_group_event([dead_img], sender=TARGET, role="member", msg_id="9802", bot=bot)
        plugin.group_admin.record_group_message(ev_dead)
        with patch.object(Image, "convert_to_file_path", AsyncMock(side_effect=FileNotFoundError("deleted"))):
            await plugin.group_admin.run_ad_patrol(GROUP, f"default:GroupMessage:{GROUP}", bot, urgent=True)
        self.assertNotIn("image_urls", judge.text_chat.await_args.kwargs)
        self.assertIn("图片未成功加载，禁止凭猜测判广告", judge.text_chat.await_args.kwargs["prompt"])

    async def test_per_group_scoped_allowed_sites_and_custom_rules_never_leak_across_groups(self):
        """验证分群专属白名单网站与专属规则严格按群号隔离，绝不串到其他群。"""
        from .group_admin import parse_group_scoped_custom_rules, parse_group_scoped_sites

        other_group = "200000002"
        cfg = {
            "ad_patrol_enabled": True,
            "ad_patrol_group_whitelist": [GROUP, other_group],
            "ad_patrol_allowed_sites": ["global-site.com"],
            "ad_patrol_group_allowed_sites": [f"{GROUP}: https://demo-site.xyz, demo.cc, 演示站"],
            "ad_patrol_custom_rules": "通用规则",
            "ad_patrol_group_custom_rules": [f"{GROUP}: 讨论演示站相关不算广告"],
        }

        sites_g1 = parse_group_scoped_sites(GROUP, cfg)
        sites_g2 = parse_group_scoped_sites(other_group, cfg)
        self.assertIn("https://demo-site.xyz", sites_g1)
        self.assertIn("demo.cc", sites_g1)
        self.assertIn("演示站", sites_g1)
        self.assertEqual(detect_external_urls("推荐 https://demo-site.xyz 和 demo.cc", sites_g1), [])

        # 其他群不得继承 GROUP 的专属站点和规则
        self.assertNotIn("demo.cc", sites_g2)
        self.assertNotIn("https://demo-site.xyz", sites_g2)
        self.assertEqual(detect_external_urls("推荐 demo-site.xyz 和 demo.cc", sites_g2), ["demo-site.xyz", "demo.cc"])

        rules_g1 = parse_group_scoped_custom_rules(GROUP, cfg)
        rules_g2 = parse_group_scoped_custom_rules(other_group, cfg)
        self.assertIn("讨论演示站相关不算广告", rules_g1)
        self.assertNotIn("讨论演示站相关不算广告", rules_g2)
        self.assertIn("通用规则", rules_g2)

        # 验证巡检提示词注入群名与对应群专属规则
        judge = SimpleNamespace(
            text_chat=AsyncMock(return_value=SimpleNamespace(completion_text='{"action_needed": false, "targets": []}'))
        )
        ctx = SimpleNamespace(
            get_provider_by_id=lambda pid: judge if pid == "judge-model" else None,
            get_using_provider_async=AsyncMock(return_value=None),
            persona_mgr=None,
        )
        bot = SimpleNamespace(call_action=AsyncMock(return_value={"group_name": "演示站交流群"}))
        plugin = make_plugin(cfg, context=ctx)
        ev1 = make_group_event([Plain("演示站杠杠的")], sender=TARGET, role="member", group=GROUP, msg_id="9901", bot=bot)
        plugin.group_admin.record_group_message(ev1)
        await plugin.group_admin.run_ad_patrol(GROUP, f"default:GroupMessage:{GROUP}", bot, urgent=True)
        prompt_g1 = judge.text_chat.await_args.kwargs["prompt"]
        self.assertIn("演示站交流群", prompt_g1)
        self.assertIn("demo.cc", prompt_g1)
        self.assertIn("讨论演示站相关不算广告", prompt_g1)

    async def test_ad_patrol_20_message_context_window_and_joke_exemption_prompt(self):
        """验证广告巡检默认携带最近 20 条群聊上下文，且提示词明确要求放过 4399 等知名公共站与玩梗测试。"""
        judge = SimpleNamespace(
            text_chat=AsyncMock(
                return_value=SimpleNamespace(
                    completion_text='{"action_needed": false, "reason": "结合前文属于知名网站玩梗测试", "targets": []}'
                )
            )
        )
        ctx = SimpleNamespace(
            get_provider_by_id=lambda pid: judge if pid == "judge-model" else None,
            get_using_provider_async=AsyncMock(return_value=None),
            persona_mgr=None,
        )
        bot = SimpleNamespace(call_action=AsyncMock(return_value={"group_name": "测试交流群"}))
        plugin = make_plugin(
            {"ad_patrol_enabled": True, "ad_patrol_group_whitelist": [GROUP], "ad_patrol_interval": 5},
            context=ctx,
        )
        # 连续写入 24 条消息，前 15 条已巡检，后 9 条待审，验证窗口精确保留最近 20 条并区分历史上下文与待审。
        for i in range(1, 25):
            sender = OWNER if i in (5, 6) else TARGET
            role = "owner" if i in (5, 6) else "member"
            txt = "来点不一样的" if i == 6 else (f"www.4399.com" if i == 24 else f"测试聊天第{i}条")
            ev = make_group_event([Plain(txt)], sender=sender, role=role, msg_id=str(7000 + i), bot=bot)
            rec = plugin.group_admin.record_group_message(ev)
            if i <= 15:
                rec.inspected = True

        actions = await plugin.group_admin.run_ad_patrol(GROUP, f"default:GroupMessage:{GROUP}", bot, urgent=True)
        self.assertEqual(actions, [])
        prompt = judge.text_chat.await_args.kwargs["prompt"]
        # 第 5 条（倒数第 20 条）必须在窗口里，第 4 条（倒数第 21 条）被自然滑出。
        self.assertIn("测试聊天第5条", prompt)
        self.assertIn("来点不一样的", prompt)
        self.assertIn("www.4399.com", prompt)
        self.assertNotIn("测试聊天第4条", prompt)
        self.assertIn("普通成员(历史上下文)", prompt)
        self.assertIn("普通成员(待审)", prompt)
        self.assertIn("4399.com", prompt)
        self.assertIn("玩梗", prompt)

    async def test_ad_patrol_split_burst_triggers_immediately_and_co_recalls_fragments_only(self):
        """验证同人短时间拆字拼外链会立即触发巡检，并能连带撤回本轮前刚发出的拆字碎片且不误翻旧账。"""
        from .group_admin import detect_split_burst_triggers

        bot = SimpleNamespace(call_action=AsyncMock(return_value={"group_name": "测试交流群"}))
        reply_provider = SimpleNamespace(
            text_chat=AsyncMock(return_value=SimpleNamespace(completion_text="拆字发外链也被我抓到啦，已撤回并禁言。"))
        )
        # 模拟模型在后半截拆字到达时识别出 2,3,4,5 组成拆字广告，同时故意尝试指向 1（无关他人旧消息）验证保护。
        judge = SimpleNamespace(
            text_chat=AsyncMock(
                return_value=SimpleNamespace(
                    completion_text=(
                        '{"action_needed": true, "reason": "拆字拼外部推广网址", "targets": ['
                        '{"msg_index": 1, "recall": true, "ban_minutes": 10, "reason": "旧消息不应动"},'
                        '{"msg_index": 2, "recall": true, "ban_minutes": 10, "reason": "拆字广告"},'
                        '{"msg_index": 3, "recall": true, "ban_minutes": 10, "reason": "拆字广告"},'
                        '{"msg_index": 4, "recall": true, "ban_minutes": 10, "reason": "拆字广告"},'
                        '{"msg_index": 5, "recall": true, "ban_minutes": 10, "reason": "拆字广告"}]}'
                    )
                )
            )
        )
        ctx = SimpleNamespace(
            get_provider_by_id=lambda pid: judge if pid == "judge-model" else None,
            get_using_provider_async=AsyncMock(return_value=reply_provider),
            persona_mgr=None,
        )
        plugin = make_plugin(
            {
                "ad_patrol_enabled": True,
                "ad_patrol_group_whitelist": [GROUP],
                "ad_patrol_allowed_sites": ["demo-allow.cc"],
                "ad_patrol_interval": 10,
                "ad_patrol_first_offense_recall_only": False,
            },
            context=ctx,
        )

        # 第 1 条：另一普通成员 earlier 已检旧消息，绝不能被连带误杀
        ev_old = make_group_event([Plain("大家晚上好")], sender=MEMBER, role="member", msg_id="8101", bot=bot)
        rec_old = plugin.group_admin.record_group_message(ev_old)
        rec_old.inspected = True

        # 第 2、3 条：拆字前半截已在上一轮标为已检
        ev_p1 = make_group_event([Plain("badad88")], sender=TARGET, role="member", msg_id="8102", bot=bot)
        rec_p1 = plugin.group_admin.record_group_message(ev_p1)
        rec_p1.inspected = True
        ev_p2 = make_group_event([Plain(".")], sender=TARGET, role="member", msg_id="8103", bot=bot)
        rec_p2 = plugin.group_admin.record_group_message(ev_p2)
        rec_p2.inspected = True

        # 第 4、5 条：拆字后半截，拼接成 badad88.com 时立刻命中拆字触发器
        ev_p3 = make_group_event([Plain("c")], sender=TARGET, role="member", msg_id="8104", bot=bot)
        rec_p3 = plugin.group_admin.record_group_message(ev_p3)
        joined_mid, urls_mid, _ = detect_split_burst_triggers(
            plugin.group_admin._recent_messages[GROUP], rec_p3, ["demo-allow.cc"], []
        )
        self.assertEqual(urls_mid, [])

        ev_p4 = make_group_event([Plain("om")], sender=TARGET, role="member", msg_id="8105", bot=bot)
        rec_p4 = plugin.group_admin.record_group_message(ev_p4)
        joined_full, urls_full, _ = detect_split_burst_triggers(
            plugin.group_admin._recent_messages[GROUP], rec_p4, ["demo-allow.cc"], []
        )
        self.assertEqual(joined_full, "badad88.com")
        self.assertEqual(urls_full, ["badad88.com"])

        # 白名单域名被拆开也不应触发外链急检
        plugin.group_admin._recent_messages["999999"] = plugin.group_admin._recent_messages[GROUP].__class__(maxlen=50)
        for idx_w, frag in enumerate(("demo-allow", ".", "cc"), 1):
            ew = make_group_event([Plain(frag)], sender=TARGET, role="member", group="999999", msg_id=f"820{idx_w}", bot=bot)
            rw = plugin.group_admin.record_group_message(ew)
        _, urls_white, _ = detect_split_burst_triggers(
            plugin.group_admin._recent_messages["999999"], rw, ["demo-allow.cc"], []
        )
        self.assertEqual(urls_white, [])

        # 执行巡检：4 条拆字碎片应全部连带撤回，同一人仅禁言 1 次，且第 1 条无关旧消息毫发无伤
        actions = await plugin.group_admin.run_ad_patrol(GROUP, f"default:GroupMessage:{GROUP}", bot, urgent=True)
        self.assertEqual(len(actions), 4)
        deleted_ids = [
            call.kwargs["message_id"]
            for call in bot.call_action.await_args_list
            if call.kwargs.get("action") == "delete_msg"
        ]
        self.assertEqual(sorted(deleted_ids), [8102, 8103, 8104, 8105])
        self.assertNotIn(8101, deleted_ids)
        ban_calls = [
            call for call in bot.call_action.await_args_list if call.kwargs.get("action") == "set_group_ban"
        ]
        self.assertEqual(len(ban_calls), 1)
        self.assertEqual(ban_calls[0].kwargs["user_id"], int(TARGET))
        # 回复生成应合并为“撤回了 4 条拆字广告消息”
        self.assertIn("撤回了 4 条拆字广告消息", reply_provider.text_chat.await_args.kwargs["prompt"])

    async def test_get_qq_avatar_targets_multimodal_send_draw_ref_and_cooldown(self):
        """验证查看 QQ 头像：支持自己/免@成员/机器人/群头像、多模态返回、可选发原图、挂画图参考图及防刷屏冷却。"""
        import io
        from PIL import Image as PILImage
        from .group_admin import AVATAR_TOOL, build_group_avatar_urls, build_qq_avatar_urls

        self.assertIsNotNone(llm_tools.get_func(AVATAR_TOOL))

        # 构造一份真实有效的 JPEG 头像字节
        buf = io.BytesIO()
        PILImage.new("RGB", (128, 128), (90, 160, 240)).save(buf, format="JPEG")
        fake_jpeg = buf.getvalue()

        members = [
            {"user_id": int(OWNER), "nickname": "大主人", "card": "本群群主", "role": "owner"},
            {"user_id": int(MEMBER), "nickname": "阿明", "card": "阿明同学", "role": "member"},
            {"user_id": int(TARGET), "nickname": "小橘", "card": "小橘猫", "role": "member"},
        ]

        async def fake_action(action, **kw):
            if action == "get_group_member_list":
                return members
            if action == "get_group_info":
                return {"group_id": int(GROUP), "group_name": "测试趣味群"}
            return {"status": "ok"}

        bot = SimpleNamespace(call_action=AsyncMock(side_effect=fake_action))
        plugin = make_plugin(
            {
                "avatar_view_enabled": True,
                "avatar_view_cooldown_seconds": 30,
                "bot_aliases": ["小助手"],
            },
            context=SimpleNamespace(
                get_provider_by_id=lambda pid: None,
                get_using_provider_async=AsyncMock(return_value=None),
                persona_mgr=None,
            ),
        )

        fetched_urls = []

        async def fake_fetch(urls, timeout=8.0):
            fetched_urls.append(urls[0])
            return fake_jpeg, "image/jpeg", urls[0]

        with patch("astrbot_plugin_qq_group_fun.group_admin.fetch_qq_avatar_image", side_effect=fake_fetch):
            # 1. 普通成员免 @ 查群友「小橘」头像（默认不发原图到群里，返回多模态 CallToolResult）
            ev_member = make_group_event([Plain("看看小橘的头像")], sender=MEMBER, role="member", bot=bot)
            res1 = await plugin.get_qq_avatar(ev_member, target_name="小橘")
            self.assertEqual(fetched_urls[-1], build_qq_avatar_urls(TARGET)[0])
            self.assertTrue(hasattr(res1, "content"))
            self.assertEqual(len(res1.content), 2)
            self.assertEqual(res1.content[0].type, "text")
            self.assertIn("小橘猫", res1.content[0].text)
            self.assertIn("未向聊天发送原图", res1.content[0].text)
            self.assertEqual(res1.content[1].type, "image")
            self.assertEqual(res1.content[1].mimeType, "image/jpeg")
            # 未传 send_to_chat 时不会往群里发图
            sent_group_calls = [c for c in bot.call_action.await_args_list if c.kwargs.get("action") == "send_group_msg"]
            self.assertEqual(sent_group_calls, [])

            # 2. 同一普通成员冷却期内再次调用被拦截
            ev_cd = make_group_event([Plain("再看看我头像")], sender=MEMBER, role="member", bot=bot)
            res_cd = await plugin.get_qq_avatar(ev_cd, target_type="self")
            self.assertIsInstance(res_cd, str)
            self.assertIn("频繁", res_cd)

            # 3. 固定主人不受冷却限制：查看当前群头像 + 明确要求发原图到群
            ev_group = make_group_event([Plain("把咱们群头像发出来")], sender=OWNER, role="owner", bot=bot)
            res_group = await plugin.get_qq_avatar(ev_group, target_type="group", send_to_chat=True)
            self.assertEqual(fetched_urls[-1], build_group_avatar_urls(GROUP)[0])
            self.assertIn("测试趣味群", res_group.content[0].text)
            self.assertIn("已将高清头像原图发送到当前聊天中", res_group.content[0].text)
            sent_group_calls = [c for c in bot.call_action.await_args_list if c.kwargs.get("action") == "send_group_msg"]
            self.assertEqual(len(sent_group_calls), 1)
            self.assertTrue(sent_group_calls[0].kwargs["message"][0]["data"]["file"].startswith("base64://"))

            # 4. 固定主人按机器人别名看机器人自己头像
            ev_bot = make_group_event([Plain("小助手看看你自己的头像")], sender=OWNER, role="owner", bot=bot)
            res_bot = await plugin.get_qq_avatar(ev_bot, target_name="小助手")
            self.assertEqual(fetched_urls[-1], build_qq_avatar_urls(BOT)[0])
            self.assertIn("机器人自己的头像", res_bot.content[0].text)

            # 5. 要求基于自己头像改图（use_as_draw_reference=True）：自动把头像 Image 挂到本轮消息组件，不改动 raw_message
            ev_edit = make_group_event([Plain("帮我把我的头像改成赛博朋克风格")], sender=OWNER, role="owner", bot=bot)
            raw_before = dict(ev_edit.message_obj.raw_message)
            res_edit = await plugin.get_qq_avatar(ev_edit, target_type="self", use_as_draw_reference=True)
            self.assertEqual(fetched_urls[-1], build_qq_avatar_urls(OWNER)[0])
            self.assertIn("挂为本轮画图参考图", res_edit.content[0].text)
            self.assertEqual(ev_edit.message_obj.raw_message, raw_before)
            attached_imgs = [c for c in ev_edit.message_obj.message if isinstance(c, Image)]
            self.assertEqual(len(attached_imgs), 1)
            self.assertEqual(attached_imgs[0].url, build_qq_avatar_urls(OWNER)[0])

            # 6. 不允许通过陌生人 QQ 号越界查非本群陌生人头像
            ev_stranger = make_group_event([Plain("看看 999888777 的头像")], sender=OWNER, role="owner", bot=bot)
            res_stranger = await plugin.get_qq_avatar(ev_stranger, target_qq="999888777")
            self.assertIsInstance(res_stranger, str)
            self.assertIn("未能在本群定位到目标成员", res_stranger)

    async def test_bot_self_recall_works_even_outside_admin_whitelist_while_blocking_other_targets(self):
        """验证主人/管理可让机器人撤回自身近期消息（含非群管白名单群），同时严禁非白名单群撤回他人或普通成员指使。"""
        other_group = "200000099"
        history_msgs = [
            {"message_id": 60001, "time": 1000, "real_seq": 1, "sender": {"user_id": int(TARGET)}},
            {"message_id": 60002, "time": 1001, "real_seq": 2, "sender": {"user_id": int(BOT)}},
            {"message_id": 60003, "time": 1002, "real_seq": 3, "sender": {"user_id": int(BOT)}},
        ]

        async def fake_action(action, **kw):
            if action == "get_group_msg_history":
                return {"messages": history_msgs}
            return {"status": "ok"}

        bot = SimpleNamespace(call_action=AsyncMock(side_effect=fake_action))
        reply_provider = SimpleNamespace(
            text_chat=AsyncMock(return_value=SimpleNamespace(completion_text="好嘞，我把自己刚发的那两条撤回啦。"))
        )
        ctx = SimpleNamespace(
            get_provider_by_id=lambda pid: None,
            get_using_provider_async=AsyncMock(return_value=reply_provider),
            persona_mgr=None,
        )
        # other_group 不在 group_admin_whitelist 中（仅 GROUP 在白名单内）
        plugin = make_plugin({"group_admin_whitelist": [GROUP], "bot_aliases": ["小助手"]}, context=ctx)

        # 1. 非群管白名单群：主人让机器人撤回自己的最新 2 条消息 -> 允许并按时间从新到旧撤回 60003、60002
        ev_self = make_group_event([Plain("撤回你自己的消息")], sender=OWNER, role="member", group=other_group, bot=bot)
        await plugin.recall_qq_message(ev_self, target_qq="bot", count=2)
        self.assertEqual(ev_self.get_extra(ADMIN_RESULT_KEY), ("recall", "success"))
        deleted_ids = [
            c.kwargs["message_id"]
            for c in bot.call_action.await_args_list
            if c.kwargs.get("action") == "delete_msg"
        ]
        self.assertEqual(deleted_ids, [60003, 60002])

        # 2. 非群管白名单群：尝试撤回他人消息 -> 仍严格拦截
        bot.call_action.reset_mock()
        ev_other = make_group_event([Plain("撤回他的消息")], sender=OWNER, role="owner", group=other_group, bot=bot)
        await plugin.recall_qq_message(ev_other, target_qq=TARGET, count=1)
        self.assertEqual(ev_other.get_extra(ADMIN_RESULT_KEY), ("recall", "group_denied"))
        bot.call_action.assert_not_awaited()

        # 3. 普通成员尝试让机器人撤回自身消息 -> 权限拒绝
        ev_member = make_group_event([Plain("撤回你自己的消息")], sender=MEMBER, role="member", group=other_group, bot=bot)
        await plugin.recall_qq_message(ev_member, target_name="小助手", count=1)
        self.assertEqual(ev_member.get_extra(ADMIN_RESULT_KEY), ("recall", "permission_denied"))
        bot.call_action.assert_not_awaited()

        # 4. 非群管白名单群内，prepare_fun_tools 对固定主人保留 RECALL_TOOL（其他群管工具仍裁剪），对普通成员全部裁剪
        shared = ToolSet(tools=[FunctionTool(name=n, description="测试", parameters={}) for n in ADMIN_TOOLS])
        req_owner = SimpleNamespace(system_prompt="原人设", func_tool=shared)
        await plugin.prepare_fun_tools(ev_self, req_owner)
        self.assertIsNotNone(req_owner.func_tool.get_tool(RECALL_TOOL))
        self.assertIsNone(req_owner.func_tool.get_tool(BAN_TOOL))
        self.assertIn("撤回自身消息规则", req_owner.system_prompt)

        req_member = SimpleNamespace(system_prompt="原人设", func_tool=shared)
        await plugin.prepare_fun_tools(ev_member, req_member)
        self.assertIsNone(req_member.func_tool.get_tool(RECALL_TOOL))

    async def test_ad_patrol_first_offense_recalls_only_then_repeat_bans_and_persists_across_restart(self):
        """验证首犯强制仅撤回提醒、重启后仍记住并在 7 天内再发触发自主禁言/默认禁言兜底且跨群隔离。"""
        import os
        import tempfile

        other_group = "200000088"
        with tempfile.TemporaryDirectory() as tmpdir:
            store_file = os.path.join(tmpdir, "ad_offense_history.json")
            judge = SimpleNamespace(
                text_chat=AsyncMock(
                    return_value=SimpleNamespace(
                        completion_text=(
                            '{"action_needed": true, "reason": "发外部中转站推广", "targets": ['
                            '{"msg_index": 1, "recall": false, "ban_minutes": 30, "reason": "外部推广外链"}]}'
                        )
                    )
                )
            )
            reply_provider = SimpleNamespace(
                text_chat=AsyncMock(
                    return_value=SimpleNamespace(completion_text="这次先帮你撤回提醒一下哦，再发就要禁言啦～")
                )
            )
            ctx = SimpleNamespace(
                get_provider_by_id=lambda pid: judge if pid == "judge-model" else None,
                get_using_provider_async=AsyncMock(return_value=reply_provider),
                persona_mgr=SimpleNamespace(
                    get_default_persona_v3=AsyncMock(return_value={"prompt": "你是温柔的群助手"})
                ),
            )
            bot = SimpleNamespace(call_action=AsyncMock(return_value={"group_name": "测试交流群"}))
            base_cfg = {
                "ad_patrol_enabled": True,
                "ad_patrol_group_whitelist": [GROUP, other_group],
                "ad_patrol_first_offense_recall_only": True,
                "ad_patrol_offense_reset_hours": 168,
                "ban_default_minutes": 10,
                "ad_patrol_max_ban_minutes": 1440,
                "_ad_patrol_offense_storage_path": store_file,
            }

            # 1. 第 1 次违规：即使判断模型给了 ban_minutes=30 且漏写 recall=true，仍强制只撤回不禁言
            plugin1 = make_plugin(base_cfg, context=ctx)
            ev1 = make_group_event([Plain("快来用 cheap-relay.ai")], sender=TARGET, role="member", msg_id="9101", bot=bot)
            plugin1.group_admin.record_group_message(ev1)
            actions1 = await plugin1.group_admin.run_ad_patrol(GROUP, f"default:GroupMessage:{GROUP}", bot, urgent=True)
            self.assertEqual(len(actions1), 1)
            self.assertTrue(actions1[0]["recalled"])
            self.assertEqual(actions1[0]["ban_seconds"], 0)
            self.assertTrue(actions1[0]["first_offense_warning"])
            self.assertEqual(actions1[0]["offense_count"], 1)
            bot.call_action.assert_any_await(action="delete_msg", message_id=9101)
            ban_calls_1 = [c for c in bot.call_action.await_args_list if c.kwargs.get("action") == "set_group_ban"]
            self.assertEqual(ban_calls_1, [])
            self.assertIn("首次违规", reply_provider.text_chat.await_args.kwargs["prompt"])
            self.assertIn("暂未禁言", reply_provider.text_chat.await_args.kwargs["prompt"])
            self.assertIn("再发就要禁言", reply_provider.text_chat.await_args.kwargs["prompt"])
            self.assertTrue(os.path.isfile(store_file))

            # 2. 模拟容器重启后重建插件实例：读取同一持久化文件，7 天内再发广告 -> 撤回并按模型时长禁言 45 分钟
            bot.call_action.reset_mock()
            reply_provider.text_chat.reset_mock()
            judge.text_chat = AsyncMock(
                return_value=SimpleNamespace(
                    completion_text=(
                        '{"action_needed": true, "reason": "再次发外部推广", "targets": ['
                        '{"msg_index": 1, "recall": true, "ban_minutes": 45, "reason": "再次推广外链"}]}'
                    )
                )
            )
            plugin2 = make_plugin(base_cfg, context=ctx)
            self.assertEqual(plugin2.group_admin.ad_offenses.count_recent(GROUP, TARGET), 1)
            ev2 = make_group_event([Plain("还是推荐 cheap-relay.ai")], sender=TARGET, role="member", msg_id="9102", bot=bot)
            plugin2.group_admin.record_group_message(ev2)
            actions2 = await plugin2.group_admin.run_ad_patrol(GROUP, f"default:GroupMessage:{GROUP}", bot, urgent=True)
            self.assertEqual(len(actions2), 1)
            self.assertTrue(actions2[0]["recalled"])
            self.assertEqual(actions2[0]["ban_seconds"], 45 * 60)
            self.assertFalse(actions2[0]["first_offense_warning"])
            self.assertEqual(actions2[0]["offense_count"], 2)
            # 确认已把历史违规次数告知判断模型
            self.assertIn("普通成员(待审|已违规1次)", judge.text_chat.await_args.kwargs["prompt"])
            bot.call_action.assert_any_await(action="delete_msg", message_id=9102)
            bot.call_action.assert_any_await(
                action="set_group_ban", group_id=int(GROUP), user_id=int(TARGET), duration=45 * 60
            )
            self.assertIn("近期第 2 次发广告", reply_provider.text_chat.await_args.kwargs["prompt"])

            # 3. 第 3 次违规但判断模型忘了给 ban_minutes（返回 0）-> 自动按 ban_default_minutes（10 分钟）兜底禁言
            bot.call_action.reset_mock()
            judge.text_chat = AsyncMock(
                return_value=SimpleNamespace(
                    completion_text=(
                        '{"action_needed": true, "reason": "屡教不改发广告", "targets": ['
                        '{"msg_index": 1, "recall": true, "ban_minutes": 0, "reason": "发广告"}]}'
                    )
                )
            )
            plugin3 = make_plugin(base_cfg, context=ctx)
            ev3 = make_group_event([Plain("再发一次 cheap-relay.ai")], sender=TARGET, role="member", msg_id="9103", bot=bot)
            plugin3.group_admin.record_group_message(ev3)
            actions3 = await plugin3.group_admin.run_ad_patrol(GROUP, f"default:GroupMessage:{GROUP}", bot, urgent=True)
            self.assertEqual(actions3[0]["ban_seconds"], 10 * 60)
            self.assertEqual(actions3[0]["offense_count"], 3)
            bot.call_action.assert_any_await(
                action="set_group_ban", group_id=int(GROUP), user_id=int(TARGET), duration=10 * 60
            )

            # 4. 跨群隔离：同一用户在另一个群仍视为首次，只撤回不禁言
            bot.call_action.reset_mock()
            judge.text_chat = AsyncMock(
                return_value=SimpleNamespace(
                    completion_text=(
                        '{"action_needed": true, "reason": "发广告", "targets": ['
                        '{"msg_index": 1, "recall": true, "ban_minutes": 20, "reason": "发外链"}]}'
                    )
                )
            )
            ev_other = make_group_event(
                [Plain("去另一个群发 cheap-relay.ai")], sender=TARGET, role="member", group=other_group, msg_id="9104", bot=bot
            )
            plugin3.group_admin.record_group_message(ev_other)
            actions_other = await plugin3.group_admin.run_ad_patrol(
                other_group, f"default:GroupMessage:{other_group}", bot, urgent=True
            )
            self.assertEqual(len(actions_other), 1)
            self.assertTrue(actions_other[0]["first_offense_warning"])
            self.assertEqual(actions_other[0]["ban_seconds"], 0)
            self.assertEqual(
                [c for c in bot.call_action.await_args_list if c.kwargs.get("action") == "set_group_ban"], []
            )

    async def test_ad_patrol_first_offense_split_burst_counts_once_and_window_expiry_resets(self):
        """验证首犯拆字连发合并仅算 1 次且不禁言、再犯拆字取最大建议禁言时长，以及 7 天过期重置与永久模式。"""
        import os
        import tempfile
        from .group_admin import AdOffenseStore

        with tempfile.TemporaryDirectory() as tmpdir:
            store_file = os.path.join(tmpdir, "offenses.json")
            bot = SimpleNamespace(call_action=AsyncMock(return_value={"group_name": "测试交流群"}))
            reply_provider = SimpleNamespace(
                text_chat=AsyncMock(return_value=SimpleNamespace(completion_text="拆字发外链先帮你撤啦，再发就禁言咯。"))
            )
            judge = SimpleNamespace(
                text_chat=AsyncMock(
                    return_value=SimpleNamespace(
                        completion_text=(
                            '{"action_needed": true, "reason": "拆字广告", "targets": ['
                            '{"msg_index": 1, "recall": true, "ban_minutes": 15, "reason": "拆字广告"},'
                            '{"msg_index": 2, "recall": true, "ban_minutes": 15, "reason": "拆字广告"},'
                            '{"msg_index": 3, "recall": true, "ban_minutes": 15, "reason": "拆字广告"}]}'
                        )
                    )
                )
            )
            ctx = SimpleNamespace(
                get_provider_by_id=lambda pid: judge if pid == "judge-model" else None,
                get_using_provider_async=AsyncMock(return_value=reply_provider),
                persona_mgr=None,
            )
            cfg = {
                "ad_patrol_enabled": True,
                "ad_patrol_group_whitelist": [GROUP],
                "ad_patrol_first_offense_recall_only": True,
                "ad_patrol_offense_reset_hours": 168,
                "ban_default_minutes": 10,
                "_ad_patrol_offense_storage_path": store_file,
            }
            plugin = make_plugin(cfg, context=ctx)
            for idx, txt in enumerate(("bad88", ".", "com"), 1):
                ev = make_group_event([Plain(txt)], sender=TARGET, role="member", msg_id=f"920{idx}", bot=bot)
                plugin.group_admin.record_group_message(ev)

            # 1. 首犯拆字 3 条：全部撤回，0 禁言，累计次数严格只记 1 次
            actions = await plugin.group_admin.run_ad_patrol(GROUP, f"default:GroupMessage:{GROUP}", bot, urgent=True)
            self.assertEqual(len(actions), 3)
            self.assertTrue(all(a["ban_seconds"] == 0 and a["first_offense_warning"] for a in actions))
            self.assertEqual(plugin.group_admin.ad_offenses.count_recent(GROUP, TARGET), 1)
            self.assertEqual(
                [c for c in bot.call_action.await_args_list if c.kwargs.get("action") == "set_group_ban"], []
            )
            self.assertIn("撤回了 3 条拆字广告消息", reply_provider.text_chat.await_args.kwargs["prompt"])

            # 2. 再犯拆字 2 条，前一条 ban_minutes=0、后一条 ban_minutes=25 -> 取最大建议值 25 分钟且只禁言 1 次
            bot.call_action.reset_mock()
            judge.text_chat = AsyncMock(
                return_value=SimpleNamespace(
                    completion_text=(
                        '{"action_needed": true, "reason": "再次拆字广告", "targets": ['
                        '{"msg_index": 4, "recall": true, "ban_minutes": 0, "reason": "拆字广告"},'
                        '{"msg_index": 5, "recall": true, "ban_minutes": 25, "reason": "拆字广告"}]}'
                    )
                )
            )
            for idx, txt in enumerate(("evil99", ".cc"), 4):
                ev = make_group_event([Plain(txt)], sender=TARGET, role="member", msg_id=f"920{idx}", bot=bot)
                plugin.group_admin.record_group_message(ev)
            actions2 = await plugin.group_admin.run_ad_patrol(GROUP, f"default:GroupMessage:{GROUP}", bot, urgent=True)
            self.assertEqual(len(actions2), 2)
            ban_calls = [c for c in bot.call_action.await_args_list if c.kwargs.get("action") == "set_group_ban"]
            self.assertEqual(len(ban_calls), 1)
            self.assertEqual(ban_calls[0].kwargs["duration"], 25 * 60)
            self.assertEqual(plugin.group_admin.ad_offenses.count_recent(GROUP, TARGET), 2)

            # 3. 7 天周期过期与永久模式验证
            t0 = 1_800_000_000.0
            store_exp = AdOffenseStore(
                {"ad_patrol_offense_reset_hours": 168, "_ad_patrol_offense_storage_path": os.path.join(tmpdir, "exp.json")}
            )
            self.assertEqual(store_exp.record_offense(GROUP, MEMBER, now=t0), 1)
            # 167 小时后仍在 7 天窗口内
            self.assertEqual(store_exp.count_recent(GROUP, MEMBER, now=t0 + 167 * 3600), 1)
            # 169 小时后已过 7 天，重新归零按首次处理
            self.assertEqual(store_exp.count_recent(GROUP, MEMBER, now=t0 + 169 * 3600), 0)

            # 设为 0（永久累计）时即使一年后依然记住
            store_perm = AdOffenseStore(
                {"ad_patrol_offense_reset_hours": 0, "_ad_patrol_offense_storage_path": os.path.join(tmpdir, "exp.json")}
            )
            self.assertEqual(store_perm.count_recent(GROUP, MEMBER, now=t0 + 365 * 86400), 1)

    async def test_mention_all_permissions_quota_and_single_turn_multi_action_combos(self):
        """验证 @全体成员 仅限固定主人/群主/管理员、发送前校验剩余次数，以及同轮组合多操作（艾特全体+群公告、撤回+禁言、同时禁言多人、跨工具防重复艾特全体）。"""
        target_b = "100000044"
        remain_state = {"can_at_all": True, "remain_at_all_count_for_group": 10, "remain_at_all_count_for_uin": 10}
        members = [
            {"user_id": int(OWNER), "nickname": "大主人", "card": "大主人", "role": "member"},
            {"user_id": int(ADMIN), "nickname": "管理A", "card": "管理A", "role": "admin"},
            {"user_id": int(TARGET), "nickname": "小捣蛋A", "card": "小捣蛋A", "role": "member"},
            {"user_id": int(target_b), "nickname": "小捣蛋B", "card": "小捣蛋B", "role": "member"},
        ]

        async def fake_action(action, **kw):
            if action == "get_group_at_all_remain":
                return dict(remain_state)
            if action == "get_group_member_list":
                return members
            if action == "get_group_member_info":
                uid = int(kw.get("user_id", 0))
                for m in members:
                    if m["user_id"] == uid:
                        return {**m, "group_id": int(GROUP)}
                return {"user_id": uid, "nickname": str(uid), "card": "", "role": "member"}
            if action == "get_group_msg_history":
                return {"messages": [{"message_id": 9901, "sender": {"user_id": int(TARGET)}}]}
            return {"status": "ok", "retcode": 0}

        bot = SimpleNamespace(call_action=AsyncMock(side_effect=fake_action))
        plugin = make_plugin({"owner_qq": OWNER, "group_admin_whitelist": [GROUP]})

        # 1. 普通成员严禁艾特全体成员（0 接口调用）
        ev_member = make_group_event([Plain("艾特全体成员开黑")], sender=MEMBER, role="member", bot=bot)
        res_mem = await plugin.mention_qq_group_all(ev_member, message="开黑啦")
        self.assertEqual(ev_member.get_extra(ADMIN_RESULT_KEY), ("mention_all", "permission_denied"))
        self.assertIn("仅限固定主人、本群群主或群管理员", res_mem)
        self.assertEqual(
            [c for c in bot.call_action.await_args_list if c.kwargs.get("action") == "send_group_msg"], []
        )

        # 2. 群管理员在同轮同时执行“@全体成员 + 发群公告”（用户真实组合场景）-> 两项均成功返回 str，且同群重复调用被拦
        ev_combo_admin = make_group_event(
            [Plain("你艾特下全体成员和群公告也发下面这段话：今晚十点维护")],
            sender=ADMIN,
            role="admin",
            bot=bot,
        )
        res_at = await plugin.mention_qq_group_all(ev_combo_admin, message="今晚十点维护")
        res_notice = await plugin.send_qq_group_notice(ev_combo_admin, content="今晚十点维护", pinned=True)
        self.assertIsInstance(res_at, str)
        self.assertIsInstance(res_notice, str)
        self.assertIn("真实艾特全体成员", res_at)
        self.assertIn("发布新群公告", res_notice)
        bot.call_action.assert_any_await(
            action="send_group_msg",
            group_id=int(GROUP),
            message=[{"type": "at", "data": {"qq": "all"}}, {"type": "text", "data": {"text": " "}}, {"type": "text", "data": {"text": "今晚十点维护"}}],
        )
        bot.call_action.assert_any_await(
            action="_send_group_notice",
            group_id=int(GROUP),
            content="今晚十点维护",
            pinned=1,
        )
        # 同轮再次调用 mention_qq_group_all 或 send_qq_group_notice -> 拦截防重复刷屏
        res_at_dup = await plugin.mention_qq_group_all(ev_combo_admin, message="重复通知")
        res_notice_dup = await plugin.send_qq_group_notice(ev_combo_admin, content="重复公告")
        self.assertIn("艾特过全体成员", res_at_dup)
        self.assertIn("发布过群公告", res_notice_dup)
        self.assertEqual(
            len([c for c in bot.call_action.await_args_list if c.kwargs.get("action") == "send_group_msg"]), 1
        )

        # 3. 本群群主允许艾特全体，且当剩余次数为 0 或无权限时提前如实拦截不瞎发
        bot.call_action.reset_mock()
        remain_state.update({"can_at_all": False, "remain_at_all_count_for_group": 0, "remain_at_all_count_for_uin": 0})
        ev_gowner = make_group_event([Plain("艾特全体")], sender="100000099", role="owner", bot=bot)
        res_no_quota = await plugin.mention_qq_group_all(ev_gowner, message="通知")
        self.assertEqual(ev_gowner.get_extra(ADMIN_RESULT_KEY), ("mention_all", "failed"))
        self.assertIn("次数已用完", res_no_quota)
        self.assertEqual(
            [c for c in bot.call_action.await_args_list if c.kwargs.get("action") == "send_group_msg"], []
        )

        # 4. 固定主人同轮跨工具防双发锁：先 mention_qq_group_all，再尝试 send_qq_group_message(at_target_qq='all') -> 第二次被拦
        bot.call_action.reset_mock()
        remain_state.update({"can_at_all": True, "remain_at_all_count_for_group": 5, "remain_at_all_count_for_uin": 5})
        ev_owner_combo = make_group_event([Plain("艾特全体并撤回禁言两人")], sender=OWNER, role="member", bot=bot)
        res_o_at = await plugin.mention_qq_group_all(ev_owner_combo, message="主人通知")
        self.assertIn("真实艾特全体成员", res_o_at)
        res_o_dup_all = await plugin.send_qq_group_message(ev_owner_combo, group_id=GROUP, message="再发一遍", at_target_qq="all")
        self.assertIn("艾特过全体成员", res_o_dup_all)
        self.assertEqual(
            len([c for c in bot.call_action.await_args_list if c.kwargs.get("action") == "send_group_msg"]), 1
        )

        # 5. 同轮组合：撤回 TARGET + 禁言 TARGET + 禁言 target_b（不同人均可执行，同人重复禁言被拦）
        res_rc = await plugin.recall_qq_message(ev_owner_combo, target_name="小捣蛋A", count=1)
        res_b1 = await plugin.ban_qq_member(ev_owner_combo, target_name="小捣蛋A", duration_seconds=600)
        res_b2 = await plugin.ban_qq_member(ev_owner_combo, target_name="小捣蛋B", duration_seconds=300)
        res_b1_dup = await plugin.ban_qq_member(ev_owner_combo, target_name="小捣蛋A", duration_seconds=600)
        self.assertIn("已成功撤回", res_rc)
        self.assertIn("禁言 10分钟", res_b1)
        self.assertIn("禁言 5分钟", res_b2)
        self.assertIn("切勿重复调用", res_b1_dup)
        ban_calls = [c for c in bot.call_action.await_args_list if c.kwargs.get("action") == "set_group_ban"]
        self.assertEqual(len(ban_calls), 2)
        bot.call_action.assert_any_await(action="delete_msg", message_id=9901)
        await plugin.group_admin.close()

    async def test_regular_member_voluntary_self_ban_cap_and_strict_bounds(self):
        """验证普通成员自愿禁言自己：允许按上限自禁、超上限自动截断，严禁禁言他人或自行解禁，关闭开关时拦截。"""
        def fake_action(action, **kw):
            if action == "get_group_member_info":
                uid = int(kw["user_id"])
                return {"user_id": uid, "group_id": int(GROUP), "nickname": f"群友{uid}", "card": "", "role": "member"}
            if action == "get_group_member_list":
                return [
                    {"user_id": int(MEMBER), "nickname": "落雪", "card": "落雪", "role": "member"},
                    {"user_id": int(TARGET), "nickname": "路人乙", "card": "路人乙", "role": "member"},
                ]
            return {"status": "ok", "retcode": 0}

        bot = SimpleNamespace(call_action=AsyncMock(side_effect=fake_action))
        plugin = make_plugin({"self_ban_enabled": True, "self_ban_max_minutes": 10})

        # 1. 普通成员主动求禁言自己 1 分钟 -> 成功执行
        ev_self = make_group_event([Plain("把我禁言一分钟")], sender=MEMBER, role="member", bot=bot)
        r_ok = await plugin.ban_qq_member(ev_self, target_qq="self", duration_seconds=60)
        self.assertEqual(ev_self.get_extra(ADMIN_RESULT_KEY), ("ban", "success"))
        self.assertIn("自愿禁言申请", r_ok)
        bot.call_action.assert_any_await(action="set_group_ban", group_id=int(GROUP), user_id=int(MEMBER), duration=60)

        # 2. 普通成员申请自禁 2 小时 -> 自动截断到单次自禁上限 10 分钟 (600s)
        bot.call_action.reset_mock()
        ev_cap = make_group_event([Plain("禁言我两小时")], sender=MEMBER, role="member", bot=bot)
        r_cap = await plugin.ban_qq_member(ev_cap, target_qq=MEMBER, duration_seconds=7200)
        self.assertEqual(ev_cap.get_extra(ADMIN_RESULT_KEY), ("ban", "success"))
        self.assertIn("单次自禁上限截断", r_cap)
        bot.call_action.assert_any_await(action="set_group_ban", group_id=int(GROUP), user_id=int(MEMBER), duration=600)

        # 3. 普通成员试图禁言别人（无论传 QQ、传昵称还是 @ 别人）-> 严格拒绝
        bot.call_action.reset_mock()
        ev_other = make_group_event([At(qq=TARGET), Plain(" 把他禁言一分钟")], sender=MEMBER, role="member", bot=bot)
        await plugin.ban_qq_member(ev_other, target_qq="self", duration_seconds=60)
        self.assertEqual(ev_other.get_extra(ADMIN_RESULT_KEY), ("ban", "permission_denied"))
        ev_other2 = make_group_event([Plain("把路人乙禁言一分钟")], sender=MEMBER, role="member", bot=bot)
        await plugin.ban_qq_member(ev_other2, target_name="路人乙", duration_seconds=60)
        self.assertEqual(ev_other2.get_extra(ADMIN_RESULT_KEY), ("ban", "permission_denied"))

        # 4. 普通成员试图给自己解禁（duration_seconds=0）-> 严格拒绝
        ev_unban = make_group_event([Plain("给我解禁")], sender=MEMBER, role="member", bot=bot)
        await plugin.ban_qq_member(ev_unban, target_qq="self", duration_seconds=0)
        self.assertEqual(ev_unban.get_extra(ADMIN_RESULT_KEY), ("ban", "permission_denied"))
        self.assertEqual(
            [c for c in bot.call_action.await_args_list if c.kwargs.get("action") == "set_group_ban"], []
        )

        # 5. 关闭 self_ban_enabled 开关 -> 普通成员自禁同样拦截
        plugin_off = make_plugin({"self_ban_enabled": False})
        ev_off = make_group_event([Plain("把我禁言一分钟")], sender=MEMBER, role="member", bot=bot)
        await plugin_off.ban_qq_member(ev_off, target_qq="self", duration_seconds=60)
        self.assertEqual(ev_off.get_extra(ADMIN_RESULT_KEY), ("ban", "permission_denied"))
        await plugin.group_admin.close()
        await plugin_off.group_admin.close()

    async def test_human_agency_mood_ban_silent_ignore_and_refusal(self):
        """验证活人感三件套：被惹烦自主短时禁言（带上限与防借刀）、自主已读不回（绝不吞主人）与自主拒绝提示。"""
        from astrbot.core.agent.tool import ToolSet
        from astrbot.core.message.message_event_result import MessageEventResult
        from .main import BAN_TOOL, SILENT_SUPPRESSED_KEY

        def fake_action(action, **kw):
            if action == "get_group_member_info":
                uid = int(kw["user_id"])
                role = "owner" if str(uid) == OWNER else "member"
                return {"user_id": uid, "group_id": int(GROUP), "nickname": f"群友{uid}", "card": "", "role": role}
            return {"status": "ok", "retcode": 0}

        bot = SimpleNamespace(call_action=AsyncMock(side_effect=fake_action))
        plugin = make_plugin(
            {
                "self_ban_enabled": False,
                "mood_ban_enabled": True,
                "mood_ban_max_minutes": 5,
                "silent_ignore_enabled": True,
                "autonomous_refusal_enabled": True,
            }
        )

        # 1. 开启情绪自主禁言（即使关闭自愿自禁）：普通群友反复刷屏惹烦机器人 -> 允许禁言当前普通群友，超 5 分钟上限自动截断到 300s
        ev_annoy = make_group_event([Plain("再放五遍嘛就五遍求你了")], sender=MEMBER, role="member", bot=bot)
        res_mood = await plugin.ban_qq_member(ev_annoy, target_qq="self", duration_seconds=900)
        self.assertEqual(ev_annoy.get_extra(ADMIN_RESULT_KEY), ("ban", "success"))
        self.assertIn("情绪禁言单次上限截断", res_mood)
        bot.call_action.assert_any_await(action="set_group_ban", group_id=int(GROUP), user_id=int(MEMBER), duration=300)

        # 2. 严防普通群友借刀禁言别人：即使开启 mood_ban，传别人 QQ 或 @别人求禁言仍严格拦截
        bot.call_action.reset_mock()
        ev_trick = make_group_event([At(qq=TARGET), Plain(" 把他禁言一分钟")], sender=MEMBER, role="member", bot=bot)
        await plugin.ban_qq_member(ev_trick, target_qq="self", duration_seconds=60)
        self.assertEqual(ev_trick.get_extra(ADMIN_RESULT_KEY), ("ban", "permission_denied"))
        ev_trick2 = make_group_event([Plain("好烦啊")], sender=MEMBER, role="member", bot=bot)
        await plugin.ban_qq_member(ev_trick2, target_qq=TARGET, duration_seconds=60)
        self.assertEqual(ev_trick2.get_extra(ADMIN_RESULT_KEY), ("ban", "permission_denied"))

        # 3. 自主已读不回：对普通群友输出 [不回复] -> 清空结果链不发送，记录时间线且不刷新热聊交互时间戳
        ev_silent = make_group_event([Plain("三遍不算刷屏吧")], sender=MEMBER, role="member", bot=bot)
        silent_res = MessageEventResult(chain=[Plain("[不回复]")])
        silent_res.use_t2i(False)
        silent_res.set_result_content_type = lambda *_: None
        silent_res.is_llm_result = lambda: True
        ev_silent.set_result(silent_res)
        await plugin.handle_silent_reply(ev_silent)
        self.assertTrue(ev_silent.get_extra(SILENT_SUPPRESSED_KEY))
        self.assertEqual(silent_res.chain, [])
        self.assertIsNone(ev_silent.get_result())
        self.assertIsNone(plugin.group_admin.get_last_bot_interaction(GROUP))

        # 4. 固定主人绝对保护：绝不对主人已读不回，仅剥除意外混入的标签
        ev_owner = make_group_event([Plain("在干嘛")], sender=OWNER, role="owner", bot=bot)
        owner_res = MessageEventResult(chain=[Plain("在呢主人 [不回复]")])
        owner_res.is_llm_result = lambda: True
        ev_owner.set_result(owner_res)
        await plugin.handle_silent_reply(ev_owner)
        self.assertFalse(ev_owner.get_extra(SILENT_SUPPRESSED_KEY, False))
        self.assertEqual("".join(p.text for p in owner_res.chain if isinstance(p, Plain)), "在呢主人")

        # 5. 验证 prepare_fun_tools 注入了与身份联动的自主拒绝、[不回复]、情绪自主禁言以及点歌/点赞/戳人拒绝联动提示，
        #    且开启自主拒绝时 ExplicitLikeTrigger 对普通群友放回主模型决定、对固定主人仍直通预执行。
        from astrbot.core.agent.tool import FunctionTool
        from .main import ExplicitLikeTrigger, LIKE_TOOL, MUSIC_PLAY_TOOL, POKE_TOOL

        ev_prompt = make_group_event([Plain("放首歌")], sender=MEMBER, role="member", bot=bot)
        req = SimpleNamespace(
            prompt="放首歌",
            system_prompt="人设",
            func_tool=ToolSet(
                tools=[
                    FunctionTool(name=BAN_TOOL, description="ban", parameters={}),
                    FunctionTool(name=LIKE_TOOL, description="like", parameters={}),
                    FunctionTool(name=POKE_TOOL, description="poke", parameters={}),
                    FunctionTool(name=MUSIC_PLAY_TOOL, description="music", parameters={}),
                ]
            ),
            extra_user_content_parts=[],
            image_urls=[],
        )
        await plugin.prepare_fun_tools(ev_prompt, req)
        self.assertIn("与身份联动的情绪自主短时禁言", req.system_prompt)
        self.assertIn("绝不是有求必应的免费工具人或点歌台", req.system_prompt)
        self.assertIn("提一个轻松无伤大雅的条件", req.system_prompt)
        self.assertIn("仅输出 [不回复]", req.system_prompt)
        self.assertIn("对「固定主人」永远温柔偏袒", req.system_prompt)
        self.assertIn("对「本群群主/管理员」保持礼貌分寸", req.system_prompt)
        self.assertIn("重复点同一首歌刷屏", req.system_prompt)
        self.assertIn("反复要赞", req.system_prompt)

        # 6. 验证使唤频次感知：非主人（含连环点歌的群主/普通群友）15分钟内连续使唤后注入动态压迫提示；固定主人绝不计入也不注入
        plugin.group_admin.record_favor_usage(GROUP, MEMBER, "点歌", is_owner=False)
        plugin.group_admin.record_favor_usage(GROUP, MEMBER, "点歌", is_owner=False)
        plugin.group_admin.record_favor_usage(GROUP, OWNER, "点歌", is_owner=True)
        req_busy = SimpleNamespace(
            prompt="再来一首晴天",
            system_prompt="人设",
            func_tool=ToolSet(tools=[FunctionTool(name=MUSIC_PLAY_TOOL, description="music", parameters={})]),
            extra_user_content_parts=[],
            image_urls=[],
        )
        await plugin.prepare_fun_tools(ev_prompt, req_busy)
        extra_joined = "\n".join(getattr(p, "text", "") for p in req_busy.extra_user_content_parts)
        self.assertIn("活人感状态参考", extra_joined)
        self.assertIn("点歌×2", extra_joined)
        self.assertIn("提一个有趣的小条件", extra_joined)

        req_owner_busy = SimpleNamespace(
            prompt="放首晴天",
            system_prompt="人设",
            func_tool=ToolSet(tools=[FunctionTool(name=MUSIC_PLAY_TOOL, description="music", parameters={})]),
            extra_user_content_parts=[],
            image_urls=[],
        )
        await plugin.prepare_fun_tools(ev_owner, req_owner_busy)
        owner_extra_joined = "\n".join(getattr(p, "text", "") for p in req_owner_busy.extra_user_content_parts)
        self.assertNotIn("活人感状态参考", owner_extra_joined)

        ExplicitLikeTrigger.config = dict(plugin.config)
        try:
            ev_like_member = make_group_event([Plain("给我点10个赞")], sender=MEMBER, role="member", bot=bot)
            ev_like_owner = make_group_event([Plain("给我点10个赞")], sender=OWNER, role="owner", bot=bot)
            self.assertFalse(ExplicitLikeTrigger().filter(ev_like_member, {}))
            self.assertTrue(ExplicitLikeTrigger().filter(ev_like_owner, {}))
        finally:
            ExplicitLikeTrigger.config = None
        await plugin.group_admin.close()

    async def test_contextual_poke_continuation_consecutive_pokes_and_three_layer_writeback(self):
        """复现连续对话后被戳与连续两人戳机器人：验证历史锚定、表情包识图、去模板引导、三层回写与纯表情补充注入。"""
        import asyncio
        from collections import defaultdict, deque
        import json
        import os
        import tempfile
        from PIL import Image as PILImage

        umo = f"default:GroupMessage:{GROUP}"
        # 构造模拟 AstrBot v4.29.4 的 GroupChatContext（含锁与 1:1 对齐的 _record_ids）。
        gcc_locks = {}
        fake_gcc = SimpleNamespace(
            raw_records=defaultdict(deque),
            _record_ids=defaultdict(deque),
            _get_lock=lambda key: gcc_locks.setdefault(key, asyncio.Lock()),
        )

        # 构造模拟 AstrBot v4.29.4 的 ConversationManager（history 为 JSON 字符串，含系统注入噪声待清洗）。
        stored_history = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "团子是一个人嘛"},
                    {"type": "text", "text": "<system_reminder>内部系统提醒</system_reminder>"},
                ],
            },
            {
                "role": "assistant",
                "content": [{"type": "text", "text": "团子才不是一个人呢，这不一堆人在群里吵着嘛。"}],
            },
        ]
        added_pairs = []

        async def fake_add_pair(cid, user_message, assistant_message):
            added_pairs.append((cid, user_message, assistant_message))
            stored_history.append(user_message)
            stored_history.append(assistant_message)

        fake_conv_mgr = SimpleNamespace(
            get_curr_conversation_id=AsyncMock(return_value="conv-1001"),
            get_conversation=AsyncMock(
                side_effect=lambda u, cid, create_if_not_exists=False: SimpleNamespace(
                    cid=cid, history=json.dumps(stored_history, ensure_ascii=False)
                )
            ),
            add_message_pair=AsyncMock(side_effect=fake_add_pair),
        )

        members = [
            {"user_id": int(MEMBER), "nickname": "小花", "card": "小花", "role": "member"},
            {"user_id": int(TARGET), "nickname": "小星", "card": "小星", "role": "member"},
            {"user_id": int(BOT), "nickname": "团子", "card": "团子", "role": "admin"},
        ]

        async def fake_action(action, **kw):
            if action == "get_group_member_info":
                uid = int(kw.get("user_id", 0))
                for m in members:
                    if m["user_id"] == uid:
                        return {**m, "group_id": int(GROUP)}
            return {"status": "ok", "retcode": 0}

        bot = SimpleNamespace(call_action=AsyncMock(side_effect=fake_action))
        reply_texts = iter([
            "团子不是嫌你们吵啦，是说大家一起热闹才开心嘛。",
            "小星也来凑热闹戳团子啦，刚刚还在哄小花呢。",
        ])
        reply_provider = SimpleNamespace(
            text_chat=AsyncMock(
                side_effect=lambda **kw: SimpleNamespace(completion_text=next(reply_texts))
            )
        )
        ctx = SimpleNamespace(
            get_using_provider_async=AsyncMock(return_value=reply_provider),
            persona_mgr=SimpleNamespace(
                get_default_persona_v3=AsyncMock(return_value={"prompt": "你是团子，平时自称团子。"})
            ),
            conversation_manager=fake_conv_mgr,
            get_config=lambda umo=None: {"provider_ltm_settings": {"group_message_max_cnt": 20}},
        )
        plugin = make_plugin(
            {
                "bot_aliases": ["团子"],
                "poke_interaction_enabled": True,
                "poke_back_probability": 100,
                "poke_reply_probability": 100,
                "poke_cooldown_seconds": 15,
            },
            context=ctx,
        )
        plugin.group_admin.bind_group_chat_context(fake_gcc)

        # 1. 记录团子上一句正常群聊回复（此时 raw_records 模拟已被 on_req_llm 清空）。
        prev_ev = make_group_event([Plain("团子是一个人嘛")], sender=MEMBER, role="member", msg_id="7001", bot=bot)
        prev_ev.get_result = lambda: SimpleNamespace(
            is_llm_result=lambda: True,
            chain=[Plain("团子才不是一个人呢，这不一堆人在群里吵着嘛。")],
        )
        await plugin.record_bot_group_reply(prev_ev)

        # 2. 小花发送“原来吵嘛”+ 委屈动画表情包，验证表情包 summary 被提取且图片被轻量缓存。
        fd, tmp_png = tempfile.mkstemp(suffix=".png")
        os.close(fd)
        try:
            PILImage.new("RGB", (48, 48), (220, 180, 150)).save(tmp_png, format="PNG")
            img_ev = make_group_event(
                [Plain("原来吵嘛"), Image.fromFileSystem(tmp_png)],
                sender=MEMBER,
                role="member",
                msg_id="7002",
                bot=bot,
                raw_extra={
                    "sender": {"user_id": int(MEMBER), "role": "member", "nickname": "小花", "card": "小花"},
                    "message": [
                        {"type": "text", "data": {"text": "原来吵嘛"}},
                        {"type": "image", "data": {"summary": "[动画表情]委屈", "sub_type": 1}},
                    ],
                },
            )
            rec_img = plugin.group_admin.record_group_message(img_ev)
            self.assertIn("原来吵嘛", rec_img.text)
            self.assertIn("[动画表情:委屈]", rec_img.text)

            # 3. 小花戳团子 -> 必须带入对话历史 contexts、含团子发言的 recent_context、委屈图与去模板指引，并三层回写。
            poke1 = make_group_event([], sender=MEMBER, role="member", bot=bot, with_send=True)
            poke1.message_obj.raw_message = {
                "post_type": "notice",
                "notice_type": "notify",
                "sub_type": "poke",
                "group_id": int(GROUP),
                "user_id": int(MEMBER),
                "target_id": int(BOT),
                "self_id": int(BOT),
            }
            poke1.stop_event = lambda: None
            await plugin.monitor_group_admin_events(poke1)

            call1_kw = reply_provider.text_chat.await_args_list[0].kwargs
            self.assertEqual(len(call1_kw["contexts"]), 2)
            self.assertEqual(call1_kw["contexts"][0]["content"], "团子是一个人嘛")
            self.assertNotIn("<system_reminder>", call1_kw["contexts"][0]["content"])
            self.assertIn("团子(你自己): 团子才不是一个人呢", call1_kw["prompt"])
            self.assertIn("原来吵嘛", call1_kw["prompt"])
            self.assertNotIn("（无额外文字）", call1_kw["prompt"])
            self.assertIn("严禁套用“戳我干嘛”", call1_kw["system_prompt"])
            self.assertTrue(call1_kw.get("image_urls"))

            # 三层回写断言：_recent_messages、GroupChatContext（长度严格 1:1）、ConversationManager。
            self.assertEqual(len(fake_gcc.raw_records[umo]), len(fake_gcc._record_ids[umo]))
            self.assertGreaterEqual(len(fake_gcc.raw_records[umo]), 2)
            self.assertEqual(len(added_pairs), 1)
            self.assertIn("团子不是嫌你们吵啦", added_pairs[0][2]["content"][0]["text"])

            # 4. 紧接着小星戳团子 -> 上下文已包含小花刚才的戳一戳和团子的回复，彻底消除割裂复读。
            poke2 = make_group_event([], sender=TARGET, role="member", bot=bot, with_send=True)
            poke2.message_obj.raw_message = {
                "post_type": "notice",
                "notice_type": "notify",
                "sub_type": "poke",
                "group_id": int(GROUP),
                "user_id": int(TARGET),
                "target_id": int(BOT),
                "self_id": int(BOT),
            }
            poke2.stop_event = lambda: None
            await plugin.monitor_group_admin_events(poke2)

            call2_kw = reply_provider.text_chat.await_args_list[1].kwargs
            self.assertIn("小花 戳了戳 团子", call2_kw["prompt"])
            self.assertIn("团子不是嫌你们吵啦", call2_kw["prompt"])
            self.assertEqual(len(fake_gcc.raw_records[umo]), len(fake_gcc._record_ids[umo]))
            self.assertEqual(len(added_pairs), 2)

            # 5. 小星发纯 QQ 表情（核心 GroupChatContext 会丢弃）-> prepare_fun_tools 精简补充至 extra_user_content_parts。
            face_only_ev = make_group_event([Face(id=271)], sender=TARGET, role="member", msg_id="7005", bot=bot)
            rec_face = plugin.group_admin.record_group_message(face_only_ev)
            self.assertTrue(rec_face.invisible_to_core_ctx)
            self.assertIn("[QQ表情:吃瓜]", rec_face.text)

            next_ev = make_group_event([Plain("你们聊啥呢")], sender=MEMBER, role="member", msg_id="7006", bot=bot)
            req = SimpleNamespace(
                prompt="你们聊啥呢",
                system_prompt="原人设",
                func_tool=ToolSet(tools=[]),
                extra_user_content_parts=[],
            )
            await plugin.prepare_fun_tools(next_ev, req)
            self.assertTrue(any("[QQ表情:吃瓜]" in p.text for p in req.extra_user_content_parts))
        finally:
            if os.path.exists(tmp_png):
                os.remove(tmp_png)
            await plugin.group_admin.close()

    async def test_bypass_writebacks_quote_extraction_ad_patrol_safety_and_degradation(self):
        """验证引用原文提取、旁路三层回写、广告巡检绝不误审机器人/系统通知，以及外部接口异常安全降级。"""
        from collections import defaultdict, deque

        umo = f"default:GroupMessage:{GROUP}"
        fake_gcc = SimpleNamespace(raw_records=defaultdict(deque), _record_ids=defaultdict(deque))
        conv_pairs = []
        broken_conv_mgr = SimpleNamespace(
            get_curr_conversation_id=AsyncMock(side_effect=RuntimeError("db temporary error")),
            add_message_pair=AsyncMock(side_effect=RuntimeError("db write failed")),
        )
        ok_conv_mgr = SimpleNamespace(
            get_curr_conversation_id=AsyncMock(return_value="conv-2002"),
            get_conversation=AsyncMock(return_value=SimpleNamespace(cid="conv-2002", history="[]")),
            add_message_pair=AsyncMock(side_effect=lambda **kw: conv_pairs.append(kw)),
        )

        bot = SimpleNamespace(
            call_action=AsyncMock(
                side_effect=lambda action, **kw: (
                    [{"group_id": int(GROUP), "group_name": "测试交流群"}]
                    if action == "get_group_list"
                    else {"status": "ok", "retcode": 0, "message_id": 88001}
                )
            )
        )
        ctx = SimpleNamespace(
            conversation_manager=ok_conv_mgr,
            get_config=lambda umo=None: {"provider_ltm_settings": {"group_message_max_cnt": 10}},
            get_provider_by_id=lambda pid: SimpleNamespace(
                text_chat=AsyncMock(
                    return_value=SimpleNamespace(completion_text='{"action_needed": false, "targets": []}')
                )
            ),
        )
        plugin = make_plugin({"bot_aliases": ["团子"], "ad_patrol_enabled": True}, context=ctx)
        plugin.group_admin.bind_group_chat_context(fake_gcc)

        # 1. 跨群发消息写回三层上下文，且后续引用该消息可自动反查出原发言人与原文。
        owner_ev = make_group_event([Plain("去测试群发消息")], sender=OWNER, role="owner", bot=bot)
        res_send = await plugin.send_qq_group_message(owner_ev, group_id=GROUP, message="大家早上好呀")
        self.assertIn("已成功向 QQ 群", res_send)
        self.assertEqual(len(fake_gcc.raw_records[umo]), len(fake_gcc._record_ids[umo]))
        self.assertEqual(len(conv_pairs), 1)
        self.assertIn("大家早上好呀", conv_pairs[0]["assistant_message"]["content"][0]["text"])

        # 群友引用刚才机器人发的消息（message_id=88001）且附带 @ 和表情。
        plugin.group_admin._known_names[MEMBER] = "小花"
        quote_ev = make_group_event(
            [Reply(id="88001"), At(qq=BOT), Plain(" 早上好"), Face(id=14)],
            sender=MEMBER,
            role="member",
            msg_id="88002",
            bot=bot,
        )
        rec_q = plugin.group_admin.record_group_message(quote_ev)
        self.assertIn('[引用 团子: "大家早上好呀"]', rec_q.text)
        self.assertIn("@团子", rec_q.text)
        self.assertIn("[QQ表情:微笑]", rec_q.text)

        # 2. 退群通知与戳一戳写入时间线，但广告巡检绝不会把机器人消息、通知或戳一戳当作待审候选。
        leave_ev = make_group_event(
            [],
            sender="666666666",
            post_type="notice",
            raw_extra={"notice_type": "group_decrease", "sub_type": "leave"},
            bot=bot,
        )
        await plugin.monitor_group_admin_events(leave_ev)
        plugin.group_admin.record_group_poke_event(
            GROUP, actor_qq=MEMBER, actor_name="小花", target_qq=BOT, target_name="团子"
        )
        # 清空普通人类消息只留机器人/通知/戳一戳，广告巡检应直接跳过零处罚。
        plugin.group_admin._recent_messages[GROUP] = deque(
            [m for m in plugin.group_admin._recent_messages[GROUP] if m.is_bot or m.event_kind != "message"],
            maxlen=80,
        )
        patrol_res = await plugin.group_admin.run_ad_patrol(GROUP, umo, bot, urgent=True)
        self.assertEqual(patrol_res, [])

        # 3. ConversationManager / GroupChatContext 异常时优雅降级不抛异常。
        plugin.group_admin.context = SimpleNamespace(conversation_manager=broken_conv_mgr)
        plugin.group_admin.bind_group_chat_context(
            SimpleNamespace(raw_records=None, _record_ids=None)
        )
        rec_deg = await plugin.group_admin.record_bot_group_activity(
            group_id=GROUP,
            text="降级测试消息",
            umo=umo,
            sync_group_context=True,
            sync_conversation=True,
        )
        self.assertIsNotNone(rec_deg)
        self.assertIn("降级测试消息", plugin.group_admin.format_recent_messages(GROUP))
        await plugin.group_admin.close()


if __name__ == "__main__":
    unittest.main()
