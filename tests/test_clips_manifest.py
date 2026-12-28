"""Track M（Manifest 免三軌快速通道）離線單元與整合測試 (tests/test_clips_manifest.py)。"""

from __future__ import annotations

import asyncio
import builtins
import csv
import importlib
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src import audit_match_clips, clips_manifest, clips_pipeline, import_gemini_manifest
from src.db import init_db


def _make_sample_game(
    *,
    match_id: int = 157,
    match_date_iso: str = "2026-10-26",
    videos: list[dict[str, Any]] | None = None,
    half_innings: list[dict[str, Any]] | None = None,
    players: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "match_id": match_id,
        "team_id": 4019,
        "league_id": 468,
        "match_date_iso": match_date_iso,
        "away_team": "台中小海盜(黑)",
        "home_team": "台中仁美M",
        "away_score": 6,
        "home_score": 9,
        "youtube_videos": videos
        if videos is not None
        else [{"video_id": "XegkC7ILcrs", "sort_order": 0, "duration_sec": 5400}],
        "half_innings": half_innings or [],
        "players": players or {},
    }


def _init_minimal_clip_db(db_path: Path) -> None:
    init_db(db_path)
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute(
        "INSERT INTO leagues (league_id, league_title, year, season, tournament_type, age_group, division) "
        "VALUES (468, '臺中U12小聯盟', 2026, '秋季', '例行賽', 'U12', '小聯盟')"
    )
    conn.execute(
        "INSERT INTO teams (team_id, league_id, team_name, team_group, source_url) "
        "VALUES (4019, 468, '台中小海盜(黑)', '黑隊', 'https://example.com/t/4019')"
    )
    conn.execute(
        "INSERT INTO players (player_uid, masked_name, birth_ym) VALUES ('王〇明_2015-05', '王〇明', '2015-05')"
    )
    conn.execute(
        "INSERT INTO players (player_uid, masked_name, birth_ym) VALUES ('林〇華_2015-08', '林〇華', '2015-08')"
    )
    conn.execute(
        "INSERT INTO players (player_uid, masked_name, birth_ym) VALUES ('coach_pitch_888', '教練', NULL)"
    )
    conn.execute(
        "INSERT INTO matches (id, team_id, league_id, match_date_iso, away_team, home_team, away_score, home_score, boxscore_url, pbp_url) "
        "VALUES (97, 4019, 468, '2026-07-05', '台中小海盜(黑)', '光芒', 3, 2, 'https://example.com/b?id=97', 'https://example.com/p?id=97')"
    )
    conn.execute(
        "INSERT INTO matches (id, team_id, league_id, match_date_iso, away_team, home_team, away_score, home_score, boxscore_url, pbp_url) "
        "VALUES (157, 4019, 468, '2026-10-26', '台中小海盜(黑)', '仁美M', 6, 9, 'https://example.com/b?id=157', 'https://example.com/p?id=157')"
    )
    conn.execute(
        "INSERT INTO matches (id, team_id, league_id, match_date_iso, away_team, home_team, away_score, home_score, boxscore_url, pbp_url) "
        "VALUES (200, 4019, 468, '2026-12-01', '台中小海盜(黑)', '待補隊', 1, 0, 'https://example.com/b?id=200', 'https://example.com/p?id=200')"
    )
    conn.execute(
        "INSERT INTO youtube_videos (video_id, channel_id, channel_handle, title, url, duration_sec) "
        "VALUES ('VID_OLD9700', 'UC1', '@pirates', 'old97', 'https://www.youtube.com/watch?v=VID_OLD9700', 5000)"
    )
    conn.execute(
        "INSERT INTO youtube_videos (video_id, channel_id, channel_handle, title, url, duration_sec) "
        "VALUES ('XegkC7ILcrs', 'UC1', '@pirates', 'g157', 'https://www.youtube.com/watch?v=XegkC7ILcrs', 5000)"
    )
    conn.execute(
        "INSERT INTO youtube_videos (video_id, channel_id, channel_handle, title, url, duration_sec) "
        "VALUES ('VID_PEND200', 'UC1', '@pirates', 'pend200', 'https://www.youtube.com/watch?v=VID_PEND200', 5000)"
    )
    conn.execute(
        "INSERT INTO match_videos (match_id, video_id, label, sort_order) VALUES (97, 'VID_OLD9700', 'full', 0)"
    )
    conn.execute(
        "INSERT INTO match_videos (match_id, video_id, label, sort_order) VALUES (157, 'XegkC7ILcrs', 'full', 0)"
    )
    conn.execute(
        "INSERT INTO match_videos (match_id, video_id, label, sort_order) VALUES (200, 'VID_PEND200', 'full', 0)"
    )
    conn.commit()
    conn.close()


def test_sanitize_manifest_payload_whitelist_strips_sensitive_fields() -> None:
    """白名單去敏應剝除所有未遮罩聽寫／自由備註欄位且不修改原 dict。"""
    raw = {
        "schema_version": "2.0",
        "source": "https://www.youtube.com/watch?v=XegkC7ILcrs",
        "title": "不該保留",
        "audit_notes": "主播提到真實全名王大明",
        "unrecorded_halves": ["1上"],
        "clips": [
            {
                "pa_id": "PA_01",
                "pa_index": 1,
                "inning_half_guess": "1下",
                "official_batter": "王〇明",
                "batter_enter_sec": 120.0,
                "clip_start_sec": 145.0,
                "clip_end_sec": 155.0,
                "official_result_zh": "一壘安打",
                "asr_text": "王大明打出安打",
                "raw_transcript": "王大明",
                "batter_raw": "王大明",
                "audit_evidence": "王大明 00:02:25",
                "notes": "私人備註",
                "commentary": "評論",
            }
        ],
        "non_pa_event_anchors": {
            "1下": [
                {
                    "text": "盜壘遭到捕手阻殺",
                    "start_sec": 190.0,
                    "end_sec": 198.0,
                    "event_type": "caught_stealing",
                    "note": "王大明被阻殺",
                    "evidence": "口播證據",
                }
            ]
        },
    }
    clean = clips_manifest.sanitize_manifest_payload(raw, resolved_video_id="XegkC7ILcrs")
    assert set(clean.keys()) == {
        "schema_version",
        "source",
        "video_id",
        "unrecorded_halves",
        "clips",
        "non_pa_event_anchors",
    }
    assert clean["video_id"] == "XegkC7ILcrs"
    clip = clean["clips"][0]
    assert set(clip.keys()) == {
        "pa_id",
        "pa_index",
        "inning_half_guess",
        "official_batter",
        "batter_enter_sec",
        "clip_start_sec",
        "clip_end_sec",
        "result_short",
    }
    assert "王大明" not in json.dumps(clean, ensure_ascii=False)
    assert "asr_text" in raw["clips"][0]  # 原 dict 未被就地修改
    assert set(clean["non_pa_event_anchors"]["1下"][0].keys()) == {
        "text",
        "start_sec",
        "end_sec",
        "event_type",
    }


def test_batting_fielding_and_non_pa_anchor_alignment() -> None:
    """驗證含/無 batter_enter_sec 打擊、PA 附帶守備減 5s、非 PA 事件命中與 coach_pitch_888 排除。"""
    half_innings = [
        {
            "half_label": "1局上",
            "inning": 1,
            "half_side": "TOP",
            "events": [
                {"event_index": 1, "is_plate_appearance": True, "batter_name": "王〇明", "text": "王〇明 一壘安打"},
                {"event_index": 2, "is_plate_appearance": True, "batter_name": "林〇華", "text": "林〇華 三振"},
            ],
        },
        {
            "half_label": "1局下",
            "inning": 1,
            "half_side": "BOT",
            "events": [
                {"event_index": 1, "is_plate_appearance": True, "batter_name": "陳〇A", "text": "陳〇A 滾地出局", "involved_positions": ["游"]},
                {"event_index": 2, "is_plate_appearance": False, "is_runner_event": True, "text": "壘上跑者盜壘在本壘遭到捕手觸殺出局", "involved_positions": ["捕"]},
            ],
        },
    ]
    players = {
        "王〇明_2015-05": {
            "masked_name": "王〇明",
            "jersey_number": "1",
            "plate_appearances": [
                {"half_label": "1局上", "inning": 1, "half_side": "TOP", "event_index": 1, "result_short": "一壘安打", "event_text": "王〇明 一壘安打", "runner_notes": ["盜二壘"]},
            ],
            "pitching_stints": [],
            "fielding_plays": [
                {"half_label": "1局下", "inning": 1, "half_side": "BOT", "event_index": 1, "position": "游", "role": "守備處理", "event_text": "陳〇A 滾地出局"},
                {"half_label": "1局下", "inning": 1, "half_side": "BOT", "event_index": 2, "position": "捕", "role": "守備處理", "event_text": "盜壘觸殺"},
            ],
        },
        "林〇華_2015-08": {
            "masked_name": "林〇華",
            "jersey_number": "2",
            "plate_appearances": [
                {"half_label": "1局上", "inning": 1, "half_side": "TOP", "event_index": 2, "result_short": "三振", "event_text": "林〇華 三振", "runner_notes": []},
            ],
            "pitching_stints": [],
            "fielding_plays": [],
        },
        "coach_pitch_888": {
            "masked_name": "教練",
            "jersey_number": None,
            "plate_appearances": [],
            "pitching_stints": [{"half_label": "1局下", "inning": 1, "half_side": "BOT", "start_event_index": 1, "batters_faced_in_half": 1}],
            "fielding_plays": [],
        },
    }
    manifest = {
        "source": "https://www.youtube.com/watch?v=XegkC7ILcrs",
        "clips": [
            {"pa_id": "PA_01", "inning_half_guess": "1上", "official_batter": "王〇明", "batter_enter_sec": 100.0, "clip_start_sec": 130.0, "clip_end_sec": 140.0},
            {"pa_id": "PA_02", "inning_half_guess": "1上", "official_batter": "林〇華", "clip_start_sec": 180.0, "clip_end_sec": 188.0},
            {"pa_id": "PA_03", "inning_half_guess": "1下", "official_batter": "陳〇A", "clip_start_sec": 300.0, "clip_end_sec": 310.0},
        ],
        "non_pa_event_anchors": {
            "1下": [{"text": "盜壘在本壘遭到捕手觸殺出局", "start_sec": 360.0, "end_sec": 368.0}],
        },
    }
    game = _make_sample_game(half_innings=half_innings, players=players)
    clips, skipped = clips_manifest.align_game_from_manifests(game, {"XegkC7ILcrs": (Path("m.json"), manifest)})
    assert skipped == set()
    assert not any(c["player_uid"] == "coach_pitch_888" for c in clips)

    by_key = {(c["clip_type"], c["half_label"], c["event_index"]): c for c in clips}
    b1 = by_key[("batting", "1局上", 1)]
    assert b1["start_sec"] == 100
    assert b1["align_method"] == "gemini_manifest"
    assert "盜二壘" in b1["event_detail"]

    b2 = by_key[("batting", "1局上", 2)]
    assert b2["start_sec"] == 175  # 180 - 5

    f1 = by_key[("fielding", "1局下", 1)]
    assert f1["start_sec"] == 295  # 300 - 5
    assert f1["align_method"] == "gemini_manifest"

    f2 = by_key[("fielding", "1局下", 2)]
    assert f2["start_sec"] == 355  # 360 - 5
    assert f2["align_method"] == "gemini_manifest"


