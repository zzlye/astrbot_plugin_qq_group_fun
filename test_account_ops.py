"""验证好友申请通知、非主人私信全量转告主人、好友全套管理、机器人账号资料与 QQ 空间操作（全限固定主人）。"""

import base64
import io
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from PIL import Image as PILImage

from astrbot.api.message_components import Image, Plain, Reply
from astrbot.core.agent.tool import FunctionTool, ToolSet

from .group_admin import ADMIN_RESULT_KEY
from .qq_account_ops import resolve_online_status_preset
from .test_group_admin import BOT, MEMBER, OWNER, TARGET, make_plugin
from .test_private_control import make_private_event


def _sample_jpeg_bytes() -> bytes:
    """生成最小有效 JPEG 图片字节，供头像更换、空间配图与私信看图测试使用。"""
    buf = io.BytesIO()
    PILImage.new("RGB", (64, 64), (120, 180, 240)).save(buf, format="JPEG")
    return buf.getvalue()


def make_friend_request_event(user_id: str, flag: str, comment: str, *, bot=None):
    """构造 OneBot 好友添加申请事件（AstrBot 映射为 FRIEND_MESSAGE/PRIVATE_MESSAGE）。"""
    raw = {
        "post_type": "request",
        "request_type": "friend",
        "user_id": int(user_id),
        "self_id": int(BOT),
        "comment": comment,
        "flag": flag,
        "time": 1700001000,
    }
    msg_obj = SimpleNamespace(raw_message=raw, message=[], message_id="req-1")
    ev = SimpleNamespace(
        message_obj=msg_obj,
        message_str="",
        unified_msg_origin=f"default:FriendMessage:{user_id}",
        is_wake=True,
        is_at_or_wake_command=True,
        call_llm=False,
        _stopped=False,
        get_platform_name=lambda: "aiocqhttp",
        get_group_id=lambda: "",
        get_sender_id=lambda: user_id,
        get_self_id=lambda: BOT,
        get_messages=lambda: [],
        get_extra=lambda key, default=None: None,
        set_extra=lambda key, value: None,
        should_call_llm=lambda flag_val: setattr(ev, "call_llm", flag_val),
        stop_event=lambda: setattr(ev, "_stopped", True),
        is_stopped=lambda: ev._stopped,
        bot=bot,
    )
    return ev


