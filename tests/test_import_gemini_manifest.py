"""Gemini `pa_clips_manifest.json` 批次校準匯入腳本離線單元測試 (tests/test_import_gemini_manifest.py)。"""

from __future__ import annotations

import csv
import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.db import get_db_connection, init_db
from src.import_gemini_manifest import (
    GEMINI_NOTE_PREFIX,
    discover_manifest_paths,
    extract_youtube_video_id,
    normalize_half_label,
    run_import,
)


def _seed_base_db(db_path: Path, *, match_id: int = 157, video_id: str = "XegkC7ILcrs") -> None:
    """建立含基本球隊、球員、比賽與影片關聯之獨立測試資料庫。"""
    init_db(db_path)
    conn = get_db_connection(db_path)
    try:
        with conn:
            conn.execute(
                """
                INSERT INTO leagues (league_id, league_title, year, season, tournament_type, age_group, division)
                VALUES (468, '臺中U12小聯盟', 2026, '秋季', '例行賽', 'U12', '小聯盟')
                """
            )
            conn.execute(
                """
                INSERT INTO teams (team_id, league_id, team_name, team_group, source_url)
                VALUES (4019, 468, '台中小海盜(黑)', '黑隊', 'https://myscore.games/team/4019')
                """
            )
            for uid, name in [
                ("曾〇瑞_2015-07", "曾〇瑞"),
                ("高〇展_2015-10", "高〇展"),
                ("楊〇皜_2015-06", "楊〇皜"),
                ("林〇恩_2015-03", "林〇恩"),
                ("羅〇宣_2014-12", "羅〇宣"),
                ("陳〇翔_2015-01", "陳〇翔"),
            ]:
                conn.execute(
                    "INSERT INTO players (player_uid, masked_name, birth_ym) VALUES (?, ?, ?)",
                    (uid, name, uid.split("_")[1]),
                )
            conn.execute(
                """
                INSERT INTO matches (
                    id, team_id, league_id, match_date, match_date_iso, match_time,
                    away_team, home_team, away_score, home_score
                ) VALUES (?, 4019, 468, '10/26', '2026-10-26', '11:00', '台中小海盜(黑)', '台中仁美M', 6, 9)
                """,
                (match_id,),
            )
            conn.execute(
                """
                INSERT INTO youtube_videos (video_id, channel_id, channel_handle, title, url, duration_sec, is_match_video)
                VALUES (?, 'UC_TEST', '@test', '測試賽事影片', ?, 4800, 1)
                """,
                (video_id, f"https://www.youtube.com/watch?v={video_id}"),
            )
            conn.execute(
                "INSERT INTO match_videos (match_id, video_id, label, sort_order) VALUES (?, ?, '比賽影片', 0)",
                (match_id, video_id),
            )
    finally:
        conn.close()


def test_extract_youtube_video_id_variants() -> None:
    """驗證各類 YouTube 網址與純 ID 字串之 video_id 解析。"""
    assert extract_youtube_video_id("https://www.youtube.com/watch?v=XegkC7ILcrs") == "XegkC7ILcrs"
    assert extract_youtube_video_id("https://youtu.be/MXqvlJCIw-g?t=120") == "MXqvlJCIw-g"
    assert extract_youtube_video_id("https://www.youtube.com/live/akXKpIQUDTM?feature=share") == "akXKpIQUDTM"
    assert extract_youtube_video_id("https://www.youtube.com/shorts/AbCdEf12345") == "AbCdEf12345"
    assert extract_youtube_video_id("XegkC7ILcrs") == "XegkC7ILcrs"
    assert extract_youtube_video_id("https://example.com/video") is None
    assert extract_youtube_video_id("") is None


def test_normalize_half_label_variants() -> None:
    """驗證中英文半局格式正規化。"""
    assert normalize_half_label("1上") == (1, "TOP")
    assert normalize_half_label("1局上") == (1, "TOP")
    assert normalize_half_label("4下") == (4, "BOT")
    assert normalize_half_label("4局下") == (4, "BOT")
    assert normalize_half_label("2T") == (2, "TOP")
    assert normalize_half_label("2B") == (2, "BOT")
    assert normalize_half_label("3TOP") == (3, "TOP")
    assert normalize_half_label("invalid") is None


