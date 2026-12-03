"""P1 雙軌對齊演算法單元測試（tests/test_clips_p1.py）。"""

from __future__ import annotations

import csv
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.clips_asr import (
    _detect_all_intro_spans,
    _extract_opponent_batter_from_fielding,
    _find_player_matches_in_text,
    _refine_fielding_clips,
    _refine_pitching_clips,
    _solve_batting_dp,
    build_player_matcher,
)
from src.clips_pipeline import (
    _sanitize_match_clips_monotonicity,
    apply_manual_overrides,
    propagate_manual_anchors,
    store_player_clips_to_db,
)
from src.clips_scorebug import (
    _estimate_effective_play_start,
    _parse_style_a_bar_text,
    _parse_style_b_ocr,
    _partition_halves_across_videos,
    _preprocess_style_a_bar,
    _preprocess_style_a_bar_tight,
    _preprocess_style_b_inning,
    align_game_all_players,
)


class TestClipsP1(unittest.TestCase):
    def test_batting_dp_avoids_greedy_tail_pushout(self) -> None:
        """第 1 棒在半局尾端出現同音雜訊時，DP 應選正確前段序列並夾擠第 2 棒為 medium。"""
        m1 = build_player_matcher("林〇安_2015-01", "林〇安", "10", batting_order="1")
        m2 = build_player_matcher("陳〇宏_2015-02", "陳〇宏", "12", batting_order="2")
        m3 = build_player_matcher("王〇宇_2015-03", "王〇宇", "15", batting_order="3")
        matchers = {m["player_uid"]: m for m in (m1, m2, m3)}

        group = [
            {
                "player_uid": "林〇安_2015-01",
                "clip_type": "batting",
                "event_index": 1,
                "label_short": "一壘安打",
                "event_detail": "林〇安擊出一壘安打",
                "start_sec": 100,
                "align_method": "scorebug_anchor_interp",
                "confidence": "medium",
            },
            {
                "player_uid": "陳〇宏_2015-02",
                "clip_type": "batting",
                "event_index": 2,
                "label_short": "滾地出局",
                "event_detail": "陳〇宏擊出內野滾地球出局",
                "start_sec": 150,
                "align_method": "bracket_interp",
                "confidence": "low",
            },
            {
                "player_uid": "王〇宇_2015-03",
                "clip_type": "batting",
                "event_index": 3,
                "label_short": "三振",
                "event_detail": "王〇宇遭到三振",
                "start_sec": 210,
                "align_method": "scorebug_anchor_interp",
                "confidence": "medium",
            },
        ]
        # 105s 正確唱名第1棒，340s 是半局尾端提到第1棒(會擠掉後面)，195s 唱名第3棒
        win_segs = [
            {"start": 105.0, "end": 110.0, "text": "第一棒背號10號林家安打擊"},
            {"start": 160.0, "end": 165.0, "text": "這球打成滾地"},
            {"start": 195.0, "end": 200.0, "text": "現在輪到第三棒王冠宇上場打擊"},
            {"start": 340.0, "end": 345.0, "text": "前面第一棒林家安表現很不錯"},
        ]
        db_segs: list[dict] = []
        upgraded = _solve_batting_dp(
            group=group,
            win_segs=win_segs,
            matchers_by_uid=matchers,
            all_matchers=list(matchers.values()),
            vid="vid_test",
            eff_start=90,
            eff_end=360,
            h_start=100,
            h_end=350,
            asr_mode="speech_pa",
            effective_pre_roll=1.0,
            matched_segments_for_db=db_segs,
        )
        self.assertEqual(upgraded, 2)
        self.assertEqual(group[0]["align_method"], "dual_track")
        self.assertEqual(group[0]["confidence"], "high")
        self.assertLess(group[0]["start_sec"], 130)

        self.assertEqual(group[1]["align_method"], "dual_track_bracket")
        self.assertEqual(group[1]["confidence"], "medium")
        self.assertGreater(group[1]["start_sec"], group[0]["start_sec"])
        self.assertLess(group[1]["start_sec"], group[2]["start_sec"])

        self.assertEqual(group[2]["align_method"], "dual_track")
        self.assertEqual(group[2]["confidence"], "high")

    def test_partition_overlapping_and_sequential_videos(self) -> None:
        """測試雙流重疊影片(match 32型)過濾與前後接續切分(match 72型)。"""
        expected = [("TOP", 1), ("BOT", 1), ("TOP", 2), ("BOT", 2), ("TOP", 3), ("BOT", 3), ("TOP", 4), ("BOT", 4)]

        # 雙流重疊：v1 含 2上~4上，v2 含 2上~4下且樣本更多
        v1 = {
            "video_id": "v_overlap_short",
            "samples": [{"detected": True, "inning": i, "half": h} for i, h in [(2, "TOP"), (2, "BOT"), (3, "TOP"), (3, "BOT"), (4, "TOP")] for _ in range(5)],
        }
        v2 = {
            "video_id": "v_full",
            "samples": [{"detected": True, "inning": i, "half": h} for i, h in [(2, "TOP"), (2, "BOT"), (3, "TOP"), (3, "BOT"), (4, "TOP"), (4, "BOT")] for _ in range(8)],
        }
        res_overlap = _partition_halves_across_videos([v1, v2], expected)
        self.assertEqual(len(res_overlap), 1)
        self.assertEqual(res_overlap[0][0], "v_full")
        self.assertEqual(res_overlap[0][1], expected)

        # 前後接續：Part 1 含 1上~2下，Part 2 含 3上~4下
        p1 = {
            "video_id": "v_p1",
            "samples": [{"detected": True, "inning": i, "half": h} for i, h in [(1, "TOP"), (1, "BOT"), (2, "TOP"), (2, "BOT")] for _ in range(5)],
        }
        p2 = {
            "video_id": "v_p2",
            "samples": [{"detected": True, "inning": i, "half": h} for i, h in [(3, "TOP"), (3, "BOT"), (4, "TOP"), (4, "BOT")] for _ in range(5)],
        }
        res_seq = _partition_halves_across_videos([p1, p2], expected)
        self.assertEqual(len(res_seq), 2)
        self.assertEqual(res_seq[0][1], expected[:4])
        self.assertEqual(res_seq[1][1], expected[4:])

    def test_pitching_and_fielding_channels(self) -> None:
        """測試中繼投球換投語境與守備 F1/F2 複合比對及同 event_index 同步。"""
        mp = build_player_matcher("吳〇叡_2015-05", "吳〇叡", "22")
        matchers = {"吳〇叡_2015-05": mp}
        segs = [
            {"start": 500.0, "end": 506.0, "text": "四局上台中小海盜更換投手背號22號"},
            {"start": 540.0, "end": 545.0, "text": "下一棒背號88號打者打擊"},
            {"start": 552.0, "end": 557.0, "text": "三壘手接到滾地球後傳向一壘刺殺打者"},
        ]
        tr_map = {"vid1": {"segments": segs}}
        win_map = {("vid1", "4局上"): (470, 620)}
        db_segs: list[dict] = []

        pitch_clips = [
            {
                "player_uid": "吳〇叡_2015-05",
                "video_id": "vid1",
                "half_label": "4局上",
                "event_index": 8,
                "start_sec": 510,
                "half_start_sec": 480,
                "half_end_sec": 600,
                "align_method": "scorebug_reliever_entry",
                "confidence": "medium",
            }
        ]
        p_up = _refine_pitching_clips(
            {("vid1", "4局上"): pitch_clips},
            tr_map,
            win_map,
            matchers,
            list(matchers.values()),
            db_segs,
        )
        self.assertEqual(p_up, 1)
        self.assertEqual(pitch_clips[0]["confidence"], "high")
        self.assertEqual(pitch_clips[0]["align_method"], "dual_track")

        # 守備：同 event_index 雙守備員（三壘手與一壘手），且先透過 F2 命中
        fld_clips = [
            {
                "player_uid": "p_3b",
                "video_id": "vid1",
                "half_label": "4局上",
                "event_index": 10,
                "label_short": "[三] 守備處理",
                "event_detail": "張〇凱打擊成三壘滾地球，三壘手接到傳向一壘刺殺出局",
                "start_sec": 560,
                "half_start_sec": 480,
                "half_end_sec": 600,
                "align_method": "scorebug_anchor_interp",
                "confidence": "medium",
            },
            {
                "player_uid": "p_1b",
                "video_id": "vid1",
                "half_label": "4局上",
                "event_index": 10,
                "label_short": "[一] 刺殺參與(接傳)",
                "event_detail": "張〇凱打擊成三壘滾地球，三壘手接到傳向一壘刺殺出局",
                "start_sec": 560,
                "half_start_sec": 480,
                "half_end_sec": 600,
                "align_method": "scorebug_anchor_interp",
                "confidence": "medium",
            },
        ]
        f_up = _refine_fielding_clips(
            {("vid1", "4局上"): fld_clips},
            tr_map,
            win_map,
            {"張〇凱": {"jersey_number": "77", "batting_order": "3"}},
            list(matchers.values()),
            db_segs,
        )
        self.assertEqual(f_up, 2)
        self.assertEqual(fld_clips[0]["confidence"], "high")
        self.assertEqual(fld_clips[1]["confidence"], "high")
        self.assertEqual(fld_clips[0]["start_sec"], fld_clips[1]["start_sec"])

    def test_runner_out_with_later_pa_in_bucket_not_pushed_to_half_end(self) -> None:
        """runner 出局事件若同出局數區間後面仍有打席，不得把終點拉到半局結束 (如 mid=148 #10)。"""
        samples = [
            {"t": t, "detected": True, "style": "A", "half": "TOP", "inning": 1, "outs": 0, "bs": "0-0"}
            for t in range(0, 621, 5)
        ] + [
            {"t": t, "detected": True, "style": "A", "half": "BOT", "inning": 1, "outs": 0, "bs": "0-0"}
            for t in range(621, 900, 5)
        ]
        events = [
            {"event_index": 2, "is_plate_appearance": True, "outs_delta": 1, "text": "廖〇捷飛球接殺"},
            {"event_index": 3, "is_plate_appearance": True, "outs_delta": 0, "text": "邱〇晨二壘安打"},
            {"event_index": 4, "is_plate_appearance": True, "outs_delta": 0, "text": "施〇富內野安打"},
            {"event_index": 5, "is_plate_appearance": True, "outs_delta": 1, "text": "王〇衡飛球接殺"},
            {"event_index": 6, "is_plate_appearance": True, "outs_delta": 1, "text": "林〇睿野選"},
            {"event_index": 8, "is_plate_appearance": True, "outs_delta": 0, "text": "陳〇竣一壘安打"},
            {"event_index": 10, "is_plate_appearance": False, "outs_delta": 1, "text": "壘上跑者陳〇竣在本壘遭到捕手觸殺出局"},
            {"event_index": 11, "is_plate_appearance": True, "outs_delta": 0, "text": "洪〇均安打"},
            {"event_index": 12, "is_plate_appearance": True, "outs_delta": 0, "text": "莊〇失誤上壘"},
            {"event_index": 13, "is_plate_appearance": True, "outs_delta": 1, "text": "柳〇升飛球接殺"},
        ]
        game = {
            "match_id": 148,
            "youtube_videos": [{"video_id": "v148", "duration_sec": 900}],
            "half_innings": [
                {"half_label": "1局上", "half_side": "TOP", "inning": 1, "events": events},
                {"half_label": "1局下", "half_side": "BOT", "inning": 1, "events": []},
            ],
            "players": {
                "林〇徹_2017-11": {
                    "masked_name": "林〇徹",
                    "jersey_number": "99",
                    "plate_appearances": [],
                    "pitching_stints": [],
                    "fielding_plays": [
                        {
                            "half_label": "1局上",
                            "inning": 1,
                            "half_side": "TOP",
                            "event_index": 10,
                            "position": "捕",
                            "role": "守備處理",
                            "event_text": "壘上跑者陳〇竣在本壘遭到捕手觸殺出局",
                        }
                    ],
                },
                "卓〇霆_2018-09": {
                    "masked_name": "卓〇霆",
                    "jersey_number": "1",
                    "plate_appearances": [],
                    "pitching_stints": [],
                    "fielding_plays": [
                        {
                            "half_label": "1局上",
                            "inning": 1,
                            "half_side": "TOP",
                            "event_index": 12,
                            "position": "投",
                            "role": "守備處理",
                            "event_text": "莊〇擊出球造成投手接球失誤上壘",
                        }
                    ],
                },
            },
        }
        clips = align_game_all_players(game, {"v148": {"video_id": "v148", "duration_sec": 900, "samples": samples}})
        by_ev = {c["event_index"]: c for c in clips}
        c10 = by_ev[10]
        c12 = by_ev[12]
        # #10 應緊接 #8 (~414s) 附近，不可跳到半局尾端 609s，也不得大於後續 #12
        self.assertGreaterEqual(c10["start_sec"], 390)
        self.assertLessEqual(c10["start_sec"], 450)
        self.assertLess(c10["start_sec"], c12["start_sec"])
        # 維持原有的 scorebug_anchor_interp / medium，避免把其他正常片段降成 low
        self.assertEqual(c10["align_method"], "scorebug_anchor_interp")
        self.assertEqual(c10["confidence"], "medium")

    def test_extract_runner_name_and_tag_out_fielding_refinement(self) -> None:
        """『壘上跑者...』句型應能萃取跑者姓名，並透過 scorebug_half_interp 全窗精修觸殺片段。"""
        detail = "壘上跑者陳〇竣在本壘遭到捕手觸殺出局"
        self.assertEqual(_extract_opponent_batter_from_fielding(detail), "陳〇竣")

        segs = [
            {"start": 375.0, "end": 378.0, "text": "現在輪到第六棒的陳〇竣"},
            {"start": 420.0, "end": 424.0, "text": "繞過三壘準備衝回分數"},
            {"start": 425.0, "end": 429.0, "text": "在本壘前遭到捕手抓到出局"},
        ]
        fld_clips = [
            {
                "player_uid": "林〇徹_2017-11",
                "video_id": "vid_r",
                "half_label": "1局上",
                "event_index": 10,
                "label_short": "[捕] 守備處理",
                "event_detail": detail,
                "start_sec": 412,
                "half_start_sec": 0,
                "half_end_sec": 621,
                "align_method": "scorebug_half_interp",
                "confidence": "low",
            }
        ]
        db_segs: list[dict] = []
        upgraded = _refine_fielding_clips(
            {("vid_r", "1局上"): fld_clips},
            {"vid_r": {"segments": segs}},
            {("vid_r", "1局上"): (0, 650)},
            {"陳〇竣": {"jersey_number": None, "batting_order": "6"}},
            [],
            db_segs,
        )
        self.assertEqual(upgraded, 1)
        self.assertEqual(fld_clips[0]["confidence"], "high")
        self.assertEqual(fld_clips[0]["align_method"], "dual_track")
        self.assertGreaterEqual(fld_clips[0]["start_sec"], 417)
        self.assertLessEqual(fld_clips[0]["start_sec"], 425)

    def test_store_player_clips_preserves_higher_confidence(self) -> None:
        """preserve_higher_confidence=True 時：僅允許同級或升級異動，不得將 high/medium 降級覆寫。"""
        conn = sqlite3.connect(":memory:")
        conn.execute(
            """
            CREATE TABLE player_video_clips (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                match_id INTEGER NOT NULL,
                player_uid TEXT NOT NULL,
                video_id TEXT NOT NULL,
                clip_type TEXT NOT NULL,
                inning INTEGER NOT NULL,
                half_side TEXT NOT NULL,
                event_index INTEGER NOT NULL,
                label_short TEXT NOT NULL,
                event_detail TEXT NOT NULL,
                start_sec INTEGER NOT NULL,
                align_method TEXT NOT NULL,
                confidence TEXT NOT NULL,
                UNIQUE(match_id, player_uid, clip_type, inning, half_side, event_index)
            )
            """
        )

        def _clip(eidx: int, start_sec: int, method: str, conf: str) -> dict:
            return {
                "match_id": 148,
                "player_uid": "p_test",
                "video_id": "v1",
                "clip_type": "batting",
                "inning": 1,
                "half_side": "TOP",
                "event_index": eidx,
                "label_short": "一壘安打",
                "event_detail": "測〇敲出一壘安打",
                "start_sec": start_sec,
                "align_method": method,
                "confidence": conf,
            }

        # 初始寫入：#1 high, #2 medium, #3 medium
        store_player_clips_to_db(
            conn,
            {
                148: [
                    _clip(1, 100, "dual_track", "high"),
                    _clip(2, 200, "scorebug_anchor_interp", "medium"),
                    _clip(3, 300, "scorebug_anchor_interp", "medium"),
                ]
            },
            preserve_higher_confidence=True,
        )

        # 重算寫入：#1 欲降級 medium（應保留 100/high），#2 同級 medium（應更新 220/medium），#3 升級 high（應更新 310/high）
        store_player_clips_to_db(
            conn,
            {
                148: [
                    _clip(1, 150, "scorebug_anchor_interp", "medium"),
                    _clip(2, 220, "scorebug_anchor_interp", "medium"),
                    _clip(3, 310, "dual_track", "high"),
                ]
            },
            preserve_higher_confidence=True,
        )

        rows = {
            r[0]: (r[1], r[2], r[3])
            for r in conn.execute(
                "SELECT event_index, start_sec, align_method, confidence FROM player_video_clips WHERE match_id=148"
            ).fetchall()
        }
        self.assertEqual(rows[1], (100, "dual_track", "high"))
        self.assertEqual(rows[2], (220, "scorebug_anchor_interp", "medium"))
        self.assertEqual(rows[3], (310, "dual_track", "high"))

    def test_defense_intro_span_and_explicit_jersey_conflict_filtering(self) -> None:
        """先發守備陣容介紹段應被打席 DP 排除，且明確背號不符者應拒絕跨隊同音誤配。"""
        m_lin = build_player_matcher("林〇晏_2017-11", "林〇晏", "49", batting_order="6")
        m_tsai = build_player_matcher("蔡〇睿_2017-12", "蔡〇睿", "7", batting_order="9")
        # 1) 明確背號衝突：對手「22號蔡全瑞」不可配對給背號 7 的「蔡〇睿」
        cands = _find_player_matches_in_text("現在上來打擊會好22號的蔡全瑞", m_tsai)
        self.assertEqual(cands, [])

        # 2) 先發守備陣容介紹段 [415..460s] 應被排除，讓 DP 命中真實打席 [116s]
        segs = [
            {"start": 116.0, "end": 122.0, "text": "現在輪到49號林俊諺打擊選到四壞球保送"},
            {"start": 415.0, "end": 417.0, "text": "第七棒張藝琪"},
            {"start": 417.6, "end": 419.0, "text": "林俊諺"},
            {"start": 421.0, "end": 423.0, "text": "第九棒的中成恩"},
            {"start": 427.0, "end": 433.0, "text": "先發投手16號鄭凱威搭配捕手55號"},
            {"start": 437.0, "end": 442.0, "text": "一壘手莊浩博，二壘手49號林俊諺"},
            {"start": 445.0, "end": 452.0, "text": "三壘手戴翼紅，游擊手蔡洪宇，中外野手林瑞靜"},
        ]
        spans = _detect_all_intro_spans(segs, [m_lin], duration_sec=1853)
        self.assertTrue(any(s <= 417 <= e for s, e in spans))

        clips = [
            {
                "player_uid": "林〇晏_2017-11",
                "clip_type": "batting",
                "inning": 1,
                "half_side": "TOP",
                "event_index": 13,
                "label_short": "四壞保送",
                "event_detail": "林〇晏獲得四壞球保送上壘",
                "start_sec": 350,
                "align_method": "asr_half_interp",
                "confidence": "low",
            }
        ]
        _solve_batting_dp(
            clips,
            segs,
            {"林〇晏_2017-11": m_lin},
            [m_lin],
            "ArSHEORs5n0",
            0,
            465,
            60,
            450,
            "targeted",
            1.0,
            [],
            intro_spans=spans,
        )
        self.assertLessEqual(clips[0]["start_sec"], 125)

    def test_sanitize_monotonicity_and_db_rejects_outdated_inversion(self) -> None:
        """離群跨局倒置錨點應被淨化重插，且 preserve_higher_confidence 不得保留造成 >30s 倒置的過時 high。"""
        # 1) _sanitize_match_clips_monotonicity：ev#16 錯配到 1 局上 298s，落在 2上(1000..1850) 外且與前後錨點倒置
        clist = [
            {"clip_type": "batting", "video_id": "v1", "inning": 2, "half_side": "TOP", "event_index": 2, "start_sec": 1074, "half_start_sec": 1000, "half_end_sec": 1850, "align_method": "dual_track", "confidence": "high"},
            {"clip_type": "batting", "video_id": "v1", "inning": 2, "half_side": "TOP", "event_index": 5, "start_sec": 1177, "half_start_sec": 1000, "half_end_sec": 1850, "align_method": "dual_track", "confidence": "high"},
            {"clip_type": "batting", "video_id": "v1", "inning": 2, "half_side": "TOP", "event_index": 16, "start_sec": 298, "half_start_sec": 1000, "half_end_sec": 1850, "align_method": "dual_track", "confidence": "high"},
            {"clip_type": "batting", "video_id": "v1", "inning": 2, "half_side": "TOP", "event_index": 19, "start_sec": 1600, "half_start_sec": 1000, "half_end_sec": 1850, "align_method": "dual_track", "confidence": "high"},
        ]
        san_cnt = _sanitize_match_clips_monotonicity(clist)
        self.assertEqual(san_cnt, 1)
        self.assertEqual(clist[2]["align_method"], "dual_track_bracket")
        self.assertEqual(clist[2]["confidence"], "medium")
        self.assertTrue(1177 < clist[2]["start_sec"] < 1600)

        # 2) DB 保留過時 high 若越界或造成倒置應自動放棄
        conn = sqlite3.connect(":memory:")
        conn.execute(
            """
            CREATE TABLE player_video_clips (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                match_id INTEGER NOT NULL, player_uid TEXT NOT NULL, video_id TEXT NOT NULL,
                clip_type TEXT NOT NULL, inning INTEGER NOT NULL, half_side TEXT NOT NULL,
                event_index INTEGER NOT NULL, label_short TEXT NOT NULL, event_detail TEXT NOT NULL,
                start_sec INTEGER NOT NULL, align_method TEXT NOT NULL, confidence TEXT NOT NULL,
                UNIQUE(match_id, player_uid, clip_type, inning, half_side, event_index)
            )
            """
        )
        conn.executemany(
            "INSERT INTO player_video_clips (match_id, player_uid, video_id, clip_type, inning, half_side, event_index, label_short, event_detail, start_sec, align_method, confidence) VALUES (93, ?, 'v1', 'batting', 1, 'TOP', ?, '一安', 'd', ?, 'dual_track', 'high')",
            [("p1", 1, 100), ("p2", 2, 900), ("p3", 3, 250)],
        )
        new_rows = [
            {"player_uid": "p1", "video_id": "v1", "clip_type": "batting", "inning": 1, "half_side": "TOP", "event_index": 1, "label_short": "一安", "event_detail": "d", "start_sec": 105, "half_start_sec": 50, "half_end_sec": 350, "align_method": "asr_half_interp", "confidence": "medium"},
            {"player_uid": "p2", "video_id": "v1", "clip_type": "batting", "inning": 1, "half_side": "TOP", "event_index": 2, "label_short": "一安", "event_detail": "d", "start_sec": 180, "half_start_sec": 50, "half_end_sec": 350, "align_method": "asr_half_interp", "confidence": "medium"},
            {"player_uid": "p3", "video_id": "v1", "clip_type": "batting", "inning": 1, "half_side": "TOP", "event_index": 3, "label_short": "一安", "event_detail": "d", "start_sec": 260, "half_start_sec": 50, "half_end_sec": 350, "align_method": "asr_half_interp", "confidence": "medium"},
        ]
        store_player_clips_to_db(conn, {93: new_rows}, preserve_higher_confidence=True)
        got = {
            r[0]: r[1]
            for r in conn.execute("SELECT event_index, start_sec FROM player_video_clips WHERE match_id=93").fetchall()
        }
        self.assertEqual(got[1], 100)  # 在半局內且不倒置 -> 保留
        self.assertEqual(got[2], 180)  # 原 900s 超出 [50,350] 且倒置 -> 改用新 180s
        self.assertEqual(got[3], 250)  # 250 >= 180 且在半局內 -> 保留

    def test_late_broadcast_pre_broadcast_and_split_jersey_guard(self) -> None:
        """修正兩位數背號斷裂誤判、DP 跳棒物理間距門檻、及開播前漏錄標記 pre_broadcast。"""
        # 1) 「90、16號」斷裂不得誤配給背號 16
        m_16 = build_player_matcher("鄭〇威_2016-01", "鄭〇威", "16", batting_order="2")
        self.assertEqual(
            _find_player_matches_in_text("現在輪到打擊背號90、16號的財富", m_16),
            [],
        )

        # 2) 模擬 byGVxbjddJA 1上：11打席中前7棒於開播前已結束，僅後4棒在影片中
        m1 = build_player_matcher("許〇士_2017-01", "許〇士", "55", batting_order="1")
        m8 = build_player_matcher("林〇晏_2017-11", "林〇晏", "49", batting_order="8")
        m9 = build_player_matcher("蔡〇宇_2017-06", "蔡〇宇", "96", batting_order="9")
        # 其餘打者建 dummy matcher
        matchers = {
            "許〇士_2017-01": m1,
            "鄭〇威_2016-01": m_16,
            "戴〇紘_2015-06": build_player_matcher("戴〇紘_2015-06", "戴〇紘", "97", batting_order="3"),
            "莊〇博_2015-02": build_player_matcher("莊〇博_2015-02", "莊〇博", "14", batting_order="4"),
            "林〇靚_2015-12": build_player_matcher("林〇靚_2015-12", "林〇靚", "18", batting_order="5"),
            "黃〇翰_2016-08": build_player_matcher("黃〇翰_2016-08", "黃〇翰", "60", batting_order="6"),
            "蔡〇宇_2015-11": build_player_matcher("蔡〇宇_2015-11", "蔡〇宇", "66", batting_order="7"),
            "林〇晏_2017-11": m8,
            "蔡〇宇_2017-06": m9,
        }
        group = [
            {"player_uid": "許〇士_2017-01", "clip_type": "batting", "inning": 1, "half_side": "TOP", "event_index": 2, "label_short": "四壞保送", "event_detail": "許〇士獲得四壞球保送", "start_sec": 90, "align_method": "asr_half_interp", "confidence": "low"},
            {"player_uid": "鄭〇威_2016-01", "clip_type": "batting", "inning": 1, "half_side": "TOP", "event_index": 3, "label_short": "一壘安打", "event_detail": "鄭〇威擊出一壘安打", "start_sec": 120, "align_method": "asr_half_interp", "confidence": "low"},
            {"player_uid": "戴〇紘_2015-06", "clip_type": "batting", "inning": 1, "half_side": "TOP", "event_index": 4, "label_short": "一壘安打", "event_detail": "戴〇紘擊出一壘安打", "start_sec": 150, "align_method": "asr_half_interp", "confidence": "low"},
            {"player_uid": "莊〇博_2015-02", "clip_type": "batting", "inning": 1, "half_side": "TOP", "event_index": 6, "label_short": "一壘安打", "event_detail": "莊〇博擊出一壘安打", "start_sec": 180, "align_method": "asr_half_interp", "confidence": "low"},
            {"player_uid": "林〇靚_2015-12", "clip_type": "batting", "inning": 1, "half_side": "TOP", "event_index": 8, "label_short": "三振", "event_detail": "林〇靚遭到三振", "start_sec": 210, "align_method": "asr_half_interp", "confidence": "low"},
            {"player_uid": "黃〇翰_2016-08", "clip_type": "batting", "inning": 1, "half_side": "TOP", "event_index": 10, "label_short": "游擊飛球", "event_detail": "黃〇翰飛球出局", "start_sec": 240, "align_method": "asr_half_interp", "confidence": "low"},
            {"player_uid": "蔡〇宇_2015-11", "clip_type": "batting", "inning": 1, "half_side": "TOP", "event_index": 11, "label_short": "一壘安打", "event_detail": "蔡〇宇擊出一壘安打", "start_sec": 270, "align_method": "asr_half_interp", "confidence": "low"},
            {"player_uid": "林〇晏_2017-11", "clip_type": "batting", "inning": 1, "half_side": "TOP", "event_index": 13, "label_short": "四壞保送", "event_detail": "林〇晏獲得四壞球保送", "start_sec": 300, "align_method": "asr_half_interp", "confidence": "low"},
            {"player_uid": "蔡〇宇_2017-06", "clip_type": "batting", "inning": 1, "half_side": "TOP", "event_index": 14, "label_short": "一壘安打", "event_detail": "蔡〇宇擊出一壘安打", "start_sec": 330, "align_method": "asr_half_interp", "confidence": "low"},
            {"player_uid": "許〇士_2017-01", "clip_type": "batting", "inning": 1, "half_side": "TOP", "event_index": 17, "label_short": "二壘安打", "event_detail": "許〇士擊出二壘安打", "start_sec": 360, "align_method": "asr_half_interp", "confidence": "low"},
            {"player_uid": "鄭〇威_2016-01", "clip_type": "batting", "inning": 1, "half_side": "TOP", "event_index": 20, "label_short": "三振", "event_detail": "鄭〇威遭到三振", "start_sec": 390, "align_method": "asr_half_interp", "confidence": "low"},
        ]
        win_segs = [
            {"start": 115.6, "end": 134.4, "text": "獲得了四壞球保送上壘"},
            {"start": 135.8, "end": 141.6, "text": "輪到的打擊背號90、16號的財富"},
            {"start": 196.2, "end": 200.0, "text": "背後55號的是剛式"},
            {"start": 309.4, "end": 313.0, "text": "北號16號的前八二棒鎮凱威"},
        ]
        _solve_batting_dp(
            group, win_segs, matchers, list(matchers.values()),
            "byGVxbjddJA", 0, 420, 60, 410, "targeted", 1.0, []
        )
        # 前 7 棒全數標記 pre_broadcast / low / 0s（含蔡〇宇_2015-11）
        for g_item in group[:7]:
            self.assertEqual(g_item["align_method"], "pre_broadcast")
            self.assertEqual(g_item["confidence"], "low")
            self.assertEqual(g_item["start_sec"], 0)
        # ev#13, #17, #20 為 dual_track；ev#14 夾擠為 dual_track_bracket / medium
        self.assertEqual(group[7]["align_method"], "dual_track")
        self.assertEqual(group[8]["align_method"], "dual_track_bracket")
        self.assertEqual(group[8]["confidence"], "medium")
        self.assertEqual(group[9]["align_method"], "dual_track")
        self.assertEqual(group[10]["align_method"], "dual_track")

    def test_manual_override_anchor_propagation_and_dp_hard_constraint(self) -> None:
        """Task 1：人工覆寫前置為全局硬錨點，自動重插同半局前後打席與衍生事件，並約束 DP 單調遞增。"""
        # 1) 5 個打席的無 Scorebug 半局（皆為 asr_half_interp / low），注入第 3 棒 manual_override
        def _make_five_pa_clips() -> list[dict]:
            bat_specs = [
                (1, "林〇安_2015-01", 100),
                (2, "陳〇宏_2015-02", 180),
                (3, "王〇宇_2015-03", 260),
                (4, "張〇凱_2015-04", 340),
                (5, "吳〇叡_2015-05", 420),
            ]
            items = [
                {
                    "match_id": 201,
                    "player_uid": uid,
                    "video_id": "vid_ov",
                    "clip_type": "batting",
                    "inning": 2,
                    "half_side": "TOP",
                    "half_label": "2局上",
                    "event_index": ev_idx,
                    "label_short": "一安",
                    "event_detail": f"{uid}擊出一壘安打",
                    "start_sec": st,
                    "half_start_sec": 100,
                    "half_end_sec": 500,
                    "align_method": "asr_half_interp",
                    "confidence": "low",
                }
                for ev_idx, uid, st in bat_specs
            ]
            # 同步掛載同半局衍生 fielding 與中繼 pitching 片段
            items.append(
                {
                    "match_id": 201,
                    "player_uid": "守〇員_2015-06",
                    "video_id": "vid_ov",
                    "clip_type": "fielding",
                    "inning": 2,
                    "half_side": "TOP",
                    "half_label": "2局上",
                    "event_index": 3,
                    "label_short": "[游] 守備處理",
                    "event_detail": "王〇宇擊出游擊滾地出局",
                    "start_sec": 250,
                    "half_start_sec": 100,
                    "half_end_sec": 500,
                    "align_method": "asr_half_interp",
                    "confidence": "low",
                }
            )
            items.append(
                {
                    "match_id": 201,
                    "player_uid": "投〇手_2015-07",
                    "video_id": "vid_ov",
                    "clip_type": "pitching",
                    "inning": 2,
                    "half_side": "TOP",
                    "half_label": "2局上",
                    "event_index": 4,
                    "label_short": "登板・對2打席",
                    "event_detail": "2局上 登板投球",
                    "start_sec": 330,
                    "half_start_sec": 100,
                    "half_end_sec": 500,
                    "align_method": "asr_half_interp",
                    "confidence": "low",
                }
            )
            return items

        with tempfile.TemporaryDirectory() as tmpdir:
            ov_csv = Path(tmpdir) / "player_clip_overrides.csv"
            with open(ov_csv, "w", newline="", encoding="utf-8-sig") as f:
                w = csv.writer(f)
                w.writerow(["match_id", "player_uid", "clip_type", "inning", "half_side", "event_index", "video_id", "start_sec", "note"])
                w.writerow([201, "王〇宇_2015-03", "batting", 2, "TOP", 3, "vid_ov", 350, "人工錨點"])

            clips = _make_five_pa_clips()
            ov_cnt = apply_manual_overrides({201: clips}, csv_path=ov_csv)
            self.assertEqual(ov_cnt, 1)
            self.assertEqual(clips[2]["align_method"], "manual_override")
            self.assertEqual(clips[2]["confidence"], "high")
            self.assertEqual(clips[2]["start_sec"], 350)

            prop_cnt = propagate_manual_anchors({201: clips})
            self.assertGreater(prop_cnt, 0)
            bat_secs = [c["start_sec"] for c in clips[:5]]
            self.assertEqual(bat_secs, [100, 225, 350, 400, 450])
            self.assertTrue(all(bat_secs[i] < bat_secs[i + 1] for i in range(4)))
            # 衍生 fielding (event_index=3, pa_start=350, pa_end=400 -> 400-12=388) 與 pitching (event_index=4 -> 400-2=398) 同步更新
            self.assertEqual(clips[5]["start_sec"], 388)
            self.assertEqual(clips[6]["start_sec"], 398)

        # 2) _solve_batting_dp：第 1、5 棒 ASR 命中、第 3 棒 manual_override -> 第 2、4 棒升級為 dual_track_bracket
        m1 = build_player_matcher("林〇安_2015-01", "林〇安", "10", batting_order="1")
        m2 = build_player_matcher("陳〇宏_2015-02", "陳〇宏", "12", batting_order="2")
        m3 = build_player_matcher("王〇宇_2015-03", "王〇宇", "15", batting_order="3")
        m4 = build_player_matcher("張〇凱_2015-04", "張〇凱", "18", batting_order="4")
        m5 = build_player_matcher("吳〇叡_2015-05", "吳〇叡", "22", batting_order="5")
        matchers = {m["player_uid"]: m for m in (m1, m2, m3, m4, m5)}

        dp_group = _make_five_pa_clips()[:5]
        dp_group[2]["start_sec"] = 300
        dp_group[2]["align_method"] = "manual_override"
        dp_group[2]["confidence"] = "high"

        win_segs = [
            {"start": 110.0, "end": 115.0, "text": "第一棒背號10號林家安打擊"},
            # 第 2 棒誤聽出現在第 3 棒 (300s) 之後，應被人工硬錨點排除
            {"start": 330.0, "end": 335.0, "text": "前面第二棒陳志宏表現不錯"},
            {"start": 380.0, "end": 385.0, "text": "輪到第五棒背號22號吳哲叡上場打擊"},
        ]
        _solve_batting_dp(
            group=dp_group,
            win_segs=win_segs,
            matchers_by_uid=matchers,
            all_matchers=list(matchers.values()),
            vid="vid_ov",
            eff_start=90,
            eff_end=520,
            h_start=100,
            h_end=500,
            asr_mode="speech_pa",
            effective_pre_roll=1.0,
            matched_segments_for_db=[],
        )
        self.assertEqual(dp_group[0]["align_method"], "dual_track")
        self.assertEqual(dp_group[1]["align_method"], "dual_track_bracket")
        self.assertEqual(dp_group[1]["confidence"], "medium")
        self.assertEqual(dp_group[2]["align_method"], "manual_override")
        self.assertEqual(dp_group[2]["start_sec"], 300)
        self.assertEqual(dp_group[3]["align_method"], "dual_track_bracket")
        self.assertEqual(dp_group[3]["confidence"], "medium")
        self.assertEqual(dp_group[4]["align_method"], "dual_track")
        dp_secs = [c["start_sec"] for c in dp_group]
        self.assertTrue(all(dp_secs[i] < dp_secs[i + 1] for i in range(4)))

        # 3) 無 ASR 命中 (win_segs=[]) 時，manual_override 仍驅動前後打席重新線性內插
        empty_asr_group = _make_five_pa_clips()[:5]
        empty_asr_group[2]["start_sec"] = 350
        empty_asr_group[2]["align_method"] = "manual_override"
        empty_asr_group[2]["confidence"] = "high"
        _solve_batting_dp(
            group=empty_asr_group,
            win_segs=[],
            matchers_by_uid=matchers,
            all_matchers=list(matchers.values()),
            vid="vid_ov",
            eff_start=90,
            eff_end=520,
            h_start=100,
            h_end=500,
            asr_mode="targeted",
            effective_pre_roll=5.0,
            matched_segments_for_db=[],
        )
        empty_secs = [c["start_sec"] for c in empty_asr_group]
        self.assertEqual(empty_secs, [100, 225, 350, 400, 450])

        # 4) _sanitize_match_clips_monotonicity：保留 manual_override 並剔除與之倒置的離群 dual_track
        san_clips = [
            {"clip_type": "batting", "video_id": "v_san", "inning": 2, "half_side": "TOP", "half_label": "2局上", "event_index": 1, "start_sec": 120, "half_start_sec": 100, "half_end_sec": 500, "align_method": "dual_track", "confidence": "high"},
            {"clip_type": "batting", "video_id": "v_san", "inning": 2, "half_side": "TOP", "half_label": "2局上", "event_index": 2, "start_sec": 380, "half_start_sec": 100, "half_end_sec": 500, "align_method": "dual_track", "confidence": "high"},
            {"clip_type": "batting", "video_id": "v_san", "inning": 2, "half_side": "TOP", "half_label": "2局上", "event_index": 3, "start_sec": 260, "half_start_sec": 100, "half_end_sec": 500, "align_method": "manual_override", "confidence": "high"},
            {"clip_type": "batting", "video_id": "v_san", "inning": 2, "half_side": "TOP", "half_label": "2局上", "event_index": 4, "start_sec": 420, "half_start_sec": 100, "half_end_sec": 500, "align_method": "dual_track", "confidence": "high"},
        ]
        san_cnt = _sanitize_match_clips_monotonicity(san_clips)
        self.assertEqual(san_cnt, 1)
        self.assertEqual(san_clips[2]["align_method"], "manual_override")
        self.assertEqual(san_clips[2]["start_sec"], 260)
        self.assertEqual(san_clips[1]["align_method"], "dual_track_bracket")
        self.assertEqual(san_clips[1]["start_sec"], 190)

    def test_style_a_b_ocr_preprocessing_and_parser_fixes(self) -> None:
        """驗證 720p Style A/B 前處理輸出規格與無空白／字元混淆解析容錯。"""
        import numpy as np

        self.assertEqual(_parse_style_a_bar_text(["0-00outsTOP2"]), ("TOP", 2, 0, "0-0"))
        self.assertEqual(_parse_style_a_bar_text(["3-120utsT0P4"]), ("TOP", 4, 2, "3-1"))
        self.assertEqual(_parse_style_a_bar_text(["1-2 20uts8OT2"]), ("BOT", 2, 2, "1-2"))
        half_b3, inn_b3, out_b3, _ = _parse_style_a_bar_text(["-210utBOT3"])
        self.assertEqual((half_b3, inn_b3, out_b3), ("BOT", 3, 1))
        self.assertEqual(_parse_style_a_bar_text(["021utBOT3"])[:2], ("BOT", 3))
        self.assertEqual(_parse_style_a_bar_text(["L0-02 utsBOT1"])[:2], ("BOT", 1))

        self.assertEqual(_parse_style_b_ocr(["12-1", "Taichung, TW"]), (1, "2-1"))
        self.assertEqual(_parse_style_b_ocr(["-3", "Clouds, 89F"]), (3, None))
        self.assertEqual(_parse_style_b_ocr(["1'0-0"]), (1, "0-0"))
        self.assertEqual(_parse_style_b_ocr(["4’2-1"]), (4, "2-1"))
        self.assertEqual(_parse_style_b_ocr(["２ 2-2"]), (2, "2-2"))

        bar_bgr = np.zeros((24, 300, 3), dtype=np.uint8)
        prep_a = _preprocess_style_a_bar(bar_bgr)
        self.assertEqual(prep_a.ndim, 3)
        self.assertEqual(prep_a.shape[0], 92)  # target_h=44 + 24*2 padding
        self.assertLessEqual(prep_a.shape[1], 688)

        tight_a = _preprocess_style_a_bar_tight(bar_bgr)
        self.assertEqual(tight_a.ndim, 3)
        self.assertEqual(tight_a.shape[0], 48)  # target_h=40 + 4*2 padding
        self.assertLessEqual(tight_a.shape[1], 496)

        sb_inn_bgr = np.zeros((60, 120, 3), dtype=np.uint8)
        full_b, inn_b = _preprocess_style_b_inning(sb_inn_bgr)
        self.assertEqual(full_b.ndim, 3)
        self.assertEqual(inn_b.ndim, 3)
        self.assertEqual(full_b.shape[0], 48)  # target_h=40 + 4*2 padding
        self.assertEqual(inn_b.shape[0], 48)

    def test_effective_play_start_reliever_buffer_and_defense_monotonicity(self) -> None:
        """驗證 Scorebug 有效開打點、換投緩衝、守備半局聯合單調性與強制重算 VLM 保護。"""
        # 1) _estimate_effective_play_start：前段 150s 全 0-0 空檔，1020s 首度出現 bs='1-0' -> 應推進至 ~1008s
        samples = [{"t": t, "outs": 0, "bs": "0-0", "bases": [0, 0, 0]} for t in range(860, 1020, 5)]
        samples.extend([{"t": t, "outs": 0, "bs": "1-0", "bases": [0, 0, 0]} for t in range(1020, 1300, 5)])
        eff_st = _estimate_effective_play_start(samples, 860, 1300, prev_half_end=860, is_first_half=False)
        self.assertGreaterEqual(eff_st, 1000)
        self.assertLessEqual(eff_st, 1015)

        # 2) align_game_all_players 中繼換投應保留 +35s 物理緩衝，不再緊貼上一事件
        game = {
            "match_id": 888,
            "away_team": "敵隊",
            "home_team": "台中小海盜(黑)",
            "youtube_videos": [{"video_id": "v_rel", "duration_sec": 900}],
            "half_innings": [
                {
                    "half_label": "1局上",
                    "inning": 1,
                    "half_side": "TOP",
                    "events": [
                        {"event_index": 1, "is_plate_appearance": False, "outs_delta": 0, "text": "先發：投手甲(1)"},
                        {"event_index": 2, "is_plate_appearance": True, "outs_delta": 1, "text": "敵1游擊滾地出局"},
                        {"event_index": 3, "is_plate_appearance": False, "outs_delta": 0, "text": "換投：投手乙(2)"},
                        {"event_index": 4, "is_plate_appearance": True, "outs_delta": 1, "text": "敵2三振"},
                        {"event_index": 5, "is_plate_appearance": True, "outs_delta": 1, "text": "敵3三振"},
                    ],
                }
            ],
            "players": {
                "甲_2015-01": {
                    "masked_name": "甲",
                    "jersey_number": "1",
                    "plate_appearances": [],
                    "pitching_stints": [{"half_label": "1局上", "inning": 1, "half_side": "TOP", "start_event_index": 1, "batters_faced_in_half": 1}],
                    "fielding_plays": [],
                },
                "乙_2015-02": {
                    "masked_name": "乙",
                    "jersey_number": "2",
                    "plate_appearances": [],
                    "pitching_stints": [{"half_label": "1局上", "inning": 1, "half_side": "TOP", "start_event_index": 3, "batters_faced_in_half": 2}],
                    "fielding_plays": [],
                },
                "游_2015-03": {
                    "masked_name": "游",
                    "jersey_number": "3",
                    "plate_appearances": [],
                    "pitching_stints": [],
                    "fielding_plays": [{"half_label": "1局上", "inning": 1, "half_side": "TOP", "event_index": 2, "position": "游", "role": "守備處理", "event_text": "敵1游擊滾地出局"}],
                },
            },
        }
        raw_scan = {
            "video_id": "v_rel",
            "duration_sec": 900,
            "sample_interval_sec": 5,
            "samples": [
                {"t": t, "detected": True, "half": "TOP", "inning": 1, "outs": (0 if t < 200 else (1 if t < 350 else 2)), "bs": "0-1", "bases": [0, 0, 0]}
                for t in range(100, 500, 5)
            ],
        }
        rel_clips = align_game_all_players(game, {"v_rel": raw_scan})
        fld_c = next(c for c in rel_clips if c["clip_type"] == "fielding")
        rel_c = next(c for c in rel_clips if c["clip_type"] == "pitching" and c["event_index"] == 3)
        self.assertGreaterEqual(rel_c["start_sec"] - fld_c["start_sec"], 30)

        # 3) _sanitize_match_clips_monotonicity 守備半局聯合單調性（pitching + fielding 倒置 >25s 應被淨化）
        def_clips = [
            {"clip_type": "pitching", "video_id": "v_d", "inning": 5, "half_side": "TOP", "half_label": "5局上", "event_index": 1, "start_sec": 3688, "half_start_sec": 3680, "half_end_sec": 4330, "align_method": "scorebug_half_start", "confidence": "high"},
            {"clip_type": "fielding", "video_id": "v_d", "inning": 5, "half_side": "TOP", "half_label": "5局上", "event_index": 5, "start_sec": 3830, "half_start_sec": 3680, "half_end_sec": 4330, "align_method": "scorebug_anchor_interp", "confidence": "medium"},
            {"clip_type": "fielding", "video_id": "v_d", "inning": 5, "half_side": "TOP", "half_label": "5局上", "event_index": 7, "start_sec": 4204, "half_start_sec": 3680, "half_end_sec": 4330, "align_method": "dual_track", "confidence": "high"},
            {"clip_type": "pitching", "video_id": "v_d", "inning": 5, "half_side": "TOP", "half_label": "5局上", "event_index": 12, "start_sec": 3981, "half_start_sec": 3680, "half_end_sec": 4330, "align_method": "scorebug_reliever_entry", "confidence": "medium"},
            {"clip_type": "pitching", "video_id": "v_d", "inning": 5, "half_side": "TOP", "half_label": "5局上", "event_index": 19, "start_sec": 4125, "half_start_sec": 3680, "half_end_sec": 4330, "align_method": "scorebug_reliever_entry", "confidence": "medium"},
        ]
        san_cnt = _sanitize_match_clips_monotonicity(def_clips)
        self.assertGreater(san_cnt, 0)
        # 無論誰調整，#05 <= #07 <= #12 <= #19 必須不再有 >25s 倒置
        secs_def = [def_clips[i]["start_sec"] for i in range(5)]
        for idx_s in range(len(secs_def) - 1):
            self.assertLessEqual(secs_def[idx_s], secs_def[idx_s + 1] + 25)

        # 4) --force-realign (preserve_higher_confidence=False) 下，既有保護錨點仍禁止被 VLM 覆寫
        conn = sqlite3.connect(":memory:")
        conn.execute(
            """
            CREATE TABLE player_video_clips (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                match_id INTEGER NOT NULL, player_uid TEXT NOT NULL, video_id TEXT NOT NULL,
                clip_type TEXT NOT NULL, inning INTEGER NOT NULL, half_side TEXT NOT NULL,
                event_index INTEGER NOT NULL, label_short TEXT NOT NULL, event_detail TEXT NOT NULL,
                start_sec INTEGER NOT NULL, align_method TEXT NOT NULL, confidence TEXT NOT NULL,
                UNIQUE(match_id, player_uid, clip_type, inning, half_side, event_index)
            )
            """
        )
        conn.execute(
            "INSERT INTO player_video_clips (match_id, player_uid, video_id, clip_type, inning, half_side, event_index, label_short, event_detail, start_sec, align_method, confidence) "
            "VALUES (115, 'p1', 'v1', 'batting', 1, 'TOP', 2, '滾地', 'd', 83, 'scorebug_anchor', 'high')"
        )
        store_player_clips_to_db(
            conn,
            {
                115: [
                    {
                        "player_uid": "p1", "video_id": "v1", "clip_type": "batting",
                        "inning": 1, "half_side": "TOP", "event_index": 2,
                        "label_short": "滾地", "event_detail": "d",
                        "start_sec": 43, "half_start_sec": 37, "half_end_sec": 561,
                        "align_method": "vlm_cv_refined", "confidence": "medium",
                    }
                ]
            },
            preserve_higher_confidence=False,
        )
        row_115 = conn.execute("SELECT start_sec, align_method, confidence FROM player_video_clips WHERE match_id=115").fetchone()
        self.assertEqual(row_115, (83, "scorebug_anchor", "high"))
        conn.close()


if __name__ == "__main__":
    unittest.main()
