"""验证自然点歌与查歌词：音频严格校验、歌名歌手打分防野歌、语音优先与自动降级发文件、冷却保护与歌词清洗。"""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from astrbot.api.message_components import Plain
from astrbot.core.provider.register import llm_tools

from .music_player import (
    MIN_VALID_AUDIO_BYTES,
    MUSIC_LYRICS_TOOL,
    MUSIC_PLAY_TOOL,
    SongCandidate,
    clean_lrc_text,
    detect_audio_format,
    score_song_candidate,
)
from .test_group_admin import GROUP, MEMBER, OWNER, make_group_event, make_plugin


def _fake_mp3_bytes(size: int = 32768) -> bytes:
    """构造通过魔数头和最小体积校验的模拟 MP3 字节流。"""
    return b"ID3\x04\x00\x00\x00\x00\x00\x00" + (b"\xff\xfb\x90\x64" * ((size // 4) + 1))


class MusicPlayerUnitTests(unittest.IsolatedAsyncioTestCase):
    def test_detect_audio_format_blocks_8_byte_garbage_and_html_pages(self):
        """验证严格音频魔数与体积校验，彻底拦截 8 字节坏文件、HTML 和 JSON 报错页。"""
        self.assertEqual(detect_audio_format(b"notfound"), "")
        self.assertEqual(detect_audio_format(b"ID3" + b"\x00" * 100), "")  # 小于 16KB 拦截
        self.assertEqual(detect_audio_format(b"<!DOCTYPE html>" + b"x" * MIN_VALID_AUDIO_BYTES, "text/html"), "")
        self.assertEqual(detect_audio_format(b'{"code":500,"msg":"err"}' + b" " * MIN_VALID_AUDIO_BYTES), "")

        self.assertEqual(detect_audio_format(_fake_mp3_bytes()), "mp3")
        self.assertEqual(detect_audio_format(b"\xff\xfb\x90\x64" + b"\x00" * MIN_VALID_AUDIO_BYTES), "mp3")
        self.assertEqual(detect_audio_format(b"fLaC" + b"\x00" * MIN_VALID_AUDIO_BYTES), "flac")
        self.assertEqual(detect_audio_format(b"\x00\x00\x00\x18ftypM4A " + b"\x00" * MIN_VALID_AUDIO_BYTES), "m4a")
        self.assertEqual(detect_audio_format(b"RIFF\x24\x00\x00\x00WAVE" + b"\x00" * MIN_VALID_AUDIO_BYTES), "wav")

    def test_score_song_candidate_prefers_exact_artist_and_penalizes_ktv_noise(self):
        """验证歌手+歌名打分能准确区分原唱与错歌手/伴奏噪声版本。"""
        exact = score_song_candidate("Represent feat. Kimbara Chieko", "DJ OKAWARI", "Represent feat. Kimbara Chieko", "DJ OKAWARI")
        wrong_artist = score_song_candidate("Represent feat. Kimbara Chieko", "DJ OKAWARI", "Represent feat. Kimbara Chieko", "Liora Voss")
        self.assertGreater(exact, wrong_artist + 0.4)

        original = score_song_candidate("晴天", "周杰伦", "晴天", "周杰伦")
        ktv_noise = score_song_candidate("晴天", "周杰伦", "晴天 (KTV版伴奏)", "周杰伦")
        self.assertGreater(original, ktv_noise + 0.2)

        unrelated = score_song_candidate("晴天", "周杰伦", "完全无关的野歌", "路人歌手")
        self.assertLess(unrelated, 0.3)

    def test_clean_lrc_text_strips_timestamps_and_duplicates(self):
        """验证歌词清洗能去除时间标签与连续重复空行。"""
        raw = "[00:00.00]作词: 测试\n[00:01.12]第一句歌词\n[00:05.00]第一句歌词\n[00:08.50]第二句歌词\n"
        cleaned = clean_lrc_text(raw)
        self.assertNotIn("[00:", cleaned)
        self.assertEqual(cleaned.splitlines(), ["作词: 测试", "第一句歌词", "第二句歌词"])

    async def test_play_music_voice_first_auto_fallback_file_cooldown_and_lyrics(self):
        """验证语音优先发送、超时长/失败自动降级发真实 MP3 文件、冷却保护与查歌词工具。"""
        self.assertIsNotNone(llm_tools.get_func(MUSIC_PLAY_TOOL))
        self.assertIsNotNone(llm_tools.get_func(MUSIC_LYRICS_TOOL))

        sample_mp3 = _fake_mp3_bytes(40000)
        cand = SongCandidate(
            source="vkeys_qq",
            source_label="QQ音乐",
            song_id="867689",
            mid="003G6GZE2t7NL4",
            title="Represent feat. Kimbara Chieko",
            artist="DJ OKAWARI",
            audio_url="https://example.invalid/represent.mp3",
            score=1.35,
        )

        bot = SimpleNamespace(call_action=AsyncMock(return_value={"status": "ok", "retcode": 0}))
        plugin = make_plugin(
            {
                "music_enabled": True,
                "music_default_send_mode": "voice",
                "music_max_voice_seconds": 360,
                "music_cooldown_seconds": 30,
            }
        )

        with (
            patch(
                "astrbot_plugin_qq_group_fun.music_player._search_and_download_best_song_sync",
                return_value=(cand, sample_mp3, "mp3", ""),
            ),
            patch(
                "astrbot_plugin_qq_group_fun.music_player._probe_and_transcode_audio_sync",
                return_value=(sample_mp3, 210.0),
            ),
        ):
            # 1. 普通成员默认点歌 -> 走 base64:// 发送 QQ 语音条
            ev1 = make_group_event([Plain("我想听 DJ OKAWARI 的 Represent")], sender=MEMBER, role="member", bot=bot)
            r1 = await plugin.play_qq_music(ev1, song_name="Represent feat. Kimbara Chieko", artist="DJ OKAWARI")
            self.assertIn("已通过 QQ 语音发送", r1)
            self.assertIn("DJ OKAWARI", r1)
            rec_calls = [c for c in bot.call_action.await_args_list if c.kwargs.get("action") == "send_group_msg"]
            self.assertEqual(len(rec_calls), 1)
            self.assertEqual(rec_calls[0].kwargs["message"][0]["type"], "record")
            self.assertTrue(rec_calls[0].kwargs["message"][0]["data"]["file"].startswith("base64://"))

            # 2. 同一普通成员冷却期内再次点歌 -> 冷却拦截
            ev_cd = make_group_event([Plain("再来一首")], sender=MEMBER, role="member", bot=bot)
            r_cd = await plugin.play_qq_music(ev_cd, song_name="晴天")
            self.assertIn("太频繁", r_cd)

            # 3. 固定主人不受冷却限制，明确要求 send_mode='file' -> 直接走 upload_group_file
            bot.call_action.reset_mock()
            ev_file = make_group_event([Plain("把这首歌发成文件")], sender=OWNER, role="owner", bot=bot)
            r_file = await plugin.play_qq_music(ev_file, song_name="Represent", artist="DJ OKAWARI", send_mode="file")
            self.assertIn("已发送真实 MP3 音频文件", r_file)
            up_calls = [c for c in bot.call_action.await_args_list if c.kwargs.get("action") == "upload_group_file"]
            self.assertEqual(len(up_calls), 1)
            self.assertTrue(up_calls[0].kwargs["name"].endswith(".mp3"))
            self.assertTrue(up_calls[0].kwargs["file"].startswith("base64://"))

        # 4. 歌曲时长超过语音上限（例如 500s > 360s）-> 自动降级发真实 MP3 文件并如实说明
        bot.call_action.reset_mock()
        with (
            patch(
                "astrbot_plugin_qq_group_fun.music_player._search_and_download_best_song_sync",
                return_value=(cand, sample_mp3, "mp3", ""),
            ),
            patch(
                "astrbot_plugin_qq_group_fun.music_player._probe_and_transcode_audio_sync",
                return_value=(sample_mp3, 500.0),
            ),
        ):
            ev_long = make_group_event([Plain("放一首长交响曲")], sender=OWNER, role="owner", bot=bot)
            r_long = await plugin.play_qq_music(ev_long, song_name="Represent", artist="DJ OKAWARI")
            self.assertIn("超过语音上限", r_long)
            self.assertIn("已自动改为发送真实 MP3 音频文件", r_long)
            self.assertEqual(
                [c for c in bot.call_action.await_args_list if c.kwargs.get("action") == "upload_group_file"][0].kwargs["group_id"],
                int(GROUP),
            )

        # 5. 查歌词只读工具
        with patch(
            "astrbot_plugin_qq_group_fun.music_player._fetch_lyrics_sync",
            return_value=(cand, "故事的小黄花\n从出生那年就飘着"),
        ):
            ev_lrc = make_group_event([Plain("查一下歌词")], sender=MEMBER, role="member", bot=bot)
            r_lrc = await plugin.query_qq_song_lyrics(ev_lrc, song_name="晴天", artist="周杰伦")
            self.assertIn("故事的小黄花", r_lrc)

    def test_kuwo_nested_parser_and_parallel_source_circuit_breaker(self):
        """验证酷我含嵌套对象的搜索结果完整解析，以及慢音源挂起时并发不阻塞并自动熔断跳过。"""
        import time as _time
        from .music_player import (
            FULL_TRACK_MIN_BYTES,
            _is_source_cooled_down,
            _parse_kuwo_search_entries,
            _reset_source_cooldowns,
            _search_and_download_best_song_sync,
        )

        # 1. 酷我返回含嵌套 dict 的单引号结构（老正则会返回空，新解析器必须完整提取）
        kuwo_raw = (
            "{'HIT':'1','abslist':[{'MUSICRID':'MUSIC_596243616','SONGNAME':'我只在乎你',"
            "'ARTIST':'邓丽君','ALBUM':'经典','payInfo':{'play':'1100'}}]}"
        )
        entries = _parse_kuwo_search_entries(kuwo_raw, limit=5)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["SONGNAME"], "我只在乎你")
        self.assertEqual(entries[0]["ARTIST"], "邓丽君")

        # 2. 模拟 vkeys 挂起 10 秒而网易云直连毫秒级返回，验证搜歌在 5 秒内完成、成功下载且 vkeys 被熔断
        _reset_source_cooldowns()
        full_mp3 = _fake_mp3_bytes(FULL_TRACK_MIN_BYTES + 4096)

        def _slow_vkeys(*_a, **_kw):
            _time.sleep(8.0)
            return []

        wy_cand = SongCandidate(
            source="netease_direct",
            source_label="网易云音乐",
            song_id="1888076998",
            title="我只在乎你",
            artist="邓丽君",
            score=1.35,
        )
        t0 = _time.monotonic()
        with (
            patch("astrbot_plugin_qq_group_fun.music_player._search_vkeys_sync", side_effect=_slow_vkeys),
            patch("astrbot_plugin_qq_group_fun.music_player._search_netease_direct_sync", return_value=[wy_cand]),
            patch("astrbot_plugin_qq_group_fun.music_player._search_kuwo_sync", return_value=[]),
            patch(
                "astrbot_plugin_qq_group_fun.music_player._download_verified_audio_ex_sync",
                return_value=(full_mp3, "mp3", False),
            ),
        ):
            cand, audio, fmt, err = _search_and_download_best_song_sync("我只在乎你", "邓丽君")
        elapsed = _time.monotonic() - t0
        self.assertEqual(err, "")
        self.assertIsNotNone(cand)
        self.assertEqual(cand.title, "我只在乎你")
        self.assertEqual(fmt, "mp3")
        self.assertGreaterEqual(len(audio), FULL_TRACK_MIN_BYTES)
        self.assertLess(elapsed, 6.0)
        self.assertTrue(_is_source_cooled_down("vkeys"))
        _reset_source_cooldowns()


if __name__ == "__main__":
    unittest.main()