def test_modern_manifest_dp_alignment_with_missing_pa(tmp_path: Path) -> None:
    """新版 manifest 含 official_batter 且半局數量略有出入時，DP 應對齊其餘打席不致整體錯位。"""
    db_path = tmp_path / "test.db"
    _seed_base_db(db_path)
    conn = get_db_connection(db_path)
    try:
        with conn:
            # DB 2局上 有 3 個打席：林〇恩(#1)、楊〇皜(#3)、陳〇翔(#7)
            for eidx, uid, name, start_s, method in [
                (1, "林〇恩_2015-03", "林〇恩", 1040, "scorebug_anchor_interp"),
                (3, "楊〇皜_2015-06", "楊〇皜", 1066, "dual_track"),
                (7, "陳〇翔_2015-01", "陳〇翔", 1345, "dual_track"),
            ]:
                conn.execute(
                    """
                    INSERT INTO match_events (match_id, inning, half_side, event_index, event_type, batter_uid, batter_name, event_text)
                    VALUES (157, 2, 'TOP', ?, 'pa', ?, ?, ?)
                    """,
                    (eidx, uid, name, f"{name}打擊"),
                )
                conn.execute(
                    """
                    INSERT INTO player_video_clips (
                        match_id, player_uid, video_id, clip_type, inning, half_side, event_index,
                        label_short, event_detail, start_sec, align_method, confidence
                    ) VALUES (157, ?, 'XegkC7ILcrs', 'batting', 2, 'TOP', ?, '安打', ?, ?, ?, 'high')
                    """,
                    (uid, eidx, f"{name}打擊", start_s, method),
                )
    finally:
        conn.close()

    # Manifest 中漏掉第 2 棒 楊〇皜，只有 林〇恩（偏晚需修）與 陳〇翔（準確免修）
    manifest = {
        "source": "https://www.youtube.com/watch?v=XegkC7ILcrs",
        "clips": [
            {
                "pa_id": "PA_09",
                "inning_half_guess": "2上",
                "official_batter": "林〇恩",
                "batter_enter_sec": 996,
                "clip_start_sec": 1020.0,
                "clip_end_sec": 1030.5,
            },
            {
                "pa_id": "PA_12",
                "inning_half_guess": "2上",
                "official_batter": "陳〇翔",
                "batter_enter_sec": 1332,
                "clip_start_sec": 1387.0,
                "clip_end_sec": 1399.0,
            },
        ],
    }
    mp = tmp_path / "pa_clips_manifest.json"
    mp.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

    summaries = run_import(
        [mp],
        db_path=db_path,
        overrides_csv=tmp_path / "overrides.csv",
        apply=False,
    )
    assert len(summaries) == 1
    s = summaries[0]
    assert s.matched_events == 2
    assert any("[PARTIAL_HALF]" in w for w in s.warnings)
    assert len(s.updates) == 1
    assert s.updates[0].player_uid == "林〇恩_2015-03"
    assert s.updates[0].target_sec == 996
    assert s.kept_accurate == 1  # 陳〇翔準確保留


