"""賽事精華檔名解析、三層配對、標題組裝與 SQLite/JSON 閉環測試 (tests/test_highlights_match.py)。"""

from __future__ import annotations

import csv
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.db import DEFAULT_DB_PATH, get_db_connection, init_db
from src.export_json import build_dataset
from src.highlights_match import (
    build_highlight_youtube_metadata,
    match_and_store_highlights,
    parse_highlight_filename,
    resolve_highlight_event,
)
from src.verify import VerificationRunner


def _seed_test_db(db_path: Path) -> sqlite3.Connection:
    """建立含一般對戰、同日雙重賽與海盜內戰雙視角之最小測試 SQLite 資料庫。"""
    init_db(db_path)
    conn = get_db_connection(db_path)
    with conn:
        conn.execute(
            """
            INSERT INTO leagues (league_id, league_title, year, season, tournament_type, age_group, division)
            VALUES
              (468, '2026 就是棒全國社區棒球秋季聯賽 【臺中U12】小聯盟', 2026, '秋季', '例行賽', 'U12', '小聯盟'),
              (414, '2026 就是棒全國社區棒球春季聯賽 【臺中U10】大聯盟', 2026, '春季', '例行賽', 'U10', '大聯盟');
            """
        )
        conn.execute(
            """
            INSERT INTO teams (team_id, league_id, csv_row_no, team_name, team_group, source_url)
            VALUES
              (4019, 468, 1, '台中小海盜(黑)', '黑隊', 'https://myscore.games/team/4019'),
              (4018, 468, 2, '台中小海盜(白)A', '白隊', 'https://myscore.games/team/4018'),
              (3439, 414, 3, '台中小海盜(白)A', '白隊', 'https://myscore.games/team/3439');
            """
        )
        # 156: 同日早場; 157: 目標測試場 (11:00); 158/159: 海盜內戰雙視角; 160: U10 場次
        conn.execute(
            """
            INSERT INTO matches (
                id, team_id, league_id, match_date, match_date_iso, match_time,
                away_team, home_team, away_score, home_score, venue, boxscore_url
            )
            VALUES
              (156, 4019, 468, '10/26', '2026-10-26', '09:30',
               '台中小海盜(黑)', '台中仁美M', 10, 4, '光隆棒球場',
               'https://myscore.games/show_record.php?id=9684&game_id=468'),
              (157, 4019, 468, '10/26', '2026-10-26', '11:00',
               '台中小海盜(黑)', '台中仁美M', 6, 9, '光隆棒球場',
               'https://myscore.games/show_record.php?id=9685&game_id=468'),
              (158, 4018, 468, '10/18', '2026-10-18', '13:30',
               '台中小海盜(白)A', '台中小海盜(黑)', 7, 3, '太原棒球場',
               'https://myscore.games/show_record.php?id=9587&game_id=468'),
              (159, 4019, 468, '10/18', '2026-10-18', '13:30',
               '台中小海盜(白)A', '台中小海盜(黑)', 7, 3, '太原棒球場',
               'https://myscore.games/show_record.php?id=9587&game_id=468'),
              (160, 3439, 414, '06/07', '2026-06-07', '09:30',
               '台中小海盜(白)A', '健行小牛', 16, 1, '台中球場',
               'https://myscore.games/show_record.php?id=8728&game_id=414');
            """
        )
        conn.execute(
            """
            INSERT INTO youtube_videos (
                video_id, channel_id, channel_handle, title, url, is_match_video
            )
            VALUES
              ('XegkC7ILcrs', 'UC1', '@justbestgames6021',
               '【臺中U12 小聯盟】G16 台中小海盜黑 vs 台中仁美M',
               'https://www.youtube.com/watch?v=XegkC7ILcrs', 1),
              ('ArSHEORs5n0', 'UC1', '@justbestgames6021',
               '【臺中U10 大聯盟】G28 台中小海盜(白)A vs 健行小牛',
               'https://www.youtube.com/watch?v=ArSHEORs5n0', 1),
              ('abc_def1234', 'UC1', '@justbestgames6021',
               '【臺中U12 小聯盟】台中小海盜(白)A vs 台中小海盜(黑)',
               'https://www.youtube.com/watch?v=abc_def1234', 1);
            """
        )
        conn.execute(
            """
            INSERT INTO match_videos (match_id, video_id, label, match_confidence, match_source, sort_order)
            VALUES
              (157, 'XegkC7ILcrs', '比賽影片', 100.0, 'auto', 0),
              (160, 'ArSHEORs5n0', '比賽影片', 100.0, 'auto', 0),
              (158, 'abc_def1234', '比賽影片', 100.0, 'auto', 0),
              (159, 'abc_def1234', '比賽影片', 100.0, 'auto', 0);
            """
        )
    return conn


