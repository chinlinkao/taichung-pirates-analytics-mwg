"""離線單元測試：Colab 重辨識前後成果分析與 YouTube Cookies 驗證 (tests/test_analyze_colab_realign.py)。"""

from __future__ import annotations

import csv
import hashlib
import json
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.analyze_colab_realign import (  # noqa: E402
    analyze_databases,
    detect_batting_monotonicity_violations,
    export_diff_csv,
    render_markdown_report,
    scan_cache_health,
)
from scripts.export_yt_cookies import verify_cookies_file  # noqa: E402
from src.db import init_db  # noqa: E402


def _seed_test_db(db_path: Path, clips: list[tuple]) -> None:
    """建立含真實外鍵與資料表結構之測試 SQLite 資料庫。"""
    init_db(db_path)
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys = ON;")
    with conn:
        conn.execute(
            "INSERT INTO leagues (league_id, league_title, year, season, tournament_type, age_group, division) "
            "VALUES (468, '測試聯賽', 2026, '秋季', '例行賽', 'U10', '大聯盟')"
        )
        conn.execute(
            "INSERT INTO teams (team_id, league_id, team_name, team_group, source_url) "
            "VALUES (1, 468, '台中小海盜', '海盜本隊', 'https://myscore.games/team/1')"
        )
        for uid in ("高〇展_2015-10", "蔡〇宇_2015-11"):
            conn.execute(
                "INSERT INTO players (player_uid, masked_name, birth_ym) VALUES (?, ?, ?)",
                (uid, uid.split("_")[0], uid.split("_")[1]),
            )
        conn.execute(
            "INSERT INTO matches (id, team_id, league_id, match_date, match_date_iso, match_time, away_team, home_team) "
            "VALUES (2353, 1, 468, '11/21', '2026-11-21', '09:00', '台中小海盜', '健行小牛')"
        )
        conn.execute(
            "INSERT INTO matches (id, team_id, league_id, match_date, match_date_iso, match_time, away_team, home_team) "
            "VALUES (2354, 1, 468, '11/21', '2026-11-21', '11:00', '東海河馬', '台中小海盜')"
        )
        for vid in ("vid_A", "vid_B"):
            conn.execute(
                "INSERT INTO youtube_videos (video_id, channel_id, channel_handle, title, url, duration_sec) "
                "VALUES (?, 'ch1', '@pirates', 'Test Match', ?, 5400)",
                (vid, f"https://www.youtube.com/watch?v={vid}"),
            )
        conn.executemany(
            """
            INSERT INTO player_video_clips (
                match_id, player_uid, video_id, clip_type, inning, half_side,
                event_index, label_short, event_detail, start_sec, align_method, confidence
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            clips,
        )
    conn.close()


def test_transition_matrix_breakdown_and_immutability(tmp_path: Path) -> None:
    before_db = tmp_path / "before.db"
    after_db = tmp_path / "after.db"

    before_clips = [
        # 1) low -> high (batting)
        (2353, "高〇展_2015-10", "vid_A", "batting", 1, "TOP", 1, "一安", "1B", 100, "bracket_interp", "low"),
        # 2) medium -> high (fielding)
        (2353, "高〇展_2015-10", "vid_A", "fielding", 1, "BOT", 2, "接殺", "F8", 300, "scorebug_anchor_interp", "medium"),
        # 3) high -> high (unchanged, pitching)
        (2353, "蔡〇宇_2015-11", "vid_A", "pitching", 2, "BOT", 1, "三振", "K", 500, "scorebug_half_start", "high"),
        # 4) low -> medium (fielding, vlm_cv_refined, big shift)
        (2354, "蔡〇宇_2015-11", "vid_B", "fielding", 1, "TOP", 1, "刺殺", "6-3", 200, "asr_half_interp", "low"),
    ]
    after_clips = [
        (2353, "高〇展_2015-10", "vid_A", "batting", 1, "TOP", 1, "一安", "1B", 145, "dual_track", "high"),
        (2353, "高〇展_2015-10", "vid_A", "fielding", 1, "BOT", 2, "接殺", "F8", 312, "dual_track", "high"),
        (2353, "蔡〇宇_2015-11", "vid_A", "pitching", 2, "BOT", 1, "三振", "K", 500, "scorebug_half_start", "high"),
        (2354, "蔡〇宇_2015-11", "vid_B", "fielding", 1, "TOP", 1, "刺殺", "6-3", 285, "vlm_cv_refined", "medium"),
    ]

    _seed_test_db(before_db, before_clips)
    _seed_test_db(after_db, after_clips)

    before_sha = hashlib.sha256(before_db.read_bytes()).hexdigest()
    after_sha = hashlib.sha256(after_db.read_bytes()).hexdigest()

    res = analyze_databases(before_db, after_db, data_dir=None)

    # 確認唯讀查詢未更動原始 DB 檔案
    assert hashlib.sha256(before_db.read_bytes()).hexdigest() == before_sha
    assert hashlib.sha256(after_db.read_bytes()).hexdigest() == after_sha

    tm = res["transition_matrix"]
    assert tm["matrix"]["low"]["high"] == 1
    assert tm["matrix"]["medium"]["high"] == 1
    assert tm["matrix"]["high"]["high"] == 1
    assert tm["matrix"]["low"]["medium"] == 1
    assert tm["upgraded_count"] == 3
    assert tm["unchanged_count"] == 1
    assert tm["downgraded_count"] == 0

    cs = res["confidence_summary"]
    assert cs["overall"]["before"] == {"high": 1, "medium": 1, "low": 2, "total": 4}
    assert cs["overall"]["after"] == {"high": 3, "medium": 1, "low": 0, "total": 4}
    assert cs["by_type"]["batting"]["after"]["high"] == 1
    assert cs["by_type"]["fielding"]["after"]["high"] == 1
    assert cs["by_type"]["pitching"]["after"]["high"] == 1

    methods = {m["align_method"]: m for m in res["align_method_stats"]}
    assert methods["dual_track"] == {"align_method": "dual_track", "before": 0, "after": 2, "delta": 2}
    assert methods["vlm_cv_refined"] == {"align_method": "vlm_cv_refined", "before": 0, "after": 1, "delta": 1}
    assert res["meta"]["changed_count"] == 3


def test_protected_anchor_violation_and_monotonicity_audit(tmp_path: Path) -> None:
    before_db = tmp_path / "before.db"
    after_db = tmp_path / "after.db"

    before_clips = [
        (2353, "高〇展_2015-10", "vid_A", "batting", 1, "TOP", 1, "一安", "1B", 200, "dual_track", "high"),
        (2353, "蔡〇宇_2015-11", "vid_A", "batting", 1, "TOP", 2, "保送", "BB", 240, "manual_override", "high"),
    ]
    after_clips = [
        # 違規1：dual_track 被 VLM 覆寫且降級為 medium
        (2353, "高〇展_2015-10", "vid_A", "batting", 1, "TOP", 1, "一安", "1B", 260, "vlm_fallback", "medium"),
        # 違規2：manual_override 降級為 low，且 start_sec=190 比前一棒 260 倒退 70s (>30s)
        (2353, "蔡〇宇_2015-11", "vid_A", "batting", 1, "TOP", 2, "保送", "BB", 190, "asr_half_interp", "low"),
    ]

    _seed_test_db(before_db, before_clips)
    _seed_test_db(after_db, after_clips)

    res = analyze_databases(before_db, after_db, data_dir=None)
    audit = res["audit"]
    assert len(audit["protected_vlm_overwrites"]) == 1
    assert audit["protected_vlm_overwrites"][0]["before_align_method"] == "dual_track"
    assert audit["protected_vlm_overwrites"][0]["after_align_method"] == "vlm_fallback"

    assert len(audit["protected_downgrades"]) == 2
    assert len(audit["before_monotonicity_violations"]) == 0
    assert len(audit["after_monotonicity_violations"]) == 1
    assert audit["after_monotonicity_violations"][0]["drop_sec"] == 70


def test_detect_monotonicity_ignores_small_jitter() -> None:
    clips = [
        {"match_id": 1, "video_id": "v1", "clip_type": "batting", "inning": 1, "half_side": "TOP", "event_index": 1, "player_uid": "p1", "start_sec": 300, "align_method": "dual_track", "confidence": "high"},
        # 僅倒退 15s (<= 30s)，不視為違規
        {"match_id": 1, "video_id": "v1", "clip_type": "batting", "inning": 1, "half_side": "TOP", "event_index": 2, "player_uid": "p2", "start_sec": 285, "align_method": "dual_track", "confidence": "high"},
        # 倒退 45s (> 30s)，視為違規
        {"match_id": 1, "video_id": "v1", "clip_type": "batting", "inning": 2, "half_side": "TOP", "event_index": 1, "player_uid": "p1", "start_sec": 255, "align_method": "asr_half_interp", "confidence": "low"},
    ]
    viol = detect_batting_monotonicity_violations(clips, threshold_sec=30)
    assert len(viol) == 1
    assert viol[0]["drop_sec"] == 45


def test_match_ids_filter_cache_health_and_exports(tmp_path: Path) -> None:
    before_db = tmp_path / "before.db"
    after_db = tmp_path / "after.db"
    _seed_test_db(
        before_db,
        [
            (2353, "高〇展_2015-10", "vid_A", "batting", 1, "TOP", 1, "一安", "1B", 100, "bracket_interp", "low"),
            (2354, "蔡〇宇_2015-11", "vid_B", "fielding", 1, "TOP", 1, "刺殺", "6-3", 200, "asr_half_interp", "low"),
        ],
    )
    _seed_test_db(
        after_db,
        [
            (2353, "高〇展_2015-10", "vid_A", "batting", 1, "TOP", 1, "一安", "1B", 180, "dual_track", "high"),
            (2354, "蔡〇宇_2015-11", "vid_B", "fielding", 1, "TOP", 1, "刺殺", "6-3", 280, "vlm_cv_refined", "medium"),
        ],
    )

    data_dir = tmp_path / "data"
    (data_dir / "transcripts").mkdir(parents=True)
    (data_dir / "vlm_cache").mkdir(parents=True)
    (data_dir / "video_timelines").mkdir(parents=True)

    (data_dir / "transcripts" / "vid_A.json").write_text(
        json.dumps({"video_id": "vid_A", "model": "large-v3-turbo", "windows": [[0, 1200], [1500, 2100]]}),
        encoding="utf-8",
    )
    (data_dir / "vlm_cache" / "vid_B.json").write_text(
        json.dumps({"windows": {"0_900_v3": {"prompt_version": "v3"}, "900_1800_v2": {"prompt_version": "v2"}}}),
        encoding="utf-8",
    )
    (data_dir / "video_timelines" / "vid_A.json").write_text("{}", encoding="utf-8")

    ch = scan_cache_health(data_dir)
    assert ch["transcripts"]["files"] == 1
    assert ch["transcripts"]["models"] == {"large-v3-turbo": 1}
    assert ch["transcripts"]["total_covered_sec"] == 1800
    assert ch["vlm_cache"]["window_versions"] == {"v2": 1, "v3": 1}
    assert ch["video_timelines"]["files"] == 1

    # 僅篩選 match_id=2353
    res_filtered = analyze_databases(before_db, after_db, data_dir=data_dir, match_ids=[2353])
    assert res_filtered["meta"]["before_match_count"] == 1
    assert res_filtered["meta"]["changed_count"] == 1
    assert res_filtered["diff_rows"][0]["match_id"] == 2353

    # 完整報告與 utf-8-sig CSV 驗證
    res_all = analyze_databases(before_db, after_db, data_dir=data_dir)
    md = render_markdown_report(res_all, top_n=10)
    assert "Colab 三軌重新辨識 Before vs After 成果分析報告" in md
    assert "https://www.youtube.com/watch?v=vid_A&t=180s" in md
    assert "large-v3-turbo" in md
    assert "清單 A：`low → high` 大幅升級抽檢" in md
    assert "清單 B：VLM 盲區變動抽檢" in md
    assert "清單 C：警示與大位移" in md

    csv_path = tmp_path / "diff.csv"
    export_diff_csv(res_all["diff_rows"], csv_path)
    raw_bytes = csv_path.read_bytes()
    assert raw_bytes.startswith(b"\xef\xbb\xbf")
    with open(csv_path, mode="r", newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 2
    assert rows[0]["delta_sec"] == "80"


def test_verify_cookies_file_validation_and_secret_redaction(tmp_path: Path) -> None:
    missing = verify_cookies_file(tmp_path / "missing.txt")
    assert not missing["valid"]

    empty = tmp_path / "empty.txt"
    empty.write_text("", encoding="utf-8")
    assert not verify_cookies_file(empty)["valid"]

    non_yt = tmp_path / "other.txt"
    non_yt.write_text(
        "# Netscape HTTP Cookie File\n.example.com\tTRUE\t/\tTRUE\t1900000000\tSID\tsecret123\n",
        encoding="utf-8",
    )
    res_non_yt = verify_cookies_file(non_yt)
    assert not res_non_yt["valid"]
    assert res_non_yt["youtube_cookies"] == 0

    secret_val = "SUPER_SECRET_COOKIE_VALUE_DO_NOT_LEAK"
    valid_yt = tmp_path / "cookies.txt"
    valid_yt.write_text(
        "# Netscape HTTP Cookie File\n"
        f".youtube.com\tTRUE\t/\tTRUE\t1900000000\tSAPISID\t{secret_val}\n"
        "#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t1900000000\tLOGIN_INFO\tanother_secret\n",
        encoding="utf-8",
    )
    res_ok = verify_cookies_file(valid_yt)
    assert res_ok["valid"] is True
    assert res_ok["has_header"] is True
    assert res_ok["youtube_cookies"] == 2
    assert res_ok["auth_cookie_names_found"] == ["LOGIN_INFO", "SAPISID"]
    # 確認驗證回傳物件絕不含 Cookie 明文數值
    serialized = json.dumps(res_ok, ensure_ascii=False)
    assert secret_val not in serialized
    assert "another_secret" not in serialized
