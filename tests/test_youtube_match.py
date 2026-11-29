"""YouTube 影片賽程配對與補傳完整版替換離線單元測試 (tests/test_youtube_match.py)。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.youtube_match import MatchEvent, _resolve_delayed_reupload_bindings


def _mk_event(event_key: str = "ev93") -> MatchEvent:
    return MatchEvent(
        event_key=event_key,
        boxscore_url="https://myscore.games/show_record.php?id=8728&game_id=414",
        league_id=414,
        league_title="2026 就是棒全國社區棒球春季聯賽【臺中U10】大聯盟",
        year=2026,
        season="春季聯賽",
        tournament_type="常規賽",
        division="大聯盟",
        age_group="U10",
        match_date_iso="2026-06-07",
        match_time="09:30",
        away_team="台中小海盜(白)A",
        home_team="健行小牛",
        away_score=16,
        home_score=1,
        is_civil_war=False,
        match_rows=[],
    )


def _mk_video(
    vid: str,
    title: str,
    date_iso: str,
    dur: int,
    part_label: str | None = None,
) -> dict:
    return {
        "video_id": vid,
        "title": title,
        "broadcast_date_iso": date_iso,
        "broadcast_time": "09:48",
        "duration_sec": dur,
        "part_label": part_label,
        "url": f"https://www.youtube.com/watch?v={vid}",
    }


class TestYoutubeDelayedReupload(unittest.TestCase):
    def test_replaces_truncated_stream_with_delayed_full_reupload(self) -> None:
        """同標題、賽後 2~7 天、片長 >=2400s 且 >=1.5 倍之補傳完整版應自動取代短殘檔。"""
        title = "【臺中U10 大聯盟】G28 台中小海盜(白)A vs 健行小牛"
        ev = _mk_event()
        short_v = _mk_video("ArSHEORs5n0", title, "2026-06-07", 1853)
        full_v = _mk_video("byGVxbjddJA", title, "2026-06-09", 4675)

        bindings = {
            ev.event_key: [{"video": short_v, "confidence": 100.0, "source": "auto", "custom_label": None}]
        }
        report_rows = [
            {"status": "matched", "confidence": 100.0, "video": short_v, "event": ev, "note": "同日"},
            {"status": "unmatched", "confidence": "", "video": full_v, "event": None, "note": "超過±1天"},
        ]

        replaced = _resolve_delayed_reupload_bindings(bindings, report_rows, set())
        self.assertEqual(replaced, 1)
        self.assertEqual(bindings[ev.event_key][0]["video"]["video_id"], "byGVxbjddJA")
        self.assertEqual(report_rows[0]["status"], "replaced_short")
        self.assertEqual(report_rows[1]["status"], "matched")
        self.assertIn("補傳完整版取代短檔", report_rows[1]["note"])

    def test_skips_cross_season_part_label_and_insufficient_length(self) -> None:
        """跨季 (>7天)、分集 (Part) 或長度比未達 1.5 倍者不得誤替換。"""
        title = "【臺中U10 大聯盟】G28 台中小海盜(白)A vs 健行小牛"
        ev = _mk_event()
        short_v = _mk_video("short1", title, "2026-06-07", 1853)
        late_v = _mk_video("late_180d", title, "2026-12-07", 4800)
        part_v = _mk_video("part_2d", title, "2026-06-09", 4800, part_label="Part 2")
        too_short_ratio = _mk_video("not_15x", title, "2026-06-09", 2500)

        bindings = {
            ev.event_key: [{"video": short_v, "confidence": 100.0, "source": "auto", "custom_label": None}]
        }
        report_rows = [
            {"status": "matched", "confidence": 100.0, "video": short_v, "event": ev, "note": "同日"},
            {"status": "unmatched", "confidence": "", "video": late_v, "event": None, "note": ""},
            {"status": "unmatched", "confidence": "", "video": part_v, "event": None, "note": ""},
            {"status": "unmatched", "confidence": "", "video": too_short_ratio, "event": None, "note": ""},
        ]

        replaced = _resolve_delayed_reupload_bindings(bindings, report_rows, set())
        self.assertEqual(replaced, 0)
        self.assertEqual(bindings[ev.event_key][0]["video"]["video_id"], "short1")


if __name__ == "__main__":
    unittest.main()