def test_physical_gap_interpolation_and_cross_half_clamping() -> None:
    """漏切 PA 與外側外推應夾擠於物理空窗與相鄰半局邊界，不產生倒置。"""
    half_innings = [
        {
            "half_label": "1局上",
            "inning": 1,
            "half_side": "TOP",
            "events": [
                {"event_index": 1, "is_plate_appearance": True, "batter_name": "A0", "text": "A0 安打"},
                {"event_index": 2, "is_plate_appearance": True, "batter_name": "A1", "text": "A1 安打"},
                {"event_index": 3, "is_plate_appearance": True, "batter_name": "A2", "text": "A2 安打"},
                {"event_index": 4, "is_plate_appearance": True, "batter_name": "A", "text": "A 安打"},
            ],
        },
        {
            "half_label": "2局上",
            "inning": 2,
            "half_side": "TOP",
            "events": [
                {"event_index": 1, "is_plate_appearance": True, "batter_name": "X", "text": "X 安打"},
                {"event_index": 2, "is_plate_appearance": True, "batter_name": "B", "text": "B 安打"},
                {"event_index": 3, "is_plate_appearance": True, "batter_name": "C", "text": "C 漏切"},
                {"event_index": 4, "is_plate_appearance": True, "batter_name": "D", "text": "D 安打"},
            ],
        },
    ]
    players = {
        "p1": {
            "masked_name": "P",
            "plate_appearances": [
                {"half_label": "1局上", "inning": 1, "half_side": "TOP", "event_index": 1, "result_short": "1B", "event_text": "A0", "runner_notes": []},
                {"half_label": "1局上", "inning": 1, "half_side": "TOP", "event_index": 2, "result_short": "1B", "event_text": "A1", "runner_notes": []},
                {"half_label": "1局上", "inning": 1, "half_side": "TOP", "event_index": 3, "result_short": "1B", "event_text": "A2", "runner_notes": []},
                {"half_label": "1局上", "inning": 1, "half_side": "TOP", "event_index": 4, "result_short": "1B", "event_text": "A", "runner_notes": []},
                {"half_label": "2局上", "inning": 2, "half_side": "TOP", "event_index": 1, "result_short": "1B", "event_text": "X", "runner_notes": []},
                {"half_label": "2局上", "inning": 2, "half_side": "TOP", "event_index": 2, "result_short": "1B", "event_text": "B", "runner_notes": []},
                {"half_label": "2局上", "inning": 2, "half_side": "TOP", "event_index": 3, "result_short": "1B", "event_text": "C", "runner_notes": []},
                {"half_label": "2局上", "inning": 2, "half_side": "TOP", "event_index": 4, "result_short": "1B", "event_text": "D", "runner_notes": []},
            ],
            "pitching_stints": [],
            "fielding_plays": [],
        }
    }
    manifest = {
        "source": "https://www.youtube.com/watch?v=XegkC7ILcrs",
        "clips": [
            {"inning_half_guess": "1上", "official_batter": "A0", "batter_enter_sec": 10, "clip_start_sec": 20, "clip_end_sec": 30},
            {"inning_half_guess": "1上", "official_batter": "A1", "batter_enter_sec": 40, "clip_start_sec": 50, "clip_end_sec": 60},
            {"inning_half_guess": "1上", "official_batter": "A2", "batter_enter_sec": 70, "clip_start_sec": 80, "clip_end_sec": 90},
            {"inning_half_guess": "1上", "official_batter": "A", "batter_enter_sec": 100, "clip_start_sec": 110, "clip_end_sec": 120},
            {"inning_half_guess": "2上", "official_batter": "B", "batter_enter_sec": 135, "clip_start_sec": 145, "clip_end_sec": 155},
            {"inning_half_guess": "2上", "official_batter": "D", "batter_enter_sec": 215, "clip_start_sec": 225, "clip_end_sec": 235},
        ],
    }
    game = _make_sample_game(half_innings=half_innings, players=players)
    clips, _ = clips_manifest.align_game_from_manifests(game, {"XegkC7ILcrs": (Path("m.json"), manifest)})
    by_ev = {(c["half_label"], c["event_index"]): c for c in clips}

    # X 外推 135-25=110，須被 1局上結束 120 + 10 = 130 夾住
    cx = by_ev[("2局上", 1)]
    assert cx["align_method"] == "gemini_manifest_interp"
    assert cx["confidence"] == "medium"
    assert cx["start_sec"] >= 130
    assert cx["start_sec"] < 135

    # C 內插夾於物理空窗 [155, 215] 中點 185
    cc = by_ev[("2局上", 3)]
    assert cc["align_method"] == "gemini_manifest_interp"
    assert cc["confidence"] == "medium"
    assert cc["start_sec"] == 185


def test_pitching_opener_continuation_reliever_and_missing_enter_downgrade() -> None:
    """驗證開局 st_idx=2、缺 batter_enter_sec 降標、跨局續投 >= st_idx、先發/登板標籤與中繼三分支。"""
    half_innings = [
        {
            "half_label": "1局下",
            "inning": 1,
            "half_side": "BOT",
            "events": [
                {"event_index": 1, "is_plate_appearance": False, "is_sub_event": True, "text": "守備異動"},
                {"event_index": 2, "is_plate_appearance": True, "batter_name": "對1", "text": "對1 出局"},
                {"event_index": 3, "is_plate_appearance": False, "is_pitching_change": True, "text": "換投"},
                {"event_index": 4, "is_plate_appearance": True, "batter_name": "對2", "text": "對2 安打"},
                {"event_index": 5, "is_plate_appearance": False, "is_pitching_change": True, "text": "換投"},
                {"event_index": 6, "is_plate_appearance": True, "batter_name": "對3", "text": "對3 三振"},
                {"event_index": 7, "is_plate_appearance": False, "is_pitching_change": True, "text": "換投"},
            ],
        },
        {
            "half_label": "2局下",
            "inning": 2,
            "half_side": "BOT",
            "events": [
                {"event_index": 1, "is_plate_appearance": True, "batter_name": "對4", "text": "對4 出局"},
            ],
        },
    ]
    players = {
        "starter": {
            "masked_name": "先發甲",
            "plate_appearances": [],
            "pitching_stints": [
                {"half_label": "1局下", "inning": 1, "half_side": "BOT", "start_event_index": 2, "batters_faced_in_half": 1},
            ],
            "fielding_plays": [],
        },
        "reliever_with_enter": {
            "masked_name": "中繼乙",
            "plate_appearances": [],
            "pitching_stints": [
                {"half_label": "1局下", "inning": 1, "half_side": "BOT", "start_event_index": 3, "batters_faced_in_half": 1},
                {"half_label": "2局下", "inning": 2, "half_side": "BOT", "start_event_index": 1, "batters_faced_in_half": 1},
            ],
            "fielding_plays": [],
        },
        "reliever_no_enter": {
            "masked_name": "中繼丙",
            "plate_appearances": [],
            "pitching_stints": [
                {"half_label": "1局下", "inning": 1, "half_side": "BOT", "start_event_index": 5, "batters_faced_in_half": 1},
            ],
            "fielding_plays": [],
        },
        "reliever_tail": {
            "masked_name": "收尾丁",
            "plate_appearances": [],
            "pitching_stints": [
                {"half_label": "1局下", "inning": 1, "half_side": "BOT", "start_event_index": 7, "batters_faced_in_half": 0},
            ],
            "fielding_plays": [],
        },
    }
    manifest = {
        "source": "https://www.youtube.com/watch?v=XegkC7ILcrs",
        "clips": [
            # 開局首棒故意缺 batter_enter_sec -> 必須降標 gemini_manifest_interp / medium
            {"inning_half_guess": "1下", "official_batter": "對1", "clip_start_sec": 200.0, "clip_end_sec": 210.0},
            {"inning_half_guess": "1下", "official_batter": "對2", "batter_enter_sec": 230.0, "clip_start_sec": 250.0, "clip_end_sec": 260.0},
            {"inning_half_guess": "1下", "official_batter": "對3", "clip_start_sec": 300.0, "clip_end_sec": 310.0},
            {"inning_half_guess": "2下", "official_batter": "對4", "batter_enter_sec": 420.0, "clip_start_sec": 440.0, "clip_end_sec": 450.0},
        ],
    }
    game = _make_sample_game(half_innings=half_innings, players=players)
    clips, _ = clips_manifest.align_game_from_manifests(game, {"XegkC7ILcrs": (Path("m.json"), manifest)})
    by_p = {(c["player_uid"], c["half_label"]): c for c in clips}

    st = by_p[("starter", "1局下")]
    assert st["label_short"].startswith("先發・")
    assert st["start_sec"] == 190  # 200 - 10 fallback
    assert st["align_method"] == "gemini_manifest_interp"
    assert st["confidence"] == "medium"

    r1 = by_p[("reliever_with_enter", "1局下")]
    assert r1["label_short"].startswith("登板・")
    assert r1["start_sec"] == 225  # max(210, 230 - 5)
    assert r1["align_method"] == "gemini_manifest"
    assert r1["confidence"] == "high"

    # 跨局續投（idx_p == 2 且無換投列，start_event_index=1 == 首名對手打者 event_index）
    r1_c = by_p[("reliever_with_enter", "2局下")]
    assert r1_c["label_short"].startswith("登板・")
    assert r1_c["start_sec"] == 415  # 420 - 5
    assert r1_c["align_method"] == "gemini_manifest"
    assert r1_c["confidence"] == "high"

    # 中繼無 next batter_enter_sec -> 夾擠於 [prev_end+5, next_clip_start-5] = [265, 295]
    r2 = by_p[("reliever_no_enter", "1局下")]
    assert r2["start_sec"] == 265
    assert r2["align_method"] == "gemini_manifest_interp"
    assert r2["confidence"] == "medium"

    # 僅有 prev_pa -> min(half_end, prev_end + 15) = min(450, 325) = 325
    r3 = by_p[("reliever_tail", "1局下")]
    assert r3["start_sec"] == 310  # half_end of 1局下 is 310
    assert r3["align_method"] == "gemini_manifest_interp"
    assert r3["confidence"] == "medium"


def test_cross_video_half_stitching_and_overlap_dedup() -> None:
    """Part 1 / Part 2 斷在半局中間應無縫拼合並保留各自 video_id，重疊打席僅配對一次。"""
    half_innings = [
        {
            "half_label": "1局上",
            "inning": 1,
            "half_side": "TOP",
            "events": [
                {"event_index": 1, "is_plate_appearance": True, "batter_name": "A", "text": "A"},
                {"event_index": 2, "is_plate_appearance": True, "batter_name": "B", "text": "B"},
                {"event_index": 3, "is_plate_appearance": True, "batter_name": "C", "text": "C"},
            ],
        }
    ]
    players = {
        "p": {
            "masked_name": "P",
            "plate_appearances": [
                {"half_label": "1局上", "inning": 1, "half_side": "TOP", "event_index": 1, "result_short": "1B", "event_text": "A", "runner_notes": []},
                {"half_label": "1局上", "inning": 1, "half_side": "TOP", "event_index": 2, "result_short": "1B", "event_text": "B", "runner_notes": []},
                {"half_label": "1局上", "inning": 1, "half_side": "TOP", "event_index": 3, "result_short": "1B", "event_text": "C", "runner_notes": []},
            ],
            "pitching_stints": [],
            "fielding_plays": [],
        }
    }
    m1 = {
        "source": "https://www.youtube.com/watch?v=VID_PART001",
        "clips": [
            {"inning_half_guess": "1上", "official_batter": "A", "batter_enter_sec": 100, "clip_start_sec": 110},
            {"inning_half_guess": "1上", "official_batter": "B", "clip_start_sec": 200},  # 無 batter_enter_sec
        ],
    }
    m2 = {
        "source": "https://www.youtube.com/watch?v=VID_PART002",
        "clips": [
            {"inning_half_guess": "1上", "official_batter": "B", "batter_enter_sec": 15, "clip_start_sec": 25},  # 重疊且有 enter
            {"inning_half_guess": "1上", "official_batter": "C", "batter_enter_sec": 60, "clip_start_sec": 70},
        ],
    }
    game = _make_sample_game(
        videos=[
            {"video_id": "VID_PART001", "sort_order": 0, "duration_sec": 300},
            {"video_id": "VID_PART002", "sort_order": 1, "duration_sec": 300},
        ],
        half_innings=half_innings,
        players=players,
    )
    clips, _ = clips_manifest.align_game_from_manifests(
        game,
        {
            "VID_PART001": (Path("m1.json"), m1),
            "VID_PART002": (Path("m2.json"), m2),
        },
    )
    by_ev = {c["event_index"]: c for c in clips}
    assert by_ev[1]["video_id"] == "VID_PART001"
    assert by_ev[1]["start_sec"] == 100
    assert by_ev[2]["video_id"] == "VID_PART002"  # 優先保留含 batter_enter_sec 者
    assert by_ev[2]["start_sec"] == 15
    assert by_ev[3]["video_id"] == "VID_PART002"
    assert by_ev[3]["start_sec"] == 60


