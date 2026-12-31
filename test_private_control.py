"""验证主人私聊门禁、称呼触发、跨群群名解析、全功能远程遥控及群内撤回私发文字修复。"""

import io
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from PIL import Image as PILImage

from astrbot.api.message_components import Plain
from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot.core.provider.register import llm_tools

from .group_admin import (
    ADMIN_RESULT_KEY,
    ADMIN_TOOLS,
    AVATAR_TOOL,
    GET_NOTICE_TOOL,
    POKE_TOOL,
    PRIVATE_OWNER_CONTROL_KEY,
    QUERY_MEMBER_TOOL,
    READ_GROUP_MSGS_TOOL,
    READ_PRIVATE_MSGS_TOOL,
    RECALL_TOOL,
    SEND_GROUP_MSG_TOOL,
    SEND_PRIVATE_MSG_TOOL,
)
from .group_summary import SUMMARY_TOOL
from .main import LIKE_TOOL, QQGroupFunPlugin
from .music_player import MUSIC_LYRICS_TOOL, MUSIC_PLAY_TOOL
from .qq_account_ops import (
    MANAGE_BOT_PROFILE_TOOL,
    MANAGE_FRIENDS_TOOL,
    MANAGE_QZONE_TOOL,
)
from .recall_archive import RECALL_QUERY_TOOL, RecallArchiveService
from .test_group_admin import (
    BOT,
    GROUP,
    MEMBER,
    OWNER,
    TARGET,
    make_group_event,
    make_plugin,
)


def make_private_event(
    text: str,
    *,
    sender: str = OWNER,
    bot=None,
    stripped_message_str: str | None = None,
    with_send: bool = True,
):
    """构造隔离的 QQ 私聊事件，模拟 OneBot FriendMessage 原始载荷与 AstrBot 唤醒标记。"""
    parts = [Plain(text)] if text else []
    extras = {}
    results = {}
    raw = {
        "post_type": "message",
        "message_type": "private",
        "sub_type": "friend",
        "user_id": int(sender),
        "self_id": int(BOT),
        "sender": {"user_id": int(sender), "nickname": f"用户{sender[-2:]}"},
        "message_id": 990001,
    }
    msg_obj = SimpleNamespace(raw_message=raw, message=parts, message_id="990001")
    ev = SimpleNamespace(
        message_obj=msg_obj,
        message_str=text if stripped_message_str is None else stripped_message_str,
        unified_msg_origin=f"default:FriendMessage:{sender}",
        is_wake=False,
        is_at_or_wake_command=False,
        call_llm=False,
        _stopped=False,
        get_platform_name=lambda: "aiocqhttp",
        get_group_id=lambda: "",
        get_sender_id=lambda: sender,
        get_self_id=lambda: BOT,
        get_messages=lambda: parts,
        get_extra=lambda key, default=None: extras.get(key, default),
        set_extra=lambda key, value: extras.__setitem__(key, value),
        plain_result=lambda t: SimpleNamespace(text=t),
        chain_result=lambda segs: SimpleNamespace(chain=list(segs)),
        set_result=lambda value: results.__setitem__("result", value),
        get_result=lambda: results.get("result"),
        clear_result=lambda: results.pop("result", None),
        should_call_llm=lambda flag: setattr(ev, "call_llm", flag),
        stop_event=lambda: setattr(ev, "_stopped", True),
        is_stopped=lambda: ev._stopped,
        bot=bot,
    )
    if with_send:
        ev.send = AsyncMock()
    return ev


def _make_sample_jpeg() -> bytes:
    """生成最小有效 JPEG 字节，用于头像与撤回图测试。"""
    buf = io.BytesIO()
    PILImage.new("RGB", (64, 64), (100, 150, 220)).save(buf, format="JPEG")
    return buf.getvalue()