def test_legacy_manifest_without_official_batter_skips_mismatched_half(tmp_path: Path) -> None:
    """舊版 manifest 無 official_batter：同數量可順序對齊，數量不符則安全跳過並警告。"""
    db_path = tmp_path / "test.db"
    _seed_base_db(db_path, match_id=97, video_id="akXKpIQUDTM")
    conn = get_db_connection(db_path)
    try:
        with conn:
            # 1上 2 個 PA（同數可對齊）
            for eidx, uid, name, cur_s in [
                (1, "曾〇瑞_2015-07", "曾〇瑞", 200),
                (2, "高〇展_2015-10", "高〇展", 220),
            ]:
                conn.execute(
                    """
                    INSERT INTO match_events (match_id, inning, half_side, event_index, event_type, batter_uid, batter_name, event_text)
                    VALUES (97, 1, 'TOP', ?, 'pa', ?, ?, ?)
                    """,
                    (eidx, uid, name, f"{name}打擊"),
                )
                conn.execute(
                    """
                    INSERT INTO player_video_clips (
                        match_id, player_uid, video_id, clip_type, inning, half_side, event_index,
                        label_short, event_detail, start_sec, align_method, confidence
                    ) VALUES (97, ?, 'akXKpIQUDTM', 'batting', 1, 'TOP', ?, '安打', ?, ?, 'dual_track', 'high')
                    """,
                    (uid, eidx, f"{name}打擊", cur_s),
                )
            # 2上 DB 有 2 個 PA，但 manifest 只有 1 個 -> 必須跳過
            for eidx, uid, name in [(1, "林〇恩_2015-03", "林〇恩"), (2, "陳〇翔_2015-01", "陳〇翔")]:
                conn.execute(
                    """
                    INSERT INTO match_events (match_id, inning, half_side, event_index, event_type, batter_uid, batter_name, event_text)
                    VALUES (97, 2, 'TOP', ?, 'pa', ?, ?, ?)
                    """,
                    (eidx, uid, name, f"{name}打擊"),
                )
                conn.execute(
                    """
                    INSERT INTO player_video_clips (
                        match_id, player_uid, video_id, clip_type, inning, half_side, event_index,
                        label_short, event_detail, start_sec, align_method, confidence
                    ) VALUES (97, ?, 'akXKpIQUDTM', 'batting', 2, 'TOP', ?, '安打', ?, 999, 'dual_track', 'high')
                    """,
                    (uid, eidx, f"{name}打擊"),
                )
    finally:
        conn.close()

    manifest = {
        "source": "https://www.youtube.com/watch?v=akXKpIQUDTM",
        "clips": [
            {"pa_id": "PA_01", "inning_half_guess": "1局上", "clip_start_sec": 120.0, "clip_end_sec": 135.0},
            {"pa_id": "PA_02", "inning_half_guess": "1局上", "clip_start_sec": 230.0, "clip_end_sec": 245.0},
            {"pa_id": "PA_03", "inning_half_guess": "2局上", "clip_start_sec": 500.0, "clip_end_sec": 515.0},
        ],
    }
    mp = tmp_path / "pa_clips_manifest.json"
    mp.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

    summaries = run_import([mp], db_path=db_path, overrides_csv=tmp_path / "overrides.csv", apply=False)
    s = summaries[0]
    assert any("[SKIP_HALF]" in w and "2上" in w for w in s.warnings)
    assert len(s.updates) == 1
    assert s.updates[0].inning == 1
    assert s.updates[0].event_index == 1
    assert s.updates[0].target_sec == 115  # 120 - 5 pre-roll