def test_pre_broadcast_exemption_and_low_match_ratio_rejection() -> None:
    """晚開播首命中 <= 120s 豁免標 pre_broadcast；單半局 1/8 低配對率退件。"""
    hi_late = [
        {"half_label": "1局上", "inning": 1, "half_side": "TOP", "events": [{"event_index": 1, "is_plate_appearance": True, "batter_name": "A", "text": "A"}]},
        {"half_label": "1局下", "inning": 1, "half_side": "BOT", "events": [{"event_index": 1, "is_plate_appearance": True, "batter_name": "B", "text": "B"}]},
    ]
    game_late = _make_sample_game(
        half_innings=hi_late,
        players={
            "p": {
                "masked_name": "P",
                "plate_appearances": [{"half_label": "1局上", "inning": 1, "half_side": "TOP", "event_index": 1, "result_short": "1B", "event_text": "A", "runner_notes": []}],
                "pitching_stints": [],
                "fielding_plays": [],
            }
        },
    )
    mf_late = {"source": "XegkC7ILcrs", "clips": [{"inning_half_guess": "1下", "official_batter": "B", "clip_start_sec": 90.0}]}
    ok, _, details = clips_manifest.check_game_manifest_eligibility(game_late, {"XegkC7ILcrs": (Path("m.json"), mf_late)})
    assert ok is True
    assert (1, "TOP") in details["pre_broadcast_halves"]
    clips, _ = clips_manifest.align_game_from_manifests(game_late, {"XegkC7ILcrs": (Path("m.json"), mf_late)})
    assert clips[0]["align_method"] == "pre_broadcast"
    assert clips[0]["start_sec"] == 0

    # 低配對率 1/8 退件
    hi_low = [
        {
            "half_label": "1局上",
            "inning": 1,
            "half_side": "TOP",
            "events": [{"event_index": i, "is_plate_appearance": True, "batter_name": f"人{i}", "text": f"人{i}"} for i in range(1, 9)],
        }
    ]
    game_low = _make_sample_game(half_innings=hi_low)
    mf_low = {"source": "XegkC7ILcrs", "clips": [{"inning_half_guess": "1上", "official_batter": "人1", "clip_start_sec": 100.0}]}
    ok_low, reason, _ = clips_manifest.check_game_manifest_eligibility(game_low, {"XegkC7ILcrs": (Path("m.json"), mf_low)})
    assert ok_low is False
    assert "配對率不足" in reason


def test_only_vs_auto_partial_half_and_skipped_halves_preservation(tmp_path: Path) -> None:
    """驗證 only 允許局部半局、auto 退回三軌，且 skipped_halves 既有 DB 片段不被 stale_ids 誤刪。"""
    db_path = tmp_path / "pirates.db"
    _init_minimal_clip_db(db_path)

    half_innings = [
        {"half_label": "1局上", "inning": 1, "half_side": "TOP", "events": [{"event_index": 1, "is_plate_appearance": True, "batter_name": "王〇明", "text": "王〇明"}]},
        {"half_label": "2局上", "inning": 2, "half_side": "TOP", "events": [{"event_index": 1, "is_plate_appearance": True, "batter_name": "林〇華", "text": "林〇華"}]},
    ]
    players = {
        "王〇明_2015-05": {
            "masked_name": "王〇明",
            "plate_appearances": [{"half_label": "1局上", "inning": 1, "half_side": "TOP", "event_index": 1, "result_short": "1B", "event_text": "王〇明", "runner_notes": []}],
            "pitching_stints": [],
            "fielding_plays": [],
        },
        "林〇華_2015-08": {
            "masked_name": "林〇華",
            "plate_appearances": [{"half_label": "2局上", "inning": 2, "half_side": "TOP", "event_index": 1, "result_short": "1B", "event_text": "林〇華", "runner_notes": []}],
            "pitching_stints": [],
            "fielding_plays": [],
        },
    }
    game = _make_sample_game(half_innings=half_innings, players=players)
    mf_partial = {"source": "XegkC7ILcrs", "clips": [{"inning_half_guess": "1上", "official_batter": "王〇明", "batter_enter_sec": 100, "clip_start_sec": 110}]}

    ok_auto, _, _ = clips_manifest.check_game_manifest_eligibility(game, {"XegkC7ILcrs": (Path("m.json"), mf_partial)}, allow_partial_halves=False)
    assert ok_auto is False

    ok_only, _, details = clips_manifest.check_game_manifest_eligibility(game, {"XegkC7ILcrs": (Path("m.json"), mf_partial)}, allow_partial_halves=True)
    assert ok_only is True
    assert details["skipped_halves"] == {(2, "TOP")}

    clips, skipped = clips_manifest.align_game_from_manifests(game, {"XegkC7ILcrs": (Path("m.json"), mf_partial)}, allow_partial_halves=True)
    assert skipped == {(2, "TOP")}

    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys = ON;")
    # 預先寫入：2局上（先前 auto 補齊之三軌片段）＋ 1局上（舊自動殘留 manual_override）＋ 1局上（不存在的舊 stale）
    conn.execute(
        "INSERT INTO player_video_clips (match_id, player_uid, video_id, clip_type, inning, half_side, event_index, label_short, event_detail, start_sec, align_method, confidence) "
        "VALUES (157, '林〇華_2015-08', 'XegkC7ILcrs', 'batting', 2, 'TOP', 1, '1B', '2上三軌補齊', 500, 'dual_track', 'high')"
    )
    conn.execute(
        "INSERT INTO player_video_clips (match_id, player_uid, video_id, clip_type, inning, half_side, event_index, label_short, event_detail, start_sec, align_method, confidence) "
        "VALUES (157, '王〇明_2015-05', 'XegkC7ILcrs', 'batting', 1, 'TOP', 1, '1B', '舊自動覆寫', 99, 'manual_override', 'high')"
    )
    conn.commit()

    clips_pipeline.store_player_clips_to_db(
        conn,
        {157: clips},
        preserved_halves_by_match={157: skipped},
        manifest_match_ids={157},
    )

    rows = conn.execute(
        "SELECT player_uid, inning, half_side, start_sec, align_method FROM player_video_clips WHERE match_id=157 ORDER BY inning"
    ).fetchall()
    conn.close()
    assert rows == [
        ("王〇明_2015-05", 1, "TOP", 100, "gemini_manifest"),  # 舊自動殘留 manual_override 無縫升級
        ("林〇華_2015-08", 2, "TOP", 500, "dual_track"),  # skipped_halves 完整保留未誤刪
    ]


def test_same_name_disambiguation_uses_timing_ratio() -> None:
    """同半局兩位同名選手漏切 1 位時，應依相鄰錨點時序比例選擇較合理之配對。"""
    db_pas = [
        {"batter_name": "首棒"},
        {"batter_name": "蔡〇宇"},
        {"batter_name": "蔡〇宇"},
        {"batter_name": "末棒"},
    ]
    m_clips = [
        {"official_batter": "首棒", "clip_start_sec": 100.0},
        {"official_batter": "蔡〇宇", "clip_start_sec": 290.0},  # 靠近末棒(300)，應配到第 3 棒(idx=2)
        {"official_batter": "末棒", "clip_start_sec": 300.0},
    ]
    pairs = clips_manifest.align_pa_sequence_with_batters(m_clips, db_pas)
    assert pairs == [(0, 0), (1, 2), (2, 3)]


def test_override_isolation_and_monotonicity_protection(tmp_path: Path) -> None:
    """Track M 場次略過 [gemini_manifest] 舊自動列但保留純人工列；單調性淨化與傳播不降級 gemini_manifest。"""
    ov_csv = tmp_path / "overrides.csv"
    with open(ov_csv, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["match_id", "player_uid", "clip_type", "inning", "half_side", "event_index", "video_id", "start_sec", "note"])
        w.writerow([157, "王〇明_2015-05", "batting", 1, "TOP", 1, "XegkC7ILcrs", 999, "[gemini_manifest] PA_01 too_late"])
        w.writerow([157, "林〇華_2015-08", "batting", 1, "TOP", 2, "XegkC7ILcrs", 222, "純人工確認起點"])

    clips_by_match = {
        157: [
            {"match_id": 157, "player_uid": "王〇明_2015-05", "video_id": "XegkC7ILcrs", "clip_type": "batting", "inning": 1, "half_side": "TOP", "half_label": "1局上", "event_index": 1, "start_sec": 100, "half_start_sec": 90, "half_end_sec": 300, "align_method": "gemini_manifest", "confidence": "high"},
            {"match_id": 157, "player_uid": "林〇華_2015-08", "video_id": "XegkC7ILcrs", "clip_type": "batting", "inning": 1, "half_side": "TOP", "half_label": "1局上", "event_index": 2, "start_sec": 150, "half_start_sec": 90, "half_end_sec": 300, "align_method": "scorebug_anchor_interp", "confidence": "low"},
            {"match_id": 157, "player_uid": "p3", "video_id": "XegkC7ILcrs", "clip_type": "batting", "inning": 1, "half_side": "TOP", "half_label": "1局上", "event_index": 3, "start_sec": 260, "half_start_sec": 90, "half_end_sec": 300, "align_method": "gemini_manifest", "confidence": "high"},
        ]
    }
    applied = clips_pipeline.apply_manual_overrides(clips_by_match, csv_path=ov_csv, skip_gemini_auto_match_ids={157})
    assert applied == 1
    assert clips_by_match[157][0]["start_sec"] == 100
    assert clips_by_match[157][0]["align_method"] == "gemini_manifest"
    assert clips_by_match[157][1]["start_sec"] == 222
    assert clips_by_match[157][1]["align_method"] == "manual_override"

    # Stage 3b 不得修改 gemini_manifest（即使相鄰間隔 < 8s）
    close_clips = [
        {"match_id": 157, "player_uid": "a", "video_id": "XegkC7ILcrs", "clip_type": "batting", "inning": 1, "half_side": "TOP", "half_label": "1局上", "event_index": 1, "start_sec": 100, "half_start_sec": 90, "half_end_sec": 200, "align_method": "gemini_manifest", "confidence": "high"},
        {"match_id": 157, "player_uid": "b", "video_id": "XegkC7ILcrs", "clip_type": "batting", "inning": 1, "half_side": "TOP", "half_label": "1局上", "event_index": 2, "start_sec": 104, "half_start_sec": 90, "half_end_sec": 200, "align_method": "gemini_manifest", "confidence": "high"},
    ]
    clips_pipeline._sanitize_match_clips_monotonicity(close_clips)
    assert close_clips[1]["start_sec"] == 104
    assert close_clips[1]["align_method"] == "gemini_manifest"