class PrivateControlTests(unittest.IsolatedAsyncioTestCase):
    async def test_private_gate_owner_only_and_alias_trigger_start_or_middle(self):
        """验证私聊门禁：非主人静默拦截、主人未叫称呼静默拦截、主人句首或句中叫称呼均可唤醒解锁控群。"""
        plugin = make_plugin(
            {
                "owner_qq": OWNER,
                "bot_aliases": ["小助手"],
                "private_control_enabled": True,
                "private_owner_only": True,
                "private_require_alias": True,
            }
        )

        # 1. 非主人即使叫了机器人称呼且已通过前缀唤醒，仍被强制静默拦截
        ev_stranger = make_private_event("小助手帮我查一下游戏群", sender=MEMBER)
        ev_stranger.is_wake = True
        ev_stranger.is_at_or_wake_command = True
        await plugin.gate_private_chat(ev_stranger)
        self.assertFalse(ev_stranger.is_wake)
        self.assertFalse(ev_stranger.is_at_or_wake_command)
        self.assertTrue(ev_stranger.call_llm)  # AstrBot 中 call_llm=True 表示跳过默认 LLM
        self.assertTrue(ev_stranger.is_stopped())
        self.assertFalse(ev_stranger.get_extra(PRIVATE_OWNER_CONTROL_KEY, False))

        # 2. 固定主人未叫机器人称呼 -> 静默拦截不响应
        ev_owner_no_alias = make_private_event("查一下游戏群撤回了什么", sender=OWNER)
        await plugin.gate_private_chat(ev_owner_no_alias)
        self.assertFalse(ev_owner_no_alias.is_wake)
        self.assertFalse(ev_owner_no_alias.is_at_or_wake_command)
        self.assertTrue(ev_owner_no_alias.call_llm)
        self.assertTrue(ev_owner_no_alias.is_stopped())
        self.assertFalse(ev_owner_no_alias.get_extra(PRIVATE_OWNER_CONTROL_KEY, False))

        # 3. 固定主人在句中提及称呼 -> 自动唤醒并解锁私聊遥控
        ev_owner_mid = make_private_event("帮我看下游戏群，小助手，刚才谁撤回了", sender=OWNER)
        await plugin.gate_private_chat(ev_owner_mid)
        self.assertTrue(ev_owner_mid.is_wake)
        self.assertTrue(ev_owner_mid.is_at_or_wake_command)
        self.assertFalse(ev_owner_mid.call_llm)  # call_llm=False 表示放行默认 LLM
        self.assertFalse(ev_owner_mid.is_stopped())
        self.assertTrue(ev_owner_mid.get_extra(PRIVATE_OWNER_CONTROL_KEY, False))

        # 4. 固定主人在句首提及称呼（即便 AstrBot 已把 message_str 里的前缀剥离）-> 正常唤醒
        ev_owner_start = make_private_event(
            "小助手看下游戏群公告", sender=OWNER, stripped_message_str="看下游戏群公告"
        )
        await plugin.gate_private_chat(ev_owner_start)
        self.assertTrue(ev_owner_start.is_wake)
        self.assertTrue(ev_owner_start.is_at_or_wake_command)
        self.assertFalse(ev_owner_start.call_llm)
        self.assertTrue(ev_owner_start.get_extra(PRIVATE_OWNER_CONTROL_KEY, False))

    async def test_prepare_fun_tools_private_owner_gets_all_tools_and_group_directory_while_stranger_stripped(self):
        """验证私聊工具裁剪：固定主人带称呼可拿到全套群工具与群目录，非主人私聊绝不暴露任何跨群工具。"""
        groups = [
            {"group_id": 200000001, "group_name": "测试交流群", "member_count": 50},
            {"group_id": 200000002, "group_name": "游戏同好交流群", "member_count": 88},
        ]
        bot = SimpleNamespace(call_action=AsyncMock(return_value=groups))
        plugin = make_plugin(
            {
                "owner_qq": OWNER,
                "bot_aliases": ["小助手"],
                "private_control_enabled": True,
                "private_require_alias": True,
                "recall_archive_enabled": True,
                "recall_archive_group_whitelist": ["200000002"],
                "group_admin_whitelist": ["200000001"],
            }
        )
        all_names = (
            LIKE_TOOL,
            *ADMIN_TOOLS,
            QUERY_MEMBER_TOOL,
            GET_NOTICE_TOOL,
            SUMMARY_TOOL,
            POKE_TOOL,
            SEND_GROUP_MSG_TOOL,
            READ_GROUP_MSGS_TOOL,
            SEND_PRIVATE_MSG_TOOL,
            READ_PRIVATE_MSGS_TOOL,
            MANAGE_FRIENDS_TOOL,
            MANAGE_BOT_PROFILE_TOOL,
            MANAGE_QZONE_TOOL,
            AVATAR_TOOL,
            RECALL_QUERY_TOOL,
            MUSIC_PLAY_TOOL,
            MUSIC_LYRICS_TOOL,
        )
        shared = ToolSet(tools=[FunctionTool(name=n, description="测试", parameters={}) for n in all_names])

        # 1. 固定主人私聊带称呼 -> 全套工具保留，且群目录注入在 extra_user_content_parts 中
        ev_owner = make_private_event("小助手看下游戏群", sender=OWNER, bot=bot)
        await plugin.gate_private_chat(ev_owner)
        req_owner = SimpleNamespace(system_prompt="原人设", func_tool=shared, extra_user_content_parts=[])
        await plugin.prepare_fun_tools(ev_owner, req_owner)
        for name in all_names:
            self.assertIsNotNone(req_owner.func_tool.get_tool(name), f"主人私聊缺少工具: {name}")
        self.assertIn("主人私聊远程遥控规则", req_owner.system_prompt)
        self.assertEqual(len(req_owner.extra_user_content_parts), 1)
        dir_text = req_owner.extra_user_content_parts[0].text
        self.assertIn("测试交流群(200000001)", dir_text)
        self.assertIn("游戏同好交流群(200000002)[已开撤回留存]", dir_text)

        # 2. 非主人私聊 -> 所有跨群查询与群管工具一律裁剪干净
        ev_member = make_private_event("小助手看下游戏群", sender=MEMBER, bot=bot)
        req_member = SimpleNamespace(system_prompt="原人设", func_tool=shared, extra_user_content_parts=[])
        await plugin.prepare_fun_tools(ev_member, req_member)
        for name in (LIKE_TOOL, *ADMIN_TOOLS, QUERY_MEMBER_TOOL, GET_NOTICE_TOOL, SUMMARY_TOOL, POKE_TOOL, SEND_GROUP_MSG_TOOL, READ_GROUP_MSGS_TOOL, SEND_PRIVATE_MSG_TOOL, READ_PRIVATE_MSGS_TOOL, MANAGE_FRIENDS_TOOL, MANAGE_BOT_PROFILE_TOOL, MANAGE_QZONE_TOOL, RECALL_QUERY_TOOL):
            self.assertIsNone(req_member.func_tool.get_tool(name), f"非主人私聊不应暴露工具: {name}")
        self.assertEqual(req_member.extra_user_content_parts, [])

    async def test_group_recall_private_mode_forwards_pure_text_and_reports_failure_honestly(self):
        """验证群内说“他撤回了什么私聊我”即使纯文字无图也会真正发私聊，失败时如实报错绝不谎称已发。"""
        with tempfile.TemporaryDirectory() as td:
            bot = SimpleNamespace(call_action=AsyncMock(return_value={"status": "ok", "retcode": 0}))
            plugin = make_plugin(
                {
                    "owner_qq": OWNER,
                    "recall_archive_enabled": True,
                    "recall_archive_group_whitelist": [GROUP],
                }
            )
            plugin.group_admin.recall_archive = RecallArchiveService(plugin.config, storage_dir=td)
            plugin.group_admin.recall_archive.stage_group_message(
                group_id=GROUP,
                message_id="55001",
                sender_qq=TARGET,
                sender_name="纯文字群友",
                text="一条纯文字撤回内容",
                image_components=[],
            )
            await plugin.group_admin.recall_archive.archive_recalled_message(
                group_id=GROUP,
                message_id="55001",
                sender_qq=TARGET,
                sender_name="纯文字群友",
            )

            # 1. 成功私聊转发纯文字撤回记录
            ev_ok = make_group_event([Plain("他撤回了什么私聊我")], sender=OWNER, role="owner", bot=bot)
            res_ok = await plugin.query_qq_recalled_messages(ev_ok, send_images="private")
            self.assertIsInstance(res_ok, str)
            self.assertIn("私聊送达状态：成功", res_ok)
            priv_calls = [c for c in bot.call_action.await_args_list if c.kwargs.get("action") == "send_private_msg"]
            self.assertEqual(len(priv_calls), 1)
            self.assertEqual(priv_calls[0].kwargs["user_id"], int(OWNER))
            self.assertIn("一条纯文字撤回内容", priv_calls[0].kwargs["message"])

            # 2. 私聊发送失败（例如未加好友 retcode != 0）时如实报告失败，严禁假称已私聊
            bot.call_action = AsyncMock(return_value={"status": "failed", "retcode": 1200, "wording": "不是好友"})
            res_fail = await plugin.query_qq_recalled_messages(ev_ok, send_images="private")
            self.assertIn("私聊送达状态：失败", res_fail)
            self.assertIn("不是好友", res_fail)
            await plugin.group_admin.close()

    async def test_private_owner_remote_control_by_group_name_across_all_features(self):
        """验证主人在私聊报群名关键词可远程查撤回、查成员、查公告、禁言、撤回、踢人、改昵称、发公告、全员禁言、戳人、点赞、看头像与拉群聊总结。"""
        remote_gid = "300000009"
        recall_gid = "300000010"
        groups = [
            {"group_id": int(remote_gid), "group_name": "测试大本营交流群", "member_count": 30},
            {"group_id": int(recall_gid), "group_name": "游戏同好交流群", "member_count": 40},
            {"group_id": 300000011, "group_name": "同名分群A", "member_count": 10},
            {"group_id": 300000012, "group_name": "同名分群B", "member_count": 10},
        ]
        members = [
            {"user_id": int(OWNER), "nickname": "大主人", "card": "大主人", "role": "owner"},
            {"user_id": int(TARGET), "nickname": "小捣蛋", "card": "小捣蛋同学", "role": "member"},
        ]

        async def fake_action(action, **kw):
            if action == "get_group_list":
                return groups
            if action == "get_group_member_list":
                return members
            if action == "get_group_member_info":
                uid = int(kw.get("user_id", 0))
                for m in members:
                    if m["user_id"] == uid:
                        return m
                return {"user_id": uid, "nickname": str(uid), "card": "", "role": "member"}
            if action == "_get_group_notice":
                return [{"notice_id": "n1", "sender_id": int(OWNER), "publish_time": 1700000000, "message": {"text": "今晚九点集合"}}]
            if action == "get_group_msg_history":
                return {
                    "messages": [
                        {"message_id": 70001, "time": 1700000001, "real_seq": 1, "sender": {"user_id": int(TARGET), "card": "小捣蛋"}, "message": [{"type": "text", "data": {"text": "哈哈哈哈今天打游戏"}}]},
                        {"message_id": 70002, "time": 1700000002, "real_seq": 2, "sender": {"user_id": int(OWNER), "card": "大主人"}, "message": [{"type": "text", "data": {"text": "准备开黑了"}}]},
                        {"message_id": 70003, "time": 1700000003, "real_seq": 3, "sender": {"user_id": int(TARGET), "card": "小捣蛋"}, "message": [{"type": "text", "data": {"text": "马上上号"}}]},
                    ]
                }
            return {"status": "ok", "retcode": 0}

        bot = SimpleNamespace(call_action=AsyncMock(side_effect=fake_action))
        summary_provider = SimpleNamespace(
            text_chat=AsyncMock(
                return_value=SimpleNamespace(
                    completion_text='{"title":"开黑日报","overview":"大家在约打游戏","topics":[{"name":"约开黑","summary":"商量上号","participants":["小捣蛋","大主人"]}],"highlights":[],"image_prompt":""}'
                )
            )
        )
        reply_provider = SimpleNamespace(
            text_chat=AsyncMock(return_value=SimpleNamespace(completion_text="好嘞，远程处理完啦～"))
        )
        ctx = SimpleNamespace(
            get_provider_by_id=lambda pid: summary_provider if pid == "judge-model" else None,
            get_using_provider_async=AsyncMock(return_value=reply_provider),
            persona_mgr=None,
        )

        with tempfile.TemporaryDirectory() as td:
            # 注意：remote_gid 刻意不在 group_admin_whitelist / summary_group_whitelist / group_whitelist 中，
            # 验证固定主人私聊远程遥控可跨白名单操作机器人所在的任意群；查撤回仍仅限 recall_archive_group_whitelist。
            plugin = make_plugin(
                {
                    "owner_qq": OWNER,
                    "bot_aliases": ["小助手"],
                    "private_control_enabled": True,
                    "private_owner_only": True,
                    "private_require_alias": True,
                    "group_admin_whitelist": [GROUP],
                    "group_whitelist": [GROUP],
                    "summary_group_whitelist": [GROUP],
                    "summary_output_mode": "text",
                    "recall_archive_enabled": True,
                    "recall_archive_group_whitelist": [recall_gid],
                },
                context=ctx,
            )
            plugin.group_admin.recall_archive = RecallArchiveService(plugin.config, storage_dir=td)
            plugin.group_admin.recall_archive.stage_group_message(
                group_id=recall_gid,
                message_id="88001",
                sender_qq=TARGET,
                sender_name="小捣蛋同学",
                text="偷偷发了张图",
                image_components=[f"base64://{__import__('base64').b64encode(_make_sample_jpeg()).decode()}"],
            )
            await plugin.group_admin.recall_archive.archive_recalled_message(
                group_id=recall_gid,
                message_id="88001",
                sender_qq=TARGET,
                sender_name="小捣蛋同学",
            )

            # 1. 重名群名模糊查询返回歧义提示，防止操作错群
            amb = await plugin.group_admin.resolve_target_group(bot, "同名分群")
            self.assertEqual(amb.status, "ambiguous")
            self.assertEqual(len(amb.candidates), 2)

            # 2. 私聊按群名关键词“游戏群”查撤回并私发撤回原图
            ev_recall_q = make_private_event("小助手看下游戏群小捣蛋撤回了什么发我下", sender=OWNER, bot=bot)
            await plugin.gate_private_chat(ev_recall_q)
            res_rq = await plugin.query_qq_recalled_messages(
                ev_recall_q, target_name="小捣蛋", group_id="游戏群", send_images="private"
            )
            self.assertTrue(hasattr(res_rq, "content"))
            self.assertIn("偷偷发了张图", res_rq.content[0].text)
            self.assertIn("已将这 1 张撤回原图发送到你的私聊", res_rq.content[0].text)

            # 3. 查撤回仍仅限开了撤回留存的群：查询未开启撤回留存的“大本营群”应准确提示未在撤回留存白名单中
            res_rq_unarchived = await plugin.query_qq_recalled_messages(
                ev_recall_q, group_id="大本营"
            )
            self.assertIsInstance(res_rq_unarchived, str)
            self.assertIn("未在撤回图文留存白名单中", res_rq_unarchived)

            # 4. 私聊跨群查成员、查公告（按群名“大本营群”，无需在白名单）
            res_mem = await plugin.query_qq_member(ev_recall_q, query="小捣蛋", group_id="大本营群")
            self.assertIn(TARGET, res_mem)
            res_notice = await plugin.get_qq_group_notice(ev_recall_q, group_id="大本营群")
            self.assertIn("今晚九点集合", res_notice)

            # 5. 私聊跨群执行禁言、改昵称、发公告、全员禁言、撤回、踢人、戳一戳、主页点赞
            ev_ban = make_private_event("小助手把大本营群的小捣蛋禁言10分钟", sender=OWNER, bot=bot)
            await plugin.gate_private_chat(ev_ban)
            await plugin.ban_qq_member(ev_ban, target_name="小捣蛋", duration_seconds=600, group_id="大本营群")
            self.assertEqual(ev_ban.get_extra(ADMIN_RESULT_KEY), ("ban", "success"))
            bot.call_action.assert_any_await(action="set_group_ban", group_id=int(remote_gid), user_id=int(TARGET), duration=600)

            ev_card = make_private_event("小助手把大本营群小捣蛋改名测试员", sender=OWNER, bot=bot)
            await plugin.gate_private_chat(ev_card)
            await plugin.set_qq_group_card(ev_card, target_name="小捣蛋", card="测试员", group_id="大本营群")
            self.assertEqual(ev_card.get_extra(ADMIN_RESULT_KEY), ("set_card", "success"))
            bot.call_action.assert_any_await(action="set_group_card", group_id=int(remote_gid), user_id=int(TARGET), card="测试员")

            ev_sn = make_private_event("小助手在大本营群发公告", sender=OWNER, bot=bot)
            await plugin.gate_private_chat(ev_sn)
            await plugin.send_qq_group_notice(ev_sn, content="远程测试公告", group_id="大本营群")
            self.assertEqual(ev_sn.get_extra(ADMIN_RESULT_KEY), ("send_notice", "success"))
            bot.call_action.assert_any_await(action="_send_group_notice", group_id=int(remote_gid), content="远程测试公告")

            ev_wb = make_private_event("小助手大本营群开全员禁言", sender=OWNER, bot=bot)
            await plugin.gate_private_chat(ev_wb)
            await plugin.set_qq_group_whole_ban(ev_wb, enable=True, group_id="大本营群")
            self.assertEqual(ev_wb.get_extra(ADMIN_RESULT_KEY), ("whole_ban", "success"))
            bot.call_action.assert_any_await(action="set_group_whole_ban", group_id=int(remote_gid), enable=True)

            ev_rc = make_private_event("小助手撤回大本营群小捣蛋最新一条消息", sender=OWNER, bot=bot)
            await plugin.gate_private_chat(ev_rc)
            await plugin.recall_qq_message(ev_rc, target_name="小捣蛋", count=1, group_id="大本营群")
            self.assertEqual(ev_rc.get_extra(ADMIN_RESULT_KEY), ("recall", "success"))
            bot.call_action.assert_any_await(action="delete_msg", message_id=70003)

            ev_poke = make_private_event("小助手去大本营群戳一下小捣蛋", sender=OWNER, bot=bot)
            await plugin.gate_private_chat(ev_poke)
            await plugin.poke_qq_member(ev_poke, target_name="小捣蛋", group_id="大本营群")
            self.assertEqual(ev_poke.get_extra(ADMIN_RESULT_KEY), ("poke", "success"))
            bot.call_action.assert_any_await(action="group_poke", group_id=int(remote_gid), user_id=int(TARGET))

            # 5.5 私聊先只读拉取目标群最新上下文（默认联动 AstrBot group_message_max_cnt + 附带最新图片画面），再引用回复并真正 @ 群友
            bot.call_action.reset_mock()
            fake_ctx_jpg = _make_sample_jpeg()
            history_with_img = {
                "messages": [
                    {
                        "message_id": 71001,
                        "time": 1700000101,
                        "real_seq": 1,
                        "sender": {"user_id": int(BOT), "card": "小助手"},
                        "message": [{"type": "at", "data": {"qq": TARGET}}, {"type": "text", "data": {"text": "来玩游戏嘛"}}],
                    },
                    {
                        "message_id": 71002,
                        "time": 1700000102,
                        "real_seq": 2,
                        "sender": {"user_id": int(TARGET), "card": "小捣蛋"},
                        "message": [{"type": "text", "data": {"text": "这绝对是真人发的"}}],
                    },
                    {
                        "message_id": 71003,
                        "time": 1700000103,
                        "real_seq": 3,
                        "sender": {"user_id": int(TARGET), "card": "小捣蛋"},
                        "message": [{"type": "image", "data": {"url": "https://example.invalid/reaction.jpg"}}],
                    },
                ]
            }
            orig_fake_action = bot.call_action.side_effect

            async def fake_action_with_img(action, **kw):
                if action == "get_group_msg_history" and int(kw.get("group_id", 0)) == int(recall_gid):
                    return history_with_img
                return await orig_fake_action(action, **kw)

            bot.call_action = AsyncMock(side_effect=fake_action_with_img)
            # 模拟 AstrBot 配置文件为该群配置了 group_message_max_cnt=2
            ctx.get_config = lambda umo=None: {"provider_ltm_settings": {"group_message_max_cnt": 2}}
            ev_read = make_private_event("小助手你回复一下游戏群里他刚说的话", sender=OWNER, bot=bot)
            await plugin.gate_private_chat(ev_read)
            with patch(
                "astrbot_plugin_qq_group_fun.group_admin.fetch_qq_avatar_image",
                AsyncMock(return_value=(fake_ctx_jpg, "image/jpeg", "https://example.invalid/reaction.jpg")),
            ):
                res_ctx = await plugin.read_qq_group_messages(ev_read, group_id="游戏群")
            self.assertTrue(hasattr(res_ctx, "content"))
            self.assertEqual(len(res_ctx.content), 2)
            # 受 AstrBot group_message_max_cnt=2 控制，只返回最新 2 条（71002 与 71003），不返回旧的 71001
            self.assertIn("这绝对是真人发的", res_ctx.content[0].text)
            self.assertIn("msg_id=71002", res_ctx.content[0].text)
            self.assertIn("[附带图片: 图1(最新)]", res_ctx.content[0].text)
            self.assertNotIn("msg_id=71001", res_ctx.content[0].text)
            self.assertEqual(res_ctx.content[1].type, "image")
            # 恢复完整默认历史，并验证带着 reply_message_id 引用回复 + 真 @ + QQ 表情 + 顺手戳一下
            ctx.get_config = lambda umo=None: {"provider_ltm_settings": {"group_message_max_cnt": 20}}
            bot.call_action = AsyncMock(side_effect=orig_fake_action)

            ev_say = make_private_event("小助手去游戏群艾特一下小捣蛋，求求和主人一起玩游戏", sender=OWNER, bot=bot)
            await plugin.gate_private_chat(ev_say)
            res_say = await plugin.send_qq_group_message(
                ev_say,
                group_id="游戏群",
                message="才不是真人啦，真是小助手本人替主人约你玩游戏[QQ表情:可爱]",
                at_target_name="小捣蛋",
                also_poke=True,
                reply_message_id="71002",
            )
            self.assertIsInstance(res_say, str)
            self.assertIn("已成功向 QQ 群", res_say)
            self.assertIn("小捣蛋", res_say)
            self.assertEqual(ev_say.get_extra(ADMIN_RESULT_KEY), ("send_group_msg", "success"))
            # 验证同轮第二次调用防重发锁直接拦截，绝不发第二遍
            res_say_dup = await plugin.send_qq_group_message(ev_say, group_id="游戏群", message="重复发送")
            self.assertIn("不要重复发送", res_say_dup)
            bot.call_action.assert_any_await(action="group_poke", group_id=int(recall_gid), user_id=int(TARGET))
            say_calls = [c for c in bot.call_action.await_args_list if c.kwargs.get("action") == "send_group_msg"]
            self.assertEqual(len(say_calls), 1)
            self.assertEqual(say_calls[0].kwargs["group_id"], int(recall_gid))
            sent_segs = say_calls[0].kwargs["message"]
            self.assertEqual(sent_segs[0], {"type": "reply", "data": {"id": "71002"}})
            self.assertEqual(sent_segs[1], {"type": "at", "data": {"qq": TARGET}})
            self.assertIn({"type": "face", "data": {"id": 21}}, sent_segs)
            self.assertTrue(any(s.get("type") == "text" and "才不是真人啦" in s.get("data", {}).get("text", "") for s in sent_segs))

            # 固定主人通过跨群发消息显式 @全体成员 -> 真实发送 qq='all'，并支持同轮再发群公告组合执行
            ev_at_all = make_private_event("小助手去游戏群艾特全体并同时发群公告", sender=OWNER, bot=bot)
            await plugin.gate_private_chat(ev_at_all)
            res_at_all = await plugin.send_qq_group_message(ev_at_all, group_id="游戏群", message="今晚集合", at_target_qq="all")
            self.assertEqual(ev_at_all.get_extra(ADMIN_RESULT_KEY), ("send_group_msg", "success"))
            self.assertIn("全体成员", res_at_all)
            res_combo_n = await plugin.send_qq_group_notice(ev_at_all, content="今晚集合", group_id="游戏群")
            self.assertIn("发布新群公告", res_combo_n)
            # 同轮同群再调用 mention_qq_group_all 被跨工具防重锁拦截
            res_dup_ma = await plugin.mention_qq_group_all(ev_at_all, message="重复全体", group_id="游戏群")
            self.assertIn("艾特过全体成员", res_dup_ma)

            ev_kick = make_private_event("小助手把大本营群的小捣蛋踢了", sender=OWNER, bot=bot)
            await plugin.gate_private_chat(ev_kick)
            await plugin.kick_qq_member(ev_kick, target_name="小捣蛋", group_id="大本营群")
            self.assertEqual(ev_kick.get_extra(ADMIN_RESULT_KEY), ("kick", "success"))
            bot.call_action.assert_any_await(action="set_group_kick", group_id=int(remote_gid), user_id=int(TARGET), reject_add_request=False)

            ev_like = make_private_event("小助手给大本营群的小捣蛋点5个赞", sender=OWNER, bot=bot)
            await plugin.gate_private_chat(ev_like)
            await plugin.like_qq_homepage(ev_like, target_name="小捣蛋", times=5, group_id="大本营群")
            bot.call_action.assert_any_await(action="send_like", user_id=int(TARGET), times=5)

            # 6. 私聊远程拉取群聊总结 -> 总结直接发到主人私聊窗口（ev_sum.send），并返回摘要文本供主模型点评
            ev_sum = make_private_event("小助手总结下大本营群今天聊了啥", sender=OWNER, bot=bot)
            await plugin.gate_private_chat(ev_sum)
            res_sum = await plugin.summarize_qq_group_chat(ev_sum, group_id="大本营群")
            self.assertIsInstance(res_sum, str)
            self.assertEqual(ev_sum.get_extra(ADMIN_RESULT_KEY), ("summary", "success"))
            self.assertEqual(ev_sum.send.await_count, 1)  # 日报正文发到私聊，点评由主模型统一返回

            # 7. 私聊远程看群头像并要求发原图 -> 发到主人私聊，绝不发到目标群里
            bot.call_action.reset_mock()
            fake_jpg = _make_sample_jpeg()
            with patch(
                "astrbot_plugin_qq_group_fun.group_admin.fetch_qq_avatar_image",
                AsyncMock(return_value=(fake_jpg, "image/jpeg", f"https://p.qlogo.cn/gh/{remote_gid}/{remote_gid}/640")),
            ):
                ev_av = make_private_event("小助手把大本营群的群头像发我看看", sender=OWNER, bot=bot)
                await plugin.gate_private_chat(ev_av)
                res_av = await plugin.get_qq_avatar(ev_av, target_type="group", group_id="大本营群", send_to_chat=True)
                self.assertTrue(hasattr(res_av, "content"))
                self.assertEqual(
                    [c for c in bot.call_action.await_args_list if c.kwargs.get("action") == "send_group_msg"], []
                )
                priv_av = [c for c in bot.call_action.await_args_list if c.kwargs.get("action") == "send_private_msg"]
                self.assertEqual(len(priv_av), 1)
                self.assertEqual(priv_av[0].kwargs["user_id"], int(OWNER))

            # 8. 纵深防御：非主人即使绕过门禁直接调用私聊群管、跨群发消息或查群工具，也必须被强制拒绝且 0 操作
            bot.call_action.reset_mock()
            ev_bad = make_private_event("小助手把大本营群小捣蛋禁言", sender=MEMBER, bot=bot)
            await plugin.ban_qq_member(ev_bad, target_name="小捣蛋", duration_seconds=600, group_id="大本营群")
            self.assertEqual(ev_bad.get_extra(ADMIN_RESULT_KEY), ("ban", "permission_denied"))
            await plugin.send_qq_group_message(ev_bad, group_id="大本营群", message="冒充主人发消息", at_target_name="小捣蛋")
            self.assertEqual(ev_bad.get_extra(ADMIN_RESULT_KEY), ("send_group_msg", "permission_denied"))
            res_bad_read = await plugin.read_qq_group_messages(ev_bad, group_id="大本营群")
            self.assertIn("仅限固定主人", res_bad_read)
            res_bad_mem = await plugin.query_qq_member(ev_bad, query="小捣蛋", group_id="大本营群")
            self.assertIn("仅限固定主人", res_bad_mem)
            self.assertEqual(
                [c for c in bot.call_action.await_args_list if c.kwargs.get("action") in ("set_group_ban", "send_group_msg")], []
            )
            await plugin.group_admin.close()

    async def test_private_owner_send_private_message_temp_fallback_and_reply_receipt(self):
        """验证主人主动发私信（直发/表情/防重发/共同群临时会话兜底/失败如实告知/对方回私信静默转告主人/非主人拒绝）。"""
        shared_gid = "300000022"
        groups = [{"group_id": int(shared_gid), "group_name": "共同游戏群", "member_count": 20}]
        members = [
            {"user_id": int(OWNER), "nickname": "大主人", "card": "大主人", "role": "owner"},
            {"user_id": int(TARGET), "nickname": "测试好友", "card": "测试好友", "role": "member"},
        ]

        # 1. 普通好友私信直发成功 + QQ 表情 + 同轮防重发
        async def ok_action(action, **kw):
            if action == "get_stranger_info":
                return {"user_id": int(kw.get("user_id", 0)), "nickname": "测试好友"}
            return {"status": "ok", "retcode": 0, "data": {"message_id": 123}}

        bot_ok = SimpleNamespace(call_action=AsyncMock(side_effect=ok_action))
        plugin = make_plugin(
            {
                "owner_qq": OWNER,
                "bot_aliases": ["小助手"],
                "private_control_enabled": True,
                "private_owner_only": True,
                "private_require_alias": True,
            }
        )
        ev_dm = make_private_event(f"小助手给{TARGET}私信问吃饭了吗", sender=OWNER, bot=bot_ok)
        await plugin.gate_private_chat(ev_dm)
        res_dm = await plugin.send_qq_private_message(
            ev_dm, target_qq=TARGET, message="吃饭了吗，喜欢我吗[QQ表情:可爱]"
        )
        self.assertIn("已成功向", res_dm)
        self.assertIn(TARGET, res_dm)
        self.assertEqual(ev_dm.get_extra(ADMIN_RESULT_KEY), ("send_private_msg", "success"))
        dm_calls = [c for c in bot_ok.call_action.await_args_list if c.kwargs.get("action") == "send_private_msg"]
        self.assertEqual(len(dm_calls), 1)
        self.assertEqual(dm_calls[0].kwargs["user_id"], int(TARGET))
        self.assertIn({"type": "face", "data": {"id": 21}}, dm_calls[0].kwargs["message"])
        # 同轮第二次调用防重发
        res_dup = await plugin.send_qq_private_message(ev_dm, target_qq=TARGET, message="再发一遍")
        self.assertIn("不要重复发送", res_dup)

        # 2. 对方回复私信时：门禁依然拦截非主人（零模型消耗），同时自动转告主人并写入私信收件箱供主人查阅
        bot_ok.call_action.reset_mock()
        ev_reply = make_private_event("刚吃完啦，超喜欢的！", sender=TARGET, bot=bot_ok)
        ev_reply.is_wake = True
        ev_reply.is_at_or_wake_command = True
        await plugin.gate_private_chat(ev_reply)
        self.assertTrue(ev_reply.is_stopped())
        self.assertTrue(ev_reply.call_llm)
        fwd_calls = [c for c in bot_ok.call_action.await_args_list if c.kwargs.get("action") == "send_private_msg"]
        self.assertEqual(len(fwd_calls), 1)
        self.assertEqual(fwd_calls[0].kwargs["user_id"], int(OWNER))
        self.assertIn("【私信回复】", fwd_calls[0].kwargs["message"])
        self.assertIn("刚吃完啦，超喜欢的！", fwd_calls[0].kwargs["message"])

        ev_read_dm = make_private_event("小助手他回你私信了吗", sender=OWNER, bot=bot_ok)
        await plugin.gate_private_chat(ev_read_dm)
        inbox_text = await plugin.read_qq_private_messages(ev_read_dm, target_qq=TARGET)
        self.assertIn("吃饭了吗，喜欢我吗", inbox_text)
        self.assertIn("刚吃完啦，超喜欢的！", inbox_text)

        # 3. 非好友直发失败 -> 自动查找共同群尝试群临时会话兜底成功
        async def temp_fallback_action(action, **kw):
            if action == "get_group_list":
                return groups
            if action == "get_group_member_list":
                return members
            if action == "get_stranger_info":
                return {"user_id": int(kw.get("user_id", 0)), "nickname": "测试好友"}
            if action == "send_private_msg":
                if not kw.get("group_id"):
                    return {"status": "failed", "retcode": 1200, "wording": "不是好友"}
                return {"status": "ok", "retcode": 0}
            return {"status": "ok", "retcode": 0}

        bot_temp = SimpleNamespace(call_action=AsyncMock(side_effect=temp_fallback_action))
        ev_temp = make_private_event(f"小助手给{TARGET}私信", sender=OWNER, bot=bot_temp)
        await plugin.gate_private_chat(ev_temp)
        res_temp = await plugin.send_qq_private_message(ev_temp, target_qq=TARGET, message="临时会话打个招呼")
        self.assertIn("已成功向", res_temp)
        self.assertIn("临时会话", res_temp)
        self.assertEqual(ev_temp.get_extra(ADMIN_RESULT_KEY), ("send_private_msg", "success"))
        bot_temp.call_action.assert_any_await(
            action="send_private_msg",
            user_id=int(TARGET),
            group_id=int(shared_gid),
            message="临时会话打个招呼",
        )

        # 4. 好友直发与临时会话均失败 -> 如实返回失败，绝不谎称已发
        async def all_fail_action(action, **kw):
            if action == "get_group_list":
                return groups
            if action == "get_group_member_list":
                return members
            if action == "get_stranger_info":
                return {"user_id": int(kw.get("user_id", 0)), "nickname": "测试好友"}
            if action == "send_private_msg":
                return {"status": "failed", "retcode": 1200, "wording": "对方拒绝接收陌生人消息"}
            return {"status": "ok", "retcode": 0}

        bot_fail = SimpleNamespace(call_action=AsyncMock(side_effect=all_fail_action))
        ev_fail = make_private_event(f"小助手给{TARGET}私信", sender=OWNER, bot=bot_fail)
        await plugin.gate_private_chat(ev_fail)
        res_fail = await plugin.send_qq_private_message(ev_fail, target_qq=TARGET, message="测试失败")
        self.assertEqual(ev_fail.get_extra(ADMIN_RESULT_KEY), ("send_private_msg", "failed"))
        self.assertIn("失败", res_fail)
        self.assertIn("对方拒绝接收陌生人消息", res_fail)

        # 5. 非主人直接调用主动私信或读私信记录 -> 强制拒绝且零发出
        bot_ok.call_action.reset_mock()
        ev_stranger = make_private_event("给别人发私信", sender=MEMBER, bot=bot_ok)
        res_deny = await plugin.send_qq_private_message(ev_stranger, target_qq=TARGET, message="冒充")
        self.assertEqual(ev_stranger.get_extra(ADMIN_RESULT_KEY), ("send_private_msg", "permission_denied"))
        self.assertIn("仅限固定主人", res_deny)
        res_deny_read = await plugin.read_qq_private_messages(ev_stranger, target_qq=TARGET)
        self.assertIn("仅限固定主人", res_deny_read)
        self.assertEqual(bot_ok.call_action.await_count, 0)
        await plugin.group_admin.close()

    async def test_image_forwarding_for_group_message_private_dm_notice_and_mention_all(self):
        """验证主人把图片转发到群（含纯发图+@人、&amp;去重、高清原样字节）、先单独发图再下一句私信转发、发带图群公告与带图@全体成员。"""
        import base64
        from astrbot.api.message_components import Image

        # 生成一张 1024x512 的高清 PNG（确保不会像头像一样被压扁缩小成 640px JPEG）
        buf = io.BytesIO()
        PILImage.new("RGB", (1024, 512), (40, 120, 200)).save(buf, format="PNG")
        hd_png = buf.getvalue()
        expected_png_b64 = "base64://" + base64.b64encode(hd_png).decode("ascii")

        gid = "300000088"
        groups = [{"group_id": int(gid), "group_name": "游戏同好交流群", "member_count": 30}]
        members = [
            {"user_id": int(OWNER), "nickname": "大主人", "card": "大主人", "role": "owner"},
            {"user_id": int(TARGET), "nickname": "六花测试", "card": "六花花", "role": "member"},
        ]

        async def fake_action(action, **kw):
            if action == "get_group_list":
                return groups
            if action == "get_group_member_list":
                return members
            if action == "get_stranger_info":
                return {"user_id": int(kw.get("user_id", 0)), "nickname": "六花测试"}
            if action == "get_group_at_all_remain":
                return {"can_at_all": True, "remain_at_all_count_for_group": 10, "remain_at_all_count_for_uin": 10}
            return {"status": "ok", "retcode": 0, "data": {"message_id": 8888}}

        bot = SimpleNamespace(call_action=AsyncMock(side_effect=fake_action))
        plugin = make_plugin(
            {
                "owner_qq": OWNER,
                "bot_aliases": ["小助手"],
                "private_control_enabled": True,
                "private_owner_only": True,
                "private_require_alias": True,
                "group_admin_whitelist": [gid],
            }
        )

        # 1. 还原截图场景：主人私聊发“小助手把这张图片发给六花在游戏群里，艾特她”+ 原图（raw 与 Image.url 有 &amp; 差异，严格去重只发 1 张高清 PNG）
        ev_grp_img = make_private_event("小助手把这张图片发给六花在游戏群里，艾特她", sender=OWNER, bot=bot)
        ev_grp_img.message_obj.raw_message["message"] = [
            {"type": "text", "data": {"text": "小助手把这张图片发给六花在游戏群里，艾特她"}},
            {"type": "image", "data": {"url": "https://example.invalid/wall.png?a=1&amp;b=2"}},
        ]
        ev_grp_img.message_obj.message.append(Image(file="wall.png", url="https://example.invalid/wall.png?a=1&b=2"))
        await plugin.gate_private_chat(ev_grp_img)
        with patch.object(
            plugin.group_admin,
            "_download_raw_image_bytes_sync",
            return_value=(hd_png, "image/png"),
        ):
            res_g = await plugin.send_qq_group_message(
                ev_grp_img,
                group_id="游戏群",
                message="",
                at_target_name="六花",
                include_images=True,
            )
        self.assertIn("已成功向 QQ 群", res_g)
        self.assertIn("1 张图片", res_g)
        grp_calls = [c for c in bot.call_action.await_args_list if c.kwargs.get("action") == "send_group_msg"]
        self.assertEqual(len(grp_calls), 1)
        self.assertEqual(
            grp_calls[0].kwargs["message"],
            [{"type": "at", "data": {"qq": TARGET}}, {"type": "image", "data": {"file": expected_png_b64}}],
        )

        # 2. 先单独发图（不叫称呼）-> 下一句“小助手把刚才那张图私信发给六花” -> 自动取 5 分钟内缓存图私信发出！
        bot.call_action.reset_mock()
        ev_only_img = make_private_event("", sender=OWNER, bot=bot)
        ev_only_img.message_obj.raw_message["message"] = [
            {"type": "image", "data": {"url": "https://example.invalid/solo.png"}}
        ]
        ev_only_img.message_obj.message = [Image(file="solo.png", url="https://example.invalid/solo.png")]
        await plugin.gate_private_chat(ev_only_img)
        self.assertTrue(ev_only_img.is_stopped())  # 未叫称呼保持静默，但图片已被默默缓存

        ev_dm_prev = make_private_event("小助手把刚才那张图私信发给六花", sender=OWNER, bot=bot)
        await plugin.gate_private_chat(ev_dm_prev)
        with patch.object(
            plugin.group_admin,
            "_download_raw_image_bytes_sync",
            return_value=(hd_png, "image/png"),
        ):
            res_dm = await plugin.send_qq_private_message(
                ev_dm_prev,
                target_name="六花",
                group_id="游戏群",
                message="给你看张图",
                include_images=True,
            )
        self.assertIn("已成功向", res_dm)
        self.assertIn("1 张图片", res_dm)
        dm_calls = [c for c in bot.call_action.await_args_list if c.kwargs.get("action") == "send_private_msg"]
        self.assertEqual(len(dm_calls), 1)
        self.assertEqual(
            dm_calls[0].kwargs["message"],
            [{"type": "text", "data": {"text": "给你看张图"}}, {"type": "image", "data": {"file": expected_png_b64}}],
        )

        # 3. 带图发群公告 + 带图 @全体成员 同轮组合执行
        bot.call_action.reset_mock()
        ev_combo = make_private_event("小助手用刚才那张图去游戏群发群公告并艾特全体", sender=OWNER, bot=bot)
        await plugin.gate_private_chat(ev_combo)
        with patch.object(
            plugin.group_admin,
            "_download_raw_image_bytes_sync",
            return_value=(hd_png, "image/png"),
        ):
            res_n = await plugin.send_qq_group_notice(ev_combo, content="活动海报", group_id="游戏群", include_images=True)
            res_a = await plugin.mention_qq_group_all(ev_combo, message="看海报啦", group_id="游戏群", include_images=True)
        self.assertIn("含 1 张配图", res_n)
        self.assertIn("附带 1 张图片", res_a)
        bot.call_action.assert_any_await(
            action="_send_group_notice", group_id=int(gid), content="活动海报", image=expected_png_b64
        )
        bot.call_action.assert_any_await(
            action="send_group_msg",
            group_id=int(gid),
            message=[
                {"type": "at", "data": {"qq": "all"}},
                {"type": "text", "data": {"text": " "}},
                {"type": "text", "data": {"text": "看海报啦"}},
                {"type": "image", "data": {"file": expected_png_b64}},
            ],
        )
        await plugin.group_admin.close()

    async def test_schedule_qq_group_task_cross_year_parse_fire_and_permission(self):
        """验证准点定时群发工具：跨年时间解析、到点同时触发 @全体成员 + 发群公告 + 回报主人，取消与非主人严拒。"""
        import asyncio
        from datetime import datetime
        from .group_admin import (
            SCHEDULE_GROUP_TASK_TOOL,
            parse_schedule_run_at,
        )

        # 1. 跨年时间解析：12月31日 23:55 传入 "1月1日0点" / "01-01 00:00" / "今晚12点" / "00:00" 均应精确解析为次年 01-01 00:00:00
        ref_now = datetime(2026, 12, 31, 23, 55, 0)
        expected_ts = datetime(2027, 1, 1, 0, 0, 0).timestamp()
        for expr in ("1月1日0点", "1月1日 00:00", "01-01 00:00", "2027-01-01 00:00:00", "明天0点", "今晚12点", "00:00", "元旦零点"):
            ts, err = parse_schedule_run_at(expr, now=ref_now)
            self.assertEqual(err, "", f"expr={expr} failed: {err}")
            self.assertEqual(ts, expected_ts, f"expr={expr} parsed wrong time")

        gid = "300000088"

        async def _call_action(action="", **kwargs):
            if action == "get_group_list":
                return [{"group_id": int(gid), "group_name": "测试交流群"}]
            if action == "get_group_at_all_remain":
                return {"can_at_all": True, "remain_at_all_count_for_group": 10, "remain_at_all_count_for_uin": 10}
            return {"status": "ok", "retcode": 0, "data": {"message_id": 55501}}

        bot = SimpleNamespace(call_action=AsyncMock(side_effect=_call_action))
        plugin = make_plugin(
            {
                "owner_qq": OWNER,
                "private_control_enabled": True,
                "private_require_alias": True,
                "bot_aliases": ["小助手"],
                "_ad_patrol_offense_storage_path": ":memory:",
                "_private_inbox_storage_path": ":memory:",
                "_scheduled_tasks_storage_path": ":memory:",
            }
        )

        # 2. 非主人绝不允许创建定时任务，且 prepare_fun_tools 隐藏该工具
        non_owner_ev = make_group_event([Plain("帮我定时发公告")], sender=MEMBER, role="member", group=gid, bot=bot)
        req = SimpleNamespace(
            prompt="帮我定时发公告",
            system_prompt="",
            func_tool=ToolSet(tools=[FunctionTool(name=SCHEDULE_GROUP_TASK_TOOL, description="定时", parameters={})]),
            extra_user_content_parts=[],
        )
        await plugin.prepare_fun_tools(non_owner_ev, req)
        self.assertIsNone(req.func_tool.get_tool(SCHEDULE_GROUP_TASK_TOOL))
        denied = await plugin.schedule_qq_group_task(
            non_owner_ev,
            action="add",
            run_at="1秒后",
            group_id=gid,
            content="新年快乐",
            at_all=True,
            send_notice=True,
        )
        self.assertIn("权限不足", denied)
        self.assertEqual(len(plugin.group_admin._scheduled_tasks), 0)

        # 3. 固定主人私聊预约 1 秒后同时 @全体成员 + 发群公告，验证实际到点自动触发并私聊回报
        owner_ev = make_private_event("小助手定时发跨年祝福", sender=OWNER, bot=bot)
        await plugin.gate_private_chat(owner_ev)
        long_text = "辞旧迎新\n祝大家 2027 新年快乐！"
        added = await plugin.schedule_qq_group_task(
            owner_ev,
            action="add",
            run_at="1秒后",
            group_id="测试交流",
            content=long_text,
            at_all=True,
            send_notice=True,
        )
        self.assertIn("已成功设定准点定时任务", added)
        self.assertIn("@全体成员发送正文 + 发布群公告", added)

        listed = await plugin.schedule_qq_group_task(owner_ev, action="list")
        self.assertIn("测试交流群", listed)
        self.assertIn("@全体成员+群公告", listed)

        # 等待 1.3 秒让定时器真实触发
        await asyncio.sleep(1.3)
        self.assertEqual(len(plugin.group_admin._scheduled_tasks), 0)
        bot.call_action.assert_any_await(
            action="send_group_msg",
            group_id=int(gid),
            message=[
                {"type": "at", "data": {"qq": "all"}},
                {"type": "text", "data": {"text": " "}},
                {"type": "text", "data": {"text": long_text}},
            ],
        )
        bot.call_action.assert_any_await(
            action="_send_group_notice",
            group_id=int(gid),
            content=long_text,
        )
        # 验证向主人私聊发了执行回报
        private_receipts = [
            call.kwargs
            for call in bot.call_action.await_args_list
            if call.kwargs.get("action") == "send_private_msg"
        ]
        self.assertTrue(private_receipts)
        self.assertEqual(private_receipts[-1]["user_id"], int(OWNER))
        self.assertIn("定时群任务已执行", private_receipts[-1]["message"])

        # 4. 验证创建远期任务后取消功能
        added2 = await plugin.schedule_qq_group_task(
            owner_ev, action="add", run_at="10分钟后", group_id="测试交流", content="待取消通知"
        )
        self.assertIn("已成功设定准点定时任务", added2)
        cancelled = await plugin.schedule_qq_group_task(owner_ev, action="cancel", task_id="all")
        self.assertIn("已取消全部 1 个", cancelled)
        self.assertEqual(len(plugin.group_admin._scheduled_tasks), 0)
        await plugin.group_admin.close()


if __name__ == "__main__":
    unittest.main()