def test_calibrate_anti_regression_non_pa_and_pitching_skip(tmp_path: Path) -> None:
    """驗證 calibrate 防退化（長打席起點不退化、too_early/too_late 觸發）、non_pa_event_anchors 與 pitching 跳過。"""
    db_path = tmp_path / "test.db"
    _seed_base_db(db_path)
    conn = get_db_connection(db_path)
    try:
        with conn:
            # 1上 PA#2 偏晚 (194 > 144+2)
            # 2上 PA#1(林〇恩) 準確 (1010 <= 1020+2)、PA#3(楊〇皜) 落在長打席起點 (1066 < enter=1128 但 >= prev_end 1030.5 - 15) -> 不退化!
            # 2上 PA#6(高〇展) 偏早落入前打席之前 (1150 < 1197 - 15) -> too_early!
            events = [
                (1, "TOP", 2, "pa", "曾〇瑞_2015-07", "曾〇瑞", "曾〇瑞打擊出一壘安打"),
                (2, "TOP", 1, "pa", "林〇恩_2015-03", "林〇恩", "林〇恩打擊出內野安打"),
                (2, "TOP", 3, "pa", "楊〇皜_2015-06", "楊〇皜", "楊〇皜打擊出二壘安打"),
                (2, "TOP", 6, "pa", "高〇展_2015-10", "高〇展", "高〇展滾地出局"),
                (1, "BOT", 1, "pitch_change", None, None, "先發：投手羅〇宣(2)"),
                (1, "BOT", 2, "pa", None, "黃〇胤", "黃〇胤飛球遭投手接殺"),
                (1, "BOT", 11, "runner", None, None, "壘上跑者吳〇頵在本壘遭到捕手觸殺出局"),
            ]
            for inn, hs, eidx, etype, buid, bname, etxt in events:
                conn.execute(
                    """
                    INSERT INTO match_events (match_id, inning, half_side, event_index, event_type, batter_uid, batter_name, event_text)
                    VALUES (157, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (inn, hs, eidx, etype, buid, bname, etxt),
                )

            clips = [
                ("曾〇瑞_2015-07", "batting", 1, "TOP", 2, 194, "vlm_cv_refined", "high"),
                ("林〇恩_2015-03", "batting", 2, "TOP", 1, 1010, "dual_track", "high"),
                ("楊〇皜_2015-06", "batting", 2, "TOP", 3, 1066, "dual_track", "high"),
                ("高〇展_2015-10", "batting", 2, "TOP", 6, 1150, "dual_track", "high"),
                ("羅〇宣_2014-12", "pitching", 1, "BOT", 1, 413, "scorebug_half_start", "high"),
                ("羅〇宣_2014-12", "fielding", 1, "BOT", 2, 451, "scorebug_anchor", "high"),
                ("陳〇翔_2015-01", "fielding", 1, "BOT", 11, 859, "scorebug_anchor_interp", "medium"),
            ]
            for uid, ct, inn, hs, eidx, ssec, am, conf in clips:
                conn.execute(
                    """
                    INSERT INTO player_video_clips (
                        match_id, player_uid, video_id, clip_type, inning, half_side, event_index,
                        label_short, event_detail, start_sec, align_method, confidence
                    ) VALUES (157, ?, 'XegkC7ILcrs', ?, ?, ?, ?, '測試', '測試事件', ?, ?, ?)
                    """,
                    (uid, ct, inn, hs, eidx, ssec, am, conf),
                )
    finally:
        conn.close()

    manifest = {
        "source": "https://www.youtube.com/watch?v=XegkC7ILcrs",
        "non_pa_event_anchors": {
            "1下": [
                {
                    "text": "壘上跑者吳〇頵在本壘遭到捕手觸殺出局",
                    "start_sec": 836.0,
                    "end_sec": 848.0,
                }
            ]
        },
        "clips": [
            {
                "pa_id": "PA_01",
                "inning_half_guess": "1上",
                "official_batter": "曾〇瑞",
                "batter_enter_sec": 137.0,
                "clip_start_sec": 144.0,
                "clip_end_sec": 158.5,
            },
            {
                "pa_id": "PA_04",
                "inning_half_guess": "1下",
                "official_batter": "黃〇胤",
                "batter_enter_sec": 384.0,
                "clip_start_sec": 442.0,
                "clip_end_sec": 451.0,
            },
            {
                "pa_id": "PA_09",
                "inning_half_guess": "2上",
                "official_batter": "林〇恩",
                "batter_enter_sec": 996.0,
                "clip_start_sec": 1020.0,
                "clip_end_sec": 1030.5,
            },
            {
                "pa_id": "PA_10",
                "inning_half_guess": "2上",
                "official_batter": "楊〇皜",
                "batter_enter_sec": 1128.0,
                "clip_start_sec": 1180.0,
                "clip_end_sec": 1197.0,
            },
            {
                "pa_id": "PA_11",
                "inning_half_guess": "2上",
                "official_batter": "高〇展",
                "batter_enter_sec": 1260.0,
                "clip_start_sec": 1322.0,
                "clip_end_sec": 1331.0,
            },
        ],
    }
    mp = tmp_path / "pa_clips_manifest.json"
    mp.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

    summaries = run_import([mp], db_path=db_path, overrides_csv=tmp_path / "overrides.csv", apply=False)
    s = summaries[0]

    assert s.skipped_pitching == 0  # pitch_change 非 PA，不被 PA 掃到；若在 non_pa 也會跳過
    assert s.kept_accurate == 2  # 林〇恩 與 楊〇皜(1066s) 都不被退化覆寫
    update_map = {(u.clip_type, u.inning, u.half_side, u.event_index): u for u in s.updates}
    assert set(update_map.keys()) == {
        ("batting", 1, "TOP", 2),
        ("batting", 2, "TOP", 6),
        ("fielding", 1, "BOT", 2),
        ("fielding", 1, "BOT", 11),
    }
    assert update_map[("batting", 1, "TOP", 2)].target_sec == 137
    assert update_map[("batting", 1, "TOP", 2)].reason == "too_late"
    assert update_map[("batting", 2, "TOP", 6)].target_sec == 1260
    assert update_map[("batting", 2, "TOP", 6)].reason == "too_early"
    assert update_map[("fielding", 1, "BOT", 2)].target_sec == 437
    assert update_map[("fielding", 1, "BOT", 11)].target_sec == 831


def test_idempotent_overrides_csv_preserves_manual_and_applies_to_db(tmp_path: Path) -> None:
    """驗證冪等合併 player_clip_overrides.csv (utf-8-sig)、保護純人工列與精準更新 DB。"""
    db_path = tmp_path / "test.db"
    _seed_base_db(db_path)
    conn = get_db_connection(db_path)
    try:
        with conn:
            for eidx, uid, name, ssec in [
                (2, "曾〇瑞_2015-07", "曾〇瑞", 194),
                (4, "高〇展_2015-10", "高〇展", 232),
                (5, "楊〇皜_2015-06", "楊〇皜", 278),
            ]:
                conn.execute(
                    """
                    INSERT INTO match_events (match_id, inning, half_side, event_index, event_type, batter_uid, batter_name, event_text)
                    VALUES (157, 1, 'TOP', ?, 'pa', ?, ?, ?)
                    """,
                    (eidx, uid, name, f"{name}打擊"),
                )
                conn.execute(
                    """
                    INSERT INTO player_video_clips (
                        match_id, player_uid, video_id, clip_type, inning, half_side, event_index,
                        label_short, event_detail, start_sec, align_method, confidence
                    ) VALUES (157, ?, 'XegkC7ILcrs', 'batting', 1, 'TOP', ?, '打擊', ?, ?, 'vlm_cv_refined', 'medium')
                    """,
                    (uid, eidx, f"{name}打擊", ssec),
                )
            # 測試 pitching 跳過（用 non_pa_event_anchors 觸發到同 event_index）
            conn.execute(
                """
                INSERT INTO match_events (match_id, inning, half_side, event_index, event_type, event_text)
                VALUES (157, 1, 'BOT', 1, 'pitch_change', '先發：投手羅〇宣(2)')
                """
            )
            conn.execute(
                """
                INSERT INTO player_video_clips (
                    match_id, player_uid, video_id, clip_type, inning, half_side, event_index,
                    label_short, event_detail, start_sec, align_method, confidence
                ) VALUES (157, '羅〇宣_2014-12', 'XegkC7ILcrs', 'pitching', 1, 'BOT', 1, '先發', '先發投球', 413, 'scorebug_half_start', 'high')
                """
            )
    finally:
        conn.close()

    # 預先寫入：1 筆其他場次列、1 筆純人工覆寫（高〇展）、1 筆舊的 [gemini_manifest] 列（曾〇瑞）
    ov_csv = tmp_path / "player_clip_overrides.csv"
    with open(ov_csv, mode="w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow(["match_id", "player_uid", "clip_type", "inning", "half_side", "event_index", "video_id", "start_sec", "note"])
        writer.writerow([99, "他場球員_2015-01", "batting", 1, "TOP", 1, "OTHERVID123", 100, "人工微調"])
        writer.writerow([157, "高〇展_2015-10", "batting", 1, "TOP", 4, "XegkC7ILcrs", 170, "人工親手校準"])
        writer.writerow([157, "曾〇瑞_2015-07", "batting", 1, "TOP", 2, "XegkC7ILcrs", 140, f"{GEMINI_NOTE_PREFIX} 舊版測試"])

    manifest = {
        "source": "https://www.youtube.com/watch?v=XegkC7ILcrs",
        "non_pa_event_anchors": {
            "1下": [{"text": "先發：投手羅〇宣(2)", "start_sec": 300.0, "end_sec": 310.0}]
        },
        "clips": [
            {"pa_id": "PA_01", "inning_half_guess": "1上", "official_batter": "曾〇瑞", "batter_enter_sec": 137.0, "clip_start_sec": 144.0, "clip_end_sec": 158.5},
            {"pa_id": "PA_02", "inning_half_guess": "1上", "official_batter": "高〇展", "batter_enter_sec": 166.0, "clip_start_sec": 190.5, "clip_end_sec": 201.0},
            {"pa_id": "PA_03", "inning_half_guess": "1上", "official_batter": "楊〇皜", "batter_enter_sec": 264.0, "clip_start_sec": 286.5, "clip_end_sec": 296.5},
        ],
    }
    mp = tmp_path / "pa_clips_manifest.json"
    mp.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

    # 第一次執行 --apply：更新既有的 [gemini_manifest] 列 (140 -> 137) 且保護純人工列
    s1 = run_import(
        [mp],
        db_path=db_path,
        overrides_csv=ov_csv,
        apply=True,
        no_export=True,
    )[0]
    assert s1.skipped_pitching == 1
    assert s1.skipped_manual == 1
    assert len(s1.updates) == 1
    assert s1.updates[0].player_uid == "曾〇瑞_2015-07"

    # 第二次重複執行 --apply（冪等驗證）：DB 已是 137s，無須再改動
    s2 = run_import(
        [mp],
        db_path=db_path,
        overrides_csv=ov_csv,
        apply=True,
        no_export=True,
    )[0]
    assert s2.skipped_pitching == 1
    assert s2.skipped_manual == 1
    assert s2.kept_accurate == 2
    assert len(s2.updates) == 0

    # 驗證 CSV 含 BOM、共 3 筆資料列且無重複
    raw_bytes = ov_csv.read_bytes()
    assert raw_bytes.startswith(b"\xef\xbb\xbf")
    with open(ov_csv, mode="r", newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 3
    by_uid = {r["player_uid"]: r for r in rows}
    assert by_uid["他場球員_2015-01"]["start_sec"] == "100"
    assert by_uid["高〇展_2015-10"]["start_sec"] == "170"  # 純人工列未被覆蓋
    assert by_uid["曾〇瑞_2015-07"]["start_sec"] == "137"  # [gemini_manifest] 列已更新且無重複

    # 驗證 DB 只精準更新曾〇瑞，其餘片段保持原狀
    conn = get_db_connection(db_path)
    try:
        db_rows = {
            r["player_uid"]: dict(r)
            for r in conn.execute("SELECT * FROM player_video_clips WHERE match_id=157").fetchall()
        }
        assert db_rows["曾〇瑞_2015-07"]["start_sec"] == 137
        assert db_rows["曾〇瑞_2015-07"]["align_method"] == "manual_override"
        assert db_rows["曾〇瑞_2015-07"]["confidence"] == "high"
        # 未納入 updates 的片段維持原值
        assert db_rows["楊〇皜_2015-06"]["start_sec"] == 278
        assert db_rows["楊〇皜_2015-06"]["align_method"] == "vlm_cv_refined"
        assert db_rows["羅〇宣_2014-12"]["start_sec"] == 413
    finally:
        conn.close()


def test_lightweight_import_without_heavy_cv_deps() -> None:
    """模擬 GitHub Actions 輕量環境，驗證匯入模組無須 cv2 / numpy / pypinyin。"""
    repo_root = Path(__file__).resolve().parent.parent
    code = (
        "import sys; "
        "sys.modules['cv2']=None; sys.modules['numpy']=None; "
        "sys.modules['pypinyin']=None; sys.modules['src.clips_pipeline']=None; "
        "import src.import_gemini_manifest as m; "
        "assert hasattr(m, 'ensure_overrides_template'); "
        "print('LIGHTWEIGHT_OK')"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=True,
    )
    assert "LIGHTWEIGHT_OK" in proc.stdout


def test_discover_supports_video_id_cache_and_ignores_index(tmp_path: Path) -> None:
    """驗證 discover_manifest_paths 同時支援 `{video_id}.json` 快取檔與 `pa_clips_manifest.json`。"""
    cache_dir = tmp_path / "gemini_manifests"
    sub_dir = tmp_path / "raw_sub"
    cache_dir.mkdir()
    sub_dir.mkdir()

    vid_json = cache_dir / "XegkC7ILcrs.json"
    vid_json.write_text("{}", encoding="utf-8")
    (cache_dir / "manifest_index.json").write_text("{}", encoding="utf-8")
    (cache_dir / "XegkC7ILcrs.json.tmp.123").write_text("{}", encoding="utf-8")
    (cache_dir / ".hidden.json").write_text("{}", encoding="utf-8")
    pa_json = sub_dir / "pa_clips_manifest.json"
    pa_json.write_text("{}", encoding="utf-8")

    found = discover_manifest_paths([tmp_path])
    assert sorted(p.name for p in found) == ["XegkC7ILcrs.json", "pa_clips_manifest.json"]


def test_run_import_allow_empty_and_corrupt_json_resilience(tmp_path: Path) -> None:
    """驗證 --allow-empty 安全處理空目錄與單檔損毀 JSON 容錯。"""
    missing_dir = tmp_path / "not_exists"
    assert run_import([missing_dir], db_path=tmp_path / "empty.db", allow_empty=True) == []

    db_path = tmp_path / "pirates.db"
    _seed_base_db(db_path, match_id=157, video_id="XegkC7ILcrs")
    conn = get_db_connection(db_path)
    try:
        with conn:
            conn.execute(
                """
                INSERT INTO match_events (match_id, inning, half_side, event_index, event_type, batter_name, event_text)
                VALUES (157, 1, 'TOP', 2, 'pa', '曾〇瑞', '曾〇瑞：安打')
                """
            )
            conn.execute(
                """
                INSERT INTO player_video_clips (
                    match_id, player_uid, video_id, clip_type, inning, half_side,
                    event_index, start_sec, label_short, event_detail, align_method, confidence
                ) VALUES (157, '曾〇瑞_2015-07', 'XegkC7ILcrs', 'batting', 1, 'TOP', 2, 180, '一安', '1上 曾〇瑞', 'asr_matched', 'medium')
                """
            )
    finally:
        conn.close()

    cache_dir = tmp_path / "gemini_manifests"
    cache_dir.mkdir()
    (cache_dir / "BadJson1234.json").write_text("{broken json", encoding="utf-8")
    (cache_dir / "XegkC7ILcrs.json").write_text(
        json.dumps(
            {
                "source": "https://www.youtube.com/watch?v=XegkC7ILcrs",
                "clips": [
                    {
                        "pa_id": "PA_01",
                        "inning_half_guess": "1上",
                        "official_batter": "曾〇瑞",
                        "batter_enter_sec": 137.0,
                        "clip_start_sec": 144.0,
                        "clip_end_sec": 158.5,
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    ov_csv = tmp_path / "overrides.csv"
    summaries = run_import(
        [cache_dir],
        db_path=db_path,
        overrides_csv=ov_csv,
        apply=True,
        no_export=True,
        allow_empty=True,
        continue_on_error=True,
    )
    assert len(summaries) == 2
    valid_s = [s for s in summaries if s.match_id == 157][0]
    bad_s = [s for s in summaries if s.match_id == -1][0]
    assert len(valid_s.updates) == 1
    assert valid_s.updates[0].target_sec == 137
    assert bad_s.warnings
