"""验证群公告查看/发布（含权限与可选自动注入）以及 QQ 原生表情解析与渲染。"""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from astrbot.api.message_components import Face, Plain
from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot.core.provider.register import llm_tools

from .group_admin import (
    ADMIN_RESULT_KEY,
    GET_NOTICE_TOOL,
    SEND_NOTICE_TOOL,
    GroupAdminService,
)
from .main import QQGroupFunPlugin
from .qq_faces import (
    build_qq_face_prompt,
    describe_qq_face_id,
    parse_qq_face_segments,
    resolve_qq_face_id,
    segments_to_onebot_message,
)
from .test_group_admin import ADMIN, BOT, GROUP, MEMBER, OWNER, make_group_event


def make_plugin(config=None, context=None):
    """创建隔离插件实例，不触发外部网络连接。"""
    plugin = object.__new__(QQGroupFunPlugin)
    defaults = {
        "owner_qq": OWNER,
        "qq_face_enabled": True,
        "qq_face_max_per_reply": 2,
        "group_notice_enabled": True,
        "group_notice_auto_inject": False,
        "group_admin_enabled": True,
        "group_admin_whitelist": [GROUP],
        "ad_patrol_enabled": True,
        "ad_patrol_interval": 5,
        "ad_patrol_provider_id": "judge-model",
        "ad_patrol_group_whitelist": [GROUP],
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


class QQFaceUnitTests(unittest.TestCase):
    def test_verified_face_ids_and_aliases(self):
        self.assertEqual(resolve_qq_face_id("微笑"), 14)
        self.assertEqual(resolve_qq_face_id("doge"), 179)
        self.assertEqual(resolve_qq_face_id("狗头"), 179)
        self.assertEqual(resolve_qq_face_id("捂脸"), 264)
        self.assertEqual(resolve_qq_face_id("吃瓜"), 271)
        self.assertEqual(resolve_qq_face_id("可爱"), 21)
        self.assertEqual(resolve_qq_face_id("冷汗"), 96)
        self.assertEqual(resolve_qq_face_id("摸头"), 216)
        self.assertEqual(resolve_qq_face_id("比心"), 319)
        self.assertIsNone(resolve_qq_face_id("完全不存在的表情"))
        self.assertEqual(describe_qq_face_id(179), "[QQ表情:doge]")
        self.assertEqual(describe_qq_face_id(96), "[QQ表情:冷汗]")

    def test_parse_face_segments_enforces_cap_cleans_unknown_and_keeps_normal_brackets(self):
        text = "早安呀[QQ表情:可爱] 今天也[图片]加油[QQ表情：狗头] 还有[QQ表情:未知怪表情]和[QQ表情:微笑]！"
        segs, cnt = parse_qq_face_segments(text, max_faces=2)
        self.assertEqual(cnt, 2)
        faces = [s for s in segs if isinstance(s, Face)]
        self.assertEqual([f.id for f in faces], [21, 179])
        plain_joined = "".join(s.text for s in segs if isinstance(s, Plain))
        self.assertIn("[图片]", plain_joined)
        self.assertNotIn("[QQ表情", plain_joined)
        self.assertNotIn("未知怪表情", plain_joined)

        ob = segments_to_onebot_message(segs)
        self.assertIsInstance(ob, list)
        self.assertIn({"type": "face", "data": {"id": 21}}, ob)
        self.assertIn({"type": "face", "data": {"id": 179}}, ob)

    def test_notice_tools_are_registered(self):
        self.assertIsNotNone(llm_tools.get_func(GET_NOTICE_TOOL))
        self.assertIsNotNone(llm_tools.get_func(SEND_NOTICE_TOOL))
        self.assertIn("最多使用 2 个", build_qq_face_prompt(2))


class NoticeAndFaceIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_face_hint_and_result_decoration_in_group_and_private_chat(self):
        plugin = make_plugin({"qq_face_enabled": True, "qq_face_max_per_reply": 2})

        # 群聊与私聊均注入克制表情指引，且重复调用幂等不重复拼接
        for group_id in (GROUP, ""):
            ev = make_group_event([Plain("你好")], group=group_id or GROUP)
            if not group_id:
                ev.get_group_id = lambda: ""
            req = SimpleNamespace(system_prompt="原人设")
            await plugin.attach_qq_face_hint(ev, req)
            await plugin.attach_qq_face_hint(ev, req)
            self.assertEqual(req.system_prompt.count("QQ 原生表情能力说明"), 1)

            # 渲染阶段把文本里的 [QQ表情:...] 转为真正 Face 组件并受上限约束
            fake_result = SimpleNamespace(
                chain=[Plain("哈哈没问题[QQ表情:doge] 交给我吧[QQ表情:比心][QQ表情:吃瓜]")],
                is_llm_result=lambda: True,
            )
            ev.set_result(fake_result)
            await plugin.render_qq_faces_in_result(ev)
            final_chain = ev.get_result().chain
            faces = [p for p in final_chain if isinstance(p, Face)]
            self.assertEqual([f.id for f in faces], [179, 319])
            plains = "".join(p.text for p in final_chain if isinstance(p, Plain))
            self.assertNotIn("[QQ表情", plains)

        # 关闭表情开关时：不注入提示，且若出现残留标签会剥离为干净纯文本
        plugin_off = make_plugin({"qq_face_enabled": False})
        ev_off = make_group_event([Plain("你好")])
        req_off = SimpleNamespace(system_prompt="原人设")
        await plugin_off.attach_qq_face_hint(ev_off, req_off)
        self.assertEqual(req_off.system_prompt, "原人设")
        ev_off.set_result(
            SimpleNamespace(
                chain=[Plain("收到啦[QQ表情:微笑]")],
                is_llm_result=lambda: True,
            )
        )
        await plugin_off.render_qq_faces_in_result(ev_off)
        self.assertEqual(len(ev_off.get_result().chain), 1)
        self.assertIsInstance(ev_off.get_result().chain[0], Plain)
        self.assertEqual(ev_off.get_result().chain[0].text, "收到啦")

    async def test_get_group_notice_sorting_unescape_cache_and_optional_auto_inject(self):
        raw_notices = [
            {
                "notice_id": "n_old",
                "sender_id": int(ADMIN),
                "publish_time": 1700000000,
                "message": {"text": "旧公告：欢迎入群", "images": []},
            },
            {
                "notice_id": "n_new",
                "sender_id": int(OWNER),
                "publish_time": 1750000000,
                "message": {
                    "text": "最新群规&#10;1. 禁止广告 &amp; 刷屏",
                    "images": [{"id": "img1"}],
                },
            },
        ]
        bot = SimpleNamespace(
            call_action=AsyncMock(return_value=raw_notices)
        )
        plugin = make_plugin({"group_notice_enabled": True, "group_notice_auto_inject": False})
        ev = make_group_event([Plain("群公告写了啥")], sender=MEMBER, role="member", bot=bot, with_send=True)

        # 1. 只读查询按最新时间排序、解码 &#10; 与 &amp;、标注附带图片，不发群消息也不调额外模型
        res = await plugin.get_qq_group_notice(ev, limit=2)
        self.assertIn("最新群规\n1. 禁止广告 & 刷屏", res)
        self.assertIn("附带 1 张图片", res)
        self.assertLess(res.index("最新群规"), res.index("旧公告"))
        ev.send.assert_not_awaited()
        bot.call_action.assert_awaited_once_with(
            action="_get_group_notice", group_id=int(GROUP)
        )

        # 2. 30 秒缓存内再次查询不重复打接口
        await plugin.get_qq_group_notice(ev, limit=2)
        bot.call_action.assert_awaited_once()

        # 3. auto_inject 默认关闭时，prepare_fun_tools 不会往 extra_user_content_parts 塞公告
        shared = ToolSet(
            tools=[FunctionTool(name=GET_NOTICE_TOOL, description="查公告", parameters={})]
        )
        req1 = SimpleNamespace(system_prompt="原人设", func_tool=shared, extra_user_content_parts=[])
        await plugin.prepare_fun_tools(ev, req1)
        self.assertFalse(any("最新群公告摘要" in p.text for p in req1.extra_user_content_parts))
        self.assertIsNotNone(req1.func_tool.get_tool(GET_NOTICE_TOOL))

        # 4. 打开 auto_inject 后，仅把最新 1 条摘要写入 extra_user_content_parts（绝不污染 system_prompt）
        plugin.config["group_notice_auto_inject"] = True
        req2 = SimpleNamespace(system_prompt="原人设", func_tool=shared, extra_user_content_parts=[])
        await plugin.prepare_fun_tools(ev, req2)
        self.assertTrue(any("最新群规" in p.text for p in req2.extra_user_content_parts))
        self.assertNotIn("最新群规", req2.system_prompt)

    async def test_send_group_notice_permissions_cache_invalidation_and_face_action_reply(self):
        bot = SimpleNamespace(call_action=AsyncMock(return_value={"status": "ok"}))
        main_provider = SimpleNamespace(
            text_chat=AsyncMock(
                return_value=SimpleNamespace(
                    completion_text="新群公告已经发好啦，大家记得看哦[QQ表情:打招呼]"
                )
            )
        )
        ctx = SimpleNamespace(
            get_using_provider_async=AsyncMock(return_value=main_provider),
            persona_mgr=SimpleNamespace(
                get_default_persona_v3=AsyncMock(return_value={"prompt": "你是活泼小助手"})
            ),
        )
        plugin = make_plugin(context=ctx)
        # 预填缓存以验证发布后立即失效
        plugin.group_admin._notice_cache[GROUP] = (9999999999.0, [{"text": "旧公告"}])

        # 1. 普通成员无权发群公告
        ev_member = make_group_event([Plain("发个群公告：明天放假")], sender=MEMBER, role="member", bot=bot)
        await plugin.send_qq_group_notice(ev_member, content="明天放假")
        self.assertEqual(ev_member.get_extra(ADMIN_RESULT_KEY), ("send_notice", "permission_denied"))
        bot.call_action.assert_not_awaited()

        # 2. 群管理员可以发布并置顶群公告，直接返回事实文本给主模型继续多操作或统一自然回复
        ev_admin = make_group_event(
            [Plain("发个置顶群公告：今晚八点维护")],
            sender=ADMIN,
            role="admin",
            bot=bot,
            with_send=True,
        )
        ev_admin.chain_result = lambda segs: SimpleNamespace(chain=segs)
        res = await plugin.send_qq_group_notice(ev_admin, content="今晚八点维护", pinned=True)
        self.assertIsInstance(res, str)
        self.assertIn("发布新群公告并已置顶", res)
        self.assertEqual(ev_admin.get_extra(ADMIN_RESULT_KEY), ("send_notice", "success"))
        bot.call_action.assert_awaited_once_with(
            action="_send_group_notice",
            group_id=int(GROUP),
            content="今晚八点维护",
            pinned=1,
        )
        # 缓存已失效
        self.assertNotIn(GROUP, plugin.group_admin._notice_cache)
        # 验证回复渲染钩子会把主模型回复里的 [QQ表情:打招呼] 转为真实 Face(341)
        ev_admin.set_result(
            SimpleNamespace(
                is_llm_result=lambda: True,
                chain=[Plain("新群公告已经发好啦，大家记得看哦[QQ表情:打招呼]")],
            )
        )
        await plugin.render_qq_faces_in_result(ev_admin)
        self.assertTrue(any(isinstance(s, Face) and s.id == 341 for s in ev_admin.get_result().chain))

        # 3. 同轮同群重复调用发群公告工具直接拦截，绝不重复发布
        res_dup = await plugin.send_qq_group_notice(ev_admin, content="今晚八点维护", pinned=True)
        self.assertIn("发布过群公告", res_dup)
        bot.call_action.assert_awaited_once()

    async def test_ad_patrol_reply_converts_qq_face_to_onebot_segments(self):
        judge = SimpleNamespace(
            text_chat=AsyncMock(
                return_value=SimpleNamespace(
                    completion_text='{"action_needed": true, "targets": [{"msg_index": 1, "recall": true, "ban_minutes": 10, "reason": "广告"}]}'
                )
            )
        )
        main_p = SimpleNamespace(
            text_chat=AsyncMock(
                return_value=SimpleNamespace(
                    completion_text="把广告撤掉禁言 10 分钟啦，大家别发外链哦[QQ表情:捂脸]"
                )
            )
        )
        ctx = SimpleNamespace(
            get_provider_by_id=lambda pid: judge,
            get_using_provider_async=AsyncMock(return_value=main_p),
            persona_mgr=SimpleNamespace(get_default_persona_v3=AsyncMock(return_value={"prompt": "你是小助手"})),
        )
        bot = SimpleNamespace(call_action=AsyncMock(return_value={"status": "ok"}))
        plugin = make_plugin(context=ctx)
        ev = make_group_event([Plain("加V刷单"), Face(id=179)], sender=MEMBER, role="member", msg_id="9911", bot=bot)
        rec = plugin.group_admin.record_group_message(ev)
        # 收到的群友表情已转成可读标签
        self.assertIn("[QQ表情:doge]", rec.text)

        await plugin.group_admin.run_ad_patrol(GROUP, f"default:GroupMessage:{GROUP}", bot, urgent=True)
        send_calls = [c for c in bot.call_action.await_args_list if c.kwargs.get("action") == "send_group_msg"]
        self.assertEqual(len(send_calls), 1)
        sent_msg = send_calls[0].kwargs["message"]
        self.assertIsInstance(sent_msg, list)
        self.assertIn({"type": "face", "data": {"id": 264}}, sent_msg)

    async def test_segmented_reply_prevents_splitting_plain_and_trailing_face(self):
        """验证开启 segmented_reply 时，[Plain, Face] 会被保护合并发送，不再拆成滞后的孤立表情气泡。"""
        from astrbot.core.message.message_event_result import MessageEventResult, ResultContentType

        # 1. only_llm_result=True（线上默认配置）：将带表情的结果切为 GENERAL_RESULT 跳过拆发，且不丢失本地回复记录。
        ctx_only_llm = SimpleNamespace(
            get_config=lambda umo=None: {
                "platform_settings": {
                    "segmented_reply": {"enable": True, "only_llm_result": True, "interval": "1.5,3.5"}
                }
            }
        )
        plugin = make_plugin({"qq_face_enabled": True, "qq_face_max_per_reply": 2}, context=ctx_only_llm)
        ev = make_group_event([Plain("原来觉得群里吵吗")], sender=MEMBER, role="member", with_send=True)
        res = MessageEventResult(chain=[Plain("团子是说大家热闹啦，不是嫌你们吵 [QQ表情:捂脸]")])
        res.set_result_content_type(ResultContentType.LLM_RESULT)
        ev.set_result(res)

        await plugin.render_qq_faces_in_result(ev)
        self.assertEqual(ev.get_result().result_content_type, ResultContentType.GENERAL_RESULT)
        self.assertTrue(any(isinstance(p, Face) and p.id == 264 for p in ev.get_result().chain))
        ev.send.assert_not_awaited()

        # 紧接着执行回复记录钩子，仍能识别这是主模型回复并写入本地时间线与热聊状态。
        await plugin.record_bot_group_reply(ev)
        timeline = plugin.group_admin.format_recent_messages(GROUP)
        self.assertIn("团子是说大家热闹啦", timeline)
        self.assertIn("[QQ表情:捂脸]", timeline)
        self.assertEqual(plugin.group_admin.get_last_bot_interaction(GROUP)["target_qq"], MEMBER)

        # 2. only_llm_result=False 兜底模式：插件直接一次性合并发送并清空 result，绝不双发。
        ctx_all_seg = SimpleNamespace(
            get_config=lambda umo=None: {
                "platform_settings": {
                    "segmented_reply": {"enable": True, "only_llm_result": False}
                }
            }
        )
        plugin2 = make_plugin({"qq_face_enabled": True, "qq_face_max_per_reply": 2}, context=ctx_all_seg)
        ev2 = make_group_event([Plain("来个表情")], sender=MEMBER, role="member", with_send=True)
        res2 = MessageEventResult(chain=[Plain("好呀[QQ表情:可爱]")])
        res2.set_result_content_type(ResultContentType.LLM_RESULT)
        ev2.set_result(res2)

        await plugin2.render_qq_faces_in_result(ev2)
        ev2.send.assert_awaited_once()
        sent_payload = ev2.send.await_args.args[0]
        self.assertTrue(any(isinstance(p, Plain) and "好呀" in p.text for p in sent_payload.chain))
        self.assertTrue(any(isinstance(p, Face) and p.id == 21 for p in sent_payload.chain))
        self.assertIsNone(ev2.get_result())
        # 二次调用记录钩子不会重复写入。
        await plugin2.record_bot_group_reply(ev2)
        bot_entries = [m for m in plugin2.group_admin._recent_messages.get(GROUP, ()) if m.is_bot]
        self.assertEqual(len(bot_entries), 1)

        # 3. 纯文字无表情回复即使开启 segmented_reply 也不改动其 ResultContentType。
        ev3 = make_group_event([Plain("纯文字")], sender=MEMBER, role="member")
        res3 = MessageEventResult(chain=[Plain("普通纯文字回复")])
        res3.set_result_content_type(ResultContentType.LLM_RESULT)
        ev3.set_result(res3)
        await plugin.render_qq_faces_in_result(ev3)
        self.assertEqual(ev3.get_result().result_content_type, ResultContentType.LLM_RESULT)


if __name__ == "__main__":
    unittest.main()