def test_audit_rule_exemptions_for_gemini_manifest() -> None:
    """審核規則對 gemini_manifest 豁免開局投球與首棒短打席 < 10s 假黃燈，並降級換投／換局間隔。"""
    match_info = {"id": 157, "team_id": 4019, "team_name": "台中小海盜(黑)", "away_team": "台中小海盜(黑)", "home_team": "仁美M"}
    ordered_events = [
        {"inning": 1, "half_side": "TOP", "event_index": 1, "event_type": "pa", "event_text": "1上末棒"},
        {"inning": 1, "half_side": "BOT", "event_index": 1, "event_type": "pa", "event_text": "首棒滾地"},
        {"inning": 1, "half_side": "BOT", "event_index": 2, "event_type": "pitch_change", "event_text": "換投"},
    ]
    db_clips = [
        {"id": 1, "player_uid": "p1", "clip_type": "batting", "inning": 1, "half_side": "TOP", "event_index": 1, "video_id": "V", "start_sec": 100, "align_method": "gemini_manifest", "confidence": "high", "label_short": "出局", "event_detail": "1上末棒"},
        {"id": 2, "player_uid": "p1", "clip_type": "pitching", "inning": 1, "half_side": "BOT", "event_index": 1, "video_id": "V", "start_sec": 135, "align_method": "gemini_manifest", "confidence": "high", "label_short": "先發", "event_detail": "先發"},
        {"id": 3, "player_uid": "p2", "clip_type": "fielding", "inning": 1, "half_side": "BOT", "event_index": 1, "video_id": "V", "start_sec": 140, "align_method": "gemini_manifest", "confidence": "high", "label_short": "[游] 守備", "event_detail": "首棒滾地"},
        {"id": 4, "player_uid": "p3", "clip_type": "pitching", "inning": 1, "half_side": "BOT", "event_index": 2, "video_id": "V", "start_sec": 150, "align_method": "gemini_manifest", "confidence": "high", "label_short": "登板", "event_detail": "換投"},
    ]
    # 模擬不同 event_index 之開局投球(135s) 與首棒守備(140s) 僅差 5s
    ordered_events_close = [
        {"inning": 1, "half_side": "TOP", "event_index": 1, "event_type": "pa", "event_text": "1上末棒"},
        {"inning": 1, "half_side": "BOT", "event_index": 1, "event_type": "sub", "event_text": "先發"},
        {"inning": 1, "half_side": "BOT", "event_index": 2, "event_type": "pa", "event_text": "首棒滾地"},
        {"inning": 1, "half_side": "BOT", "event_index": 3, "event_type": "pitch_change", "event_text": "換投"},
    ]
    db_clips_close = [
        {**db_clips[0]},
        {**db_clips[1], "event_index": 1, "start_sec": 135},
        {**db_clips[2], "event_index": 2, "start_sec": 140},
        {**db_clips[3], "event_index": 3, "start_sec": 150},
    ]
    report = audit_match_clips.audit_match_timeline(
        match_info=match_info,
        events=ordered_events_close,
        clips=db_clips_close,
    )
    findings = report.findings
    stacked = [f for f in findings if f.rule_id == "DUPLICATE_OR_STACKED_TIMESTAMP"]
    assert stacked == []
    half_sw = [f for f in findings if f.rule_id == "HALF_SWITCH_TOO_SHORT"]
    assert all(f.severity == "info" for f in half_sw)
    rel_sw = [f for f in findings if f.rule_id == "RELIEVER_ENTRY_TOO_CLOSE"]
    assert all(f.severity == "info" for f in rel_sw)