class TestHighlightsMatch(unittest.TestCase):
    def test_parse_real_example_and_parent_fallback(self) -> None:
        fname = "20261026_468_XegkC7ILcrs_臺中U12小聯盟_G16_台中小海盜黑_vs_台中仁美M.mp4"
        parsed = parse_highlight_filename(fname)
        self.assertEqual(parsed["match_date_iso"], "2026-10-26")
        self.assertEqual(parsed["league_id"], 468)
        self.assertIn("XegkC7ILcrs", parsed["source_video_ids"])
        self.assertEqual(parsed["age_group"], "U12")
        self.assertEqual(parsed["division"], "小聯盟")
        self.assertIsNone(parsed["db_match_id"])
        self.assertEqual(parsed["team_a"], "台中小海盜黑")
        self.assertEqual(parsed["team_b"], "台中仁美M")

        # 若檔案為簡化命名，置於完整命名子資料夾時應由父資料夾補齊線索
        fallback_parsed = parse_highlight_filename(
            "taichung_u12_g9_pa_highlights_720p30.mp4",
            parent_folder_name="20261010_468_MXqvlJCIw-g_臺中U12小聯盟_G9_台中戰狼_vs_台中小海盜黑",
        )
        self.assertEqual(fallback_parsed["match_date_iso"], "2026-10-10")
        self.assertEqual(fallback_parsed["league_id"], 468)
        self.assertIn("MXqvlJCIw-g", fallback_parsed["source_video_ids"])
        self.assertEqual(fallback_parsed["team_a"], "台中戰狼")
        self.assertEqual(fallback_parsed["team_b"], "台中小海盜黑")

    def test_parse_structured_underscore_video_ids_and_negative_cases(self) -> None:
        cases = [
            (
                "20260502_8360__PqyNudo1P4_【臺中U12_大聯盟】G19_德芙蘭黑熊_vs_台中小海盜",
                ["_PqyNudo1P4"],
            ),
            (
                "20260503_8365_34VfvsLY_Vo_【臺中U10_小聯盟】G14_台中小海盜(白)B_vs_台中戰狼",
                ["34VfvsLY_Vo"],
            ),
            (
                "20260531_8699_eRYHGLT_ssM_【臺中U8】G16_台中小洋基_vs_台中小海盜(白)",
                ["eRYHGLT_ssM"],
            ),
            (
                "20260621_8886_FChV_H1s3pc_【臺中U10_小聯盟】G22_台中擊速王牌_vs_台中小海盜(白)B",
                ["FChV_H1s3pc"],
            ),
            ("20261018_9999__L0x_dlWv1o_多底線測試", ["_L0x_dlWv1o"]),
            ("20261018_9999_abcd123456__結尾底線測試", ["abcd123456_"]),
            ("20261018_2_l3YjUJ2gU_海盜內戰", ["2_l3YjUJ2gU"]),
            ("20261018_123_abcDEF0_海盜內戰", ["123_abcDEF0"]),
            (
                "20261026_468__PqyNudo1P4_34VfvsLY_Vo_G16",
                ["_PqyNudo1P4", "34VfvsLY_Vo"],
            ),
        ]
        for name, expected in cases:
            with self.subTest(name=name):
                parsed = parse_highlight_filename(name)
                self.assertEqual(parsed["source_video_ids"], expected)

        # 負面防誤判：日期與層級/組別中繼詞不得被誤判為 YouTube video_id
        for non_vid_name in (
            "2026-10-26_0930_U12_台中小海盜黑_vs_台中仁美M.mp4",
            "20261026_468_U12_Major_1_台中小海盜",
            "20261026_468_Part1_720p3_台中小海盜",
        ):
            with self.subTest(name=non_vid_name):
                parsed = parse_highlight_filename(non_vid_name)
                self.assertEqual(parsed["source_video_ids"], [])

    def test_tier1_and_tier2_resolution_including_doubleheader_and_civil_war(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "pirates.db"
            conn = _seed_test_db(db_path)
            try:
                # Tier 1-A：目標實例 video_id 命中 match_id=157
                res_real = resolve_highlight_event(
                    conn,
                    "20261026_468_XegkC7ILcrs_臺中U12小聯盟_G16_台中小海盜黑_vs_台中仁美M.mp4",
                )
                self.assertEqual(res_real["status"], "matched")
                self.assertEqual(res_real["tier"], "tier1_video_id")
                self.assertEqual(res_real["confidence"], 100.0)
                self.assertEqual([r["id"] for r in res_real["event"].match_rows], [157])

                # Tier 1-A：含 [video_id]、yt_video_id、以及含底線之 video_id
                res_br = resolve_highlight_event(conn, "2026-06-07_[ArSHEORs5n0]_精華.mp4")
                self.assertEqual([r["id"] for r in res_br["event"].match_rows], [160])

                res_yt = resolve_highlight_event(conn, "yt_ArSHEORs5n0_highlights.mp4")
                self.assertEqual([r["id"] for r in res_yt["event"].match_rows], [160])

                res_us = resolve_highlight_event(conn, "20261018_abc_def1234_海盜內戰.mp4")
                self.assertEqual([r["id"] for r in res_us["event"].match_rows], [158, 159])

                # Tier 1-B / Tier 1-C：官網場次 ID 與資料庫場次 ID
                res_site = resolve_highlight_event(conn, "highlight_id9587_內戰精華.mp4")
                self.assertEqual(res_site["tier"], "tier1_site_id")
                self.assertEqual([r["id"] for r in res_site["event"].match_rows], [158, 159])

                res_db = resolve_highlight_event(conn, "match157_賽事精華.mp4")
                self.assertEqual(res_db["tier"], "tier1_match_id")
                self.assertEqual([r["id"] for r in res_db["event"].match_rows], [157])

                # Tier 2：同日雙重賽靠時間消歧義（1100 應命中 157，0930 應命中 156）
                res_dh1 = resolve_highlight_event(
                    conn, "2026-10-26_0930_U12_台中小海盜黑_vs_台中仁美M.mp4"
                )
                self.assertEqual(res_dh1["status"], "matched")
                self.assertEqual([r["id"] for r in res_dh1["event"].match_rows], [156])

                res_dh2 = resolve_highlight_event(
                    conn, "2026-10-26_1100_U12_台中小海盜黑_vs_台中仁美M.mp4"
                )
                self.assertEqual(res_dh2["status"], "matched")
                self.assertEqual([r["id"] for r in res_dh2["event"].match_rows], [157])

                # 嚴格同日鐵則：日期差一天不得誤配
                res_wrong_day = resolve_highlight_event(
                    conn, "2026-10-27_U12_台中小海盜黑_vs_台中仁美M.mp4"
                )
                self.assertEqual(res_wrong_day["status"], "unmatched")
            finally:
                conn.close()

    def test_youtube_metadata_builder_and_truncation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "pirates.db"
            conn = _seed_test_db(db_path)
            try:
                res = resolve_highlight_event(
                    conn,
                    "20261026_468_XegkC7ILcrs_臺中U12小聯盟_G16_台中小海盜黑_vs_台中仁美M.mp4",
                )
                title, desc = build_highlight_youtube_metadata(
                    "20261026_468_XegkC7ILcrs_臺中U12小聯盟_G16_台中小海盜黑_vs_台中仁美M.mp4",
                    res["event"],
                    res["parsed"],
                )
                self.assertEqual(title, "【2026秋季 U12】台中小海盜(黑) vs 台中仁美M 賽事精華")
                self.assertIn("2026-10-26 11:00", desc)
                self.assertIn("台中小海盜(黑) 6 : 9 台中仁美M", desc)
                self.assertIn("https://myscore.games/show_record.php?id=9685&game_id=468", desc)

                long_title, _ = build_highlight_youtube_metadata(
                    ("超長隊名" * 30) + ".mp4",
                    None,
                    {"age_group": "U12", "match_date_iso": "2026-10-26", "team_a": "A" * 60, "team_b": "B" * 60},
                )
                self.assertLessEqual(len(long_title), 100)
                self.assertTrue(long_title.endswith("…"))
            finally:
                conn.close()

    def test_end_to_end_store_overrides_verify_and_export_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            db_path = tmp_dir / "pirates.db"
            conn = _seed_test_db(db_path)
            conn.close()

            cache_path = tmp_dir / "highlight_videos.json"
            overrides_path = tmp_dir / "highlight_manual_overrides.csv"
            report_path = tmp_dir / "highlight_match_mapping_report.csv"

            cache_payload = {
                "schema_version": "1.0.0",
                "updated_at": "2026-12-16T00:00:00Z",
                "videos": {
                    "HL_G16_P1": {
                        "video_id": "HL_G16_P1",
                        "drive_file_id": "drv1",
                        "drive_file_name": "20261026_468_XegkC7ILcrs_臺中U12小聯盟_G16_台中小海盜黑_vs_台中仁美M_Part1.mp4",
                        "channel_id": "UC1",
                        "title": "【2026秋季 U12】台中小海盜(黑) vs 台中仁美M 賽事精華 (Part 1)",
                        "url": "https://www.youtube.com/watch?v=HL_G16_P1",
                        "privacy_status": "unlisted",
                        "match_date_hint": "2026-10-26",
                        "part_label": "Part 1",
                        "uploaded_at": "2026-10-27T01:00:00Z",
                    },
                    "HL_G16_P2": {
                        "video_id": "HL_G16_P2",
                        "drive_file_id": "drv2",
                        "drive_file_name": "20261026_468_XegkC7ILcrs_臺中U12小聯盟_G16_台中小海盜黑_vs_台中仁美M_Part2.mp4",
                        "channel_id": "UC1",
                        "title": "【2026秋季 U12】台中小海盜(黑) vs 台中仁美M 賽事精華 (Part 2)",
                        "url": "https://www.youtube.com/watch?v=HL_G16_P2",
                        "privacy_status": "unlisted",
                        "match_date_hint": "2026-10-26",
                        "part_label": "Part 2",
                        "uploaded_at": "2026-10-27T02:00:00Z",
                    },
                    "HL_CIVIL_MANUAL": {
                        "video_id": "HL_CIVIL_MANUAL",
                        "drive_file_id": "drv3",
                        "drive_file_name": "custom_highlight_name.mp4",
                        "channel_id": "UC1",
                        "title": "海盜內戰特別剪輯",
                        "url": "https://www.youtube.com/watch?v=HL_CIVIL_MANUAL",
                        "privacy_status": "unlisted",
                        "match_date_hint": None,
                        "part_label": None,
                        "uploaded_at": "2026-10-20T00:00:00Z",
                    },
                    "HL_IGNORED": {
                        "video_id": "HL_IGNORED",
                        "drive_file_id": "drv4",
                        "drive_file_name": "match160_unused.mp4",
                        "channel_id": "UC1",
                        "title": "忽略的片段",
                        "url": "https://www.youtube.com/watch?v=HL_IGNORED",
                        "privacy_status": "unlisted",
                        "match_date_hint": "2026-06-07",
                        "part_label": None,
                        "uploaded_at": "2026-06-08T00:00:00Z",
                    },
                },
            }
            cache_path.write_text(json.dumps(cache_payload, ensure_ascii=False), encoding="utf-8")

            with open(overrides_path, mode="w", encoding="utf-8-sig", newline="") as f:
                writer = csv.writer(f)
                writer.writerow(["action", "video_id", "boxscore_url", "label", "note"])
                writer.writerow(
                    [
                        "bind",
                        "HL_CIVIL_MANUAL",
                        "https://myscore.games/show_record.php?id=9587&game_id=468",
                        "內戰精華",
                        "人工指定內戰",
                    ]
                )
                writer.writerow(["ignore", "HL_IGNORED", "", "", "測試忽略"])

            # 預先寫入一筆不在註冊表內之舊孤兒列與一筆已忽略影片關聯，驗證配對重跑時會自動清除且不觸發外鍵錯誤
            seed_conn = get_db_connection(db_path)
            with seed_conn:
                seed_conn.execute(
                    """
                    INSERT INTO highlight_videos (video_id, drive_file_id, drive_file_name, channel_id, title, url, privacy_status)
                    VALUES ('HL_STALE_ORPHAN', 'drv_old', 'old.mp4', 'UC1', '舊孤兒影片', 'https://www.youtube.com/watch?v=HL_STALE_ORPHAN', 'unlisted');
                    """
                )
                seed_conn.execute(
                    """
                    INSERT INTO match_highlights (match_id, video_id, label, match_confidence, match_source, sort_order)
                    VALUES (160, 'HL_STALE_ORPHAN', '賽事精華', 100.0, 'auto', 0);
                    """
                )
            seed_conn.close()

            stats = match_and_store_highlights(
                db_path=db_path,
                cache_path=cache_path,
                overrides_path=overrides_path,
                report_path=report_path,
            )
            self.assertEqual(stats["matched_videos"], 3)
            self.assertEqual(stats["matched_matches"], 3)  # 157, 158, 159
            self.assertTrue(report_path.exists())

            # 驗證既有 match_videos 完整保留未受影響，且海盜內戰雙視角同步綁定
            conn = get_db_connection(db_path)
            try:
                hl_vids_in_db = {
                    r[0] for r in conn.execute("SELECT video_id FROM highlight_videos;").fetchall()
                }
                self.assertEqual(len(hl_vids_in_db), 3)
                self.assertNotIn("HL_IGNORED", hl_vids_in_db)
                self.assertNotIn("HL_STALE_ORPHAN", hl_vids_in_db)

                mv_cnt = conn.execute("SELECT COUNT(*) FROM match_videos;").fetchone()[0]
                self.assertEqual(mv_cnt, 4)

                runner = VerificationRunner(db_path=db_path)
                runner.check_highlight_videos(conn)
                self.assertTrue(runner.passed, f"verify 失敗: {runner.errors}")

                dataset = build_dataset(conn, gameday_dir=tmp_dir / "no_gameday")
                self.assertEqual(dataset["meta"]["counts"]["highlight_videos"], 3)
                self.assertEqual(dataset["meta"]["counts"]["matches_with_highlight"], 3)

                by_id = {m["id"]: m for m in dataset["matches"]}
                self.assertEqual(
                    [h["label"] for h in by_id[157]["highlight_videos"]],
                    ["賽事精華 (Part 1)", "賽事精華 (Part 2)"],
                )
                self.assertEqual(
                    [h["video_id"] for h in by_id[158]["highlight_videos"]],
                    ["HL_CIVIL_MANUAL"],
                )
                self.assertEqual(
                    [h["video_id"] for h in by_id[159]["highlight_videos"]],
                    ["HL_CIVIL_MANUAL"],
                )
                self.assertEqual(by_id[160]["highlight_videos"], [])
            finally:
                conn.close()

    def test_real_pirates_db_matches_target_example(self) -> None:
        if not DEFAULT_DB_PATH.exists():
            self.skipTest("data/pirates.db 不存在，跳過真實資料庫對照測試")
        conn = sqlite3.connect(f"{DEFAULT_DB_PATH.resolve().as_uri()}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            res = resolve_highlight_event(
                conn,
                "20261026_468_XegkC7ILcrs_臺中U12小聯盟_G16_台中小海盜黑_vs_台中仁美M.mp4",
            )
            self.assertEqual(res["status"], "matched")
            self.assertEqual(res["tier"], "tier1_video_id")
            self.assertEqual([r["id"] for r in res["event"].match_rows], [157])
            title, _ = build_highlight_youtube_metadata(
                "20261026_468_XegkC7ILcrs_臺中U12小聯盟_G16_台中小海盜黑_vs_台中仁美M.mp4",
                res["event"],
                res["parsed"],
            )
            self.assertEqual(title, "【2026秋季 U12】台中小海盜(黑) vs 台中仁美M 賽事精華")
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
