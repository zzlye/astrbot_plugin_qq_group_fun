"""使用 AstrBot 实际请求类型验证插件隔离、配置默认值与异常路径。"""

import asyncio
from copy import deepcopy
import json
from pathlib import Path
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from astrbot.core.provider.entities import ProviderRequest
from .main import QQGroupFunPlugin
from .test_identity import GROUP, MEMBER, OWNER, make_event


class PluginTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # 跳过真实插件生命周期，所有事件和接口均为隔离的合成数据。
        self.plugin = object.__new__(QQGroupFunPlugin)
        self.plugin.config = {
            'recognize_identity_enabled': True,
            'owner_qq': OWNER,
            'recognize_group_roles': True,
        }
        self.plugin._restore_astrna = None
        self.plugin._like_cooldowns = {}

    async def asyncTearDown(self):
        await self.plugin.terminate()

    async def attach(self, event=None, request=None):
        request = request or ProviderRequest(prompt='你好', system_prompt='原有人设')
        await self.plugin.attach_identity(event or make_event(), request)
        return request

    def test_open_source_schema_defaults_are_clean(self):
        schema_path = Path(__file__).parent / '_conf_schema.json'
        schema = json.loads(schema_path.read_text(encoding='utf-8'))
        self.assertFalse(schema['dog_voice_enabled']['default'])
        self.assertTrue(schema['qq_face_enabled']['default'])
        self.assertEqual(schema['qq_face_max_per_reply']['default'], 2)
        self.assertTrue(schema['group_notice_enabled']['default'])
        self.assertFalse(schema['group_notice_auto_inject']['default'])
        self.assertEqual(schema['owner_qq']['default'], '')
        self.assertEqual(schema['bot_aliases']['default'], [])
        self.assertEqual(schema['ad_patrol_instant_trigger_keywords']['default'], [])
        self.assertEqual(schema['ad_patrol_context_size']['default'], 20)
        self.assertEqual(schema['ad_patrol_group_allowed_sites']['default'], [])
        self.assertEqual(schema['ad_patrol_group_custom_rules']['default'], [])
        self.assertTrue(schema['summary_enabled']['default'])
        self.assertEqual(schema['summary_permission_mode']['default'], 'admin')
        self.assertEqual(schema['summary_permission_mode']['options'], ['admin', 'owner_only'])
        self.assertEqual(schema['summary_output_mode']['default'], 'card')
        self.assertEqual(schema['summary_image_api_url']['default'], '')
        self.assertEqual(schema['summary_image_api_key']['default'], '')
        self.assertTrue(schema['poke_interaction_enabled']['default'])
        self.assertEqual(schema['poke_back_probability']['default'], 70)
        self.assertEqual(schema['poke_reply_probability']['default'], 80)
        self.assertEqual(schema['poke_cooldown_seconds']['default'], 15)
        self.assertTrue(schema['avatar_view_enabled']['default'])
        self.assertEqual(schema['avatar_view_cooldown_seconds']['default'], 10)
        self.assertFalse(schema['recall_archive_enabled']['default'])
        self.assertEqual(schema['recall_archive_group_whitelist']['default'], [])
        self.assertEqual(schema['recall_archive_retention_hours']['default'], 24)
        self.assertEqual(schema['recall_archive_max_disk_mb']['default'], 100)

    async def test_request_contents_and_event_unchanged(self):
        event = make_event(OWNER)
        event.is_admin = False
        event.is_wake = False
        event.is_at_or_wake_command = False
        raw_before = deepcopy(event.message_obj.raw_message)
        request = ProviderRequest(prompt='普通正文', system_prompt='原有人设',
                                  contexts=[{'role': 'user', 'content': '已有记忆'}])
        before = deepcopy(request.__dict__)
        await self.attach(event, request)
        for key, value in before.items():
            if key != 'system_prompt':
                self.assertEqual(getattr(request, key), value, key)
        self.assertEqual(event.message_obj.raw_message, raw_before)
        self.assertFalse(event.is_admin)
        self.assertFalse(event.is_wake)
        self.assertFalse(event.is_at_or_wake_command)
        self.assertTrue(request.system_prompt.startswith('原有人设'))
        self.assertIn('"当前发送者是主人":true', request.system_prompt)

    async def test_disabled_and_other_platforms(self):
        self.plugin.config['recognize_identity_enabled'] = False
        request = await self.attach(make_event(OWNER))
        self.assertEqual(request.system_prompt, '原有人设')
        self.plugin.config['recognize_identity_enabled'] = True
        for platform in ('qq_official', 'telegram', ''):
            request = await self.attach(make_event(OWNER, platform=platform))
            self.assertEqual(request.system_prompt, '原有人设')

    async def test_repeated_hook_replaces_only_own_block(self):
        request = await self.attach(make_event(OWNER))
        await self.attach(make_event(MEMBER), request)
        self.assertEqual(request.system_prompt.count('<qq_chat_identity_v1>'), 1)
        self.assertIn('"当前发送者是主人":false', request.system_prompt)
        self.assertTrue(request.system_prompt.startswith('原有人设'))
        self.plugin.config['recognize_identity_enabled'] = False
        await self.attach(make_event(), request)
        self.assertEqual(request.system_prompt, '原有人设')

    async def test_owner_configuration_updates(self):
        request = await self.attach(make_event(OWNER))
        self.plugin.config['owner_qq'] = MEMBER
        await self.attach(make_event(OWNER), request)
        self.assertIn('"当前发送者是主人":false', request.system_prompt)

    async def test_concurrent_requests_do_not_share_identity(self):
        owner, member = await asyncio.gather(self.attach(make_event(OWNER)), self.attach(make_event()))
        self.assertIn('"当前发送者是主人":true', owner.system_prompt)
        self.assertIn('"当前发送者是主人":false', member.system_prompt)

    async def test_role_present_never_queries_api(self):
        event = make_event()
        event.bot = SimpleNamespace(call_action=AsyncMock())
        await self.attach(event)
        event.bot.call_action.assert_not_awaited()

    async def test_role_missing_queries_only_current_member(self):
        event = make_event(role=None)
        event.bot = SimpleNamespace(call_action=AsyncMock(return_value={
            'user_id': int(MEMBER), 'group_id': int(GROUP), 'role': 'admin'}))
        request = await self.attach(event)
        event.bot.call_action.assert_awaited_once_with(action='get_group_member_info',
            group_id=int(GROUP), user_id=int(MEMBER), no_cache=True)
        self.assertIn('"当前群身份":"管理员"', request.system_prompt)

    async def test_role_disabled_never_queries_api(self):
        self.plugin.config['recognize_group_roles'] = False
        event = make_event(role=None)
        event.bot = SimpleNamespace(call_action=AsyncMock())
        await self.attach(event)
        event.bot.call_action.assert_not_awaited()

    async def test_lookup_failure_does_not_interrupt_chat(self):
        for error in (TimeoutError(), RuntimeError('模拟失败')):
            event = make_event(role=None)
            event.bot = SimpleNamespace(call_action=AsyncMock(side_effect=error))
            request = await self.attach(event)
            self.assertIn('"当前群身份":"未确认"', request.system_prompt)

    async def test_lookup_is_bounded(self):
        event = make_event(role=None)
        async def slow(**kwargs):
            await asyncio.sleep(60)
        event.bot = SimpleNamespace(call_action=slow)
        start = asyncio.get_running_loop().time()
        request = await self.attach(event)
        elapsed = asyncio.get_running_loop().time() - start
        self.assertLess(elapsed, 3)
        self.assertIn('"当前群身份":"未确认"', request.system_prompt)

    async def test_cancellation_not_swallowed(self):
        event = make_event(role=None)
        event.bot = SimpleNamespace(call_action=AsyncMock(side_effect=asyncio.CancelledError()))
        with self.assertRaises(asyncio.CancelledError):
            await self.attach(event)

    async def test_unverified_events_do_not_query_or_grant_owner(self):
        event = make_event(OWNER)
        event.message_obj.raw_message['post_type'] = 'notice'
        event.bot = SimpleNamespace(call_action=AsyncMock())
        request = await self.attach(event)
        event.bot.call_action.assert_not_awaited()
        self.assertIn('"发送者已核实":false', request.system_prompt)

    async def test_identity_not_saved_in_assembled_context(self):
        request = await self.attach(make_event(OWNER))
        context = await request.assemble_context()
        self.assertNotIn('qq_chat_identity_v1', str(context))
        self.assertEqual(request.contexts, [])

    async def test_astrna_cannot_move_identity_to_user_content(self):
        from astrbot.api import logger
        from data.plugins.astrbot_plugin_AstrNa.astrna.modules.dynamic_system_prompt import DynamicSystemPromptModule
        from .compat import install_astrna_compat
        original = DynamicSystemPromptModule._run_wrapped_handler
        restore = install_astrna_compat()
        self.assertIsNotNone(restore)
        module = DynamicSystemPromptModule(logger=logger, kv_store=SimpleNamespace())
        handler = SimpleNamespace(handler_module_path='data.plugins.astrbot_plugin_qq_group_fun.main',
                                  handler_full_name='chat_identity.attach_identity')
        wrapper = module._build_handler_wrapper(handler, self.plugin.attach_identity)
        try:
            # 超过缓存插件的三轮学习门槛，仍必须保留每一轮独立的系统身份。
            for sender in (OWNER, MEMBER, '112233445', OWNER, MEMBER):
                request = ProviderRequest(prompt='你好', system_prompt='原有人设')
                await wrapper(make_event(sender), request)
                self.assertIn('qq_chat_identity_v1', request.system_prompt)
                self.assertNotIn('qq_chat_identity_v1', str(request.extra_user_content_parts))
                self.assertEqual(module._observed_diffs, {})
                self.assertEqual(module._takeover_rules, {})
            self.assertIsNone(install_astrna_compat())
        finally:
            restore()
        self.assertIs(DynamicSystemPromptModule._run_wrapped_handler, original)

    async def test_astrna_still_optimizes_other_plugins(self):
        from astrbot.api import logger
        from data.plugins.astrbot_plugin_AstrNa.astrna.modules.dynamic_system_prompt import DynamicSystemPromptModule
        from .compat import install_astrna_compat
        restore = install_astrna_compat()
        module = DynamicSystemPromptModule(logger=logger, kv_store=SimpleNamespace())
        handler = SimpleNamespace(handler_module_path='example.other_plugin',
                                  handler_full_name='example.append_prompt')
        async def ordinary_handler(event, request):
            request.system_prompt += '\n其他插件动态内容：' + event.get_sender_id()
        wrapper = module._build_handler_wrapper(handler, ordinary_handler)
        try:
            for sender in (OWNER, MEMBER, '112233445', '556677889'):
                request = ProviderRequest(prompt='你好', system_prompt='原有人设')
                await wrapper(make_event(sender), request)
            self.assertTrue(module._takeover_rules)
            self.assertTrue(request.extra_user_content_parts)
        finally:
            if restore:
                restore()


if __name__ == '__main__':
    unittest.main()
