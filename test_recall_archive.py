"""验证群撤回图文静默留存、临时文件删除免疫、权限联动查询、多模态返图与自动滚动清理。"""

import asyncio
import io
import os
from pathlib import Path
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from PIL import Image as PILImage

from astrbot.api.message_components import Image, Plain
from astrbot.core.provider.register import llm_tools

from .recall_archive import (
    RECALL_QUERY_TOOL,
    RecallArchiveService,
    recall_archive_group_allowed,
)
from .test_group_admin import (
    ADMIN,
    BOT,
    GROUP,
    MEMBER,
    OWNER,
    TARGET,
    make_group_event,
    make_plugin,
)


def _make_sample_png(color=(220, 80, 90), size=(96, 96)) -> bytes:
    """生成真实有效的 PNG 图片字节用于隔离测试。"""
    buf = io.BytesIO()
    PILImage.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


class RecallArchiveUnitTests(unittest.IsolatedAsyncioTestCase):
    def test_independent_whitelist_and_safe_path_guard(self):
        """验证撤回留存使用独立开关和独立群白名单，并拒绝路径穿越。"""
        self.assertFalse(recall_archive_group_allowed(GROUP, {}))
        self.assertFalse(
            recall_archive_group_allowed(
                GROUP,
                {"recall_archive_enabled": True, "group_admin_whitelist": [GROUP], "recall_archive_group_whitelist": []},
            )
        )
        self.assertTrue(
            recall_archive_group_allowed(
                GROUP,
                {"recall_archive_enabled": True, "recall_archive_group_whitelist": [GROUP]},
            )
        )
        self.assertFalse(
            recall_archive_group_allowed(
                "299999999",
                {"recall_archive_enabled": True, "recall_archive_group_whitelist": [GROUP]},
            )
        )

        with tempfile.TemporaryDirectory() as td:
            svc = RecallArchiveService({"recall_archive_enabled": True}, storage_dir=td)
            self.assertIsNone(svc._safe_archive_path("../evil.txt"))
            self.assertIsNotNone(svc._safe_archive_path(f"{GROUP}/ok.jpg"))

    async def test_recall_archive_captures_deleted_temp_image_and_enforces_identity_permissions(self):
        """验证消息刚发出临时图即被清理时仍能完整留存撤回图；普通成员严禁查询，主人/管理默认看图不刷屏，按需发群/私聊。"""
        self.assertIsNotNone(llm_tools.get_func(RECALL_QUERY_TOOL))

        with tempfile.TemporaryDirectory() as td:
            members = [
                {"user_id": int(OWNER), "nickname": "大主人", "card": "大主人", "role": "owner"},
                {"user_id": int(ADMIN), "nickname": "副管", "card": "群管理小王", "role": "admin"},
                {"user_id": int(MEMBER), "nickname": "普通路人", "card": "普通路人", "role": "member"},
                {"user_id": int(TARGET), "nickname": "捣乱分子", "card": "捣乱小号", "role": "member"},
            ]

            async def fake_action(action, **kw):
                if action == "get_group_member_list":
                    return members
                return {"status": "ok"}

            bot = SimpleNamespace(call_action=AsyncMock(side_effect=fake_action))
            plugin = make_plugin(
                {
                    "recall_archive_enabled": True,
                    "recall_archive_group_whitelist": [GROUP],
                    "recall_archive_retention_hours": 24,
                    "recall_archive_max_disk_mb": 100,
                }
            )
            plugin.group_admin.recall_archive = RecallArchiveService(plugin.config, storage_dir=td)

            # 1. 捣乱成员发送文字+本地临时图片，随后模拟 native_video 钩子立刻删掉临时图文件
            fd, tmp_png = tempfile.mkstemp(suffix=".png")
            os.close(fd)
            try:
                Path(tmp_png).write_bytes(_make_sample_png((200, 50, 50)))
                img_comp = Image(file=tmp_png, url=tmp_png, path=tmp_png)
                ev_msg = make_group_event(
                    [Plain("骂人测试内容"), img_comp],
                    sender=TARGET,
                    role="member",
                    msg_id="77001",
                    bot=bot,
                )
                ev_msg.message_obj.raw_message["sender"]["card"] = "捣乱小号"
                await plugin.monitor_group_admin_events(ev_msg)
            finally:
                if os.path.exists(tmp_png):
                    os.remove(tmp_png)
            self.assertFalse(os.path.exists(tmp_png))

            # 2. 捣乱成员立刻撤回该消息 -> 静默归档，不发群刷屏，不触发默认对话
            ev_recall = make_group_event([], sender=TARGET, role="member", bot=bot)
            ev_recall.message_obj.raw_message = {
                "post_type": "notice",
                "notice_type": "group_recall",
                "group_id": int(GROUP),
                "user_id": int(TARGET),
                "operator_id": int(TARGET),
                "message_id": 77001,
                "self_id": int(BOT),
            }
            ev_recall.stopped = False
            ev_recall.stop_event = lambda: setattr(ev_recall, "stopped", True)
            ev_recall.should_call_llm = lambda flag: setattr(ev_recall, "_llm_flag", flag)
            await plugin.monitor_group_admin_events(ev_recall)
            self.assertTrue(ev_recall.stopped)
            self.assertFalse(ev_recall._llm_flag)
            archived = ev_recall.get_extra("_qqfun_recall_archived")
            self.assertIsNotNone(archived)
            self.assertEqual(len(archived["image_files"]), 1)
            self.assertTrue((Path(td) / archived["image_files"][0]).is_file())
            # 撤回归档期间静默，绝不往群里发送播报消息
            self.assertEqual(
                [c for c in bot.call_action.await_args_list if c.kwargs.get("action") == "send_group_msg"],
                [],
            )

            # 3. 普通成员尝试问“刚才撤回了什么” -> 严禁查看，不泄露任何正文和图片
            ev_member_ask = make_group_event([Plain("刚才撤回了什么")], sender=MEMBER, role="member", bot=bot)
            res_denied = await plugin.query_qq_recalled_messages(ev_member_ask)
            self.assertIsInstance(res_denied, str)
            self.assertIn("权限不足", res_denied)
            self.assertNotIn("骂人测试内容", res_denied)

            # 4. 群管理员按免 @ 昵称查询（默认 send_images='none'）-> 返回多模态 CallToolResult 且不往群里发图
            ev_admin_ask = make_group_event([Plain("捣乱小号刚才撤回了什么")], sender=ADMIN, role="admin", bot=bot)
            res_admin = await plugin.query_qq_recalled_messages(ev_admin_ask, target_name="捣乱")
            self.assertTrue(hasattr(res_admin, "content"))
            self.assertEqual(len(res_admin.content), 2)
            self.assertIn("骂人测试内容", res_admin.content[0].text)
            self.assertIn("本人撤回", res_admin.content[0].text)
            self.assertIn("未将撤回原图发出", res_admin.content[0].text)
            self.assertEqual(res_admin.content[1].type, "image")
            self.assertEqual(
                [c for c in bot.call_action.await_args_list if c.kwargs.get("action") == "send_group_msg"],
                [],
            )

            # 5. 固定主人明确要求私聊发（send_images='private'）-> 同时私聊发文字记录和原图，绝不发群里
            ev_owner_priv = make_group_event([Plain("把撤回的私聊发我")], sender=OWNER, role="owner", bot=bot)
            res_priv = await plugin.query_qq_recalled_messages(ev_owner_priv, send_images="private")
            self.assertIn("私聊送达状态：成功", res_priv.content[0].text)
            self.assertIn("1 张撤回原图", res_priv.content[0].text)
            priv_calls = [c for c in bot.call_action.await_args_list if c.kwargs.get("action") == "send_private_msg"]
            self.assertEqual(len(priv_calls), 2)
            self.assertEqual(priv_calls[0].kwargs["user_id"], int(OWNER))
            self.assertIsInstance(priv_calls[0].kwargs["message"], str)
            self.assertIn("骂人测试内容", priv_calls[0].kwargs["message"])
            self.assertEqual(priv_calls[1].kwargs["user_id"], int(OWNER))
            self.assertTrue(priv_calls[1].kwargs["message"][0]["data"]["file"].startswith("base64://"))

            # 6. 固定主人明确要求发到群里（send_images='group'）-> 发到本群
            ev_owner_grp = make_group_event([Plain("把撤回的图发群里")], sender=OWNER, role="owner", bot=bot)
            res_grp = await plugin.query_qq_recalled_messages(ev_owner_grp, send_images="group")
            self.assertIn("已将这 1 张撤回原图发送到", res_grp.content[0].text)
            grp_calls = [c for c in bot.call_action.await_args_list if c.kwargs.get("action") == "send_group_msg"]
            self.assertEqual(len(grp_calls), 1)

            await plugin.group_admin.close()

    async def test_instant_recall_waits_for_background_remote_image_fetch(self):
        """验证仅含远程 URL 的图片刚发完 0.05 秒就被秒撤时，归档流程会短暂等待抓取完成再落盘。"""
        with tempfile.TemporaryDirectory() as td:
            cfg = {"recall_archive_enabled": True, "recall_archive_group_whitelist": [GROUP]}
            svc = RecallArchiveService(cfg, storage_dir=td)
            png_bytes = _make_sample_png((60, 180, 120))

            def slow_download(url, timeout=8.0):
                time.sleep(0.08)
                return png_bytes, "image/png"

            with patch("astrbot_plugin_qq_group_fun.recall_archive._download_image_url_sync", side_effect=slow_download):
                svc.stage_group_message(
                    group_id=GROUP,
                    message_id="88001",
                    sender_qq=TARGET,
                    sender_name="秒撤测试员",
                    text="[图片]",
                    image_components=[Image(url="https://example.invalid/pic.png", file="https://example.invalid/pic.png")],
                    raw_image_urls=["https://example.invalid/pic.png"],
                )
                rec = await svc.archive_recalled_message(
                    group_id=GROUP,
                    message_id="88001",
                    sender_qq=TARGET,
                    sender_name="秒撤测试员",
                )
            self.assertIsNotNone(rec)
            self.assertEqual(len(rec["image_files"]), 1)
            self.assertTrue((Path(td) / rec["image_files"][0]).is_file())
            await svc.close()

    async def test_retention_expiration_and_rolling_disk_cap_cleanup(self):
        """验证超期撤回记录与图片自动删除，且超磁盘上限时从最旧图片滚动清理。"""
        with tempfile.TemporaryDirectory() as td:
            cfg = {
                "recall_archive_enabled": True,
                "recall_archive_group_whitelist": [GROUP],
                "recall_archive_retention_hours": 1,
                "recall_archive_max_disk_mb": 10,
            }
            svc = RecallArchiveService(cfg, storage_dir=td)
            gdir = Path(td) / GROUP
            gdir.mkdir(parents=True, exist_ok=True)

            # 写入一条 3 小时前过期记录 + 一条当前有效记录
            old_img = gdir / "old.jpg"
            new_img = gdir / "new.jpg"
            old_img.write_bytes(_make_sample_png((10, 10, 10)))
            new_img.write_bytes(_make_sample_png((250, 250, 250)))
            now = time.time()
            svc._save_group_records(
                GROUP,
                [
                    {
                        "group_id": GROUP,
                        "message_id": "1",
                        "sender_qq": TARGET,
                        "sender_name": "旧人",
                        "recalled_ts": now - 7200,
                        "time_str": "2026-01-01 00:00:00",
                        "text": "过期消息",
                        "image_files": [f"{GROUP}/old.jpg"],
                    },
                    {
                        "group_id": GROUP,
                        "message_id": "2",
                        "sender_qq": TARGET,
                        "sender_name": "新人",
                        "recalled_ts": now - 60,
                        "time_str": "2026-01-01 02:00:00",
                        "text": "有效消息",
                        "image_files": [f"{GROUP}/new.jpg"],
                    },
                ],
            )
            stats = svc.prune_archives(force=True)
            self.assertEqual(stats["expired_records"], 1)
            self.assertFalse(old_img.exists())
            self.assertTrue(new_img.exists())
            remaining = svc.query_records(GROUP, limit=5)
            self.assertEqual(len(remaining), 1)
            self.assertEqual(remaining[0]["text"], "有效消息")
            await svc.close()


if __name__ == "__main__":
    unittest.main()
