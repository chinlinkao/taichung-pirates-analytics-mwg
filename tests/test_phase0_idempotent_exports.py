"""Phase 0 冪等性匯出與幽靈提交止血測試 (tests/test_phase0_idempotent_exports.py)。"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path
from unittest import mock

import yaml

from scripts.cloud_clips_update import normalize_pirates_json_text
from src import parse as parse_mod
from src import youtube_sync
from src.db import get_db_connection, init_db
from src.export_clips_json import export_clips_json
from src.export_json import export_json

REPO_ROOT = Path(__file__).resolve().parent.parent
UPDATE_WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "update-data.yml"
SYNC_WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "sync-highlights.yml"


def _seed_minimal_db(db_path: Path) -> None:
    init_db(db_path)
    conn = get_db_connection(db_path)
    with conn:
        conn.execute(
            """
            INSERT INTO leagues (league_id, league_title, year, season, tournament_type, age_group, division)
            VALUES (467, '測試春季 U10', 2026, '春季', '例行賽', 'U10', '小聯盟');
            """
        )
        conn.execute(
            """
            INSERT INTO teams (
                team_id, league_id, csv_row_no, team_name, team_group,
                leader, head_coach, manager, coaches, source_url, last_fetched_at
            )
            VALUES (
                4011, 467, 1, '台中小海盜(白)A', '白隊',
                '領隊甲', '總教乙', '管理丙', '教練丁',
                'https://myscore.games/team/4011', '2026-12-20T00:00:00+00:00'
            );
            """
        )
        conn.execute(
            """
            INSERT INTO players (player_uid, site_player_id, masked_name, birth_ym)
            VALUES ('蔡〇宇_2015-11', 1001, '蔡〇宇', '2015-11');
            """
        )
        conn.execute(
            """
            INSERT INTO team_rosters (team_id, player_uid, jersey_number, position)
            VALUES (4011, '蔡〇宇_2015-11', '07', 'P');
            """
        )
        conn.execute(
            """
            INSERT INTO team_batting_stats (
                team_id, player_uid, jersey_number, g, pa, ab, h,
                doubles, triples, hr, bb, so, rbi, r
            )
            VALUES (4011, '蔡〇宇_2015-11', '07', 1, 3, 2, 1, 0, 0, 0, 1, 0, 1, 1);
            """
        )
        conn.execute(
            """
            INSERT INTO matches (
                id, team_id, league_id, match_date, match_date_iso, match_time,
                away_team, home_team, away_score, home_score, venue,
                boxscore_url, pbp_url, summary_url
            )
            VALUES (
                1, 4011, 467, '03/15', '2026-03-15', '08:00',
                '台中小海盜(白)A', '測試對手', 5, 3, '文小十',
                'https://myscore.games/box/1', 'https://myscore.games/pbp/1', 'https://myscore.games/sum/1'
            );
            """
        )
        conn.execute(
            """
            INSERT INTO youtube_videos (
                video_id, channel_id, channel_handle, source_tab, title, url, is_match_video
            )
            VALUES (
                'vid12345678', 'ch1', '@test', 'streams', '測試比賽影片',
                'https://www.youtube.com/watch?v=vid12345678', 1
            );
            """
        )
        conn.execute(
            """
            INSERT INTO player_video_clips (
                match_id, player_uid, video_id, clip_type, inning, half_side,
                event_index, label_short, event_detail, start_sec, align_method, confidence
            )
            VALUES (
                1, '蔡〇宇_2015-11', 'vid12345678', 'batting', 1, 'TOP',
                1, '1上 安打', '一壘安打', 120, 'manifest_exact', 'high'
            );
            """
        )
    conn.close()


def test_export_json_skips_rewrite_when_only_timestamps_change(tmp_path: Path) -> None:
    db_path = tmp_path / "pirates.db"
    out_path = tmp_path / "pirates.json"
    gameday_dir = tmp_path / "gameday"
    _seed_minimal_db(db_path)

    export_json(db_path=db_path, output_path=out_path, gameday_dir=gameday_dir)
    first_raw = out_path.read_text(encoding="utf-8")
    first_mtime = out_path.stat().st_mtime_ns

    # 僅更新 teams.last_fetched_at，並確保 mtime 時間差可分辨
    time.sleep(0.02)
    conn = sqlite3.connect(db_path)
    with conn:
        conn.execute("UPDATE teams SET last_fetched_at = '2026-12-25T12:00:00+00:00';")
    conn.close()

    export_json(db_path=db_path, output_path=out_path, gameday_dir=gameday_dir)
    assert out_path.read_text(encoding="utf-8") == first_raw
    assert out_path.stat().st_mtime_ns == first_mtime

    # 修改實質欄位（比分）後，必重寫檔案
    conn = sqlite3.connect(db_path)
    with conn:
        conn.execute("UPDATE matches SET away_score = 7 WHERE id = 1;")
    conn.close()

    export_json(db_path=db_path, output_path=out_path, gameday_dir=gameday_dir)
    updated = json.loads(out_path.read_text(encoding="utf-8"))
    assert updated["matches"][0]["away_score"] == 7


def test_export_clips_json_skips_rewrite_when_only_id_and_timestamp_change(tmp_path: Path) -> None:
    db_path = tmp_path / "pirates.db"
    out_path = tmp_path / "player-clips.json"
    gameday_dir = tmp_path / "gameday"
    _seed_minimal_db(db_path)

    export_clips_json(db_path=db_path, output_path=out_path, gameday_dir=gameday_dir)
    first_raw = out_path.read_text(encoding="utf-8")
    first_mtime = out_path.stat().st_mtime_ns

    # 刪除重建片段，刻意讓 SQLite AUTOINCREMENT id 遞增
    time.sleep(0.02)
    conn = sqlite3.connect(db_path)
    with conn:
        conn.execute("DELETE FROM player_video_clips;")
        conn.execute(
            """
            INSERT INTO player_video_clips (
                match_id, player_uid, video_id, clip_type, inning, half_side,
                event_index, label_short, event_detail, start_sec, align_method, confidence
            )
            VALUES (
                1, '蔡〇宇_2015-11', 'vid12345678', 'batting', 1, 'TOP',
                1, '1上 安打', '一壘安打', 120, 'manifest_exact', 'high'
            );
            """
        )
        conn.execute(
            """
            INSERT INTO player_video_clips (
                match_id, player_uid, video_id, clip_type, inning, half_side,
                event_index, label_short, event_detail, start_sec, align_method, confidence
            )
            VALUES (
                1, '蔡〇宇_2015-11', 'vid12345678', 'baserunning', 1, 'TOP',
                2, '盜二壘', '壘上跑者蔡〇宇盜二壘成功', 150, 'gemini_manifest', 'high'
            );
            """
        )
        new_id = conn.execute("SELECT id FROM player_video_clips WHERE clip_type = 'batting';").fetchone()[0]
    conn.close()
    assert new_id != 1

    # 先重寫一次（納入 baserunning），再驗證僅 id 遞增時略過覆寫
    export_clips_json(db_path=db_path, output_path=out_path, gameday_dir=gameday_dir)
    br_first_raw = out_path.read_text(encoding="utf-8")
    br_first_mtime = out_path.stat().st_mtime_ns
    assert json.loads(br_first_raw)["players"]["蔡〇宇_2015-11"]["total_baserunning"] == 1

    time.sleep(0.02)
    conn = sqlite3.connect(db_path)
    with conn:
        conn.execute("DELETE FROM player_video_clips WHERE clip_type = 'baserunning';")
        conn.execute(
            """
            INSERT INTO player_video_clips (
                match_id, player_uid, video_id, clip_type, inning, half_side,
                event_index, label_short, event_detail, start_sec, align_method, confidence
            )
            VALUES (
                1, '蔡〇宇_2015-11', 'vid12345678', 'baserunning', 1, 'TOP',
                2, '盜二壘', '壘上跑者蔡〇宇盜二壘成功', 150, 'gemini_manifest', 'high'
            );
            """
        )
    conn.close()

    export_clips_json(db_path=db_path, output_path=out_path, gameday_dir=gameday_dir)
    assert out_path.read_text(encoding="utf-8") == br_first_raw
    assert out_path.stat().st_mtime_ns == br_first_mtime

    # 修改實質欄位（start_sec）後，必重寫檔案
    conn = sqlite3.connect(db_path)
    with conn:
        conn.execute("UPDATE player_video_clips SET start_sec = 135 WHERE clip_type = 'batting';")
    conn.close()

    export_clips_json(db_path=db_path, output_path=out_path, gameday_dir=gameday_dir)
    updated = json.loads(out_path.read_text(encoding="utf-8"))
    clip = updated["players"]["蔡〇宇_2015-11"]["matches"][0]["batting_clips"][0]
    assert clip["start_sec"] == 135


def test_sync_youtube_videos_preserves_updated_at_when_unchanged(tmp_path: Path) -> None:
    cache_path = tmp_path / "youtube_videos.json"
    initial_payload = {
        "updated_at": "2026-12-20T01:00:00Z",
        "videos": {
            "vid12345678": {
                "video_id": "vid12345678",
                "channel_id": "ch1",
                "channel_handle": "@test",
                "source_tab": "streams",
                "title": "【2026春季 U10】台中小海盜 vs 測試對手",
                "url": "https://www.youtube.com/watch?v=vid12345678",
                "duration_sec": 3600,
                "is_live_content": 1,
                "broadcast_start_utc": "2026-03-15T00:00:00Z",
                "broadcast_date_iso": "2026-03-15",
                "broadcast_time": "08:00",
                "part_label": None,
                "is_match_video": 1,
                "fetched_at": "2026-12-20T01:00:00Z",
            }
        },
    }
    cache_path.write_text(json.dumps(initial_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    first_mtime = cache_path.stat().st_mtime_ns
    first_raw = cache_path.read_text(encoding="utf-8")

    same_entry = {
        "video_id": "vid12345678",
        "channel_id": "ch1",
        "channel_handle": "@test",
        "source_tab": "streams",
        "title": "【2026春季 U10】台中小海盜 vs 測試對手",
        "url": "https://www.youtube.com/watch?v=vid12345678",
        "duration_sec": 3600,
        "is_live_content": True,
    }

    time.sleep(0.02)
    with (
        mock.patch.object(youtube_sync, "YOUTUBE_CHANNELS", [("ch1", "@test", "https://example.com")]),
        mock.patch.object(youtube_sync, "list_channel_pirate_entries", return_value=[same_entry]),
        mock.patch.object(youtube_sync, "list_channel_search_pirate_entries", return_value=[]),
    ):
        res = youtube_sync.sync_youtube_videos(cache_path=cache_path)

    assert res["updated_at"] == "2026-12-20T01:00:00Z"
    assert cache_path.read_text(encoding="utf-8") == first_raw
    assert cache_path.stat().st_mtime_ns == first_mtime

    # 新增一支影片時必須更新 updated_at 並寫檔
    new_entry = {
        "video_id": "vid87654321",
        "channel_id": "ch1",
        "channel_handle": "@test",
        "source_tab": "streams",
        "title": "【2026春季 U10】台中小海盜 vs 新對手",
        "url": "https://www.youtube.com/watch?v=vid87654321",
        "duration_sec": 3600,
        "is_live_content": True,
    }
    meta_mock = {
        "title": new_entry["title"],
        "duration_sec": 3600,
        "is_live_content": True,
        "broadcast_start_utc": "2026-03-22T00:00:00Z",
        "broadcast_date_iso": "2026-03-22",
        "broadcast_time": "09:00",
    }
    with (
        mock.patch.object(youtube_sync, "YOUTUBE_CHANNELS", [("ch1", "@test", "https://example.com")]),
        mock.patch.object(youtube_sync, "list_channel_pirate_entries", return_value=[same_entry, new_entry]),
        mock.patch.object(youtube_sync, "list_channel_search_pirate_entries", return_value=[]),
        mock.patch.object(youtube_sync, "fetch_watch_metadata", return_value=meta_mock),
    ):
        res2 = youtube_sync.sync_youtube_videos(cache_path=cache_path)

    saved = json.loads(cache_path.read_text(encoding="utf-8"))
    assert "vid87654321" in saved["videos"]
    assert res2["updated_at"] != "2026-12-20T01:00:00Z"


def test_parse_and_store_team_only_updates_last_fetched_at_on_real_change(tmp_path: Path) -> None:
    db_path = tmp_path / "pirates.db"
    cache_dir = tmp_path / "raw_html"
    cache_dir.mkdir()
    html_file = cache_dir / "467_4011.html"
    html_file.write_text("<html><body>ok</body></html>", encoding="utf-8")
    os.utime(html_file, (1766000000, 1766000000))

    init_db(db_path)
    conn = get_db_connection(db_path)
    seed = {
        "league_id": 467,
        "league_title": "測試春季 U10",
        "year": 2026,
        "season": "春季",
        "tournament_type": "例行賽",
        "age_group": "U10",
        "division": "小聯盟",
        "team_id": 4011,
        "csv_row_no": 1,
        "team_name": "台中小海盜(白)A",
        "team_group": "白隊",
        "source_url": "https://myscore.games/team/4011",
    }
    coaches = {"leader": "甲", "head_coach": "乙", "manager": "丙", "coaches": "丁"}
    roster = [{"player_uid": "蔡〇宇_2015-11", "site_player_id": 1001, "masked_name": "蔡〇宇", "birth_ym": "2015-11", "jersey_number": "07", "position": "P"}]
    batting = [{
        "team_id": 4011, "player_uid": "蔡〇宇_2015-11", "jersey_number": "07",
        "g": 1, "pa": 3, "ab": 2, "h": 1, "doubles": 0, "triples": 0, "hr": 0,
        "bb": 1, "so": 0, "rbi": 1, "r": 1, "sb_top10": None,
        "site_obp": 0.667, "site_slg": 0.5, "site_avg": 0.5,
    }]
    match_row = {
        "team_id": 4011, "league_id": 467, "match_date": "03/15", "match_date_iso": "2026-03-15",
        "match_time": "08:00", "away_team": "台中小海盜(白)A", "home_team": "測試對手",
        "away_score": 5, "home_score": 3, "venue": "文小十",
        "boxscore_url": "https://myscore.games/box/1", "pbp_url": "https://myscore.games/pbp/1",
        "summary_url": "https://myscore.games/sum/1",
    }

    with (
        mock.patch.object(parse_mod, "parse_coaches", return_value=coaches),
        mock.patch.object(parse_mod, "parse_roster", return_value=(roster, {}, {})),
        mock.patch.object(parse_mod, "parse_matches", return_value=[match_row]),
        mock.patch.object(parse_mod, "parse_batting_stats", return_value=batting),
        mock.patch.object(parse_mod, "parse_pitching_stats", return_value=[]),
        mock.patch.object(parse_mod, "parse_top10_sb", return_value={}),
    ):
        parse_mod.parse_and_store_team(seed=seed, conn=conn, cache_dir=cache_dir)
        ts_first = conn.execute("SELECT last_fetched_at FROM teams WHERE team_id = 4011;").fetchone()[0]

        # 僅推進 HTML mtime，實質數據不變
        os.utime(html_file, (1766100000, 1766100000))
        parse_mod.parse_and_store_team(seed=seed, conn=conn, cache_dir=cache_dir)
        ts_second = conn.execute("SELECT last_fetched_at FROM teams WHERE team_id = 4011;").fetchone()[0]
        assert ts_second == ts_first

        # 修改實質數據（比分）後，last_fetched_at 必更新
        changed_match = dict(match_row, away_score=9)
        with mock.patch.object(parse_mod, "parse_matches", return_value=[changed_match]):
            parse_mod.parse_and_store_team(seed=seed, conn=conn, cache_dir=cache_dir)
        ts_third = conn.execute("SELECT last_fetched_at FROM teams WHERE team_id = 4011;").fetchone()[0]
        assert ts_third != ts_first
    conn.close()


def test_cloud_clips_normalize_pirates_ignores_all_timestamps() -> None:
    a = {
        "meta": {"generated_at": "2026-12-20T00:00:00Z", "last_fetched_at": "2026-12-20T00:00:00Z"},
        "teams": [{"team_id": 4011, "team_name": "A", "last_fetched_at": "2026-12-20T00:00:00Z"}],
        "matches": [{"id": 1, "away_score": 5}],
    }
    b = {
        "meta": {"generated_at": "2026-12-25T12:00:00Z", "last_fetched_at": "2026-12-25T12:00:00Z"},
        "teams": [{"team_id": 4011, "team_name": "A", "last_fetched_at": "2026-12-25T12:00:00Z"}],
        "matches": [{"id": 1, "away_score": 5}],
    }
    c = {
        "meta": {"generated_at": "2026-12-25T12:00:00Z", "last_fetched_at": "2026-12-25T12:00:00Z"},
        "teams": [{"team_id": 4011, "team_name": "A", "last_fetched_at": "2026-12-25T12:00:00Z"}],
        "matches": [{"id": 1, "away_score": 6}],
    }
    assert normalize_pirates_json_text(json.dumps(a)) == normalize_pirates_json_text(json.dumps(b))
    assert normalize_pirates_json_text(json.dumps(a)) != normalize_pirates_json_text(json.dumps(c))


def test_workflows_phase0_diff_and_restore_contracts() -> None:
    update_wf = yaml.safe_load(UPDATE_WORKFLOW_PATH.read_text(encoding="utf-8"))
    update_steps = {s.get("name"): s for s in update_wf["jobs"]["update-data"]["steps"]}
    update_detect = update_steps["檢查核心賽事數據是否有實質異動"]["run"]
    update_commit = update_steps["提交並推送最新數據至 main"]["run"]

    for token in (
        "last_fetched_at",
        "updated_at",
        'if k != "id"',
        '"checkout"',
        "yt_videos_changed",
    ):
        assert token in update_detect, f"update-data.yml detect 缺少防護：{token}"
    assert "git diff --cached --quiet" in update_commit

    sync_wf = yaml.safe_load(SYNC_WORKFLOW_PATH.read_text(encoding="utf-8"))
    sync_steps = {s.get("name"): s for s in sync_wf["jobs"]["sync-highlights"]["steps"]}
    sync_detect = sync_steps["檢查精華註冊表與靜態 JSON 是否有實質異動"]["run"]
    for token in (
        "last_fetched_at",
        "updated_at",
        'if k != "id"',
        '"checkout"',
        "yt_videos_changed",
        "clips_changed",
    ):
        assert token in sync_detect, f"sync-highlights.yml detect 缺少防護：{token}"
