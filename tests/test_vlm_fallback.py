"""軌道 C Targeted VLM Fallback 與 Scorebug 防呆離線單元測試 (tests/test_vlm_fallback.py)。"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.clips_pipeline import store_player_clips_to_db
from src.clips_scorebug import align_game_all_players, clean_scorebug_timeline
from src.clips_vlm_fallback import (
    DEFAULT_VLM_MODEL,
    FALLBACK_VLM_MODELS,
    PROMPT_VERSION,
    STRONG_VLM_MODEL,
    VLM_FALLBACK_CHAIN,
    _apply_vlm_alignment_to_clips,
    _build_vlm_prompt,
    _load_gemini_api_key,
    _resolve_env_model,
    build_contact_sheets,
    call_vlm_on_sheets,
    compute_grid_hit_rate,
    detect_blind_windows,
    parse_vlm_response_json,
    refine_clips_with_vlm_fallback,
    refine_event_sec_with_opencv,
)


def _create_synthetic_video(path: Path, duration_sec: int = 26, fps: int = 10) -> None:
    """建立含紅土背景與本壘打擊區人物移動的合成測試影片。"""
    w, h = 320, 180
    fourcc = cv2.VideoWriter_fourcc(*"mp4v")
    writer = cv2.VideoWriter(str(path), fourcc, float(fps), (w, h))
    try:
        total = duration_sec * fps
        for i in range(total):
            t = i / fps
            frame = np.full((h, w, 3), (60, 100, 150), dtype=np.uint8)  # 紅土底色
            # 在 t=10~15s 於本壘打擊區 ROI (0.58..0.72, 0.48..0.60) 放入黑色打者輪廓
            if 10.0 <= t <= 15.0:
                cv2.rectangle(
                    frame,
                    (int(w * 0.60), int(h * 0.49)),
                    (int(w * 0.68), int(h * 0.59)),
                    (15, 15, 15),
                    -1,
                )
            writer.write(frame)
    finally:
        writer.release()


class TestVlmFallback(unittest.TestCase):
    def test_clean_scorebug_filters_isolated_single_frame(self) -> None:
        """孤立單幀 OCR 命中（如 t=20s 僅 1 幀）應降級為插值，且無真實出局數不得標為 high。"""
        samples = [{"t": t, "detected": False, "half": None, "inning": None, "outs": None, "bs": None} for t in range(0, 960, 5)]
        # t=20s (index 4) 僅 1 幀誤抓 TOP 1
        samples[4] = {"t": 20, "detected": True, "half": "TOP", "inning": 1, "outs": None, "bs": None}
        # t=860..950s 穩定抓到 TOP 2 與 1 Out
        for idx, s in enumerate(samples):
            if s["t"] >= 860:
                s["detected"] = True
                s["half"] = "TOP"
                s["inning"] = 2
                s["outs"] = 1 if s["t"] >= 910 else 0

        raw_scan = {"video_id": "vid_iso", "duration_sec": 960, "sample_interval_sec": 5, "samples": samples}
        expected = [("TOP", 1), ("BOT", 1), ("TOP", 2)]
        pa_counts = {"1局上": 3, "1局下": 4, "2局上": 3}

        cleaned = clean_scorebug_timeline(raw_scan, expected, pa_counts)
        segs = {s["half_label"]: s for s in cleaned["half_segments"]}
        self.assertTrue(segs["1局上"]["is_interpolated"])
        self.assertTrue(segs["1局下"]["is_interpolated"])
        self.assertFalse(segs["2局上"]["is_interpolated"])

        game = {
            "match_id": 999,
            "youtube_videos": [{"video_id": "vid_iso", "duration_sec": 960}],
            "half_innings": [
                {
                    "half_label": "1局上",
                    "half_side": "TOP",
                    "inning": 1,
                    "events": [
                        {"event_index": 1, "is_plate_appearance": True, "outs_delta": 0, "text": "曾〇瑞安打"},
                        {"event_index": 2, "is_plate_appearance": True, "outs_delta": 1, "text": "高〇展滾地出局"},
                        {"event_index": 3, "is_plate_appearance": True, "outs_delta": 1, "text": "楊〇皓三振"},
                    ],
                },
                {"half_label": "1局下", "half_side": "BOT", "inning": 1, "events": []},
                {
                    "half_label": "2局上",
                    "half_side": "TOP",
                    "inning": 2,
                    "events": [
                        {"event_index": 1, "is_plate_appearance": True, "outs_delta": 1, "text": "林〇恩飛球出局"},
                    ],
                },
            ],
            "players": {
                "曾〇瑞_2015-07": {
                    "masked_name": "曾〇瑞",
                    "jersey_number": "1",
                    "plate_appearances": [
                        {"half_label": "1局上", "inning": 1, "half_side": "TOP", "event_index": 1, "result_short": "一安", "event_text": "曾〇瑞安打", "runner_notes": []}
                    ],
                    "pitching_stints": [],
                    "fielding_plays": [],
                }
            },
        }
        clips = align_game_all_players(game, {"vid_iso": raw_scan})
        self.assertEqual(len(clips), 1)
        self.assertEqual(clips[0]["align_method"], "bracket_interp")
        self.assertEqual(clips[0]["confidence"], "low")

    def test_detect_blind_windows_skips_asr_covered_and_normal_halves(self) -> None:
        """模擬 match 157：1上/1下盲區合併輸出，2上/3上正常與 4上已有 ASR 均不觸發。"""
        conn = sqlite3.connect(":memory:")
        conn.execute(
            """
            CREATE TABLE video_scorebug_segments (
                video_id TEXT, inning INTEGER, half_side TEXT,
                start_sec INTEGER, end_sec INTEGER, sample_count INTEGER, is_interpolated INTEGER
            )
            """
        )
        conn.executemany(
            "INSERT INTO video_scorebug_segments VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                ("vid157", 1, "TOP", 90, 300, 0, 1),
                ("vid157", 1, "BOT", 300, 858, 0, 1),
                ("vid157", 2, "TOP", 858, 1563, 129, 0),
                ("vid157", 4, "TOP", 2528, 2933, 0, 1),
            ],
        )

        game = {
            "match_id": 157,
            "away_team": "台中小海盜(黑)",
            "home_team": "台中仁美M",
            "youtube_videos": [{"video_id": "vid157", "duration_sec": 4878}],
            "half_innings": [
                {"half_label": "1局上", "inning": 1, "half_side": "TOP", "events": [{"event_index": 2, "is_plate_appearance": True, "text": "曾〇瑞安打"}]},
                {"half_label": "1局下", "inning": 1, "half_side": "BOT", "events": [{"event_index": 2, "is_plate_appearance": True, "text": "黃〇胤接殺"}]},
                {"half_label": "2局上", "inning": 2, "half_side": "TOP", "events": [{"event_index": 1, "is_plate_appearance": True, "text": "林〇恩安打"}]},
                {"half_label": "4局上", "inning": 4, "half_side": "TOP", "events": [{"event_index": 1, "is_plate_appearance": True, "text": "梁〇華出局"}]},
            ],
        }
        clips = [
            {"video_id": "vid157", "half_label": "1局上", "clip_type": "batting", "align_method": "bracket_interp", "confidence": "low"},
            {"video_id": "vid157", "half_label": "1局下", "clip_type": "fielding", "align_method": "bracket_interp", "confidence": "low"},
            {"video_id": "vid157", "half_label": "2局上", "clip_type": "batting", "align_method": "dual_track", "confidence": "high"},
            {"video_id": "vid157", "half_label": "4局上", "clip_type": "batting", "align_method": "dual_track", "confidence": "high"},
        ]

        windows = detect_blind_windows(game, clips, conn=conn)
        self.assertEqual(len(windows), 1)
        self.assertEqual([h["half_label"] for h in windows[0]["halves"]], ["1局上", "1局下"])
        self.assertEqual(windows[0]["win_start"], 0)
        self.assertEqual(windows[0]["win_end"], 858 + 15)

    def test_vlm_fallback_skips_gracefully_without_api_key_but_uses_cache(self) -> None:
        """無 GEMINI_API_KEY 時不報錯、不呼 API；但既有本地快取仍正常套用。"""
        conn = sqlite3.connect(":memory:")
        conn.execute(
            "CREATE TABLE video_scorebug_segments (video_id TEXT, inning INTEGER, half_side TEXT, start_sec INTEGER, end_sec INTEGER, sample_count INTEGER, is_interpolated INTEGER)"
        )
        conn.execute("INSERT INTO video_scorebug_segments VALUES ('vid_cache', 1, 'TOP', 90, 300, 0, 1)")

        game = {
            "match_id": 157,
            "away_team": "台中小海盜(黑)",
            "home_team": "台中仁美M",
            "youtube_videos": [{"video_id": "vid_cache", "duration_sec": 900}],
            "half_innings": [
                {"half_label": "1局上", "inning": 1, "half_side": "TOP", "events": [{"event_index": 2, "is_plate_appearance": True, "text": "曾〇瑞安打"}]}
            ],
        }
        base_clip = {
            "match_id": 157,
            "player_uid": "曾〇瑞_2015-07",
            "video_id": "vid_cache",
            "clip_type": "batting",
            "inning": 1,
            "half_side": "TOP",
            "half_label": "1局上",
            "event_index": 2,
            "start_sec": 50,
            "half_start_sec": 90,
            "half_end_sec": 300,
            "align_method": "bracket_interp",
            "confidence": "low",
        }

        with tempfile.TemporaryDirectory() as tmpdir:
            cache_dir = Path(tmpdir) / "vlm_cache"
            tmp_media = Path(tmpdir) / "tmp_media"
            cache_dir.mkdir(parents=True, exist_ok=True)

            # 情況 A：無 GEMINI_API_KEY 且無快取 -> 安全跳過不報錯
            with mock.patch.dict(os.environ, {"GEMINI_API_KEY": ""}, clear=False), mock.patch(
                "src.clips_vlm_fallback._load_gemini_api_key", return_value=None
            ):
                clips_no_key = [dict(base_clip)]
                stats = refine_clips_with_vlm_fallback(
                    [game],
                    {157: clips_no_key},
                    conn,
                    vlm_mode="blind_only",
                    cache_dir=cache_dir,
                    tmp_dir=tmp_media,
                )
                self.assertEqual(stats["blind_windows"], 1)
                self.assertEqual(stats["vlm_calls"], 0)
                self.assertEqual(clips_no_key[0]["start_sec"], 50)

            # 情況 B：無 GEMINI_API_KEY 但有本地快取 -> 直接命中並升級
            win_key = f"0_900_{PROMPT_VERSION}"
            (cache_dir / "vid_cache.json").write_text(
                json.dumps(
                    {
                        "video_id": "vid_cache",
                        "windows": {
                            win_key: {
                                "game_start_sec": 138,
                                "half_boundaries": {"1局上": {"start_sec": 138, "end_sec": 294}},
                                "events": [
                                    {
                                        "half_label": "1局上",
                                        "event_index": 2,
                                        "start_sec": 138,
                                        "end_sec": 156,
                                        "matched_by_vlm": True,
                                        "opencv_refined": True,
                                        "opencv_refined_sec": 138,
                                    }
                                ],
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch("src.clips_vlm_fallback._load_gemini_api_key", return_value=None):
                clips_cached = [dict(base_clip)]
                stats_c = refine_clips_with_vlm_fallback(
                    [game],
                    {157: clips_cached},
                    conn,
                    vlm_mode="blind_only",
                    cache_dir=cache_dir,
                    tmp_dir=tmp_media,
                )
                self.assertEqual(stats_c["cache_hits"], 1)
                self.assertEqual(stats_c["vlm_calls"], 0)
                self.assertEqual(clips_cached[0]["align_method"], "vlm_cv_refined")
                self.assertEqual(clips_cached[0]["confidence"], "high")
                self.assertEqual(clips_cached[0]["start_sec"], 136)

    def test_vlm_json_parsing_and_monotonic_clamp(self) -> None:
        """驗證 markdown JSON 解析、超界夾緊與單調遞增約束。"""
        raw = """```json
        {
          "game_start_sec": 140,
          "half_boundaries": [{"half_label": "1局上", "start_sec": 136, "end_sec": 295}],
          "events": [
            {"half_label": "1局上", "event_index": 2, "start_sec": 140, "end_sec": 160},
            {"half_label": "1局上", "event_index": 4, "start_sec": 120, "end_sec": 5000}
          ]
        }
        ```"""
        expected = [
            {"half_label": "1局上", "event_index": 2},
            {"half_label": "1局上", "event_index": 4},
        ]
        parsed = parse_vlm_response_json(raw, win_start=0, win_end=350, expected_events=expected)
        self.assertEqual(parsed["game_start_sec"], 140)
        evs = parsed["events"]
        self.assertEqual(evs[0]["start_sec"], 140)
        self.assertGreaterEqual(evs[1]["start_sec"], evs[0]["start_sec"])
        self.assertLessEqual(evs[1]["end_sec"], 350)

    def test_contact_sheet_generation_and_opencv_refine_bounds(self) -> None:
        """驗證合成影片九宮格拼接尺寸 (1278x720) 與 OpenCV 局部微調約束在 ±5s 內。"""
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            vid_path = tmp / "synth.mp4"
            _create_synthetic_video(vid_path, duration_sec=26, fps=10)

            sheets = build_contact_sheets(vid_path, [0, 3, 6, 9, 12, 15, 18], tmp / "sheets", prefix="test")
            self.assertEqual(len(sheets), 1)
            img = cv2.imread(str(sheets[0]["path"]))
            self.assertIsNotNone(img)
            self.assertEqual(img.shape[:2], (720, 1278))

            est = 12
            refined, did_ref = refine_event_sec_with_opencv(vid_path, est, (0, 26))
            self.assertLessEqual(abs(refined - est), 5)
            self.assertTrue(0 <= refined <= 26)

    def test_fine_pass_merges_only_target_cluster_without_overwriting_coarse(self) -> None:
        """驗證 R1：細掃 Prompt 僅含緊湊群組，未掃事件保留粗掃結果且寫入 pass_type='coarse_and_fine'。"""
        conn = sqlite3.connect(":memory:")
        conn.execute(
            "CREATE TABLE video_scorebug_segments (video_id TEXT, inning INTEGER, half_side TEXT, start_sec INTEGER, end_sec INTEGER, sample_count INTEGER, is_interpolated INTEGER)"
        )
        conn.execute("INSERT INTO video_scorebug_segments VALUES ('vid_r1', 1, 'TOP', 0, 120, 0, 1)")

        game = {
            "match_id": 901,
            "away_team": "客隊",
            "home_team": "主隊",
            "youtube_videos": [{"video_id": "vid_r1", "duration_sec": 120}],
            "half_innings": [
                {
                    "half_label": "1局上",
                    "inning": 1,
                    "half_side": "TOP",
                    "events": [
                        {"event_index": 2, "is_plate_appearance": True, "text": "一棒安打"},
                        {"event_index": 3, "is_plate_appearance": True, "text": "二棒滾地"},
                        {"event_index": 4, "is_plate_appearance": True, "text": "三棒飛球"},
                    ],
                }
            ],
        }
        clips = [
            {
                "match_id": 901,
                "player_uid": f"P{i}_2016-01",
                "video_id": "vid_r1",
                "clip_type": "batting",
                "inning": 1,
                "half_side": "TOP",
                "half_label": "1局上",
                "event_index": i,
                "start_sec": 10,
                "align_method": "bracket_interp",
                "confidence": "low",
            }
            for i in (2, 3, 4)
        ]

        prompts_seen: list[str] = []

        def fake_caller(sheets, prompt, model, api_key):
            prompts_seen.append(prompt)
            if len(prompts_seen) == 1:
                return json.dumps(
                    {
                        "game_start_sec": 10,
                        "half_boundaries": [{"half_label": "1局上", "start_sec": 10, "end_sec": 115}],
                        "events": [
                            {"half_label": "1局上", "event_index": 2, "start_sec": 10, "end_sec": 22, "needs_fine_scan": False},
                            {"half_label": "1局上", "event_index": 3, "start_sec": 20, "end_sec": 30, "needs_fine_scan": True},
                            {"half_label": "1局上", "event_index": 4, "start_sec": 100, "end_sec": 112, "needs_fine_scan": False},
                        ],
                    }
                ), DEFAULT_VLM_MODEL
            # 細掃：僅應收到 event 2 與 3（因 <35s 緊湊），絕不應包含 event 4
            return json.dumps(
                {
                    "events": [
                        {"half_label": "1局上", "event_index": 2, "start_sec": 12, "end_sec": 18},
                        {"half_label": "1局上", "event_index": 3, "start_sec": 24, "end_sec": 32},
                    ]
                }
            ), DEFAULT_VLM_MODEL

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            vid_path = tmp / "vid_r1.mp4"
            _create_synthetic_video(vid_path, duration_sec=20, fps=5)
            with mock.patch("src.clips_vlm_fallback._download_blind_section", return_value=vid_path):
                stats = refine_clips_with_vlm_fallback(
                    [game],
                    {901: clips},
                    conn,
                    use_opencv_refine=False,
                    cache_dir=tmp / "cache",
                    tmp_dir=tmp / "media",
                    vlm_caller=fake_caller,
                )

            self.assertEqual(stats["vlm_calls"], 2)
            self.assertEqual(len(prompts_seen), 2)
            self.assertIn("event_index=3", prompts_seen[1])
            self.assertNotIn("event_index=4", prompts_seen[1])

            cached = json.loads((tmp / "cache" / "vid_r1.json").read_text(encoding="utf-8"))
            wdata = cached["windows"][f"0_120_{PROMPT_VERSION}"]
            self.assertEqual(wdata["pass_type"], "coarse_and_fine")
            by_idx = {e["event_index"]: e["start_sec"] for e in wdata["events"]}
            self.assertEqual(by_idx[2], 12)
            self.assertEqual(by_idx[3], 24)
            self.assertEqual(by_idx[4], 100)  # 未掃事件保留粗掃結果

    def test_detect_blind_windows_splits_reliable_sb_and_ignores_interp_truncation(self) -> None:
        """驗證 R2/R3：可靠 SB 半局獨立鎖定不合併；插值鄰局不提前截斷視窗。"""
        conn = sqlite3.connect(":memory:")
        conn.execute(
            "CREATE TABLE video_scorebug_segments (video_id TEXT, inning INTEGER, half_side TEXT, start_sec INTEGER, end_sec INTEGER, sample_count INTEGER, is_interpolated INTEGER)"
        )
        conn.executemany(
            "INSERT INTO video_scorebug_segments VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                ("vid_r2", 1, "TOP", 90, 260, 0, 1),     # no_sb 盲區
                ("vid_r2", 1, "BOT", 260, 1200, 0, 1),   # 插值非盲區（因有 dual_track）
                ("vid_r2", 2, "TOP", 1200, 1700, 90, 0), # 可靠 SB 但內部 low_ratio > 0.5 -> sb_bounded 獨立視窗
                ("vid_r2", 2, "BOT", 1700, 2100, 80, 0), # 可靠 SB 且無 low -> 略過
            ],
        )
        game = {
            "match_id": 902,
            "away_team": "客",
            "home_team": "主",
            "youtube_videos": [{"video_id": "vid_r2", "duration_sec": 2200}],
            "half_innings": [
                {"half_label": "1局上", "inning": 1, "half_side": "TOP", "events": [{"event_index": 1, "text": "a"}]},
                {"half_label": "1局下", "inning": 1, "half_side": "BOT", "events": [{"event_index": 1, "text": "b"}]},
                {"half_label": "2局上", "inning": 2, "half_side": "TOP", "events": [{"event_index": 1, "text": "c"}]},
                {"half_label": "2局下", "inning": 2, "half_side": "BOT", "events": [{"event_index": 1, "text": "d"}]},
            ],
        }
        clips = [
            {"video_id": "vid_r2", "half_label": "1局上", "clip_type": "batting", "align_method": "bracket_interp", "confidence": "low", "event_index": 1, "start_sec": 100},
            {"video_id": "vid_r2", "half_label": "1局下", "clip_type": "batting", "align_method": "dual_track", "confidence": "high", "event_index": 1, "start_sec": 500},
            {"video_id": "vid_r2", "half_label": "2局上", "clip_type": "fielding", "align_method": "scorebug_anchor_interp", "confidence": "low", "event_index": 1, "start_sec": 1300},
            {"video_id": "vid_r2", "half_label": "2局上", "clip_type": "fielding", "align_method": "scorebug_anchor_interp", "confidence": "low", "event_index": 2, "start_sec": 1400},
            {"video_id": "vid_r2", "half_label": "2局下", "clip_type": "batting", "align_method": "scorebug_anchor", "confidence": "high", "event_index": 1, "start_sec": 1800},
        ]
        windows = detect_blind_windows(game, clips, conn=conn)
        self.assertEqual(len(windows), 2)
        # 1局上視窗不被 1局下插值(260)截死，而是延伸參考 1局下 dual_track(500+15=515)
        self.assertEqual(windows[0]["half_labels"], ["1局上"])
        self.assertEqual(windows[0]["win_start"], 0)
        self.assertEqual(windows[0]["win_end"], 515)
        # 2局上獨立鎖定於自身 SB 1200~1700 ± 15s
        self.assertEqual(windows[1]["half_labels"], ["2局上"])
        self.assertEqual(windows[1]["win_start"], 1185)
        self.assertEqual(windows[1]["win_end"], 1715)

    def test_apply_vlm_guards_protect_methods_whitelist_sb_and_monotonicity(self) -> None:
        """驗證 R4：保護既定方法、視窗白名單（#253）、可靠 SB 邊界與錨點單調性 5 道閘門。"""
        seg_map = {
            ("vid_g", "1局上"): {"start_sec": 160, "end_sec": 450, "sample_count": 70, "is_interpolated": False},
            ("vid_g", "1局下"): {"start_sec": 452, "end_sec": 836, "sample_count": 90, "is_interpolated": False},
            ("vid_g", "4局上"): {"start_sec": 3450, "end_sec": 3880, "sample_count": 100, "is_interpolated": False},
            ("vid_g", "4局下"): {"start_sec": 3884, "end_sec": 4364, "sample_count": 120, "is_interpolated": False},
        }
        clips = [
            # 1. scorebug_half_start 屬於 1局上（非白名單），必須保留 159s（模擬 #253）
            {"video_id": "vid_g", "inning": 1, "half_side": "TOP", "half_label": "1局上", "event_index": 1, "clip_type": "pitching", "start_sec": 159, "align_method": "scorebug_half_start", "confidence": "high"},
            # 2. scorebug_anchor 受保護不被 VLM 覆寫
            {"video_id": "vid_g", "inning": 1, "half_side": "BOT", "half_label": "1局下", "event_index": 2, "clip_type": "batting", "start_sec": 500, "align_method": "scorebug_anchor", "confidence": "high"},
            # 3. 1局下未保護錨點 ev4：VLM 若在錨點 500s 之前(470s)則拒絕單調性倒置
            {"video_id": "vid_g", "inning": 1, "half_side": "BOT", "half_label": "1局下", "event_index": 4, "clip_type": "batting", "start_sec": 550, "align_method": "bracket_interp", "confidence": "low"},
            # 4. 4局下 ev1：掉進他局可靠 SB 4局上(3710s)必須拒絕
            {"video_id": "vid_g", "inning": 4, "half_side": "BOT", "half_label": "4局下", "event_index": 1, "clip_type": "batting", "start_sec": 3950, "align_method": "bracket_interp", "confidence": "low"},
            # 5. 1局下 ev6：合規事件(620s)應正常升級
            {"video_id": "vid_g", "inning": 1, "half_side": "BOT", "half_label": "1局下", "event_index": 6, "clip_type": "batting", "start_sec": 650, "align_method": "bracket_interp", "confidence": "low"},
        ]
        vlm_result = {
            "half_boundaries": {
                "1局上": {"start_sec": 442, "end_sec": 452},  # 非視窗半局幻覺
                "1局下": {"start_sec": 452, "end_sec": 836},
                "4局下": {"start_sec": 3710, "end_sec": 4300},
            },
            "events": [
                {"half_label": "1局上", "event_index": 1, "start_sec": 442, "end_sec": 452, "matched_by_vlm": True},
                {"half_label": "1局下", "event_index": 2, "start_sec": 700, "end_sec": 720, "matched_by_vlm": True},
                {"half_label": "1局下", "event_index": 4, "start_sec": 470, "end_sec": 485, "matched_by_vlm": True},
                {"half_label": "4局下", "event_index": 1, "start_sec": 3710, "end_sec": 3730, "matched_by_vlm": True},
                {"half_label": "1局下", "event_index": 6, "start_sec": 622, "end_sec": 640, "matched_by_vlm": True},
            ],
        }
        upgraded = _apply_vlm_alignment_to_clips(
            clips,
            vid="vid_g",
            vlm_result=vlm_result,
            use_opencv_refine=False,
            window_half_labels={"1局下", "4局下"},
            seg_map=seg_map,
        )
        self.assertEqual(upgraded, 1)
        self.assertEqual(clips[0]["start_sec"], 159)
        self.assertEqual(clips[1]["start_sec"], 500)
        self.assertEqual(clips[2]["start_sec"], 550)
        self.assertEqual(clips[3]["start_sec"], 3950)
        self.assertEqual(clips[4]["start_sec"], 620)
        self.assertEqual(clips[4]["align_method"], "vlm_fallback")
        self.assertEqual(clips[4]["confidence"], "high")

    def test_parse_vlm_omitted_events_do_not_pile_and_keep_original_clip(self) -> None:
        """驗證 R5：VLM 缺漏事件不以 prev_t 填補堆疊，且寫回時保留原片段。"""
        raw = json.dumps(
            {
                "half_boundaries": [{"half_label": "1局上", "start_sec": 100, "end_sec": 400}],
                "events": [{"half_label": "1局上", "event_index": 2, "start_sec": 150, "end_sec": 165}],
            }
        )
        expected = [
            {"half_label": "1局上", "event_index": 2},
            {"half_label": "1局上", "event_index": 4},
        ]
        parsed = parse_vlm_response_json(raw, win_start=0, win_end=500, expected_events=expected)
        ev2, ev4 = parsed["events"]
        self.assertTrue(ev2["matched_by_vlm"])
        self.assertEqual(ev2["start_sec"], 150)
        self.assertFalse(ev4["matched_by_vlm"])
        self.assertIsNone(ev4["start_sec"])

        clips = [
            {"video_id": "v", "inning": 1, "half_side": "TOP", "half_label": "1局上", "event_index": 2, "clip_type": "batting", "start_sec": 10, "align_method": "bracket_interp", "confidence": "low"},
            {"video_id": "v", "inning": 1, "half_side": "TOP", "half_label": "1局上", "event_index": 4, "clip_type": "batting", "start_sec": 350, "align_method": "bracket_interp", "confidence": "low"},
        ]
        upgraded = _apply_vlm_alignment_to_clips(clips, vid="v", vlm_result=parsed, use_opencv_refine=False)
        self.assertEqual(upgraded, 1)
        self.assertEqual(clips[0]["start_sec"], 148)
        self.assertEqual(clips[1]["start_sec"], 350)  # 保留原值不擠在 148s

    def test_prompt_no_136_bias_and_filters_whisper_hallucination(self) -> None:
        """驗證 R6：Prompt 無寫死 136、含可靠 SB 與錨點上下文，並過濾 Whisper 靜音幻覺句。"""
        with tempfile.TemporaryDirectory() as tmpdir:
            tdir = Path(tmpdir)
            (tdir / "vid_p.json").write_text(
                json.dumps(
                    {
                        "segments": [
                            {"start": 100.0, "text": "常見詞彙１一局上、二局下、三振、換投。"},
                            {"start": 270.0, "text": "一局上半海盜隊進攻第一棒站上打擊區"},
                        ]
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            game = {"away_team": "小海盜", "home_team": "健行"}
            win = {
                "video_id": "vid_p",
                "win_start": 0,
                "win_end": 400,
                "prev_anchor_sec": None,
                "next_anchor_sec": 410,
                "halves": [{"half_label": "1局上"}],
                "sb_bounds_by_half": {"1局上": (250, 390)},
                "known_anchors": [{"half_label": "1局上", "event_index": 2, "start_sec": 280, "align_method": "dual_track"}],
            }
            prompt = _build_vlm_prompt(
                game,
                win,
                [{"half_label": "1局上", "event_index": 4, "is_plate_appearance": True, "event_text": "安打"}],
                transcript_dir=tdir,
            )
            self.assertNotIn("136", prompt)
            self.assertIn("250s ~ 390s", prompt)
            self.assertIn("event_index=2 已鎖定於 280s", prompt)
            self.assertIn("第一棒站上打擊區", prompt)
            self.assertNotIn("常見詞彙", prompt)

    def test_coarse_low_grid_hit_rate_auto_escalates_and_db_protection(self) -> None:
        """驗證 P2 取樣點吻合率、低吻合率自動升階 STRONG_VLM_MODEL 與 DB 保護/回退邏輯。"""
        self.assertAlmostEqual(
            compute_grid_hit_rate(
                [
                    {"start_sec": 100, "matched_by_vlm": True},
                    {"start_sec": 111, "matched_by_vlm": True},
                    {"start_sec": 115, "matched_by_vlm": True},
                ],
                [100, 110, 120],
            ),
            2 / 3,
        )

        # 低吻合率觸發升階
        conn = sqlite3.connect(":memory:")
        conn.execute(
            "CREATE TABLE video_scorebug_segments (video_id TEXT, inning INTEGER, half_side TEXT, start_sec INTEGER, end_sec INTEGER, sample_count INTEGER, is_interpolated INTEGER)"
        )
        conn.execute("INSERT INTO video_scorebug_segments VALUES ('vid_esc', 1, 'TOP', 0, 120, 0, 1)")
        game = {
            "match_id": 903,
            "away_team": "A",
            "home_team": "B",
            "youtube_videos": [{"video_id": "vid_esc", "duration_sec": 120}],
            "half_innings": [
                {
                    "half_label": "1局上",
                    "inning": 1,
                    "half_side": "TOP",
                    "events": [
                        {"event_index": 2, "is_plate_appearance": True, "text": "e2"},
                        {"event_index": 3, "is_plate_appearance": True, "text": "e3"},
                        {"event_index": 4, "is_plate_appearance": True, "text": "e4"},
                    ],
                }
            ],
        }
        clips = [
            {"match_id": 903, "player_uid": f"P{i}", "video_id": "vid_esc", "clip_type": "batting", "inning": 1, "half_side": "TOP", "half_label": "1局上", "event_index": i, "start_sec": 5, "align_method": "bracket_interp", "confidence": "low"}
            for i in (2, 3, 4)
        ]
        models_called: list[str] = []

        def esc_caller(sheets, prompt, model, api_key):
            models_called.append(model)
            if model == DEFAULT_VLM_MODEL:
                # 均不落在 10k 抽幀格點上 (hit_rate=0.0 < 0.5)
                return json.dumps(
                    {
                        "events": [
                            {"half_label": "1局上", "event_index": 2, "start_sec": 15, "end_sec": 55},
                            {"half_label": "1局上", "event_index": 3, "start_sec": 55, "end_sec": 95},
                            {"half_label": "1局上", "event_index": 4, "start_sec": 95, "end_sec": 115},
                        ]
                    }
                ), DEFAULT_VLM_MODEL
            return json.dumps(
                {
                    "events": [
                        {"half_label": "1局上", "event_index": 2, "start_sec": 20, "end_sec": 60},
                        {"half_label": "1局上", "event_index": 3, "start_sec": 60, "end_sec": 100},
                        {"half_label": "1局上", "event_index": 4, "start_sec": 100, "end_sec": 118},
                    ]
                }
            ), STRONG_VLM_MODEL

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            vid_path = tmp / "vid_esc.mp4"
            _create_synthetic_video(vid_path, duration_sec=20, fps=5)
            with mock.patch("src.clips_vlm_fallback._download_blind_section", return_value=vid_path):
                refine_clips_with_vlm_fallback(
                    [game],
                    {903: clips},
                    conn,
                    use_opencv_refine=False,
                    cache_dir=tmp / "cache",
                    tmp_dir=tmp / "media",
                    vlm_caller=esc_caller,
                )
            self.assertEqual(models_called, [DEFAULT_VLM_MODEL, STRONG_VLM_MODEL])
            wdata = json.loads((tmp / "cache" / "vid_esc.json").read_text(encoding="utf-8"))["windows"][f"0_120_{PROMPT_VERSION}"]
            self.assertTrue(wdata["escalated_model"])
            self.assertEqual(wdata["actual_model"], STRONG_VLM_MODEL)

        # DB 硬保護與 --reset-vlm 回退測試
        db_conn = sqlite3.connect(":memory:")
        db_conn.execute(
            """
            CREATE TABLE player_video_clips (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                match_id INTEGER, player_uid TEXT, video_id TEXT, clip_type TEXT,
                inning INTEGER, half_side TEXT, event_index INTEGER,
                label_short TEXT, event_detail TEXT, start_sec INTEGER,
                align_method TEXT, confidence TEXT,
                UNIQUE(match_id, player_uid, clip_type, inning, half_side, event_index)
            )
            """
        )
        db_conn.execute(
            "INSERT INTO player_video_clips (match_id, player_uid, video_id, clip_type, inning, half_side, event_index, label_short, event_detail, start_sec, align_method, confidence) "
            "VALUES (1, 'P1', 'V1', 'batting', 1, 'TOP', 1, '安打', 'd', 400, 'dual_track', 'high')"
        )
        db_conn.execute(
            "INSERT INTO player_video_clips (match_id, player_uid, video_id, clip_type, inning, half_side, event_index, label_short, event_detail, start_sec, align_method, confidence) "
            "VALUES (1, 'P2', 'V1', 'batting', 1, 'TOP', 2, '三振', 'd', 120, 'vlm_cv_refined', 'high')"
        )
        new_rows = [
            {"player_uid": "P1", "clip_type": "batting", "inning": 1, "half_side": "TOP", "event_index": 1, "video_id": "V1", "label_short": "安打", "event_detail": "d", "start_sec": 100, "align_method": "vlm_cv_refined", "confidence": "high"},
            {"player_uid": "P2", "clip_type": "batting", "inning": 1, "half_side": "TOP", "event_index": 2, "video_id": "V1", "label_short": "三振", "event_detail": "d", "start_sec": 350, "align_method": "scorebug_anchor_interp", "confidence": "low"},
        ]
        store_player_clips_to_db(db_conn, {1: new_rows}, preserve_higher_confidence=True, allow_vlm_rollback=True)
        r1 = db_conn.execute("SELECT start_sec, align_method FROM player_video_clips WHERE player_uid='P1'").fetchone()
        r2 = db_conn.execute("SELECT start_sec, align_method FROM player_video_clips WHERE player_uid='P2'").fetchone()
        self.assertEqual(r1, (400, "dual_track"))               # VLM 不可覆寫 dual_track
        self.assertEqual(r2, (350, "scorebug_anchor_interp"))   # allow_vlm_rollback=True 可回退舊 VLM

    def test_contact_sheet_burnin_overlay_grid_lines_and_v3_prompt(self) -> None:
        """Task 2：驗證九宮格左上角 [#格號 | 秒數] 烙印、亮黃分隔線、Prompt 指示與 v2 快取相容性。"""
        self.assertEqual(PROMPT_VERSION, "v3")
        for model_id in (DEFAULT_VLM_MODEL, STRONG_VLM_MODEL, *FALLBACK_VLM_MODELS):
            self.assertFalse(model_id.startswith("gemini-2.5-"))
            self.assertFalse(model_id.startswith("gemini-1.5-"))

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            vid_path = tmp / "synth_overlay.mp4"
            _create_synthetic_video(vid_path, duration_sec=26, fps=10)

            # 1) 預設尺寸九宮格：維持 1278x720，且格界與左上角標籤框呈現亮黃與黑底
            sheets = build_contact_sheets(
                vid_path, [0, 3, 6, 9, 12, 15, 18, 21, 24], tmp / "sheets_std", prefix="std"
            )
            self.assertEqual(len(sheets), 1)
            img = cv2.imread(str(sheets[0]["path"]))
            self.assertIsNotNone(img)
            self.assertEqual(img.shape[:2], (720, 1278))

            # 分隔線位置 (y=240, 480, x=426, 852) 應為亮黃色 BGR (B < 60, G > 200, R > 200)
            for b, g, r in (
                img[240, 100],
                img[480, 700],
                img[100, 426],
                img[500, 852],
            ):
                self.assertLess(int(b), 60)
                self.assertGreater(int(g), 200)
                self.assertGreater(int(r), 200)

            # 第 1 格左上角烙印區同時存在黑底與黃字像素
            top_left = img[4:34, 4:190]
            has_black_bg = bool(
                np.any((top_left[:, :, 0] < 35) & (top_left[:, :, 1] < 35) & (top_left[:, :, 2] < 35))
            )
            has_yellow_fg = bool(
                np.any((top_left[:, :, 0] < 70) & (top_left[:, :, 1] > 190) & (top_left[:, :, 2] > 190))
            )
            self.assertTrue(has_black_bg)
            self.assertTrue(has_yellow_fg)

            # 2) 小尺寸 tile_w=160, tile_h=90 不拋維度例外
            small_sheets = build_contact_sheets(
                vid_path, [0, 5, 10], tmp / "sheets_small", prefix="sm", tile_w=160, tile_h=90
            )
            self.assertEqual(len(small_sheets), 1)
            small_img = cv2.imread(str(small_sheets[0]["path"]))
            self.assertIsNotNone(small_img)
            self.assertEqual(small_img.shape[:2], (270, 480))

            # 3) Prompt 同步驗證（粗掃與細掃）
            game = {"away_team": "小海盜", "home_team": "仁美"}
            win = {
                "video_id": "vid_overlay",
                "win_start": 700,
                "win_end": 800,
                "prev_anchor_sec": 690,
                "next_anchor_sec": 810,
                "halves": [{"half_label": "3局上"}],
            }
            events = [{"half_label": "3局上", "event_index": 1, "is_plate_appearance": True, "event_text": "安打"}]
            coarse_prompt = _build_vlm_prompt(game, win, events, is_fine_pass=False, transcript_dir=tmp)
            fine_prompt = _build_vlm_prompt(game, win, events, is_fine_pass=True, transcript_dir=tmp)
            for pr in (coarse_prompt, fine_prompt):
                self.assertIn("#格號 | 秒數", pr)
                self.assertIn("直接讀取該格左上角烙印的格號與秒數回傳，切勿自行推算格子順序", pr)
                self.assertNotIn("136", pr)

            # 4) 向後相容既有 *_v2 快取
            conn = sqlite3.connect(":memory:")
            conn.execute(
                "CREATE TABLE video_scorebug_segments (video_id TEXT, inning INTEGER, half_side TEXT, start_sec INTEGER, end_sec INTEGER, sample_count INTEGER, is_interpolated INTEGER)"
            )
            conn.execute("INSERT INTO video_scorebug_segments VALUES ('vid_v2', 1, 'TOP', 90, 300, 0, 1)")
            v2_game = {
                "match_id": 904,
                "away_team": "A",
                "home_team": "B",
                "youtube_videos": [{"video_id": "vid_v2", "duration_sec": 900}],
                "half_innings": [
                    {"half_label": "1局上", "inning": 1, "half_side": "TOP", "events": [{"event_index": 2, "is_plate_appearance": True, "text": "安打"}]}
                ],
            }
            v2_clips = [
                {
                    "match_id": 904,
                    "player_uid": "P1",
                    "video_id": "vid_v2",
                    "clip_type": "batting",
                    "inning": 1,
                    "half_side": "TOP",
                    "half_label": "1局上",
                    "event_index": 2,
                    "start_sec": 50,
                    "align_method": "bracket_interp",
                    "confidence": "low",
                }
            ]
            cache_dir = tmp / "vlm_cache"
            cache_dir.mkdir(parents=True, exist_ok=True)
            (cache_dir / "vid_v2.json").write_text(
                json.dumps(
                    {
                        "video_id": "vid_v2",
                        "windows": {
                            "0_900_v2": {
                                "game_start_sec": 140,
                                "half_boundaries": {"1局上": {"start_sec": 140, "end_sec": 300}},
                                "events": [
                                    {
                                        "half_label": "1局上",
                                        "event_index": 2,
                                        "start_sec": 140,
                                        "end_sec": 160,
                                        "matched_by_vlm": True,
                                        "opencv_refined": False,
                                    }
                                ],
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch("src.clips_vlm_fallback._load_gemini_api_key", return_value=None):
                stats = refine_clips_with_vlm_fallback(
                    [v2_game],
                    {904: v2_clips},
                    conn,
                    vlm_mode="blind_only",
                    cache_dir=cache_dir,
                    tmp_dir=tmp / "media",
                )
            self.assertEqual(stats["cache_hits"], 1)
            self.assertEqual(stats["vlm_calls"], 0)
            self.assertEqual(v2_clips[0]["align_method"], "vlm_fallback")
            self.assertEqual(v2_clips[0]["start_sec"], 138)

    def test_load_gemini_api_key_from_dotenv_and_env_precedence(self) -> None:
        """驗證無環境變數時可從 .env 讀取並去除引號，且環境變數優先於 .env。"""
        with tempfile.TemporaryDirectory() as tmpdir:
            env_file = Path(tmpdir) / ".env"
            env_file.write_text('# comment\nGEMINI_API_KEY="TEST_KEY_FROM_DOTENV"\n', encoding="utf-8")

            with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "", "GOOGLE_API_KEY": ""}, clear=False):
                self.assertEqual(_load_gemini_api_key(env_file), "TEST_KEY_FROM_DOTENV")

            with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "TEST_KEY_FROM_ENV", "GOOGLE_API_KEY": ""}, clear=False):
                self.assertEqual(_load_gemini_api_key(env_file), "TEST_KEY_FROM_ENV")

            google_only_env = Path(tmpdir) / "google.env"
            google_only_env.write_text("GOOGLE_API_KEY='TEST_GOOGLE_KEY'\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "", "GOOGLE_API_KEY": ""}, clear=False):
                self.assertEqual(_load_gemini_api_key(google_only_env), "TEST_GOOGLE_KEY")

    def test_vlm_model_constants_and_env_override(self) -> None:
        """驗證 VLM 模型預設常數、備援鏈順序與環境變數覆寫行為。"""
        self.assertEqual(
            VLM_FALLBACK_CHAIN,
            ["gemini-3.8-flash", "gemini-4-hydrogen", "gemini-3.5-flash-lite"],
        )
        self.assertEqual(FALLBACK_VLM_MODELS, tuple(VLM_FALLBACK_CHAIN))

        if not (os.getenv("GEMINI_VLM_MODEL") or "").strip():
            self.assertEqual(DEFAULT_VLM_MODEL, "gemini-3.8-flash")
        if not (os.getenv("GEMINI_STRONG_VLM_MODEL") or "").strip():
            self.assertEqual(STRONG_VLM_MODEL, "gemini-4-hydrogen")

        with mock.patch.dict(
            os.environ,
            {"GEMINI_VLM_MODEL": "", "GEMINI_STRONG_VLM_MODEL": "   "},
            clear=False,
        ):
            self.assertEqual(_resolve_env_model("GEMINI_VLM_MODEL", "gemini-3.8-flash"), "gemini-3.8-flash")
            self.assertEqual(
                _resolve_env_model("GEMINI_STRONG_VLM_MODEL", "gemini-4-hydrogen"),
                "gemini-4-hydrogen",
            )

        with mock.patch.dict(
            os.environ,
            {
                "GEMINI_VLM_MODEL": " gemini-custom-vlm ",
                "GEMINI_STRONG_VLM_MODEL": "gemini-custom-strong",
            },
            clear=False,
        ):
            self.assertEqual(_resolve_env_model("GEMINI_VLM_MODEL", "gemini-3.8-flash"), "gemini-custom-vlm")
            self.assertEqual(
                _resolve_env_model("GEMINI_STRONG_VLM_MODEL", "gemini-4-hydrogen"),
                "gemini-custom-strong",
            )

    def test_call_vlm_fast_failover_on_503_429_with_exponential_backoff(self) -> None:
        """驗證 503/429 指數退避後立即跨算力池備援、404 直接切換、401 不備援及全失敗報錯。"""

        class _CodeError(RuntimeError):
            def __init__(self, msg: str, code: int) -> None:
                super().__init__(msg)
                self.code = code

        class _Resp:
            def __init__(self, text: str) -> None:
                self.output_text = text

        with tempfile.TemporaryDirectory() as tmpdir:
            sheet_path = Path(tmpdir) / "sheet_01.jpg"
            sheet_path.write_bytes(b"\xff\xd8\xff\xe0TEST_JPEG")

            # 情境 1：跨池連續 503 -> 429 -> code=503 重試成功
            calls_1: list[str] = []
            sleeps_1: list[float] = []
            outcomes_1: list[Any] = [
                RuntimeError("503 Service Unavailable"),
                RuntimeError("503 Service Unavailable"),
                RuntimeError("429 Resource Exhausted"),
                RuntimeError("429 Resource Exhausted"),
                _CodeError("backend overloaded", code=503),
                _Resp('{"events": []}'),
            ]

            def fake_create_1(*, model: str, **kwargs: Any) -> Any:
                calls_1.append(model)
                res = outcomes_1.pop(0)
                if isinstance(res, Exception):
                    raise res
                return res

            client_1 = mock.MagicMock()
            client_1.interactions.create.side_effect = fake_create_1

            with mock.patch("google.genai.Client", return_value=client_1), mock.patch(
                "src.clips_vlm_fallback.time.sleep", side_effect=sleeps_1.append
            ):
                txt, actual_model = call_vlm_on_sheets(
                    [sheet_path],
                    "test prompt",
                    model_name="gemini-3.8-flash",
                    api_key="DUMMY_KEY",
                )

            self.assertEqual(txt, '{"events": []}')
            self.assertEqual(actual_model, "gemini-3.5-flash-lite")
            self.assertEqual(
                calls_1,
                [
                    "gemini-3.8-flash",
                    "gemini-3.8-flash",
                    "gemini-4-hydrogen",
                    "gemini-4-hydrogen",
                    "gemini-3.5-flash-lite",
                    "gemini-3.5-flash-lite",
                ],
            )
            self.assertEqual(sleeps_1, [2.0, 4.0, 8.0])

            # 情境 2：404 立即切換且不 sleep
            calls_2: list[str] = []
            sleeps_2: list[float] = []

            def fake_create_2(*, model: str, **kwargs: Any) -> Any:
                calls_2.append(model)
                if model == "gemini-3.8-flash":
                    raise RuntimeError("404 NOT_FOUND")
                return _Resp('{"events": [{"event_index": 1}]}')

            client_2 = mock.MagicMock()
            client_2.interactions.create.side_effect = fake_create_2

            with mock.patch("google.genai.Client", return_value=client_2), mock.patch(
                "src.clips_vlm_fallback.time.sleep", side_effect=sleeps_2.append
            ):
                txt2, actual_model2 = call_vlm_on_sheets(
                    [sheet_path],
                    "test prompt",
                    model_name="gemini-3.8-flash",
                    api_key="DUMMY_KEY",
                )

            self.assertEqual(actual_model2, "gemini-4-hydrogen")
            self.assertIn('"event_index": 1', txt2)
            self.assertEqual(calls_2, ["gemini-3.8-flash", "gemini-4-hydrogen"])
            self.assertEqual(sleeps_2, [])

            # 情境 3：非暫時性 401 錯誤直接拋出，不重試亦不切換
            calls_3: list[str] = []
            sleeps_3: list[float] = []

            def fake_create_3(*, model: str, **kwargs: Any) -> Any:
                calls_3.append(model)
                raise _CodeError("401 Unauthorized", code=401)

            client_3 = mock.MagicMock()
            client_3.interactions.create.side_effect = fake_create_3

            with mock.patch("google.genai.Client", return_value=client_3), mock.patch(
                "src.clips_vlm_fallback.time.sleep", side_effect=sleeps_3.append
            ):
                with self.assertRaises(_CodeError):
                    call_vlm_on_sheets(
                        [sheet_path],
                        "test prompt",
                        model_name="gemini-3.8-flash",
                        api_key="DUMMY_KEY",
                    )

            self.assertEqual(calls_3, ["gemini-3.8-flash"])
            self.assertEqual(sleeps_3, [])

            # 情境 4：所有候選模型皆 503/429 耗盡 -> 拋出 RuntimeError
            calls_4: list[str] = []
            sleeps_4: list[float] = []

            def fake_create_4(*, model: str, **kwargs: Any) -> Any:
                calls_4.append(model)
                raise RuntimeError("503 Service Unavailable")

            client_4 = mock.MagicMock()
            client_4.interactions.create.side_effect = fake_create_4

            with mock.patch("google.genai.Client", return_value=client_4), mock.patch(
                "src.clips_vlm_fallback.time.sleep", side_effect=sleeps_4.append
            ):
                with self.assertRaises(RuntimeError) as ctx:
                    call_vlm_on_sheets(
                        [sheet_path],
                        "test prompt",
                        model_name="gemini-3.8-flash",
                        api_key="DUMMY_KEY",
                    )

            self.assertIn("所有候選 VLM 模型皆呼叫失敗", str(ctx.exception))
            self.assertEqual(
                calls_4,
                [
                    "gemini-3.8-flash",
                    "gemini-3.8-flash",
                    "gemini-4-hydrogen",
                    "gemini-4-hydrogen",
                    "gemini-3.5-flash-lite",
                    "gemini-3.5-flash-lite",
                ],
            )
            self.assertEqual(sleeps_4, [2.0, 4.0, 8.0])

    def test_upgrade_v3_bypasses_legacy_v2_and_resumes_from_v3_cache(self) -> None:
        """upgrade_v3 應略過舊版 *_v2 快取強制重跑 v3，且第二次執行直接命中新寫入的 *_v3 快取支援斷點續跑。"""
        conn = sqlite3.connect(":memory:")
        conn.execute(
            "CREATE TABLE video_scorebug_segments (video_id TEXT, inning INTEGER, half_side TEXT, start_sec INTEGER, end_sec INTEGER, sample_count INTEGER, is_interpolated INTEGER)"
        )
        conn.execute("INSERT INTO video_scorebug_segments VALUES ('vid_upg', 1, 'TOP', 0, 120, 0, 1)")
        game = {
            "match_id": 906,
            "away_team": "A",
            "home_team": "B",
            "youtube_videos": [{"video_id": "vid_upg", "duration_sec": 120}],
            "half_innings": [
                {
                    "half_label": "1局上",
                    "inning": 1,
                    "half_side": "TOP",
                    "events": [
                        {"event_index": 2, "is_plate_appearance": True, "text": "安打"},
                    ],
                }
            ],
        }
        clips = [
            {
                "match_id": 906,
                "player_uid": "P1",
                "video_id": "vid_upg",
                "clip_type": "batting",
                "inning": 1,
                "half_side": "TOP",
                "half_label": "1局上",
                "event_index": 2,
                "start_sec": 10,
                "align_method": "bracket_interp",
                "confidence": "low",
            }
        ]

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            cache_dir = tmp / "vlm_cache"
            cache_dir.mkdir(parents=True, exist_ok=True)
            cache_file = cache_dir / "vid_upg.json"
            cache_file.write_text(
                json.dumps(
                    {
                        "video_id": "vid_upg",
                        "windows": {
                            "0_120_v2": {
                                "game_start_sec": 20,
                                "half_boundaries": {"1局上": {"start_sec": 20, "end_sec": 120}},
                                "events": [
                                    {
                                        "half_label": "1局上",
                                        "event_index": 2,
                                        "start_sec": 20,
                                        "end_sec": 40,
                                        "matched_by_vlm": True,
                                        "opencv_refined": False,
                                    }
                                ],
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )

            vid_path = tmp / "vid_upg.mp4"
            _create_synthetic_video(vid_path, duration_sec=20, fps=5)

            caller_calls = 0

            def fake_v3_caller(sheets, prompt, model, api_key):
                nonlocal caller_calls
                caller_calls += 1
                return (
                    json.dumps(
                        {
                            "game_start_sec": 50,
                            "half_boundaries": [{"half_label": "1局上", "start_sec": 50, "end_sec": 120}],
                            "events": [
                                {"half_label": "1局上", "event_index": 2, "start_sec": 50, "end_sec": 80}
                            ],
                        }
                    ),
                    DEFAULT_VLM_MODEL,
                )

            with mock.patch("src.clips_vlm_fallback._download_blind_section", return_value=vid_path):
                # 第 1 次：upgrade_v3 忽略 0_120_v2，呼叫 VLM 並寫入 0_120_v3
                stats_1 = refine_clips_with_vlm_fallback(
                    [game],
                    {906: clips},
                    conn,
                    vlm_mode="upgrade_v3",
                    use_opencv_refine=False,
                    cache_dir=cache_dir,
                    tmp_dir=tmp / "media",
                    vlm_caller=fake_v3_caller,
                )

                self.assertEqual(stats_1["vlm_calls"], 1)
                self.assertEqual(stats_1["cache_hits"], 0)
                self.assertEqual(caller_calls, 1)
                self.assertEqual(clips[0]["start_sec"], 48)
                self.assertEqual(clips[0]["align_method"], "vlm_fallback")

                saved_doc = json.loads(cache_file.read_text(encoding="utf-8"))
                self.assertIn(f"0_120_{PROMPT_VERSION}", saved_doc["windows"])
                self.assertIn("0_120_v2", saved_doc["windows"])

                # 第 2 次（模擬斷點續跑）：命中已寫入的 0_120_v3 快取，不再呼叫 VLM
                clips[0]["start_sec"] = 10
                clips[0]["align_method"] = "bracket_interp"
                clips[0]["confidence"] = "low"
                stats_2 = refine_clips_with_vlm_fallback(
                    [game],
                    {906: clips},
                    conn,
                    vlm_mode="upgrade_v3",
                    use_opencv_refine=False,
                    cache_dir=cache_dir,
                    tmp_dir=tmp / "media",
                    vlm_caller=fake_v3_caller,
                )
                self.assertEqual(stats_2["vlm_calls"], 0)
                self.assertEqual(stats_2["cache_hits"], 1)
                self.assertEqual(caller_calls, 1)
                self.assertEqual(clips[0]["start_sec"], 48)
                self.assertEqual(clips[0]["align_method"], "vlm_fallback")

    def test_low_quality_vlm_window_circuit_breaker(self) -> None:
        """驗證閘門 5b：VLM 低吻合率 (<0.35) 或極低覆蓋率 (<0.30) 時不得覆寫 medium/high，對 low 最高僅標 medium。"""
        clips = [
            {"video_id": "v_q", "inning": 1, "half_side": "TOP", "half_label": "1局上", "clip_type": "batting", "event_index": 2, "start_sec": 120, "align_method": "scorebug_anchor_interp", "confidence": "medium"},
            {"video_id": "v_q", "inning": 1, "half_side": "TOP", "half_label": "1局上", "clip_type": "batting", "event_index": 3, "start_sec": 180, "align_method": "scorebug_half_interp", "confidence": "low"},
        ]
        bad_vlm = {
            "coarse_grid_hit_rate": 0.25,
            "half_boundaries": {"1局上": {"start_sec": 40, "end_sec": 400}},
            "events": [
                {"half_label": "1局上", "event_index": 2, "start_sec": 60, "end_sec": 90, "matched_by_vlm": True},
                {"half_label": "1局上", "event_index": 3, "start_sec": 190, "end_sec": 220, "matched_by_vlm": True},
            ],
        }
        up = _apply_vlm_alignment_to_clips(clips, vid="v_q", vlm_result=bad_vlm, use_opencv_refine=False)
        self.assertEqual(up, 1)
        self.assertEqual(clips[0]["start_sec"], 120)
        self.assertEqual(clips[0]["align_method"], "scorebug_anchor_interp")
        self.assertEqual(clips[1]["align_method"], "vlm_fallback")
        self.assertEqual(clips[1]["confidence"], "medium")

    def test_align_only_applies_cached_window_and_skips_uncached_api_calls(self) -> None:
        """align_only=True 且 vlm_mode='blind_only' 時，應套用既有快取但跳過未快取盲區，不下載也不呼叫 VLM API。"""
        conn = sqlite3.connect(":memory:")
        conn.execute(
            "CREATE TABLE video_scorebug_segments (video_id TEXT, inning INTEGER, half_side TEXT, start_sec INTEGER, end_sec INTEGER, sample_count INTEGER, is_interpolated INTEGER)"
        )
        conn.execute("INSERT INTO video_scorebug_segments VALUES ('vid_cached', 1, 'TOP', 0, 120, 0, 1)")
        conn.execute("INSERT INTO video_scorebug_segments VALUES ('vid_uncached', 1, 'TOP', 0, 120, 0, 1)")

        games = [
            {
                "match_id": 910,
                "away_team": "A",
                "home_team": "B",
                "youtube_videos": [{"video_id": "vid_cached", "duration_sec": 120}],
                "half_innings": [
                    {
                        "half_label": "1局上",
                        "inning": 1,
                        "half_side": "TOP",
                        "events": [{"event_index": 2, "is_plate_appearance": True, "text": "安打"}],
                    }
                ],
            },
            {
                "match_id": 911,
                "away_team": "C",
                "home_team": "D",
                "youtube_videos": [{"video_id": "vid_uncached", "duration_sec": 120}],
                "half_innings": [
                    {
                        "half_label": "1局上",
                        "inning": 1,
                        "half_side": "TOP",
                        "events": [{"event_index": 2, "is_plate_appearance": True, "text": "三振"}],
                    }
                ],
            },
        ]
        clips_by_match = {
            910: [
                {
                    "match_id": 910,
                    "player_uid": "P1",
                    "video_id": "vid_cached",
                    "clip_type": "batting",
                    "inning": 1,
                    "half_side": "TOP",
                    "half_label": "1局上",
                    "event_index": 2,
                    "start_sec": 10,
                    "align_method": "bracket_interp",
                    "confidence": "low",
                }
            ],
            911: [
                {
                    "match_id": 911,
                    "player_uid": "P2",
                    "video_id": "vid_uncached",
                    "clip_type": "batting",
                    "inning": 1,
                    "half_side": "TOP",
                    "half_label": "1局上",
                    "event_index": 2,
                    "start_sec": 15,
                    "align_method": "bracket_interp",
                    "confidence": "low",
                }
            ],
        }

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            cache_dir = tmp / "vlm_cache"
            cache_dir.mkdir(parents=True, exist_ok=True)
            (cache_dir / "vid_cached.json").write_text(
                json.dumps(
                    {
                        "video_id": "vid_cached",
                        "windows": {
                            f"0_120_{PROMPT_VERSION}": {
                                "coarse_grid_hit_rate": 0.9,
                                "half_boundaries": {"1局上": {"start_sec": 45, "end_sec": 120}},
                                "events": [
                                    {
                                        "half_label": "1局上",
                                        "event_index": 2,
                                        "start_sec": 50,
                                        "end_sec": 75,
                                        "matched_by_vlm": True,
                                        "opencv_refined": False,
                                    }
                                ],
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )

            mock_caller = mock.MagicMock()
            with mock.patch("src.clips_vlm_fallback._download_blind_section") as mock_dl:
                stats = refine_clips_with_vlm_fallback(
                    games,
                    clips_by_match,
                    conn,
                    vlm_mode="blind_only",
                    use_opencv_refine=False,
                    align_only=True,
                    cache_dir=cache_dir,
                    tmp_dir=tmp / "media",
                    vlm_caller=mock_caller,
                )

            self.assertEqual(stats["cache_hits"], 1)
            self.assertEqual(stats["vlm_calls"], 0)
            self.assertEqual(mock_caller.call_count, 0)
            self.assertEqual(mock_dl.call_count, 0)
            self.assertEqual(clips_by_match[910][0]["start_sec"], 48)
            self.assertEqual(clips_by_match[910][0]["align_method"], "vlm_fallback")
            self.assertEqual(clips_by_match[911][0]["start_sec"], 15)
            self.assertEqual(clips_by_match[911][0]["align_method"], "bracket_interp")
            self.assertFalse((cache_dir / "vid_uncached.json").exists())


if __name__ == "__main__":
    unittest.main()
