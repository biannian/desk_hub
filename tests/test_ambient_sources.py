# Copyright (c) iGroup China.
# All rights reserved.
"""画面配置解析。"""

import unittest
from unittest.mock import Mock, patch

from ambient_sources import check_source, effective_sources, parse_sources


class AmbientSourceHealthTest(unittest.TestCase):
    def _response(self, body: bytes):
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.status = 200
        response.read.return_value = body
        return response

    def test_bilibili_replay_is_not_treated_as_live(self):
        response = self._response(b'{"data":{"live_status":2}}')
        with patch("ambient_sources._open", return_value=response):
            self.assertEqual(check_source({"type": "bilibili", "room_id": "123"}), "当前未开播")

    def test_youtube_embed_must_be_live_now(self):
        response = self._response(b'{"playabilityStatus":{"status":"OK"},"videoDetails":{"isLiveContent":true}}')
        with patch("ambient_sources._open", return_value=response):
            self.assertEqual(
                check_source({"type": "youtube", "video_id": "BVKRAzTSnB0"}),
                "YouTube 当前未开播或不是实时直播",
            )

    def test_youtube_unplayable_video_is_rejected(self):
        response = self._response(b'{"playabilityStatus":{"status":"ERROR"},"isLiveNow":true}')
        with patch("ambient_sources._open", return_value=response):
            self.assertEqual(
                check_source({"type": "youtube", "video_id": "BVKRAzTSnB0"}),
                "YouTube 当前不可播放",
            )


class AmbientSourceParseTest(unittest.TestCase):
    def test_disabled_sources_are_excluded_without_resuming_defaults(self) -> None:
        """验证旧配置默认启用，同时支持整份自定义列表停用。

        @author Kai
        @date 2026/12/23 11:37
        """
        old = {"title": "旧直播", "type": "youtube", "video_id": "BVKRAzTSnB0"}
        disabled = {**old, "title": "暂时停用", "enabled": False}
        self.assertEqual([source["title"] for source in effective_sources([old, disabled])], ["旧直播"])
        self.assertEqual(effective_sources([disabled]), [])

    def test_empty_text_uses_checked_defaults(self) -> None:
        sources, errors = parse_sources("")
        self.assertEqual(sources, [])
        self.assertEqual(errors, [])
        titles = [item["title"] for item in effective_sources(sources)]
        self.assertIn("泸沽湖星空", titles)
        self.assertIn("SkiesLIVE 全天空", titles)

    def test_youtube_link_keeps_video_id(self) -> None:
        sources, errors = parse_sources("星空 | youtube | https://www.youtube.com/watch?v=zY-ep8L9KGQ")
        self.assertEqual(errors, [])
        self.assertEqual(sources[0]["video_id"], "zY-ep8L9KGQ")

    def test_bilibili_room_is_kept(self) -> None:
        sources, errors = parse_sources("湖边 | bilibili | 房间 22694438")
        self.assertEqual(errors, [])
        self.assertEqual(sources[0]["room_id"], "22694438")

    def test_youtube_rejects_bad_id_and_foreign_website(self) -> None:
        """验证解析不会截断伪造 ID 或从其他域名提取视频。

        @author Kai
        @date 2026/12/17 13:52
        """
        for target in (
            "2783282721500000000",
            "https://www.youtube.com/watch?v=zY-ep8L9KGQlong",
            "https://example.org/watch?v=zY-ep8L9KGQ",
        ):
            with self.subTest(target=target):
                sources, errors = parse_sources(f"直播 | youtube | {target}")
                self.assertEqual(sources, [])
                self.assertEqual(len(errors), 1)

    def test_douyin_link_keeps_room_id(self) -> None:
        sources, errors = parse_sources("星空 | douyin | https://live.douyin.com/394260640881")
        self.assertEqual(errors, [])
        self.assertEqual(sources[0]["type"], "douyin")
        self.assertEqual(sources[0]["room_id"], "394260640881")