def test_pipeline_only_mode_history_no_since_cutoff_orphan_warn_pending_and_zero_tracks(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """驗證 only 模式預設不截斷 2026-07-05 歷史場次、孤兒告警、[PENDING_MANIFEST] 與零三軌呼叫。"""
    db_path = tmp_path / "pirates.db"
    _init_minimal_clip_db(db_path)
    mf_dir = tmp_path / "manifests"
    mf_dir.mkdir()
    (mf_dir / "VID_OLD9700.json").write_text(
        json.dumps({"source": "https://www.youtube.com/watch?v=VID_OLD9700", "clips": [{"inning_half_guess": "1上", "official_batter": "王〇明", "batter_enter_sec": 50, "clip_start_sec": 60}]}),
        encoding="utf-8",
    )
    (mf_dir / "VID_ORPHAN1.json").write_text(
        json.dumps({"source": "https://www.youtube.com/watch?v=VID_ORPHAN1", "clips": []}),
        encoding="utf-8",
    )
    old_game = _make_sample_game(
        match_id=97,
        match_date_iso="2026-07-05",
        videos=[{"video_id": "VID_OLD9700", "sort_order": 0, "duration_sec": 5000}],
        half_innings=[{"half_label": "1局上", "inning": 1, "half_side": "TOP", "events": [{"event_index": 1, "is_plate_appearance": True, "batter_name": "王〇明", "text": "王〇明"}]}],
        players={"王〇明_2015-05": {"masked_name": "王〇明", "plate_appearances": [{"half_label": "1局上", "inning": 1, "half_side": "TOP", "event_index": 1, "result_short": "1B", "event_text": "王〇明", "runner_notes": []}], "pitching_stints": [], "fielding_plays": []}},
    )

    with (
        mock.patch.object(clips_pipeline, "fetch_and_parse_matches", return_value=[old_game]) as m_fetch,
        mock.patch.object(clips_pipeline, "ensure_scorebug_scans", new=mock.AsyncMock()) as m_sb,
        mock.patch.object(clips_pipeline, "refine_clips_with_asr") as m_asr,
        mock.patch.object(clips_pipeline, "refine_clips_with_vlm_fallback") as m_vlm,
    ):
        asyncio.run(
            clips_pipeline.run_clips_pipeline(
                manifest_mode="only",
                manifest_dir=mf_dir,
                parse_only=True,
                db_path=db_path,
                json_output=tmp_path / "player-clips.json",
            )
        )

    assert m_fetch.call_args.kwargs["since_date"] is None
    assert m_fetch.call_args.kwargs["match_ids"] == [97]
    m_sb.assert_not_called()
    m_asr.assert_not_called()
    m_vlm.assert_not_called()

    out = capsys.readouterr().out
    assert "VID_ORPHAN1" in out
    assert "[PENDING_MANIFEST]" in out
    assert "match_id=200" in out


def test_pipeline_only_mode_empty_cache_zero_fetch_calls(tmp_path: Path) -> None:
    """manifest_mode=only 且快取為空時應 0 次呼叫 fetch_and_parse_matches。"""
    db_path = tmp_path / "pirates.db"
    _init_minimal_clip_db(db_path)
    empty_dir = tmp_path / "empty_mf"
    empty_dir.mkdir()
    with mock.patch.object(clips_pipeline, "fetch_and_parse_matches") as m_fetch:
        asyncio.run(
            clips_pipeline.run_clips_pipeline(
                manifest_mode="only",
                manifest_dir=empty_dir,
                db_path=db_path,
                json_output=tmp_path / "out.json",
            )
        )
    m_fetch.assert_not_called()


def test_import_gemini_manifest_skips_native_track_m(tmp_path: Path) -> None:
    """import_gemini_manifest 遇已有原生 gemini_manifest 之場次應自動略過防止洗回 manual_override。"""
    db_path = tmp_path / "pirates.db"
    _init_minimal_clip_db(db_path)
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute(
        "INSERT INTO player_video_clips (match_id, player_uid, video_id, clip_type, inning, half_side, event_index, label_short, event_detail, start_sec, align_method, confidence) "
        "VALUES (157, '王〇明_2015-05', 'XegkC7ILcrs', 'batting', 1, 'TOP', 1, '1B', '王〇明', 100, 'gemini_manifest', 'high')"
    )
    conn.commit()
    conn.row_factory = sqlite3.Row
    mf_path = tmp_path / "XegkC7ILcrs.json"
    mf_path.write_text(
        json.dumps({"source": "https://www.youtube.com/watch?v=XegkC7ILcrs", "clips": [{"inning_half_guess": "1上", "official_batter": "王〇明", "clip_start_sec": 110}]}),
        encoding="utf-8",
    )
    summaries = import_gemini_manifest.evaluate_manifest_file(conn, mf_path)
    conn.close()
    assert len(summaries) == 1
    assert summaries[0].updates == []
    assert any("SKIP_NATIVE_TRACK_M" in w for w in summaries[0].warnings)


def test_lightweight_import_without_heavy_deps(monkeypatch: pytest.MonkeyPatch) -> None:
    """模擬無 cv2 / numpy / faster_whisper 環境，確認 clips_manifest 與 clips_pipeline 皆可正常匯入。"""
    real_import = builtins.__import__
    blocked = {"cv2", "numpy", "faster_whisper", "pypinyin", "src.clips_asr", "src.clips_scorebug", "src.clips_vlm_fallback"}

    def fake_import(name: str, *args: Any, **kwargs: Any) -> Any:
        if name in blocked or any(name.startswith(b + ".") for b in blocked):
            raise ImportError(f"blocked heavy dep: {name}")
        return real_import(name, *args, **kwargs)

    saved_mods = {k: sys.modules.pop(k, None) for k in ("src.clips_pipeline", "src.clips_manifest")}
    try:
        monkeypatch.setattr(builtins, "__import__", fake_import)
        cm = importlib.import_module("src.clips_manifest")
        cp = importlib.import_module("src.clips_pipeline")
        assert cm.DEFAULT_MANIFEST_MODE == "only"
        assert cp.DEFAULT_MANIFEST_MODE == "only"
        assert "gemini_manifest" in cp.PROTECTED_ALIGN_METHODS
    finally:
        for k, v in saved_mods.items():
            if v is not None:
                sys.modules[k] = v


def test_normalize_batter_name_strips_sacrifice_suffix_preserves_four_char_names() -> None:
    """驗證尾端犧牲詞綴正規化，且絕不誤刪四／五字真名。"""
    assert clips_manifest._normalize_batter_name("陳〇澤犧牲") == "陳〇澤"
    assert clips_manifest._normalize_batter_name("呂〇佑犧牲打") == "呂〇佑"
    assert clips_manifest._normalize_batter_name("林〇恩犧牲觸擊") == "林〇恩"
    assert clips_manifest._normalize_batter_name("黃〇越犧牲飛球") == "黃〇越"

    assert clips_manifest._normalize_batter_name("郭〇有魚") == "郭〇有魚"
    assert clips_manifest._normalize_batter_name("許〇品彥") == "許〇品彥"
    assert clips_manifest._normalize_batter_name("茨〇航輝") == "茨〇航輝"
    assert clips_manifest._normalize_batter_name("閻〇迪澌維") == "閻〇迪澌維"

    m_clips = [
        {"official_batter": "陳〇澤犧牲", "clip_start_sec": 100},
        {"official_batter": "呂〇佑犧牲", "clip_start_sec": 140},
    ]
    db_pas = [
        {"batter_name": "陳〇澤"},
        {"batter_name": "呂〇佑"},
    ]
    assert clips_manifest.align_pa_sequence_with_batters(m_clips, db_pas) == [(0, 0), (1, 1)]


@pytest.mark.parametrize(
    ("manifest_batters", "db_batters"),
    [
        (["余〇恆", None, None, None], ["余〇恆", "蔡〇珉", "施〇宇", "黃〇瑀"]),
        (["", "", "黃〇楷", ""], ["林〇齊", "林〇劭", "黃〇楷", "陳〇霖"]),
    ],
)
def test_eligibility_equal_length_sparse_batters_fallback_zero_conflict(
    tmp_path: Path,
    manifest_batters: list[str | None],
    db_batters: list[str],
) -> None:
    """等長半局僅填寫少數姓名且零錯位零衝突時，應安全退回 1:1 依序配對。"""
    vid = "SPARSE12345"
    mf_path = tmp_path / f"{vid}.json"
    clips = [
        {
            "inning_half_guess": "2下",
            "official_batter": name,
            "clip_start_sec": 100 + idx * 30,
        }
        for idx, name in enumerate(manifest_batters)
    ]
    game = _make_sample_game(
        videos=[{"video_id": vid, "sort_order": 0, "duration_sec": 3600}],
        half_innings=[
            {
                "half_label": "2局下",
                "inning": 2,
                "half_side": "BOT",
                "events": [
                    {
                        "event_index": idx + 1,
                        "is_plate_appearance": True,
                        "batter_name": name,
                        "text": name,
                    }
                    for idx, name in enumerate(db_batters)
                ],
            }
        ],
    )
    manifests = {vid: (mf_path, {"source": vid, "clips": clips})}
    eligible, reason, details = clips_manifest.check_game_manifest_eligibility(game, manifests)
    assert eligible is True, reason
    assert details["pairs_by_half"][(2, "BOT")] == [(0, 0), (1, 1), (2, 2), (3, 3)]


@pytest.mark.parametrize(
    "manifest_batters",
    [
        # (a) 姓名衝突
        ["余〇恆", "張〇錯", None, None],
        # (b) 位置錯位
        [None, "余〇恆", None, None],
        # (c) 局部缺漏（3 vs 4）
        ["余〇恆", None, None],
    ],
)
def test_eligibility_equal_length_sparse_batters_rejects_conflict_or_misalignment(
    tmp_path: Path,
    manifest_batters: list[str | None],
) -> None:
    """含姓名衝突、位置錯位或長度不符之稀疏半局，必須拒絕退回 1:1 配對。"""
    vid = "SPARSE_BAD1"
    mf_path = tmp_path / f"{vid}.json"
    db_batters = ["余〇恆", "蔡〇珉", "施〇宇", "黃〇瑀"]
    clips = [
        {
            "inning_half_guess": "2下",
            "official_batter": name,
            "clip_start_sec": 100 + idx * 30,
        }
        for idx, name in enumerate(manifest_batters)
    ]
    game = _make_sample_game(
        videos=[{"video_id": vid, "sort_order": 0, "duration_sec": 3600}],
        half_innings=[
            {
                "half_label": "2局下",
                "inning": 2,
                "half_side": "BOT",
                "events": [
                    {
                        "event_index": idx + 1,
                        "is_plate_appearance": True,
                        "batter_name": name,
                        "text": name,
                    }
                    for idx, name in enumerate(db_batters)
                ],
            }
        ],
    )
    manifests = {vid: (mf_path, {"source": vid, "clips": clips})}
    eligible, reason, _ = clips_manifest.check_game_manifest_eligibility(game, manifests)
    assert eligible is False, f"預期應拒絕，但通過：{reason}"


def test_head_truncation_marks_unrecorded_prefix_as_pre_broadcast_without_extrapolation() -> None:
    """片頭截斷半局：前序未錄到打席標 pre_broadcast（0s/low），不外推假時間，開局投手亦標 pre_broadcast。"""
    vid = "HEADTRUNC01"
    half_innings = [
        {
            "half_label": "1局上",
            "inning": 1,
            "half_side": "TOP",
            "events": [
                {"event_index": i, "is_plate_appearance": True, "batter_name": f"甲{i}", "text": f"甲{i}"}
                for i in range(1, 8)
            ],
        },
        {
            "half_label": "1局下",
            "inning": 1,
            "half_side": "BOT",
            "events": [
                {"event_index": i, "is_plate_appearance": True, "batter_name": f"乙{i}", "text": f"乙{i}"}
                for i in range(1, 4)
            ],
        },
    ]
    players = {
        "p_bat": {
            "masked_name": "打者組",
            "plate_appearances": [
                {
                    "half_label": "1局上",
                    "inning": 1,
                    "half_side": "TOP",
                    "event_index": i,
                    "result_short": "1B",
                    "event_text": f"甲{i}",
                    "runner_notes": [],
                }
                for i in range(1, 8)
            ],
            "pitching_stints": [],
            "fielding_plays": [],
        },
        "p_pit": {
            "masked_name": "投手組",
            "plate_appearances": [],
            "pitching_stints": [
                {"half_label": "1局上", "inning": 1, "half_side": "TOP", "start_event_index": 1, "batters_faced_in_half": 7}
            ],
            "fielding_plays": [],
        },
    }
    game = _make_sample_game(
        videos=[{"video_id": vid, "sort_order": 0, "duration_sec": 3600}],
        half_innings=half_innings,
        players=players,
    )
    mf = {
        "source": vid,
        "clips": [
            {"inning_half_guess": "1上", "official_batter": "甲5", "batter_enter_sec": 0.5, "clip_start_sec": 12.0, "clip_end_sec": 25.0},
            {"inning_half_guess": "1上", "official_batter": "甲6", "batter_enter_sec": 30.0, "clip_start_sec": 45.0, "clip_end_sec": 55.0},
            {"inning_half_guess": "1上", "official_batter": "甲7", "batter_enter_sec": 60.0, "clip_start_sec": 75.0, "clip_end_sec": 90.0},
            {"inning_half_guess": "1下", "official_batter": "乙1", "batter_enter_sec": 150.0, "clip_start_sec": 165.0, "clip_end_sec": 180.0},
            {"inning_half_guess": "1下", "official_batter": "乙2", "batter_enter_sec": 190.0, "clip_start_sec": 205.0, "clip_end_sec": 220.0},
            {"inning_half_guess": "1下", "official_batter": "乙3", "batter_enter_sec": 230.0, "clip_start_sec": 245.0, "clip_end_sec": 260.0},
        ],
    }
    manifests = {vid: (Path("m.json"), mf)}

    ok_strict, _, _ = clips_manifest.check_game_manifest_eligibility(game, manifests, allow_partial_halves=False)
    assert ok_strict is False

    ok_partial, reason, details = clips_manifest.check_game_manifest_eligibility(game, manifests, allow_partial_halves=True)
    assert ok_partial is True, reason
    assert (1, "TOP") in details["head_truncated_halves"]

    clips, _ = clips_manifest.align_game_from_manifests(game, manifests, allow_partial_halves=True)
    bat_by_idx = {c["event_index"]: c for c in clips if c["clip_type"] == "batting"}
    for i in (1, 2, 3, 4):
        assert bat_by_idx[i]["align_method"] == "pre_broadcast"
        assert bat_by_idx[i]["start_sec"] == 0
        assert bat_by_idx[i]["confidence"] == "low"
    for i in (5, 6, 7):
        assert bat_by_idx[i]["align_method"] == "gemini_manifest"
        assert bat_by_idx[i]["confidence"] == "high"
    pit_clips = [c for c in clips if c["clip_type"] == "pitching"]
    assert len(pit_clips) == 1
    assert pit_clips[0]["align_method"] == "pre_broadcast"
    assert pit_clips[0]["start_sec"] == 0
    assert pit_clips[0]["confidence"] == "low"
    assert not any(c["align_method"] == "gemini_manifest_interp" for c in clips)


def test_tail_truncation_omits_unrecorded_suffix_relievers_and_post_broadcast_half(tmp_path: Path) -> None:
    """片尾截斷半局：不產出截斷後棒次、後援投手與後續全缺半局，並清除 DB 中後續半局舊假片段。"""
    db_path = tmp_path / "pirates.db"
    _init_minimal_clip_db(db_path)

    vid = "XegkC7ILcrs"
    half_innings = [
        {
            "half_label": "1局上",
            "inning": 1,
            "half_side": "TOP",
            "events": [
                {"event_index": i, "is_plate_appearance": True, "batter_name": f"甲{i}", "text": f"甲{i}"}
                for i in range(1, 4)
            ],
        },
        {
            "half_label": "2局上",
            "inning": 2,
            "half_side": "TOP",
            "events": [
                {"event_index": i, "is_plate_appearance": True, "batter_name": f"乙{i}", "text": f"乙{i}"}
                for i in range(1, 8)
            ],
        },
        {
            "half_label": "2局下",
            "inning": 2,
            "half_side": "BOT",
            "events": [
                {"event_index": 1, "is_plate_appearance": True, "batter_name": "林〇華", "text": "林〇華"}
            ],
        },
    ]
    players = {
        "王〇明_2015-05": {
            "masked_name": "王〇明",
            "plate_appearances": [
                {
                    "half_label": "2局上",
                    "inning": 2,
                    "half_side": "TOP",
                    "event_index": i,
                    "result_short": "1B",
                    "event_text": f"乙{i}",
                    "runner_notes": [],
                }
                for i in range(1, 8)
            ],
            "pitching_stints": [
                {"half_label": "2局上", "inning": 2, "half_side": "TOP", "start_event_index": 1, "batters_faced_in_half": 4},
                {"half_label": "2局上", "inning": 2, "half_side": "TOP", "start_event_index": 5, "batters_faced_in_half": 3},
            ],
            "fielding_plays": [],
        },
        "林〇華_2015-08": {
            "masked_name": "林〇華",
            "plate_appearances": [
                {
                    "half_label": "2局下",
                    "inning": 2,
                    "half_side": "BOT",
                    "event_index": 1,
                    "result_short": "K",
                    "event_text": "林〇華",
                    "runner_notes": [],
                }
            ],
            "pitching_stints": [],
            "fielding_plays": [],
        },
    }
    game = _make_sample_game(
        match_id=157,
        videos=[{"video_id": vid, "sort_order": 0, "duration_sec": 1000}],
        half_innings=half_innings,
        players=players,
    )
    mf = {
        "source": vid,
        "clips": [
            {"inning_half_guess": "1上", "official_batter": "甲1", "batter_enter_sec": 10.0, "clip_start_sec": 25.0, "clip_end_sec": 40.0},
            {"inning_half_guess": "1上", "official_batter": "甲2", "batter_enter_sec": 50.0, "clip_start_sec": 65.0, "clip_end_sec": 80.0},
            {"inning_half_guess": "1上", "official_batter": "甲3", "batter_enter_sec": 90.0, "clip_start_sec": 105.0, "clip_end_sec": 120.0},
            {"inning_half_guess": "2上", "official_batter": "乙1", "batter_enter_sec": 300.0, "clip_start_sec": 315.0, "clip_end_sec": 330.0},
            {"inning_half_guess": "2上", "official_batter": "乙2", "batter_enter_sec": 340.0, "clip_start_sec": 355.0, "clip_end_sec": 370.0},
            {"inning_half_guess": "2上", "official_batter": "乙3", "batter_enter_sec": 380.0, "clip_start_sec": 395.0, "clip_end_sec": 410.0},
        ],
    }
    manifests = {vid: (Path("m.json"), mf)}

    ok_strict, _, _ = clips_manifest.check_game_manifest_eligibility(game, manifests, allow_partial_halves=False)
    assert ok_strict is False

    ok_partial, reason, details = clips_manifest.check_game_manifest_eligibility(game, manifests, allow_partial_halves=True)
    assert ok_partial is True, reason
    assert (2, "TOP") in details["tail_truncated_halves"]
    assert (2, "BOT") in details["post_broadcast_halves"]
    assert details["skipped_halves"] == set()

    clips, skipped = clips_manifest.align_game_from_manifests(game, manifests, allow_partial_halves=True)
    assert skipped == set()
    bat_indices = sorted(c["event_index"] for c in clips if c["clip_type"] == "batting")
    assert bat_indices == [1, 2, 3]
    pit_indices = sorted(c["event_index"] for c in clips if c["clip_type"] == "pitching")
    assert pit_indices == [1]
    assert not any(c["inning"] == 2 and c["half_side"] == "BOT" for c in clips)

    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys = ON;")
    # 預存舊三軌 2局下 假片段
    conn.execute(
        "INSERT INTO player_video_clips (match_id, player_uid, video_id, clip_type, inning, half_side, event_index, label_short, event_detail, start_sec, align_method, confidence) "
        "VALUES (157, '林〇華_2015-08', 'XegkC7ILcrs', 'batting', 2, 'BOT', 1, 'K', '假片段', 900, 'bracket_interp', 'low')"
    )
    conn.commit()
    clips_pipeline.store_player_clips_to_db(
        conn,
        {157: clips},
        preserved_halves_by_match={157: skipped},
        manifest_match_ids={157},
    )
    rem_2b = conn.execute(
        "SELECT COUNT(*) FROM player_video_clips WHERE match_id=157 AND inning=2 AND half_side='BOT'"
    ).fetchone()[0]
    conn.close()
    assert rem_2b == 0


def test_boundary_truncation_rejects_middle_half_or_non_contiguous_or_late_head() -> None:
    """中間半局殘缺、非連續截斷、首局首打席 > 120s、單半局僅命中 1 棒皆必須拒絕。"""
    vid = "REJECTBDY01"

    def _mk_half(inn: int, hs: str, label: str, prefix: str, n: int) -> dict[str, Any]:
        return {
            "half_label": label,
            "inning": inn,
            "half_side": hs,
            "events": [
                {"event_index": i, "is_plate_appearance": True, "batter_name": f"{prefix}{i}", "text": f"{prefix}{i}"}
                for i in range(1, n + 1)
            ],
        }

    # (a) 中間半局殘缺
    g_mid = _make_sample_game(
        videos=[{"video_id": vid, "sort_order": 0, "duration_sec": 3600}],
        half_innings=[_mk_half(1, "TOP", "1局上", "A", 3), _mk_half(1, "BOT", "1局下", "B", 8), _mk_half(2, "TOP", "2局上", "C", 3)],
    )
    mf_mid = {
        "source": vid,
        "clips": [
            {"inning_half_guess": "1上", "official_batter": "A1", "clip_start_sec": 10},
            {"inning_half_guess": "1上", "official_batter": "A2", "clip_start_sec": 30},
            {"inning_half_guess": "1上", "official_batter": "A3", "clip_start_sec": 50},
            {"inning_half_guess": "1下", "official_batter": "B1", "clip_start_sec": 100},
            {"inning_half_guess": "1下", "official_batter": "B2", "clip_start_sec": 120},
            {"inning_half_guess": "2上", "official_batter": "C1", "clip_start_sec": 200},
            {"inning_half_guess": "2上", "official_batter": "C2", "clip_start_sec": 220},
            {"inning_half_guess": "2上", "official_batter": "C3", "clip_start_sec": 240},
        ],
    }
    assert clips_manifest.check_game_manifest_eligibility(g_mid, {vid: (Path("m.json"), mf_mid)}, allow_partial_halves=False)[0] is False
    ok_mid, reason_mid, details_mid = clips_manifest.check_game_manifest_eligibility(g_mid, {vid: (Path("m.json"), mf_mid)}, allow_partial_halves=True)
    assert ok_mid is True, reason_mid
    assert details_mid["skipped_halves"] == {(1, "BOT")}
    assert details_mid["head_truncated_halves"] == set()
    assert details_mid["tail_truncated_halves"] == set()

    # (b) 非連續截斷（首局只對到 2, 4, 6）
    g_head = _make_sample_game(
        videos=[{"video_id": vid, "sort_order": 0, "duration_sec": 3600}],
        half_innings=[_mk_half(1, "TOP", "1局上", "A", 6), _mk_half(1, "BOT", "1局下", "B", 3)],
    )
    mf_non_contig = {
        "source": vid,
        "clips": [
            {"inning_half_guess": "1上", "official_batter": "A2", "batter_enter_sec": 1.0, "clip_start_sec": 10},
            {"inning_half_guess": "1上", "official_batter": "A4", "clip_start_sec": 30},
            {"inning_half_guess": "1上", "official_batter": "A6", "clip_start_sec": 50},
            {"inning_half_guess": "1下", "official_batter": "B1", "clip_start_sec": 100},
            {"inning_half_guess": "1下", "official_batter": "B2", "clip_start_sec": 120},
            {"inning_half_guess": "1下", "official_batter": "B3", "clip_start_sec": 140},
        ],
    }
    assert clips_manifest.check_game_manifest_eligibility(g_head, {vid: (Path("m.json"), mf_non_contig)}, allow_partial_halves=True)[0] is False

    # (c) 首局連續尾段但首打席 > 120s
    mf_late_head = {
        "source": vid,
        "clips": [
            {"inning_half_guess": "1上", "official_batter": "A5", "batter_enter_sec": 150.0, "clip_start_sec": 160},
            {"inning_half_guess": "1上", "official_batter": "A6", "clip_start_sec": 190},
            {"inning_half_guess": "1下", "official_batter": "B1", "clip_start_sec": 250},
            {"inning_half_guess": "1下", "official_batter": "B2", "clip_start_sec": 270},
            {"inning_half_guess": "1下", "official_batter": "B3", "clip_start_sec": 290},
        ],
    }
    assert clips_manifest.check_game_manifest_eligibility(g_head, {vid: (Path("m.json"), mf_late_head)}, allow_partial_halves=True)[0] is False

    # (d) 單半局且僅命中 1 棒
    g_single = _make_sample_game(
        videos=[{"video_id": vid, "sort_order": 0, "duration_sec": 3600}],
        half_innings=[_mk_half(1, "TOP", "1局上", "A", 8)],
    )
    mf_single = {
        "source": vid,
        "clips": [{"inning_half_guess": "1上", "official_batter": "A8", "batter_enter_sec": 1.0, "clip_start_sec": 10}],
    }
    assert clips_manifest.check_game_manifest_eligibility(g_single, {vid: (Path("m.json"), mf_single)}, allow_partial_halves=True)[0] is False


def test_nameless_mismatched_half_skips_and_preserves_db_while_upgrading_full_halves(tmp_path: Path) -> None:
    """無姓名殘缺半局（only 模式）：歸入 skipped_halves 保留 DB 原紀錄，其餘完整半局升級 gemini_manifest。"""
    db_path = tmp_path / "pirates.db"
    _init_minimal_clip_db(db_path)

    vid = "XegkC7ILcrs"

    def _mk_h(inn: int, hs: str, label: str, n: int) -> dict[str, Any]:
        return {
            "half_label": label,
            "inning": inn,
            "half_side": hs,
            "events": [
                {"event_index": i, "is_plate_appearance": True, "batter_name": "王〇明", "text": f"{label}{i}"}
                for i in range(1, n + 1)
            ],
        }

    half_innings = [
        _mk_h(1, "TOP", "1局上", 2),
        _mk_h(1, "BOT", "1局下", 3),  # 無名殘缺：2 vs 3
        _mk_h(2, "TOP", "2局上", 2),
        _mk_h(2, "BOT", "2局下", 2),
    ]
    players = {
        "王〇明_2015-05": {
            "masked_name": "王〇明",
            "plate_appearances": [
                {"half_label": "1局上", "inning": 1, "half_side": "TOP", "event_index": 1, "result_short": "1B", "event_text": "1上1", "runner_notes": []},
                {"half_label": "1局下", "inning": 1, "half_side": "BOT", "event_index": 1, "result_short": "K", "event_text": "1下1", "runner_notes": []},
                {"half_label": "2局上", "inning": 2, "half_side": "TOP", "event_index": 1, "result_short": "1B", "event_text": "2上1", "runner_notes": []},
                {"half_label": "2局下", "inning": 2, "half_side": "BOT", "event_index": 1, "result_short": "1B", "event_text": "2下1", "runner_notes": []},
            ],
            "pitching_stints": [],
            "fielding_plays": [],
        }
    }
    game = _make_sample_game(
        match_id=157,
        videos=[{"video_id": vid, "sort_order": 0, "duration_sec": 3600}],
        half_innings=half_innings,
        players=players,
    )
    mf = {
        "source": vid,
        "clips": [
            {"inning_half_guess": "1上", "clip_start_sec": 100},
            {"inning_half_guess": "1上", "clip_start_sec": 130},
            {"inning_half_guess": "1下", "clip_start_sec": 200},
            {"inning_half_guess": "1下", "clip_start_sec": 230},
            {"inning_half_guess": "2上", "clip_start_sec": 300},
            {"inning_half_guess": "2上", "clip_start_sec": 330},
            {"inning_half_guess": "2下", "clip_start_sec": 400},
            {"inning_half_guess": "2下", "clip_start_sec": 430},
        ],
    }
    manifests = {vid: (Path("m.json"), mf)}

    assert clips_manifest.check_game_manifest_eligibility(game, manifests, allow_partial_halves=False)[0] is False
    ok_p, reason, details = clips_manifest.check_game_manifest_eligibility(game, manifests, allow_partial_halves=True)
    assert ok_p is True, reason
    assert details["skipped_halves"] == {(1, "BOT")}

    clips, skipped = clips_manifest.align_game_from_manifests(game, manifests, allow_partial_halves=True)
    assert skipped == {(1, "BOT")}

    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute(
        "INSERT INTO player_video_clips (match_id, player_uid, video_id, clip_type, inning, half_side, event_index, label_short, event_detail, start_sec, align_method, confidence) "
        "VALUES (157, '王〇明_2015-05', 'XegkC7ILcrs', 'batting', 1, 'BOT', 1, 'K', '保留舊紀錄', 210, 'dual_track', 'high')"
    )
    conn.commit()
    clips_pipeline.store_player_clips_to_db(
        conn,
        {157: clips},
        preserved_halves_by_match={157: skipped},
        manifest_match_ids={157},
    )
    rows = conn.execute(
        "SELECT inning, half_side, start_sec, align_method FROM player_video_clips WHERE match_id=157 "
        "ORDER BY inning, CASE WHEN half_side='TOP' THEN 0 ELSE 1 END"
    ).fetchall()
    conn.close()
    assert rows == [
        (1, "TOP", 95, "gemini_manifest"),
        (1, "BOT", 210, "dual_track"),
        (2, "TOP", 295, "gemini_manifest"),
        (2, "BOT", 395, "gemini_manifest"),
    ]


def test_nameless_single_clip_tail_truncation_near_end_clears_post_broadcast_half(tmp_path: Path) -> None:
    """末局無名單棒且近片尾截斷（模擬 m178）：對齊首棒、不產出後援與截斷後棒次，並清除後續全缺半局假片段。"""
    db_path = tmp_path / "pirates.db"
    _init_minimal_clip_db(db_path)

    vid = "XegkC7ILcrs"
    half_innings = [
        {
            "half_label": "1局上",
            "inning": 1,
            "half_side": "TOP",
            "events": [
                {"event_index": 1, "is_plate_appearance": True, "batter_name": "A1", "text": "A1"},
                {"event_index": 2, "is_plate_appearance": True, "batter_name": "A2", "text": "A2"},
            ],
        },
        {
            "half_label": "1局下",
            "inning": 1,
            "half_side": "BOT",
            "events": [
                {"event_index": 1, "is_plate_appearance": True, "batter_name": "B1", "text": "B1"},
                {"event_index": 2, "is_plate_appearance": True, "batter_name": "B2", "text": "B2"},
            ],
        },
        {
            "half_label": "2局上",
            "inning": 2,
            "half_side": "TOP",
            "events": [
                {"event_index": i, "is_plate_appearance": True, "batter_name": f"C{i}", "text": f"C{i}"}
                for i in range(1, 6)
            ],
        },
        {
            "half_label": "2局下",
            "inning": 2,
            "half_side": "BOT",
            "events": [
                {"event_index": 1, "is_plate_appearance": True, "batter_name": "林〇華", "text": "林〇華"}
            ],
        },
    ]
    players = {
        "王〇明_2015-05": {
            "masked_name": "王〇明",
            "plate_appearances": [],
            "pitching_stints": [
                {"half_label": "2局上", "inning": 2, "half_side": "TOP", "start_event_index": 1, "batters_faced_in_half": 3},
                {"half_label": "2局上", "inning": 2, "half_side": "TOP", "start_event_index": 4, "batters_faced_in_half": 2},
            ],
            "fielding_plays": [
                {"half_label": "2局上", "inning": 2, "half_side": "TOP", "event_index": 2, "position": "左", "role": "守備", "event_text": "截斷後守備"},
            ],
        },
        "林〇華_2015-08": {
            "masked_name": "林〇華",
            "plate_appearances": [
                {"half_label": "2局下", "inning": 2, "half_side": "BOT", "event_index": 1, "result_short": "1B", "event_text": "林〇華", "runner_notes": []}
            ],
            "pitching_stints": [],
            "fielding_plays": [],
        },
    }
    game = _make_sample_game(
        match_id=157,
        videos=[{"video_id": vid, "sort_order": 0, "duration_sec": 1000}],
        half_innings=half_innings,
        players=players,
    )
    mf = {
        "source": vid,
        "clips": [
            {"inning_half_guess": "1上", "clip_start_sec": 100},
            {"inning_half_guess": "1上", "clip_start_sec": 140},
            {"inning_half_guess": "1下", "clip_start_sec": 240},
            {"inning_half_guess": "1下", "clip_start_sec": 280},
            {"inning_half_guess": "2上", "batter_enter_sec": 935, "clip_start_sec": 940, "clip_end_sec": 950},
        ],
    }
    manifests = {vid: (Path("m.json"), mf)}

    assert clips_manifest.check_game_manifest_eligibility(game, manifests, allow_partial_halves=False)[0] is False
    ok_p, reason, details = clips_manifest.check_game_manifest_eligibility(game, manifests, allow_partial_halves=True)
    assert ok_p is True, reason
    assert (2, "TOP") in details["tail_truncated_halves"]
    assert (2, "BOT") in details["post_broadcast_halves"]
    assert details["skipped_halves"] == set()

    clips, skipped = clips_manifest.align_game_from_manifests(game, manifests, allow_partial_halves=True)
    assert skipped == set()
    assert [(c["clip_type"], c["inning"], c["half_side"], c["event_index"]) for c in clips] == [
        ("pitching", 2, "TOP", 1)
    ]

    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute(
        "INSERT INTO player_video_clips (match_id, player_uid, video_id, clip_type, inning, half_side, event_index, label_short, event_detail, start_sec, align_method, confidence) "
        "VALUES (157, '林〇華_2015-08', 'XegkC7ILcrs', 'batting', 2, 'BOT', 1, '1B', '假片段', 960, 'bracket_interp', 'low')"
    )
    conn.commit()
    clips_pipeline.store_player_clips_to_db(
        conn,
        {157: clips},
        preserved_halves_by_match={157: skipped},
        manifest_match_ids={157},
    )
    cnt_2b = conn.execute(
        "SELECT COUNT(*) FROM player_video_clips WHERE match_id=157 AND inning=2 AND half_side='BOT'"
    ).fetchone()[0]
    conn.close()
    assert cnt_2b == 0


def test_nameless_mismatched_half_rejects_when_valid_halves_too_few_or_not_near_end() -> None:
    """無名殘缺比例過高必須拒絕；末局無名單棒若遠離片尾不得誤列 tail_truncated_halves。"""
    vid = "NAMELESSCHK"

    def _mk_h(inn: int, hs: str, label: str, n: int) -> dict[str, Any]:
        return {
            "half_label": label,
            "inning": inn,
            "half_side": hs,
            "events": [
                {"event_index": i, "is_plate_appearance": True, "batter_name": f"P{i}", "text": f"P{i}"}
                for i in range(1, n + 1)
            ],
        }

    # (a) 3 局中 2 局無名殘缺（僅 1/3 完整 < 50% 且 < 2）-> 拒絕
    g_few = _make_sample_game(
        videos=[{"video_id": vid, "sort_order": 0, "duration_sec": 3600}],
        half_innings=[_mk_h(1, "TOP", "1局上", 2), _mk_h(1, "BOT", "1局下", 3), _mk_h(2, "TOP", "2局上", 3)],
    )
    mf_few = {
        "source": vid,
        "clips": [
            {"inning_half_guess": "1上", "clip_start_sec": 10},
            {"inning_half_guess": "1上", "clip_start_sec": 30},
            {"inning_half_guess": "1下", "clip_start_sec": 100},
            {"inning_half_guess": "2上", "clip_start_sec": 200},
        ],
    }
    ok_few, reason_few, _ = clips_manifest.check_game_manifest_eligibility(
        g_few, {vid: (Path("m.json"), mf_few)}, allow_partial_halves=True
    )
    assert ok_few is False
    assert "有效完整半局數不足" in reason_few

    # (b) 末局無名單棒但 clip_end_sec=300 / duration_sec=3600（遠離片尾）-> 改走 skipped_halves
    g_far = _make_sample_game(
        videos=[{"video_id": vid, "sort_order": 0, "duration_sec": 3600}],
        half_innings=[
            _mk_h(1, "TOP", "1局上", 2),
            _mk_h(1, "BOT", "1局下", 2),
            _mk_h(2, "TOP", "2局上", 5),
            _mk_h(2, "BOT", "2局下", 2),
        ],
    )
    mf_far = {
        "source": vid,
        "clips": [
            {"inning_half_guess": "1上", "clip_start_sec": 10},
            {"inning_half_guess": "1上", "clip_start_sec": 30},
            {"inning_half_guess": "1下", "clip_start_sec": 100},
            {"inning_half_guess": "1下", "clip_start_sec": 120},
            {"inning_half_guess": "2上", "clip_start_sec": 290, "clip_end_sec": 300},
        ],
    }
    ok_far, reason_far, details_far = clips_manifest.check_game_manifest_eligibility(
        g_far, {vid: (Path("m.json"), mf_far)}, allow_partial_halves=True
    )
    assert ok_far is True, reason_far
    assert details_far["tail_truncated_halves"] == set()
    assert details_far["post_broadcast_halves"] == set()
    assert details_far["skipped_halves"] == {(2, "TOP"), (2, "BOT")}


def test_head_truncation_single_last_batter_with_multiple_halves() -> None:
    """片頭截斷僅錄到最後 1 棒（模擬 G134 m158）：有 >= 2 半局時允許放行，前 3 棒標 pre_broadcast。"""
    vid = "HEADONE0001"
    half_innings = [
        {
            "half_label": "1局上",
            "inning": 1,
            "half_side": "TOP",
            "events": [
                {"event_index": i, "is_plate_appearance": True, "batter_name": f"甲{i}", "text": f"甲{i}"}
                for i in range(1, 5)
            ],
        },
        {
            "half_label": "1局下",
            "inning": 1,
            "half_side": "BOT",
            "events": [
                {"event_index": i, "is_plate_appearance": True, "batter_name": f"乙{i}", "text": f"乙{i}"}
                for i in range(1, 4)
            ],
        },
    ]
    players = {
        "p_bat": {
            "masked_name": "打者組",
            "plate_appearances": [
                {
                    "half_label": "1局上",
                    "inning": 1,
                    "half_side": "TOP",
                    "event_index": i,
                    "result_short": "1B",
                    "event_text": f"甲{i}",
                    "runner_notes": [],
                }
                for i in range(1, 5)
            ],
            "pitching_stints": [],
            "fielding_plays": [],
        }
    }
    game = _make_sample_game(
        videos=[{"video_id": vid, "sort_order": 0, "duration_sec": 3600}],
        half_innings=half_innings,
        players=players,
    )
    mf = {
        "source": vid,
        "clips": [
            {"inning_half_guess": "1上", "official_batter": "甲4", "batter_enter_sec": 0.5, "clip_start_sec": 36.5, "clip_end_sec": 45.5},
            {"inning_half_guess": "1下", "official_batter": "乙1", "batter_enter_sec": 120.0, "clip_start_sec": 135.0, "clip_end_sec": 150.0},
            {"inning_half_guess": "1下", "official_batter": "乙2", "batter_enter_sec": 160.0, "clip_start_sec": 175.0, "clip_end_sec": 190.0},
            {"inning_half_guess": "1下", "official_batter": "乙3", "batter_enter_sec": 200.0, "clip_start_sec": 215.0, "clip_end_sec": 230.0},
        ],
    }
    manifests = {vid: (Path("m.json"), mf)}

    assert clips_manifest.check_game_manifest_eligibility(game, manifests, allow_partial_halves=False)[0] is False
    ok_p, reason, details = clips_manifest.check_game_manifest_eligibility(game, manifests, allow_partial_halves=True)
    assert ok_p is True, reason
    assert (1, "TOP") in details["head_truncated_halves"]

    clips, _ = clips_manifest.align_game_from_manifests(game, manifests, allow_partial_halves=True)
    bat_by_idx = {c["event_index"]: c for c in clips if c["clip_type"] == "batting"}
    for i in (1, 2, 3):
        assert bat_by_idx[i]["align_method"] == "pre_broadcast"
        assert bat_by_idx[i]["start_sec"] == 0
        assert bat_by_idx[i]["confidence"] == "low"
    assert bat_by_idx[4]["align_method"] == "gemini_manifest"
    assert bat_by_idx[4]["confidence"] == "high"


def test_named_mismatched_half_skips_and_preserves_db_while_upgrading_full_halves(tmp_path: Path) -> None:
    """有姓名殘缺半局（only 模式）：歸入 skipped_halves 保留 DB 舊三軌紀錄，其餘完整半局升級 gemini_manifest。"""
    db_path = tmp_path / "pirates.db"
    _init_minimal_clip_db(db_path)

    vid = "XegkC7ILcrs"

    def _mk_h(inn: int, hs: str, label: str, names: list[str]) -> dict[str, Any]:
        return {
            "half_label": label,
            "inning": inn,
            "half_side": hs,
            "events": [
                {"event_index": i, "is_plate_appearance": True, "batter_name": nm, "text": f"{nm} 打席"}
                for i, nm in enumerate(names, start=1)
            ],
        }

    half_innings = [
        _mk_h(1, "TOP", "1局上", ["甲1", "甲2", "甲3", "甲4", "甲5", "甲6", "甲7", "甲8"]),
        _mk_h(1, "BOT", "1局下", ["乙1", "乙2"]),  # 全漏
        _mk_h(2, "TOP", "2局上", ["王〇明", "林〇華"]),
        _mk_h(2, "BOT", "2局下", ["林〇華", "王〇明"]),
    ]
    players = {
        "王〇明_2015-05": {
            "masked_name": "王〇明",
            "plate_appearances": [
                {"half_label": "1局上", "inning": 1, "half_side": "TOP", "event_index": 1, "result_short": "GO", "event_text": "甲1", "runner_notes": []},
                {"half_label": "2局上", "inning": 2, "half_side": "TOP", "event_index": 1, "result_short": "1B", "event_text": "2上1", "runner_notes": []},
                {"half_label": "2局下", "inning": 2, "half_side": "BOT", "event_index": 2, "result_short": "K", "event_text": "2下2", "runner_notes": []},
            ],
            "pitching_stints": [],
            "fielding_plays": [],
        },
        "林〇華_2015-08": {
            "masked_name": "林〇華",
            "plate_appearances": [
                {"half_label": "1局下", "inning": 1, "half_side": "BOT", "event_index": 1, "result_short": "1B", "event_text": "乙1", "runner_notes": []},
                {"half_label": "2局上", "inning": 2, "half_side": "TOP", "event_index": 2, "result_short": "BB", "event_text": "2上2", "runner_notes": []},
                {"half_label": "2局下", "inning": 2, "half_side": "BOT", "event_index": 1, "result_short": "FO", "event_text": "2下1", "runner_notes": []},
            ],
            "pitching_stints": [],
            "fielding_plays": [],
        },
    }
    game = _make_sample_game(
        match_id=157,
        videos=[{"video_id": vid, "sort_order": 0, "duration_sec": 3600}],
        half_innings=half_innings,
        players=players,
    )
    # 模擬 ID=162：1上非連續收錄 1,5,6 棒 (3/8=38%) + 1下全漏 + 2上/2下完整
    mf = {
        "source": vid,
        "clips": [
            {"inning_half_guess": "1上", "official_batter": "甲1", "clip_start_sec": 10},
            {"inning_half_guess": "1上", "official_batter": "甲5", "clip_start_sec": 80},
            {"inning_half_guess": "1上", "official_batter": "甲6", "clip_start_sec": 140},
            {"inning_half_guess": "2上", "official_batter": "王〇明", "batter_enter_sec": 300, "clip_start_sec": 320},
            {"inning_half_guess": "2上", "official_batter": "林〇華", "batter_enter_sec": 360, "clip_start_sec": 380},
            {"inning_half_guess": "2下", "official_batter": "林〇華", "batter_enter_sec": 500, "clip_start_sec": 520},
            {"inning_half_guess": "2下", "official_batter": "王〇明", "batter_enter_sec": 560, "clip_start_sec": 580},
        ],
    }
    manifests = {vid: (Path("m.json"), mf)}

    assert clips_manifest.check_game_manifest_eligibility(game, manifests, allow_partial_halves=False)[0] is False
    ok_p, reason, details = clips_manifest.check_game_manifest_eligibility(game, manifests, allow_partial_halves=True)
    assert ok_p is True, reason
    assert details["skipped_halves"] == {(1, "TOP"), (1, "BOT")}

    clips, skipped = clips_manifest.align_game_from_manifests(game, manifests, allow_partial_halves=True)
    assert skipped == {(1, "TOP"), (1, "BOT")}

    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.executemany(
        "INSERT INTO player_video_clips (match_id, player_uid, video_id, clip_type, inning, half_side, event_index, label_short, event_detail, start_sec, align_method, confidence) "
        "VALUES (157, ?, 'XegkC7ILcrs', 'batting', ?, ?, ?, 'OLD', '舊三軌', ?, ?, 'high')",
        [
            ("王〇明_2015-05", 1, "TOP", 1, 15, "bracket_interp"),
            ("林〇華_2015-08", 1, "BOT", 1, 200, "dual_track"),
            ("王〇明_2015-05", 2, "TOP", 1, 290, "dual_track"),
            ("林〇華_2015-08", 2, "TOP", 2, 350, "scorebug_half_interp"),
        ],
    )
    conn.commit()
    clips_pipeline.store_player_clips_to_db(
        conn,
        {157: clips},
        preserved_halves_by_match={157: skipped},
        manifest_match_ids={157},
    )
    rows = conn.execute(
        "SELECT player_uid, inning, half_side, event_index, start_sec, align_method FROM player_video_clips WHERE match_id=157 "
        "ORDER BY inning, CASE WHEN half_side='TOP' THEN 0 ELSE 1 END, event_index"
    ).fetchall()
    conn.close()
    assert rows == [
        ("王〇明_2015-05", 1, "TOP", 1, 15, "bracket_interp"),
        ("林〇華_2015-08", 1, "BOT", 1, 200, "dual_track"),
        ("王〇明_2015-05", 2, "TOP", 1, 300, "gemini_manifest"),
        ("林〇華_2015-08", 2, "TOP", 2, 360, "gemini_manifest"),
        ("林〇華_2015-08", 2, "BOT", 1, 500, "gemini_manifest"),
        ("王〇明_2015-05", 2, "BOT", 2, 560, "gemini_manifest"),
    ]


def test_concat_timeline_manifest_splits_videos_without_mutating_cache() -> None:
    """雙段合併時間軸 Manifest 應自動拆分映射至各原片 video_id 與相對秒數，且重複呼叫冪等不竄改快取。"""
    vid1 = "PART1VID001"
    vid2 = "PART2VID002"
    half_innings = [
        {
            "half_label": "1局上",
            "inning": 1,
            "half_side": "TOP",
            "events": [
                {"event_index": 1, "is_plate_appearance": True, "batter_name": "王〇明", "text": "王〇明 1B"},
                {"event_index": 2, "is_plate_appearance": True, "batter_name": "林〇華", "text": "林〇華 GO"},
            ],
        },
        {
            "half_label": "2局上",
            "inning": 2,
            "half_side": "TOP",
            "events": [
                {"event_index": 1, "is_plate_appearance": True, "batter_name": "王〇明", "text": "王〇明 2B"},
                {"event_index": 2, "is_plate_appearance": False, "is_runner_event": True, "text": "盜壘遭到阻殺", "involved_positions": ["捕"]},
            ],
        },
    ]
    players = {
        "王〇明_2015-05": {
            "masked_name": "王〇明",
            "plate_appearances": [
                {"half_label": "1局上", "inning": 1, "half_side": "TOP", "event_index": 1, "result_short": "1B", "event_text": "1上1", "runner_notes": []},
                {"half_label": "2局上", "inning": 2, "half_side": "TOP", "event_index": 1, "result_short": "2B", "event_text": "2上1", "runner_notes": []},
            ],
            "pitching_stints": [],
            "fielding_plays": [
                {"half_label": "2局上", "inning": 2, "half_side": "TOP", "event_index": 2, "position": "捕", "role": "阻殺", "event_text": "盜壘阻殺"},
            ],
        },
        "林〇華_2015-08": {
            "masked_name": "林〇華",
            "plate_appearances": [
                {"half_label": "1局上", "inning": 1, "half_side": "TOP", "event_index": 2, "result_short": "GO", "event_text": "1上2", "runner_notes": []},
            ],
            "pitching_stints": [],
            "fielding_plays": [],
        },
    }
    game = _make_sample_game(
        match_id=162,
        videos=[
            {"video_id": vid1, "sort_order": 0, "duration_sec": 248},
            {"video_id": vid2, "sort_order": 1, "duration_sec": 4581},
        ],
        half_innings=half_innings,
        players=players,
    )
    mf = {
        "source": vid1,
        "clips": [
            {"inning_half_guess": "1上", "official_batter": "王〇明", "batter_enter_sec": 10.0, "clip_start_sec": 20.0, "clip_end_sec": 30.0},
            {"inning_half_guess": "1上", "official_batter": "林〇華", "batter_enter_sec": 100.0, "clip_start_sec": 120.0, "clip_end_sec": 130.0},
            {"inning_half_guess": "2上", "official_batter": "王〇明", "batter_enter_sec": 330.0, "clip_start_sec": 348.0, "clip_end_sec": 360.0},
        ],
        "non_pa_event_anchors": {
            "2上": [{"text": "盜壘遭到阻殺", "start_sec": 400.0, "end_sec": 410.0}],
        },
    }
    manifests = {vid1: (Path("m.json"), mf)}

    # 連續呼叫兩次驗證冪等性且原始快取 dict 未被修改
    clips_1, skipped_1 = clips_manifest.align_game_from_manifests(game, manifests, allow_partial_halves=True)
    clips_2, skipped_2 = clips_manifest.align_game_from_manifests(game, manifests, allow_partial_halves=True)
    assert skipped_1 == set()
    assert skipped_2 == set()
    assert clips_1 == clips_2
    assert mf["clips"][2]["clip_start_sec"] == 348.0
    assert mf["clips"][2]["batter_enter_sec"] == 330.0
    assert mf["non_pa_event_anchors"]["2上"][0]["start_sec"] == 400.0

    by_key = {(c["clip_type"], c["half_label"], c["event_index"]): c for c in clips_1}
    assert by_key[("batting", "1局上", 1)]["video_id"] == vid1
    assert by_key[("batting", "1局上", 1)]["start_sec"] == 10
    assert by_key[("batting", "1局上", 2)]["video_id"] == vid1
    assert by_key[("batting", "1局上", 2)]["start_sec"] == 100
    assert by_key[("batting", "2局上", 1)]["video_id"] == vid2
    assert by_key[("batting", "2局上", 1)]["start_sec"] == 82  # 330 - 248
    assert by_key[("fielding", "2局上", 2)]["video_id"] == vid2
    assert by_key[("fielding", "2局上", 2)]["start_sec"] == 147  # (400 - 248) - 5


def test_ensure_player_video_clips_schema_migrates_idempotently(tmp_path: Path) -> None:
    """驗證舊版僅含 3 種 clip_type CHECK 的表可原子無損遷移並支援 'baserunning'。"""
    import sqlite3
    from src.db import ensure_player_video_clips_schema

    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.executescript(
        """
        CREATE TABLE matches (id INTEGER PRIMARY KEY);
        CREATE TABLE players (player_uid TEXT PRIMARY KEY);
        CREATE TABLE youtube_videos (video_id TEXT PRIMARY KEY);
        CREATE TABLE player_video_clips (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            match_id INTEGER NOT NULL REFERENCES matches(id) ON DELETE CASCADE,
            player_uid TEXT NOT NULL REFERENCES players(player_uid),
            video_id TEXT NOT NULL REFERENCES youtube_videos(video_id) ON DELETE CASCADE,
            clip_type TEXT NOT NULL CHECK (clip_type IN ('batting', 'pitching', 'fielding')),
            inning INTEGER NOT NULL,
            half_side TEXT NOT NULL CHECK (half_side IN ('TOP', 'BOT')),
            event_index INTEGER NOT NULL,
            label_short TEXT NOT NULL,
            event_detail TEXT NOT NULL,
            start_sec INTEGER NOT NULL,
            align_method TEXT NOT NULL,
            confidence TEXT NOT NULL CHECK (confidence IN ('high', 'medium', 'low')),
            UNIQUE(match_id, player_uid, clip_type, inning, half_side, event_index)
        );
        INSERT INTO matches VALUES (1);
        INSERT INTO players VALUES ('p1');
        INSERT INTO youtube_videos VALUES ('vid12345678');
        INSERT INTO player_video_clips (
            match_id, player_uid, video_id, clip_type, inning, half_side,
            event_index, label_short, event_detail, start_sec, align_method, confidence
        ) VALUES (1, 'p1', 'vid12345678', 'batting', 1, 'TOP', 1, '安打', '一壘安打', 50, 'gemini_manifest', 'high');
        """
    )
    conn.commit()
    try:
        assert ensure_player_video_clips_schema(conn) is True
        assert ensure_player_video_clips_schema(conn) is False
        # 既有資料零遺失
        rows = conn.execute("SELECT clip_type, start_sec FROM player_video_clips").fetchall()
        assert rows == [("batting", 50)]
        # 可寫入 baserunning
        conn.execute(
            """
            INSERT INTO player_video_clips (
                match_id, player_uid, video_id, clip_type, inning, half_side,
                event_index, label_short, event_detail, start_sec, align_method, confidence
            ) VALUES (1, 'p1', 'vid12345678', 'baserunning', 1, 'TOP', 2, '盜二壘', '盜二壘成功', 80, 'gemini_manifest', 'high');
            """
        )
        conn.commit()
        cnt = conn.execute("SELECT COUNT(*) FROM player_video_clips WHERE clip_type = 'baserunning'").fetchone()[0]
        assert cnt == 1
    finally:
        conn.close()


def test_track_m_aligns_baserunning_anchor_and_interp() -> None:
    """驗證 Track M 跑壘事件：命中 non_pa_event_anchors 標 high，未命中走空窗內插標 medium。"""
    vid = "BRTRACKM001"
    half_innings = [
        {
            "half_label": "1局上",
            "inning": 1,
            "half_side": "TOP",
            "events": [
                {"event_index": 1, "is_plate_appearance": True, "batter_name": "王〇明", "text": "王〇明擊出一壘安打"},
                {"event_index": 2, "is_plate_appearance": False, "is_runner_event": True, "text": "壘上跑者王〇明盜二壘成功"},
                {"event_index": 3, "is_plate_appearance": False, "is_runner_event": True, "text": "壘上跑者王〇明因暴投上三壘"},
                {"event_index": 4, "is_plate_appearance": True, "batter_name": "林〇華", "text": "林〇華遭到三振出局"},
            ],
        }
    ]
    players = {
        "p1": {
            "masked_name": "王〇明",
            "plate_appearances": [
                {"half_label": "1局上", "inning": 1, "half_side": "TOP", "event_index": 1, "result_short": "一壘安打", "event_text": "王〇明擊出一壘安打", "runner_notes": []}
            ],
            "pitching_stints": [],
            "fielding_plays": [],
            "baserunning_plays": [
                {"half_label": "1局上", "inning": 1, "half_side": "TOP", "event_index": 2, "result_short": "盜二壘", "event_text": "壘上跑者王〇明盜二壘成功"},
                {"half_label": "1局上", "inning": 1, "half_side": "TOP", "event_index": 3, "result_short": "暴投進壘", "event_text": "壘上跑者王〇明因暴投上三壘"},
            ],
        },
        "p2": {
            "masked_name": "林〇華",
            "plate_appearances": [
                {"half_label": "1局上", "inning": 1, "half_side": "TOP", "event_index": 4, "result_short": "三振", "event_text": "林〇華遭到三振出局", "runner_notes": []}
            ],
            "pitching_stints": [],
            "fielding_plays": [],
            "baserunning_plays": [],
        },
    }
    game = _make_sample_game(
        match_id=301,
        videos=[{"video_id": vid, "sort_order": 0, "duration_sec": 3600}],
        half_innings=half_innings,
        players=players,
    )
    mf = {
        "source": vid,
        "clips": [
            {"inning_half_guess": "1上", "official_batter": "王〇明", "batter_enter_sec": 10.0, "clip_start_sec": 20.0, "clip_end_sec": 30.0},
            {"inning_half_guess": "1上", "official_batter": "林〇華", "batter_enter_sec": 120.0, "clip_start_sec": 130.0, "clip_end_sec": 140.0},
        ],
        "non_pa_event_anchors": {
            "1上": [{"text": "盜二壘成功", "start_sec": 60.0, "end_sec": 68.0}],
        },
    }
    clips, skipped = clips_manifest.align_game_from_manifests(game, {vid: (Path("m.json"), mf)})
    assert skipped == set()
    br_clips = {(c["event_index"]): c for c in clips if c["clip_type"] == "baserunning"}
    assert br_clips[2]["align_method"] == "gemini_manifest"
    assert br_clips[2]["confidence"] == "high"
    assert br_clips[2]["start_sec"] == 55  # 60 - 5
    assert br_clips[3]["align_method"] == "gemini_manifest_interp"
    assert br_clips[3]["confidence"] == "medium"
    assert 68 <= br_clips[3]["start_sec"] <= 120