class QQAccountOpsTests(unittest.IsolatedAsyncioTestCase):
    async def test_friend_request_notify_and_approve_reject_with_doubt_fallback(self):
        """验证收到好友申请立即私聊通知主人（附验证理由），主人可查看并同意/拒绝普通与可疑申请。"""
        doubt_list = [
            {
                "flag": "doubt_uid_abc",
                "uin": 100000099,
                "nick": "折叠用户",
                "source": "QQ号搜索",
                "msg": "加一下聊聊",
                "time": 1700001200,
                "type": "doubt",
            }
        ]

        async def fake_action(action, **kw):
            if action == "get_stranger_info":
                return {"user_id": int(kw["user_id"]), "nickname": "新朋友小明"}
            if action == "get_doubt_friends_add_request":
                return doubt_list
            return {"status": "ok", "retcode": 0}

        bot = SimpleNamespace(call_action=AsyncMock(side_effect=fake_action))
        plugin = make_plugin(
            {
                "owner_qq": OWNER,
                "bot_aliases": ["小助手"],
                "private_control_enabled": True,
                "friend_request_notify_owner": True,
            }
        )

        # 1. 收到好友申请 -> 阻止 LLM，并立刻私聊通知固定主人（带验证理由）；同 flag 不重复提醒
        ev_req = make_friend_request_event(TARGET, "flag_9001", "我是群里的小明呀", bot=bot)
        await plugin.gate_private_chat(ev_req)
        self.assertTrue(ev_req.is_stopped())
        self.assertTrue(ev_req.call_llm)
        notify_calls = [c for c in bot.call_action.await_args_list if c.kwargs.get("action") == "send_private_msg"]
        self.assertEqual(len(notify_calls), 1)
        self.assertEqual(notify_calls[0].kwargs["user_id"], int(OWNER))
        self.assertIn("新朋友小明", notify_calls[0].kwargs["message"])
        self.assertIn("我是群里的小明呀", notify_calls[0].kwargs["message"])

        # 重复推送同 flag 不再重复发通知
        await plugin.gate_private_chat(ev_req)
        notify_calls2 = [c for c in bot.call_action.await_args_list if c.kwargs.get("action") == "send_private_msg"]
        self.assertEqual(len(notify_calls2), 1)

        # 2. 主人查看待处理好友申请列表（同时展示普通申请与可疑折叠申请）
        ev_owner = make_private_event("小助手看看有哪些好友申请", sender=OWNER, bot=bot)
        await plugin.gate_private_chat(ev_owner)
        res_list = await plugin.manage_qq_friends(ev_owner, action="list_requests")
        self.assertIn("新朋友小明", res_list)
        self.assertIn("我是群里的小明呀", res_list)
        self.assertIn("折叠用户", res_list)
        self.assertIn("可疑/被过滤申请", res_list)

        # 3. 主人同意普通申请并顺手设备注
        res_app = await plugin.manage_qq_friends(
            ev_owner, action="approve_request", target_qq=TARGET, remark="小明同学"
        )
        self.assertIn("已成功同意", res_app)
        self.assertIn("小明同学", res_app)
        bot.call_action.assert_any_await(
            action="set_friend_add_request", flag="flag_9001", approve=True, remark="小明同学"
        )

        # 4. 主人尝试拒绝可疑申请 -> 如实提示协议端仅支持同意
        res_rej_doubt = await plugin.manage_qq_friends(
            ev_owner, action="reject_request", target_qq="100000099"
        )
        self.assertIn("仅提供同意接口", res_rej_doubt)

        # 5. 主人同意可疑申请并顺手改备注
        res_app_doubt = await plugin.manage_qq_friends(
            ev_owner, action="approve_request", target_qq="100000099", remark="可疑转正"
        )
        self.assertIn("已成功同意", res_app_doubt)
        bot.call_action.assert_any_await(
            action="set_doubt_friends_add_request", flag="doubt_uid_abc", approve=True
        )
        bot.call_action.assert_any_await(
            action="set_friend_remark", user_id="100000099", remark="可疑转正"
        )

        # 6. 再来一条普通申请 -> 主人拒绝
        ev_req2 = make_friend_request_event("100000088", "flag_9002", "推广广告", bot=bot)
        await plugin.gate_private_chat(ev_req2)
        res_rej = await plugin.manage_qq_friends(ev_owner, action="reject_request", target_qq="100000088")
        self.assertIn("已拒绝", res_rej)
        bot.call_action.assert_any_await(
            action="set_friend_add_request", flag="flag_9002", approve=False
        )
        await plugin.group_admin.close()

    async def test_all_unsolicited_private_messages_forwarded_to_owner_with_images_and_history_read(self):
        """验证任意非主人发私信（含文字与图片）都会静默拦截并第一时间转发给主人，且主人可拉取真实好友历史与看图。"""
        fake_jpg = _sample_jpeg_bytes()

        async def fake_action(action, **kw):
            if action == "get_friend_msg_history":
                return {
                    "messages": [
                        {
                            "time": 1700002001,
                            "real_seq": 1,
                            "sender": {"user_id": int(TARGET), "nickname": "路人小美"},
                            "message": [
                                {"type": "text", "data": {"text": "你好呀看看这张图"}},
                                {"type": "image", "data": {"url": "https://example.com/pic.jpg"}},
                            ],
                        },
                        {
                            "time": 1700002002,
                            "real_seq": 2,
                            "sender": {"user_id": int(BOT), "nickname": "小助手"},
                            "message": [{"type": "text", "data": {"text": "收到啦"}}],
                        },
                    ]
                }
            return {"status": "ok", "retcode": 0}

        bot = SimpleNamespace(call_action=AsyncMock(side_effect=fake_action))
        plugin = make_plugin(
            {
                "owner_qq": OWNER,
                "bot_aliases": ["小助手"],
                "private_control_enabled": True,
                "private_owner_only": True,
                "private_message_forward_to_owner": True,
            }
        )

        # 1. 未曾主动私信过的陌生人/好友发来图文私信 -> 静默拦截非主人 + 立即把文字和图片转发给固定主人
        ev_dm = make_private_event("在吗，给你发张截图", sender=TARGET, bot=bot)
        ev_dm.message_obj.message.append(Image(file="https://example.com/dm.jpg", url="https://example.com/dm.jpg"))
        ev_dm.is_wake = True
        ev_dm.is_at_or_wake_command = True
        with patch(
            "astrbot_plugin_qq_group_fun.group_admin.fetch_qq_avatar_image",
            AsyncMock(side_effect=RuntimeError("offline")),
        ):
            await plugin.gate_private_chat(ev_dm)
        self.assertTrue(ev_dm.is_stopped())
        self.assertTrue(ev_dm.call_llm)
        fwd_calls = [c for c in bot.call_action.await_args_list if c.kwargs.get("action") == "send_private_msg"]
        self.assertEqual(len(fwd_calls), 1)
        self.assertEqual(fwd_calls[0].kwargs["user_id"], int(OWNER))
        sent_msg = fwd_calls[0].kwargs["message"]
        self.assertIsInstance(sent_msg, list)
        self.assertIn("【收到私信】", sent_msg[0]["data"]["text"])
        self.assertIn("在吗，给你发张截图", sent_msg[0]["data"]["text"])
        self.assertEqual(sent_msg[1], {"type": "image", "data": {"file": "https://example.com/dm.jpg"}})

        # 2. 主人读取与该好友的真实历史私聊记录（走 get_friend_msg_history + 自动附带多模态图片）
        ev_owner = make_private_event(f"小助手看看和{TARGET}的私聊记录", sender=OWNER, bot=bot)
        await plugin.gate_private_chat(ev_owner)
        with patch(
            "astrbot_plugin_qq_group_fun.group_admin.fetch_qq_avatar_image",
            AsyncMock(return_value=(fake_jpg, "image/jpeg", "https://example.com/pic.jpg")),
        ):
            res_hist = await plugin.read_qq_private_messages(ev_owner, target_qq=TARGET, limit=10)
        self.assertTrue(hasattr(res_hist, "content"))
        # 合并协议端历史图(pic.jpg)与本地刚收到的私信图(dm.jpg)，共 1 段文字 + 2 张图片
        self.assertEqual(len(res_hist.content), 3)
        self.assertIn("你好呀看看这张图", res_hist.content[0].text)
        self.assertIn("在吗，给你发张截图", res_hist.content[0].text)
        self.assertIn("我发给对方: 收到啦", res_hist.content[0].text)
        self.assertEqual(res_hist.content[1].type, "image")
        self.assertEqual(res_hist.content[2].type, "image")

        # 3. 紧接着主人私聊提问（未引用原消息）时，刚才转告给主人的私信与好友申请会自动注入 extra_user_content_parts，模型不会断片
        ev_req = make_friend_request_event("100000077", "flag_ctx_1", "加好友测试", bot=bot)
        await plugin.gate_private_chat(ev_req)
        ev_owner_followup = make_private_event("小助手你觉得怎么回复他", sender=OWNER, bot=bot)
        await plugin.gate_private_chat(ev_owner_followup)
        req_owner = SimpleNamespace(
            system_prompt="原人设",
            func_tool=ToolSet(tools=[FunctionTool(name="send_qq_private_message", description="测试", parameters={})]),
            extra_user_content_parts=[],
        )
        await plugin.prepare_fun_tools(ev_owner_followup, req_owner)
        extra_texts = "\n".join(getattr(p, "text", "") for p in req_owner.extra_user_content_parts)
        self.assertIn("【收到私信】", extra_texts)
        self.assertIn("在吗，给你发张截图", extra_texts)
        self.assertIn("【新的好友申请】", extra_texts)
        self.assertIn("加好友测试", extra_texts)

        # 非主人私聊绝不能拿到主人转告上下文
        ev_stranger = make_private_event("小助手怎么回复", sender=MEMBER, bot=bot)
        req_stranger = SimpleNamespace(
            system_prompt="原人设",
            func_tool=ToolSet(tools=[]),
            extra_user_content_parts=[],
        )
        await plugin.prepare_fun_tools(ev_stranger, req_stranger)
        self.assertEqual(req_stranger.extra_user_content_parts, [])
        await plugin.group_admin.close()

    async def test_group_temp_session_pure_image_and_text_forwarded_with_real_nickname(self):
        """验证 NapCat 群临时会话（sub_type='group'、带 group_id 且 sender.nickname='临时会话'）发纯图与文字时，均会真实转存图片并以真实昵称转告主人。"""
        fake_jpg = _sample_jpeg_bytes()
        expected_b64 = "base64://" + base64.b64encode(fake_jpg).decode("ascii")

        async def fake_action(action, **kw):
            if action == "get_stranger_info":
                return {"user_id": int(kw["user_id"]), "nickname": "小花测试号"}
            return {"status": "ok", "retcode": 0}

        bot = SimpleNamespace(call_action=AsyncMock(side_effect=fake_action))
        plugin = make_plugin(
            {
                "owner_qq": OWNER,
                "bot_aliases": ["小助手"],
                "private_control_enabled": True,
                "private_owner_only": True,
                "private_message_forward_to_owner": True,
            }
        )

        # 1. 群临时会话纯图片消息（无任何文字，sender.nickname='临时会话'，带来源 group_id 与 temp_source=0；
        #    模拟真实情况：event.get_messages() 里 Image.url 与 raw['message'] 里的 URL 有 &amp; 差异，验证绝不重复发成 2 张，且原样保留 GIF 动图字节！）
        _gbuf = io.BytesIO()
        PILImage.new("RGB", (32, 32), (80, 180, 220)).save(_gbuf, format="GIF")
        fake_gif = _gbuf.getvalue()
        expected_gif_b64 = "base64://" + base64.b64encode(fake_gif).decode("ascii")
        ev_temp_img = make_private_event("", sender=TARGET, bot=bot)
        ev_temp_img.message_obj.raw_message.update(
            {
                "sub_type": "group",
                "temp_source": 0,
                "group_id": 300000099,
                "sender": {"user_id": int(TARGET), "nickname": "临时会话"},
                "message": [{"type": "image", "data": {"url": "https://example.com/temp_img.gif?a=1&amp;b=2"}}],
            }
        )
        ev_temp_img.message_obj.message = [
            Image(file="local_alias_name.gif", url="https://example.com/temp_img.gif?a=1&b=2")
        ]
        with patch.object(
            plugin.group_admin,
            "_download_raw_image_bytes_sync",
            return_value=(fake_gif, "image/gif"),
        ):
            await plugin.gate_private_chat(ev_temp_img)

        self.assertTrue(ev_temp_img.is_stopped())
        self.assertTrue(ev_temp_img.call_llm)
        fwd_calls = [c for c in bot.call_action.await_args_list if c.kwargs.get("action") == "send_private_msg"]
        self.assertEqual(len(fwd_calls), 1)
        self.assertEqual(fwd_calls[0].kwargs["user_id"], int(OWNER))
        sent_msg = fwd_calls[0].kwargs["message"]
        self.assertIsInstance(sent_msg, list)
        # 严格只有 1 段文字 + 1 张原样 GIF 动图（绝不重复发 2 张，也不压扁成静态图）
        self.assertEqual(len(sent_msg), 2)
        self.assertIn("[临时会话]小花测试号", sent_msg[0]["data"]["text"])
        self.assertIn("[图片]", sent_msg[0]["data"]["text"])
        self.assertEqual(sent_msg[1], {"type": "image", "data": {"file": expected_gif_b64}})

        # 2. 紧接着群临时会话再发文字 -> 同样立即转发给主人，且后续 read_qq_private_messages 可直接解码 base64 缓存图给模型看
        bot.call_action.reset_mock()
        ev_temp_txt = make_private_event("这ai也魔了嘛", sender=TARGET, bot=bot)
        ev_temp_txt.message_obj.raw_message.update(
            {
                "sub_type": "group",
                "temp_source": 0,
                "group_id": 300000099,
                "sender": {"user_id": int(TARGET), "nickname": "临时会话"},
                "message": [{"type": "text", "data": {"text": "这ai也魔了嘛"}}],
            }
        )
        await plugin.gate_private_chat(ev_temp_txt)
        fwd_txt = [c for c in bot.call_action.await_args_list if c.kwargs.get("action") == "send_private_msg"]
        self.assertEqual(len(fwd_txt), 1)
        self.assertIn("[临时会话]小花测试号", fwd_txt[0].kwargs["message"])
        self.assertIn("这ai也魔了嘛", fwd_txt[0].kwargs["message"])

        # 主人查看私聊记录（历史接口为空时回退内存缓存并直接附带刚才转存的 base64 图片画面）
        ev_owner = make_private_event(f"小助手看看{TARGET}发了什么图", sender=OWNER, bot=bot)
        await plugin.gate_private_chat(ev_owner)
        res_read = await plugin.read_qq_private_messages(ev_owner, target_qq=TARGET)
        self.assertTrue(hasattr(res_read, "content"))
        self.assertEqual(len(res_read.content), 2)
        self.assertIn("这ai也魔了嘛", res_read.content[0].text)
        self.assertEqual(res_read.content[1].type, "image")
        await plugin.group_admin.close()

    async def test_private_recall_persistence_silent_diff_detection_and_no_double_send(self):
        """验证：1) 指定共同群发私信只发1次绝不双发；2) 私聊撤回实时转告主人且落盘跨重启不丢；3) 即使协议端未推 friend_recall，读私信历史也能凭差集自动检出【对方已撤回】；4) query_qq_recalled_messages 私聊留空群号可联动查私聊撤回。"""
        fake_jpg = _sample_jpeg_bytes()
        with tempfile.TemporaryDirectory() as td:
            # 1. 指定共同群发私信：一次性带 group_id 发送，严格只发 1 次（杜绝先无群号再有群号双发）
            async def send_action(action, **kw):
                if action == "get_group_list":
                    return [{"group_id": 300000088, "group_name": "游戏群", "member_count": 20}]
                if action == "get_stranger_info":
                    return {"user_id": int(kw["user_id"]), "nickname": "小花测试"}
                if action == "send_private_msg":
                    return {"status": "ok", "retcode": 0, "data": {"message_id": 50001}}
                return {"status": "ok", "retcode": 0}

            bot = SimpleNamespace(call_action=AsyncMock(side_effect=send_action))
            cfg = {
                "owner_qq": OWNER,
                "bot_aliases": ["小助手"],
                "private_control_enabled": True,
                "private_owner_only": True,
                "private_message_forward_to_owner": True,
                "_private_inbox_storage_path": td,
            }
            plugin1 = make_plugin(cfg)
            ev_send = make_private_event("小助手给游戏群的目标发私信", sender=OWNER, bot=bot)
            await plugin1.gate_private_chat(ev_send)
            res_send = await plugin1.send_qq_private_message(
                ev_send, target_qq=TARGET, message="可以加好友吗", group_id="游戏群"
            )
            self.assertIn("已成功向", res_send)
            send_calls = [c for c in bot.call_action.await_args_list if c.kwargs.get("action") == "send_private_msg"]
            self.assertEqual(len(send_calls), 1)
            self.assertEqual(send_calls[0].kwargs.get("group_id"), 300000088)

            # 2. 对方通过临时会话发来图片(mid=60001)和一句文字(mid=60002)，随后显式撤回图片(friend_recall=60001)
            bot.call_action.reset_mock()
            ev_in_img = make_private_event("", sender=TARGET, bot=bot)
            ev_in_img.message_obj.message_id = "60001"
            ev_in_img.message_obj.raw_message.update(
                {
                    "message_id": 60001,
                    "sub_type": "group",
                    "temp_source": 0,
                    "group_id": 300000099,
                    "sender": {"user_id": int(TARGET), "nickname": "临时会话"},
                    "message": [{"type": "image", "data": {"url": "https://example.com/q.jpg"}}],
                }
            )
            ev_in_img.message_obj.message = [Image(file="https://example.com/q.jpg", url="https://example.com/q.jpg")]
            with patch(
                "astrbot_plugin_qq_group_fun.group_admin.fetch_qq_avatar_image",
                AsyncMock(return_value=(fake_jpg, "image/jpeg", "https://example.com/q.jpg")),
            ):
                await plugin1.gate_private_chat(ev_in_img)

            ev_in_txt = make_private_event("这ai也魔了嘛", sender=TARGET, bot=bot)
            ev_in_txt.message_obj.message_id = "60002"
            ev_in_txt.message_obj.raw_message.update(
                {
                    "message_id": 60002,
                    "sub_type": "group",
                    "temp_source": 0,
                    "group_id": 300000099,
                    "sender": {"user_id": int(TARGET), "nickname": "临时会话"},
                    "message": [{"type": "text", "data": {"text": "这ai也魔了嘛"}}],
                }
            )
            await plugin1.gate_private_chat(ev_in_txt)
            # 模拟 60002 是在 10 秒前收到的，之后被对方静默撤回（超过 3 秒同步保护窗口）
            for row in plugin1.group_admin._private_inbox[TARGET]:
                if row.get("message_id") == "60002":
                    row["ts"] = float(row["ts"]) - 10.0
            plugin1.group_admin._save_private_inbox()

            # 触发 friend_recall 通知（撤回 60001 图片） -> 立即通知主人【私信撤回】并附原图
            bot.call_action.reset_mock()
            ev_recall = make_private_event("", sender=TARGET, bot=bot)
            ev_recall.message_obj.raw_message = {
                "post_type": "notice",
                "notice_type": "friend_recall",
                "user_id": int(TARGET),
                "self_id": int(BOT),
                "message_id": 60001,
            }
            await plugin1.gate_private_chat(ev_recall)
            self.assertTrue(ev_recall.is_stopped())
            rc_calls = [c for c in bot.call_action.await_args_list if c.kwargs.get("action") == "send_private_msg"]
            self.assertEqual(len(rc_calls), 1)
            self.assertEqual(rc_calls[0].kwargs["user_id"], int(OWNER))
            self.assertIn("【私信撤回】", rc_calls[0].kwargs["message"][0]["data"]["text"])
            await plugin1.group_admin.close()

            # 3. 模拟 AstrBot 重启（新插件实例加载同一持久化目录）：
            #    QQ get_friend_msg_history 只剩下 50001（60001 已撤回、60002 没推 friend_recall 也被静默撤回）
            now_ts = int(__import__("time").time())

            async def hist_action(action, **kw):
                if action == "get_friend_msg_history":
                    return {
                        "messages": [
                            {
                                "message_id": 50001,
                                "time": now_ts - 20,
                                "real_seq": 1,
                                "sender": {"user_id": int(BOT), "nickname": "小助手"},
                                "message": [{"type": "text", "data": {"text": "可以加好友吗"}}],
                            }
                        ]
                    }
                return {"status": "ok", "retcode": 0}

            bot2 = SimpleNamespace(call_action=AsyncMock(side_effect=hist_action))
            plugin2 = make_plugin(cfg)
            ev_owner = make_private_event("小助手她有说什么或撤回什么吗", sender=OWNER, bot=bot2)
            await plugin2.gate_private_chat(ev_owner)

            # read_qq_private_messages 自动合并本地持久化记录，并凭历史差集把 60001 与 60002 均标成【对方已撤回】且附回原图！
            res_merged = await plugin2.read_qq_private_messages(ev_owner, target_qq=TARGET)
            self.assertTrue(hasattr(res_merged, "content"))
            self.assertEqual(len(res_merged.content), 2)
            self.assertIn("可以加好友吗", res_merged.content[0].text)
            self.assertIn("【对方已撤回】", res_merged.content[0].text)
            self.assertIn("这ai也魔了嘛", res_merged.content[0].text)
            self.assertEqual(res_merged.content[1].type, "image")

            # query_qq_recalled_messages 私聊留空 group_id 也能直接查到这两条私聊撤回记录与原图！
            res_qrec = await plugin2.query_qq_recalled_messages(ev_owner, target_qq=TARGET)
            self.assertTrue(hasattr(res_qrec, "content"))
            self.assertIn("私聊撤回", res_qrec.content[0].text)
            self.assertIn("这ai也魔了嘛", res_qrec.content[0].text)
            await plugin2.group_admin.close()

    async def test_friend_management_actions_and_owner_protection(self):
        """验证好友列表筛选、改备注、删好友（保护主人）、私聊戳一戳、查资料与主动加好友如实拒答。"""
        friends = [
            {"user_id": int(OWNER), "nickname": "大主人", "remark": "我的主人"},
            {"user_id": int(TARGET), "nickname": "阿泽", "remark": "游戏搭子"},
        ]

        async def fake_action(action, **kw):
            if action == "get_friend_list":
                return friends
            if action == "get_stranger_info":
                return {"user_id": int(kw["user_id"]), "nickname": "阿泽", "sex": "male", "age": 22, "qqLevel": 35}
            return {"status": "ok", "retcode": 0}

        bot = SimpleNamespace(call_action=AsyncMock(side_effect=fake_action))
        plugin = make_plugin({"owner_qq": OWNER, "bot_aliases": ["小助手"], "private_control_enabled": True})
        ev_owner = make_private_event("小助手管理好友", sender=OWNER, bot=bot)
        await plugin.gate_private_chat(ev_owner)

        # 查好友列表
        res_fl = await plugin.manage_qq_friends(ev_owner, action="list_friends", query="搭子")
        self.assertIn("阿泽", res_fl)
        self.assertIn(TARGET, res_fl)

        # 按昵称/备注改好友备注
        res_rmk = await plugin.manage_qq_friends(ev_owner, action="set_remark", target_name="游戏搭子", remark="开黑老铁")
        self.assertIn("开黑老铁", res_rmk)
        bot.call_action.assert_any_await(action="set_friend_remark", user_id=TARGET, remark="开黑老铁")

        # 私聊戳一戳好友
        res_pk = await plugin.manage_qq_friends(ev_owner, action="poke_friend", target_qq=TARGET)
        self.assertIn("戳了一下", res_pk)
        bot.call_action.assert_any_await(action="friend_poke", user_id=int(TARGET))

        # 查陌生人公开资料
        res_info = await plugin.manage_qq_friends(ev_owner, action="get_stranger_info", target_qq=TARGET)
        self.assertIn("阿泽", res_info)
        self.assertIn("LV.35", res_info)

        # 尝试删主人本人 -> 绝对保护拒绝
        res_prot = await plugin.manage_qq_friends(ev_owner, action="delete_friend", target_qq=OWNER)
        self.assertEqual(ev_owner.get_extra(ADMIN_RESULT_KEY), ("friend_delete", "protected_target"))
        self.assertIn("禁止删除主人", res_prot)

        # 删普通好友（双向删除）
        res_del = await plugin.manage_qq_friends(ev_owner, action="delete_friend", target_qq=TARGET, both_delete=True)
        self.assertIn("双向删除", res_del)
        bot.call_action.assert_any_await(
            action="delete_friend", user_id=int(TARGET), temp_block=False, temp_both_del=True
        )

        # 主动加好友 -> 如实说明协议限制绝不撒谎
        res_add = await plugin.manage_qq_friends(ev_owner, action="add_friend", target_qq=TARGET)
        self.assertIn("不支持机器人主动", res_add)

        # 非主人调用 -> 强制拒绝且 0 调用
        bot.call_action.reset_mock()
        ev_bad = make_private_event("删好友", sender=MEMBER, bot=bot)
        res_bad = await plugin.manage_qq_friends(ev_bad, action="delete_friend", target_qq=TARGET)
        self.assertIn("仅限固定主人", res_bad)
        self.assertEqual(bot.call_action.await_count, 0)
        await plugin.group_admin.close()

    async def test_bot_profile_and_qzone_operations(self):
        """验证仅主人修改机器人昵称、个签、在线状态、换头像（含引用图片）及发/删 QQ 空间说说。"""
        fake_jpg = _sample_jpeg_bytes()
        expected_b64 = "base64://" + base64.b64encode(fake_jpg).decode("ascii")

        async def fake_action(action, **kw):
            if action == "get_msg":
                return {
                    "message": [{"type": "image", "data": {"url": "https://example.com/new_avatar.jpg"}}]
                }
            if action == "send_qzone_msg":
                return {"tid": "qz_tid_12345"}
            return {"status": "ok", "retcode": 0}

        bot = SimpleNamespace(call_action=AsyncMock(side_effect=fake_action))
        plugin = make_plugin({"owner_qq": OWNER, "bot_aliases": ["小助手"], "private_control_enabled": True})
        ev_owner = make_private_event("小助手改资料", sender=OWNER, bot=bot)
        await plugin.gate_private_chat(ev_owner)

        # 1. 改昵称、改个签、切换在线状态（支持口语别名与电量）
        res_nick = await plugin.manage_qq_bot_profile(ev_owner, action="set_nickname", value="新昵称测试")
        self.assertIn("新昵称测试", res_nick)
        bot.call_action.assert_any_await(action="set_qq_profile", nickname="新昵称测试")

        res_sig = await plugin.manage_qq_bot_profile(ev_owner, action="set_signature", value="今天也很开心")
        self.assertIn("今天也很开心", res_sig)
        bot.call_action.assert_any_await(action="set_self_longnick", longNick="今天也很开心")

        self.assertEqual(resolve_online_status_preset("摸鱼"), ("摸鱼中", 10, 1300))
        res_st = await plugin.manage_qq_bot_profile(ev_owner, action="set_online_status", value="摸鱼")
        self.assertIn("摸鱼中", res_st)
        bot.call_action.assert_any_await(
            action="set_online_status", status=10, ext_status=1300, battery_status=100
        )

        res_bat = await plugin.manage_qq_bot_profile(ev_owner, action="set_online_status", value="电量", battery=42)
        self.assertIn("42%", res_bat)
        bot.call_action.assert_any_await(
            action="set_online_status", status=10, ext_status=1000, battery_status=42
        )

        # 2. 引用带图消息更换机器人头像
        ev_av = make_private_event("小助手换这个头像", sender=OWNER, bot=bot)
        ev_av.message_obj.message.append(Reply(id="66601"))
        await plugin.gate_private_chat(ev_av)
        with patch("astrbot_plugin_qq_group_fun.qq_account_ops._is_safe_public_http_url", return_value=True), patch(
            "astrbot_plugin_qq_group_fun.qq_account_ops.fetch_qq_avatar_image",
            AsyncMock(return_value=(fake_jpg, "image/jpeg", "https://example.com/new_avatar.jpg")),
        ):
            res_av = await plugin.manage_qq_bot_profile(ev_av, action="set_avatar")
        self.assertIn("更换机器人 QQ 头像", res_av)
        bot.call_action.assert_any_await(action="set_qq_avatar", file=expected_b64)

        # 3. 发 QQ 空间说说（带图 + 仅好友可见 + 同轮防重发），查列表并自动删最新说说
        ev_qz = make_private_event("小助手发条说说", sender=OWNER, bot=bot)
        ev_qz.message_obj.message.append(Image(file="https://example.com/qz1.jpg", url="https://example.com/qz1.jpg"))
        await plugin.gate_private_chat(ev_qz)
        with patch("astrbot_plugin_qq_group_fun.qq_account_ops._is_safe_public_http_url", return_value=True), patch(
            "astrbot_plugin_qq_group_fun.qq_account_ops.fetch_qq_avatar_image",
            AsyncMock(return_value=(fake_jpg, "image/jpeg", "https://example.com/qz1.jpg")),
        ):
            res_pub = await plugin.manage_qq_qzone(
                ev_qz, action="publish", content="今日份好心情", visibility="friends"
            )
            res_pub_dup = await plugin.manage_qq_qzone(
                ev_qz, action="publish", content="重复发"
            )
        self.assertIn("qz_tid_12345", res_pub)
        self.assertIn("仅好友可见", res_pub)
        self.assertIn("不要重复发表", res_pub_dup)
        bot.call_action.assert_any_await(
            action="send_qzone_msg", content="今日份好心情", images=[expected_b64], ugc_right=4
        )

        res_recent = await plugin.manage_qq_qzone(ev_owner, action="list_recent")
        self.assertIn("qz_tid_12345", res_recent)

        res_del_qz = await plugin.manage_qq_qzone(ev_owner, action="delete")
        self.assertIn("已成功删除", res_del_qz)
        bot.call_action.assert_any_await(action="delete_qzone_msg", tid="qz_tid_12345")

        # 4. 非主人禁止改资料与发说说
        bot.call_action.reset_mock()
        ev_stranger = make_private_event("改昵称发说说", sender=MEMBER, bot=bot)
        self.assertIn("仅限固定主人", await plugin.manage_qq_bot_profile(ev_stranger, action="set_nickname", value="坏人"))
        self.assertIn("仅限固定主人", await plugin.manage_qq_qzone(ev_stranger, action="publish", content="乱发"))
        self.assertEqual(bot.call_action.await_count, 0)
        await plugin.group_admin.close()

    async def test_group_chat_full_owner_account_qzone_cross_group_and_non_owner_awareness(self):
        """验证任意非白名单 QQ 群聊内：固定主人可发空间动态（含图片&amp;去重不双发）、改资料、查跨群成员/公告/撤回/私聊撤回、跨联系人私信，且提示词明确禁止误说发不了动态；普通群友仍严格裁剪高危工具但知晓自身能力。"""
        from .group_admin import (
            AVATAR_TOOL,
            GET_NOTICE_TOOL,
            QUERY_MEMBER_TOOL,
            READ_GROUP_MSGS_TOOL,
            READ_PRIVATE_MSGS_TOOL,
            SEND_GROUP_MSG_TOOL,
            SEND_PRIVATE_MSG_TOOL,
        )
        from .qq_account_ops import (
            MANAGE_BOT_PROFILE_TOOL,
            MANAGE_FRIENDS_TOOL,
            MANAGE_QZONE_TOOL,
        )
        from .recall_archive import RECALL_QUERY_TOOL
        from .test_group_admin import make_group_event

        other_group = "300000099"  # 模拟不在群管/撤回白名单的任意交流群
        recall_group = "300000077"
        fake_jpg = _sample_jpeg_bytes()
        expected_b64 = "base64://" + base64.b64encode(fake_jpg).decode("ascii")

        groups = [
            {"group_id": int(other_group), "group_name": "中转站交流群", "member_count": 100},
            {"group_id": int(recall_group), "group_name": "游戏同好交流群", "member_count": 50},
        ]
        friends = [
            {"user_id": int(TARGET), "nickname": "小花测试", "remark": "小花花"},
        ]

        async def fake_action(action, **kw):
            if action == "get_group_list":
                return groups
            if action == "get_friend_list":
                return friends
            if action == "get_group_member_list":
                if int(kw.get("group_id", 0)) == int(recall_group):
                    return [{"user_id": int(TARGET), "nickname": "小花测试", "card": "小花花", "role": "member"}]
                return [{"user_id": int(OWNER), "nickname": "主人", "card": "主人", "role": "member"}]
            if action == "_get_group_notice":
                return [{"notice_id": "n1", "sender_id": int(OWNER), "publish_time": 1700000000, "message": {"text": "游戏群今晚开黑"}}]
            if action == "get_stranger_info":
                return {"user_id": int(kw["user_id"]), "nickname": "小花测试", "sex": "female", "qqLevel": 40}
            if action == "send_qzone_msg":
                return {"tid": "grp_qz_tid_999"}
            return {"status": "ok", "retcode": 0}

        bot = SimpleNamespace(call_action=AsyncMock(side_effect=fake_action))
        plugin = make_plugin(
            {
                "owner_qq": OWNER,
                "bot_aliases": ["小助手"],
                "private_control_enabled": False,  # 故意关闭私聊遥控开关，验证群聊内主人账号/空间功能照常可用！
                "group_admin_whitelist": [recall_group],
                "recall_archive_enabled": True,
                "recall_archive_group_whitelist": [recall_group],
                "private_message_forward_to_owner": True,
            }
        )
        # 预置一条私聊撤回记录，验证在非白名单群内主人也能查私聊撤回
        plugin.group_admin._private_inbox[TARGET] = __import__("collections").deque(
            [
                {
                    "message_id": "pm-rc-1",
                    "ts": 1700000100.0,
                    "time_str": "20:10:00",
                    "sender_qq": TARGET,
                    "sender_name": "小花花",
                    "direction": "in",
                    "text": "私聊里撤回的一句话",
                    "has_image": False,
                    "image_files": [],
                    "img_refs": [],
                    "recalled": True,
                    "recalled_at": 1700000105.0,
                    "recalled_time_str": "20:10:05",
                }
            ],
            maxlen=30,
        )

        tool_names = (
            MANAGE_QZONE_TOOL,
            MANAGE_BOT_PROFILE_TOOL,
            MANAGE_FRIENDS_TOOL,
            SEND_GROUP_MSG_TOOL,
            READ_GROUP_MSGS_TOOL,
            SEND_PRIVATE_MSG_TOOL,
            READ_PRIVATE_MSGS_TOOL,
            QUERY_MEMBER_TOOL,
            GET_NOTICE_TOOL,
            AVATAR_TOOL,
            RECALL_QUERY_TOOL,
        )
        shared = ToolSet(tools=[FunctionTool(name=n, description="测试", parameters={}) for n in tool_names])

        # 1. 非白名单群聊内固定主人说话 -> 保留全部账号/空间/跨群/查撤回工具，且注入明确“发动态”正面指引
        ev_owner_grp = make_group_event([Plain("我是说你也可以发动态")], sender=OWNER, role="member", group=other_group, bot=bot)
        req_owner = SimpleNamespace(system_prompt="原人设", func_tool=shared, extra_user_content_parts=[])
        await plugin.prepare_fun_tools(ev_owner_grp, req_owner)
        for name in tool_names:
            self.assertIsNotNone(req_owner.func_tool.get_tool(name), f"非白名单群内主人缺少工具: {name}")
        self.assertIn("发动态", req_owner.system_prompt)
        self.assertIn("严禁说“自己发不了动态", req_owner.system_prompt)

        # 2. 同一群内普通群友说话 -> 严格裁剪所有主人专用工具与查撤回，但保留简短能力自知避免误称“发不了动态”
        ev_member_grp = make_group_event([Plain("你能发动态吗")], sender=MEMBER, role="member", group=other_group, bot=bot)
        req_member = SimpleNamespace(system_prompt="原人设", func_tool=shared, extra_user_content_parts=[])
        await plugin.prepare_fun_tools(ev_member_grp, req_member)
        for forbidden in (
            MANAGE_QZONE_TOOL,
            MANAGE_BOT_PROFILE_TOOL,
            MANAGE_FRIENDS_TOOL,
            SEND_GROUP_MSG_TOOL,
            READ_GROUP_MSGS_TOOL,
            SEND_PRIVATE_MSG_TOOL,
            READ_PRIVATE_MSGS_TOOL,
            RECALL_QUERY_TOOL,
        ):
            self.assertIsNone(req_member.func_tool.get_tool(forbidden), f"普通群友不应获得工具: {forbidden}")
        self.assertIn("QQ 账号能力说明", req_member.system_prompt)
        self.assertIn("不要误说自己发不了动态", req_member.system_prompt)

        # 3. 群聊内固定主人带图发空间动态（模拟 raw['message'] 与 Image.url 有 &amp; 差异 -> 严格去重只传 1 张图！）
        ev_pub = make_group_event([Plain("发一条动态，写群里测试发动态")], sender=OWNER, role="member", group=other_group, bot=bot)
        ev_pub.message_obj.raw_message["message"] = [
            {"type": "text", "data": {"text": "发一条动态，写群里测试发动态"}},
            {"type": "image", "data": {"url": "https://example.com/duck.jpg?a=1&amp;b=2"}},
        ]
        ev_pub.message_obj.message.append(Image(file="duck.jpg", url="https://example.com/duck.jpg?a=1&b=2"))
        with patch("astrbot_plugin_qq_group_fun.qq_account_ops._is_safe_public_http_url", return_value=True), patch(
            "astrbot_plugin_qq_group_fun.qq_account_ops.fetch_qq_avatar_image",
            AsyncMock(return_value=(fake_jpg, "image/jpeg", "https://example.com/duck.jpg?a=1&b=2")),
        ):
            res_qz = await plugin.manage_qq_qzone(ev_pub, action="publish", content="群里测试发动态")
        self.assertIn("已成功发表 QQ 空间动态", res_qz)
        self.assertIn("grp_qz_tid_999", res_qz)
        bot.call_action.assert_any_await(
            action="send_qzone_msg", content="群里测试发动态", images=[expected_b64], ugc_right=1
        )

        # 4. 群聊内固定主人跨群查成员、查公告、查私聊撤回、跨群给非本群好友发私信均正常生效
        res_mem = await plugin.query_qq_member(ev_owner_grp, query="小花花", group_id="游戏群")
        self.assertIn(TARGET, res_mem)
        res_notice = await plugin.get_qq_group_notice(ev_owner_grp, group_id="游戏群")
        self.assertIn("游戏群今晚开黑", res_notice)
        res_priv_rc = await plugin.query_qq_recalled_messages(ev_owner_grp, target_name="小花花")
        self.assertIn("私聊里撤回的一句话", res_priv_rc)
        res_dm = await plugin.send_qq_private_message(ev_owner_grp, target_name="小花花", message="在吗测试一下")
        self.assertIn("已成功向", res_dm)
        dm_calls = [c for c in bot.call_action.await_args_list if c.kwargs.get("action") == "send_private_msg"]
        self.assertEqual(len(dm_calls), 1)
        self.assertEqual(dm_calls[0].kwargs["user_id"], int(TARGET))
        self.assertNotIn("group_id", dm_calls[0].kwargs)  # 非当前群好友，不误带当前群号

        # 5. 非主人直接在群聊调用空间/私信工具仍严格拒绝
        self.assertIn("仅限固定主人", await plugin.manage_qq_qzone(ev_member_grp, action="publish", content="越权"))
        self.assertIn("仅限固定主人", await plugin.send_qq_private_message(ev_member_grp, target_qq=TARGET, message="越权"))
        await plugin.group_admin.close()


if __name__ == "__main__":
    unittest.main()
