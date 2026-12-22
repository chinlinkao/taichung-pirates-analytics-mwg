"""測試 scripts/export_match_links.py 的場次歸併、狀態分類、格式與 CLI 篩選邏輯。"""

import csv
import json
import sqlite3
import sys
from pathlib import Path

import pytest

# 確保可匯入 src 與 scripts 模組
ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

from scripts.export_match_links import (  # noqa: E402
    build_gemini_prompt,
    export_match_links,
    get_readonly_connection,
    load_match_link_records,
    main as cli_main,
)
from src.db import get_db_connection, init_db  # noqa: E402


def _seed_test_db(db_path: Path) -> None:
    """建立包含單片、多片、缺片與海盜內戰重複列的測試 SQLite 資料庫。"""
    init_db(db_path)
    conn = get_db_connection(db_path)
    try:
        conn.execute(
            """
            INSERT INTO leagues (league_id, league_title, year, season, tournament_type, age_group, division)
            VALUES (468, '2026 就是棒全國社區棒球秋季聯賽 【臺中U12】小聯盟', 2026, '秋季', '例行賽', 'U12', '小聯盟')
            """
        )
        conn.executemany(
            """
            INSERT INTO teams (team_id, league_id, csv_row_no, team_name, team_group, source_url)
            VALUES (?, 468, ?, ?, ?, ?)
            """,
            [
                (1, 1, "台中小海盜(黑)", "黑隊", "https://myscore.games/team/1"),
                (2, 2, "台中小海盜(白)", "白隊", "https://myscore.games/team/2"),
            ],
        )

        # 場次 A：單一影片 (ready) - 與測試場次一致
        # 場次 B：海盜內戰雙視角重複列 (ready，應歸併為 1 場並保留雙 match_id)
        # 場次 C：多段影片 Part 1 / Part 2 (multi_video)
        # 場次 D：缺少影片 (missing_video)
        conn.executemany(
            """
            INSERT INTO matches (
                id, team_id, league_id, match_date, match_date_iso, match_time,
                away_team, home_team, away_score, home_score, boxscore_url, pbp_url
            )
            VALUES (?, ?, 468, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    155,
                    1,
                    "10/10",
                    "2026-10-10",
                    "09:30",
                    "台中戰狼",
                    "台中小海盜(黑)",
                    9,
                    10,
                    "https://myscore.games/show_record.php?id=9588&game_id=468",
                    "https://myscore.games/show_text.php?id=9588&game_id=468",
                ),
                (
                    83,
                    2,
                    "10/10",
                    "2026-10-10",
                    "08:00",
                    "台中小海盜(黑)",
                    "台中小海盜(白)",
                    6,
                    11,
                    "https://myscore.games/show_record.php?id=9587&game_id=468",
                    "https://myscore.games/show_text.php?id=9587&game_id=468",
                ),
                (
                    154,
                    1,
                    "10/10",
                    "2026-10-10",
                    "08:00",
                    "台中小海盜(黑)",
                    "台中小海盜(白)",
                    6,
                    11,
                    "https://myscore.games/show_record.php?id=9587&game_id=468",
                    "https://myscore.games/show_text.php?id=9587&game_id=468",
                ),
                (
                    200,
                    1,
                    "10/11",
                    "2026-10-11",
                    "10:00",
                    "台中小海盜(黑)",
                    "健行小牛",
                    5,
                    3,
                    "https://myscore.games/show_record.php?id=9600&game_id=468",
                    "https://myscore.games/show_text.php?id=9600&game_id=468",
                ),
                (
                    201,
                    2,
                    "12/06",
                    "2026-12-06",
                    "13:30",
                    "台中小海盜(白)",
                    "台中道奇Minor",
                    4,
                    2,
                    "https://myscore.games/show_record.php?id=10138&game_id=468",
                    "https://myscore.games/show_text.php?id=10138&game_id=468",
                ),
            ],
        )

        conn.executemany(
            """
            INSERT INTO youtube_videos (
                video_id, channel_id, channel_handle, title, url, part_label
            )
            VALUES (?, 'UC1', '@test', ?, ?, ?)
            """,
            [
                (
                    "MXqvlJCIw-g",
                    "【臺中U12 小聯盟】G9 台中戰狼 vs 台中小海盜黑",
                    "https://www.youtube.com/watch?v=MXqvlJCIw-g",
                    None,
                ),
                (
                    "pHzNMoBhQ2k",
                    "【臺中U12 小聯盟】G8 台中小海盜黑 vs 台中小海盜白",
                    "https://www.youtube.com/watch?v=pHzNMoBhQ2k",
                    None,
                ),
                (
                    "vid_part2",
                    "G10 Part 2",
                    "https://www.youtube.com/watch?v=vid_part2",
                    "Part 2",
                ),
                (
                    "vid_part1",
                    "G10 Part 1",
                    "https://www.youtube.com/watch?v=vid_part1",
                    "Part 1",
                ),
            ],
        )

        conn.executemany(
            """
            INSERT INTO match_videos (match_id, video_id, label, sort_order)
            VALUES (?, ?, ?, ?)
            """,
            [
                (155, "MXqvlJCIw-g", "比賽影片", 0),
                (83, "pHzNMoBhQ2k", "比賽影片", 0),
                (154, "pHzNMoBhQ2k", "比賽影片", 0),
                (200, "vid_part2", "比賽影片 (Part 2)", 1),
                (200, "vid_part1", "比賽影片 (Part 1)", 0),
            ],
        )
        conn.commit()
    finally:
        conn.close()


def test_build_gemini_prompt_exact_format() -> None:
    prompt = build_gemini_prompt(
        ["https://www.youtube.com/watch?v=MXqvlJCIw-g"],
        "https://myscore.games/show_text.php?id=9588&game_id=468",
    )
    expected = (
        "調用最新版 skill baseball-pa-highlight-clipper-gemini-vm  "
        "將此網址 https://www.youtube.com/watch?v=MXqvlJCIw-g "
        "比賽搭配官網文字紀錄 https://myscore.games/show_text.php?id=9588&game_id=468\n"
        "產出的精華影片和相關檔案 存到我的google drive的指定資料夾中\n"
        "執行前先檢查 Google Drive 指定資料夾是否已有此場次的精華影片與 manifest，若已存在請直接回報略過、不要重新剪輯"
    )
    assert prompt == expected
    assert build_gemini_prompt([], "https://myscore.games/show_text.php?id=1") == ""
    assert build_gemini_prompt(["https://www.youtube.com/watch?v=1"], "") == ""


def test_dedup_civil_war_and_status_classification(tmp_path: Path) -> None:
    db_path = tmp_path / "test.db"
    _seed_test_db(db_path)

    conn = get_readonly_connection(db_path)
    try:
        records = load_match_link_records(conn)
    finally:
        conn.close()

    assert len(records) == 4
    by_pbp = {r["pbp_url"]: r for r in records}

    # 海盜內戰雙視角合併為 1 場並保留雙 match_id
    civil = by_pbp["https://myscore.games/show_text.php?id=9587&game_id=468"]
    assert civil["match_ids"] == [83, 154]
    assert civil["status"] == "ready"
    assert civil["video_count"] == 1

    # 多段影片依 sort_order 排列
    multi = by_pbp["https://myscore.games/show_text.php?id=9600&game_id=468"]
    assert multi["status"] == "multi_video"
    assert multi["video_count"] == 2
    assert [v["video_id"] for v in multi["videos"]] == ["vid_part1", "vid_part2"]
    assert multi["video_url"] == (
        "https://www.youtube.com/watch?v=vid_part1 | https://www.youtube.com/watch?v=vid_part2"
    )

    # 缺影片場次
    missing = by_pbp["https://myscore.games/show_text.php?id=10138&game_id=468"]
    assert missing["status"] == "missing_video"
    assert missing["gemini_prompt"] == ""


def test_export_csv_bom_and_json_structure(tmp_path: Path) -> None:
    db_path = tmp_path / "test.db"
    csv_path = tmp_path / "out.csv"
    json_path = tmp_path / "out.json"
    _seed_test_db(db_path)

    payload = export_match_links(db_path, csv_path, json_path)
    assert payload["summary"] == {
        "total": 4,
        "ready": 2,
        "multi_video": 1,
        "missing_video": 1,
        "missing_pbp": 0,
    }

    raw_bytes = csv_path.read_bytes()
    assert raw_bytes.startswith(b"\xef\xbb\xbf")

    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        csv_rows = list(csv.DictReader(f))
    assert len(csv_rows) == 4
    assert any(r["match_ids"] == "83|154" for r in csv_rows)

    json_data = json.loads(json_path.read_text(encoding="utf-8"))
    assert json_data["summary"]["total"] == 4
    assert len(json_data["matches"]) == 4


def test_cli_only_print_prompt(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db_path = tmp_path / "test.db"
    _seed_test_db(db_path)

    exit_code = cli_main(
        [
            "--db",
            str(db_path),
            "--date",
            "2026-10-10",
            "--time",
            "09:30",
            "--team",
            "戰狼",
            "--only-print-prompt",
        ]
    )
    assert exit_code == 0
    captured = capsys.readouterr()
    assert "https://www.youtube.com/watch?v=MXqvlJCIw-g" in captured.out
    assert "https://myscore.games/show_text.php?id=9588&game_id=468" in captured.out
    assert "若已存在請直接回報略過、不要重新剪輯" in captured.out

    # 命中多場或 0 場時須回傳非零狀態碼
    assert cli_main(["--db", str(db_path), "--date", "2026-10-10", "--only-print-prompt"]) == 1
    assert cli_main(["--db", str(db_path), "--date", "2099-01-01", "--only-print-prompt"]) == 1
