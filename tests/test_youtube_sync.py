"""YouTube 影片同步與抗 Bot 多層備援解析離線單元測試 (tests/test_youtube_sync.py)。"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.youtube_match import MatchEvent, parse_video_title, score_video_against_event
from src.youtube_sync import (
    TAIPEI_TZ,
    _extract_next_metadata_from_payload,
    _parse_channel_rss_xml,
    _parse_human_date_to_iso,
    _parse_iso8601_duration,
    fetch_next_metadata,
    fetch_watch_metadata,
    sync_youtube_videos,
)


def _mock_response(
    status_code: int = 200,
    *,
    text: str = "",
    json_data: dict | None = None,
    url: str = "https://www.youtube.com/test",
) -> httpx.Response:
    req = httpx.Request("GET", url)
    if json_data is not None:
        return httpx.Response(status_code, json=json_data, request=req)
    return httpx.Response(status_code, text=text, request=req)


class TestYoutubeSyncParsers(unittest.TestCase):
    def test_parse_iso8601_duration(self) -> None:
        """驗證 ISO 8601 片長解析支援時分秒、純秒數、天數與異常格式。"""
        self.assertEqual(_parse_iso8601_duration("PT1H42M50S"), 6170)
        self.assertEqual(_parse_iso8601_duration("PT5896S"), 5896)
        self.assertEqual(_parse_iso8601_duration("P0DT1H38M17S"), 5897)
        self.assertEqual(_parse_iso8601_duration("PT45M"), 2700)
        self.assertIsNone(_parse_iso8601_duration(None))
        self.assertIsNone(_parse_iso8601_duration(""))
        self.assertIsNone(_parse_iso8601_duration("invalid"))
        self.assertIsNone(_parse_iso8601_duration("PT"))

    def test_parse_human_date_to_iso(self) -> None:
        """驗證中文、英文、斜線與相對時間文案能正確轉為台灣日期。"""
        fixed_now = datetime(2026, 12, 6, 17, 30, tzinfo=TAIPEI_TZ)

        self.assertEqual(
            _parse_human_date_to_iso("串流直播日期：2026年12月6日"),
            "2026-12-06",
        )
        self.assertEqual(_parse_human_date_to_iso("2026年6月9日"), "2026-06-09")
        self.assertEqual(
            _parse_human_date_to_iso("Streamed live on Dec 6, 2026"),
            "2026-12-06",
        )
        self.assertEqual(_parse_human_date_to_iso("2026/12/6"), "2026-12-06")
        self.assertEqual(
            _parse_human_date_to_iso("3 小時前開始直播", now_taipei=fixed_now),
            "2026-12-06",
        )
        self.assertEqual(
            _parse_human_date_to_iso("Streamed live 5 hours ago", now_taipei=fixed_now),
            "2026-12-06",
        )
        self.assertEqual(
            _parse_human_date_to_iso("2 天前", now_taipei=fixed_now),
            "2026-12-04",
        )
        self.assertIsNone(_parse_human_date_to_iso("2026年13月45日"))
        self.assertIsNone(_parse_human_date_to_iso("未知日期"))

    def test_fetch_watch_metadata_falls_back_to_meta_tags_on_login_required(self) -> None:
        """模擬 watch page 因 LOGIN_REQUIRED 缺 microformat 時，從 <meta> 標籤還原台灣日期與片長。"""
        login_required_pr = json.dumps(
            {"playabilityStatus": {"status": "LOGIN_REQUIRED", "reason": "Sign in to confirm you're not a bot"}}
        )
        fake_html = f"""
        <html><head>
        <meta content="【臺中U10 小聯盟】G19 台中小海盜黑 vs 台中小海盜白" itemprop="name">
        <meta itemprop="duration" content="PT1H42M50S">
        <meta itemprop="isLiveBroadcast" content="True">
        <meta itemprop="startDate" content="2026-12-06T07:07:09+00:00">
        </head><body>
        <script>var ytInitialPlayerResponse = {login_required_pr};</script>
        </body></html>
        """
        mock_client = mock.MagicMock(spec=httpx.Client)
        mock_client.get.return_value = _mock_response(200, text=fake_html)

        meta = fetch_watch_metadata("GjvnuNQzPXE", mock_client)
        self.assertEqual(meta["title"], "【臺中U10 小聯盟】G19 台中小海盜黑 vs 台中小海盜白")
        self.assertEqual(meta["duration_sec"], 6170)
        self.assertTrue(meta["is_live_content"])
        self.assertEqual(meta["broadcast_start_utc"], "2026-12-06T07:07:09Z")
        self.assertEqual(meta["broadcast_date_iso"], "2026-12-06")
        self.assertEqual(meta["broadcast_time"], "15:07")

    def test_fetch_next_metadata_sends_taipei_context_and_parses_date(self) -> None:
        """驗證 Layer 2 /youtubei/v1/next 帶入台灣時區並正確解析串流直播日期。"""
        payload = {
            "contents": {
                "twoColumnWatchNextResults": {
                    "results": {
                        "results": {
                            "contents": [
                                {
                                    "videoPrimaryInfoRenderer": {
                                        "title": {
                                            "runs": [{"text": "【臺中U10 小聯盟】G17 台中道奇Minor vs 台中小海盜黑"}]
                                        },
                                        "dateText": {"simpleText": "串流直播日期：2026年12月6日"},
                                    }
                                }
                            ]
                        }
                    }
                }
            }
        }
        extracted = _extract_next_metadata_from_payload(payload)
        self.assertEqual(extracted["broadcast_date_iso"], "2026-12-06")
        self.assertTrue(extracted["is_live_content"])
        self.assertIsNone(extracted["broadcast_time"])

        mock_client = mock.MagicMock(spec=httpx.Client)
        mock_client.post.return_value = _mock_response(200, json_data=payload)
        res = fetch_next_metadata("HcKxIQOQRtc", mock_client)

        self.assertEqual(res["broadcast_date_iso"], "2026-12-06")
        self.assertTrue(res["is_live_content"])
        self.assertIsNone(res["broadcast_time"])
        call_kwargs = mock_client.post.call_args.kwargs
        client_ctx = call_kwargs["json"]["context"]["client"]
        self.assertEqual(client_ctx["utcOffsetMinutes"], 480)
        self.assertEqual(client_ctx["timeZone"], "Asia/Taipei")

    def test_parse_channel_rss_xml_keeps_broadcast_time_none(self) -> None:
        """驗證 Layer 3 RSS XML 能萃取出台灣日期，且刻意保留 broadcast_time 與 utc 為 None。"""
        xml_text = """<?xml version="1.0" encoding="UTF-8"?>
        <feed xmlns:yt="http://www.youtube.com/xml/schemas/2015" xmlns="http://www.w3.org/2005/Atom">
          <entry>
            <yt:videoId>GjvnuNQzPXE</yt:videoId>
            <title>【臺中U10 小聯盟】G19 台中小海盜黑 vs 台中小海盜白</title>
            <published>2026-12-06T20:53:52+00:00</published>
          </entry>
        </feed>
        """
        parsed = _parse_channel_rss_xml(xml_text)
        self.assertIn("GjvnuNQzPXE", parsed)
        item = parsed["GjvnuNQzPXE"]
        # 2026-12-06T20:53:52+00:00 換算台灣時間為 2026-12-07 04:53（屬於賽後歸檔 ±1 天內）
        self.assertEqual(item["broadcast_date_iso"], "2026-12-07")
        self.assertIsNone(item["broadcast_time"])
        self.assertIsNone(item["broadcast_start_utc"])


class TestYoutubeSyncFallbackChain(unittest.TestCase):
    def test_sync_uses_next_fallback_without_calling_ytdlp(self) -> None:
        """Case A：模擬雲端 watch page 被擋時，由 Layer 2 補齊日期且完全不觸發 yt-dlp。"""
        entry = {
            "video_id": "GjvnuNQzPXE",
            "channel_id": "UCZBmgBnKf1GOFEGq1tMdJcg",
            "channel_handle": "@就是棒-臺中桃園高雄",
            "source_tab": "search",
            "title": "【臺中U10 小聯盟】G19 台中小海盜黑 vs 台中小海盜白",
            "url": "https://www.youtube.com/watch?v=GjvnuNQzPXE",
            "duration_sec": 6170,
            "is_live_content": 1,
        }
        empty_meta = {
            "title": None,
            "duration_sec": None,
            "is_live_content": None,
            "broadcast_start_utc": None,
            "broadcast_date_iso": None,
            "broadcast_time": None,
        }
        next_meta = {
            "title": entry["title"],
            "duration_sec": None,
            "is_live_content": True,
            "broadcast_start_utc": None,
            "broadcast_date_iso": "2026-12-06",
            "broadcast_time": None,
        }

        with tempfile.TemporaryDirectory() as tmpdir:
            cache_path = Path(tmpdir) / "youtube_videos.json"
            with (
                mock.patch("src.youtube_sync.list_channel_pirate_entries", side_effect=[[], [entry]]),
                mock.patch("src.youtube_sync.list_channel_search_pirate_entries", return_value=[]),
                mock.patch("src.youtube_sync.fetch_watch_metadata", return_value=dict(empty_meta)),
                mock.patch("src.youtube_sync.fetch_next_metadata", return_value=next_meta) as mock_next,
                mock.patch("src.youtube_sync.fetch_video_metadata_ytdlp") as mock_ytdlp,
            ):
                res = sync_youtube_videos(cache_path=cache_path, full=False, strict=True)

            mock_next.assert_called_once()
            mock_ytdlp.assert_not_called()
            saved_vid = res["videos"]["GjvnuNQzPXE"]
            self.assertEqual(saved_vid["broadcast_date_iso"], "2026-12-06")
            self.assertEqual(saved_vid["is_match_video"], 1)
            self.assertEqual(saved_vid["duration_sec"], 6170)

    def test_sync_falls_back_to_rss_once_per_channel_when_layer1_and_2_fail(self) -> None:
        """Case B：Layer 1 拋 HTTP 錯且 Layer 2 無日期時，同頻道僅抓一次 RSS 並成功補齊，且不呼 yt-dlp。"""
        entries = [
            {
                "video_id": "HcKxIQOQRtc",
                "channel_id": "UCZBmgBnKf1GOFEGq1tMdJcg",
                "channel_handle": "@就是棒-臺中桃園高雄",
                "source_tab": "videos",
                "title": "【臺中U10 小聯盟】G17 台中道奇Minor vs 台中小海盜黑",
                "url": "https://www.youtube.com/watch?v=HcKxIQOQRtc",
                "duration_sec": 5897,
                "is_live_content": 1,
            },
            {
                "video_id": "bWF0F8RgXzo",
                "channel_id": "UCZBmgBnKf1GOFEGq1tMdJcg",
                "channel_handle": "@就是棒-臺中桃園高雄",
                "source_tab": "videos",
                "title": "【臺中U10 小聯盟】G18 台中小海盜白 vs 台中道奇Minor",
                "url": "https://www.youtube.com/watch?v=bWF0F8RgXzo",
                "duration_sec": 4730,
                "is_live_content": 1,
            },
        ]
        empty_meta = {
            "title": None,
            "duration_sec": None,
            "is_live_content": None,
            "broadcast_start_utc": None,
            "broadcast_date_iso": None,
            "broadcast_time": None,
        }
        rss_map = {
            "HcKxIQOQRtc": {**empty_meta, "broadcast_date_iso": "2026-12-06"},
            "bWF0F8RgXzo": {**empty_meta, "broadcast_date_iso": "2026-12-06"},
        }

        with tempfile.TemporaryDirectory() as tmpdir:
            cache_path = Path(tmpdir) / "youtube_videos.json"
            with (
                mock.patch("src.youtube_sync.REQUEST_INTERVAL_SEC", 0.0),
                mock.patch("src.youtube_sync.list_channel_pirate_entries", side_effect=[[], entries]),
                mock.patch("src.youtube_sync.list_channel_search_pirate_entries", return_value=[]),
                mock.patch(
                    "src.youtube_sync.fetch_watch_metadata",
                    side_effect=httpx.HTTPError("403 Forbidden"),
                ),
                mock.patch("src.youtube_sync.fetch_next_metadata", return_value=dict(empty_meta)),
                mock.patch("src.youtube_sync.fetch_channel_rss_metadata", return_value=rss_map) as mock_rss,
                mock.patch("src.youtube_sync.fetch_video_metadata_ytdlp") as mock_ytdlp,
            ):
                res = sync_youtube_videos(cache_path=cache_path, full=False, strict=True)

            mock_rss.assert_called_once()
            mock_ytdlp.assert_not_called()
            self.assertEqual(res["videos"]["HcKxIQOQRtc"]["broadcast_date_iso"], "2026-12-06")
            self.assertEqual(res["videos"]["bWF0F8RgXzo"]["broadcast_date_iso"], "2026-12-06")

    def test_layer2_output_matches_2026_12_06_events_with_high_confidence(self) -> None:
        """整合驗證：Layer 2 產出無具體 HH:MM 的 2026-12-06 影片仍能高分通過自動配對門檻。"""
        ev_normal = MatchEvent(
            event_key="ev_g17",
            boxscore_url="https://myscore.games/show_record.php?id=10137&game_id=470",
            league_id=470,
            league_title="2026 就是棒全國社區棒球秋季聯賽【臺中U10】小聯盟",
            year=2026,
            season="秋季聯賽",
            tournament_type="常規賽",
            age_group="U10",
            division="小聯盟",
            match_date_iso="2026-12-06",
            match_time="12:00",
            away_team="台中道奇Minor",
            home_team="台中小海盜(黑)",
            away_score=11,
            home_score=7,
            is_civil_war=False,
        )
        ev_civil = MatchEvent(
            event_key="ev_g19",
            boxscore_url="https://myscore.games/show_record.php?id=10139&game_id=470",
            league_id=470,
            league_title="2026 就是棒全國社區棒球秋季聯賽【臺中U10】小聯盟",
            year=2026,
            season="秋季聯賽",
            tournament_type="常規賽",
            age_group="U10",
            division="小聯盟",
            match_date_iso="2026-12-06",
            match_time="15:00",
            away_team="台中小海盜(黑)",
            home_team="台中小海盜(白)",
            away_score=24,
            home_score=6,
            is_civil_war=True,
        )

        v_g17 = {
            "video_id": "HcKxIQOQRtc",
            "title": "【臺中U10 小聯盟】G17 台中道奇Minor vs 台中小海盜黑",
            "broadcast_date_iso": "2026-12-06",
            "broadcast_time": None,
        }
        v_g19 = {
            "video_id": "GjvnuNQzPXE",
            "title": "【臺中U10 小聯盟】G19 台中小海盜黑 vs 台中小海盜白",
            "broadcast_date_iso": "2026-12-06",
            "broadcast_time": None,
        }

        res_g17 = score_video_against_event(v_g17, parse_video_title(v_g17["title"]), ev_normal)
        res_g19 = score_video_against_event(v_g19, parse_video_title(v_g19["title"]), ev_civil)

        self.assertIsNotNone(res_g17)
        self.assertIsNotNone(res_g19)
        self.assertGreaterEqual(res_g17[0], 75.0)
        self.assertGreaterEqual(res_g19[0], 75.0)


if __name__ == "__main__":
    unittest.main()
