"""tests/test_batch_queue_enqueue.py — 新場次自動入列模組離線單元測試。"""

from __future__ import annotations

import copy
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

from scripts import setup_google_oauth  # noqa: E402
from src import batch_queue_enqueue as bqe  # noqa: E402
from src.db import get_db_connection, init_db  # noqa: E402


class _FakeRequest:
    def __init__(self, fn):
        self._fn = fn

    def execute(self):
        return self._fn()


class _FakeValuesAPI:
    def __init__(self, store: dict[str, list[list[Any]]], error_map: dict[str, Exception] | None = None):
        self.store = store
        self.error_map = error_map or {}
        self.append_calls: list[dict[str, Any]] = []
        self.update_calls: list[dict[str, Any]] = []

    def _sheet_from_range(self, range_name: str) -> str:
        return range_name.split("!", 1)[0]

    def get(self, spreadsheetId: str, range: str):
        def _run():
            sheet = self._sheet_from_range(range)
            if sheet in self.error_map:
                raise self.error_map[sheet]
            if range in self.error_map:
                raise self.error_map[range]
            return {"values": copy.deepcopy(self.store.get(sheet, []))}

        return _FakeRequest(_run)

    def append(
        self,
        spreadsheetId: str,
        range: str,
        valueInputOption: str,
        insertDataOption: str,
        body: dict[str, Any],
    ):
        def _run():
            sheet = self._sheet_from_range(range)
            rows = copy.deepcopy(body.get("values") or [])
            self.append_calls.append(
                {
                    "spreadsheetId": spreadsheetId,
                    "range": range,
                    "valueInputOption": valueInputOption,
                    "insertDataOption": insertDataOption,
                    "values": rows,
                }
            )
            self.store.setdefault(sheet, []).extend(rows)
            return {"updates": {"updatedRows": len(rows)}}

        return _FakeRequest(_run)

    def update(
        self,
        spreadsheetId: str,
        range: str,
        valueInputOption: str,
        body: dict[str, Any],
    ):
        def _run():
            self.update_calls.append(
                {
                    "spreadsheetId": spreadsheetId,
                    "range": range,
                    "valueInputOption": valueInputOption,
                    "values": copy.deepcopy(body.get("values") or []),
                }
            )
            sheet, cell = range.split("!", 1)
            if sheet == "CONFIG" and cell.startswith("B"):
                row_idx = int(cell[1:]) - 1
                if row_idx < len(self.store.get("CONFIG", [])):
                    self.store["CONFIG"][row_idx][1] = body["values"][0][0]
            return {"updatedCells": 1}

        return _FakeRequest(_run)


class _FakeSpreadsheetsAPI:
    def __init__(self, values_api: _FakeValuesAPI):
        self._values = values_api

    def values(self) -> _FakeValuesAPI:
        return self._values


class _FakeSheetsService:
    def __init__(
        self,
        store: dict[str, list[list[Any]]],
        error_map: dict[str, Exception] | None = None,
    ):
        self.values_api = _FakeValuesAPI(store, error_map=error_map)
        self._spreadsheets = _FakeSpreadsheetsAPI(self.values_api)

    def spreadsheets(self) -> _FakeSpreadsheetsAPI:
        return self._spreadsheets


def _base_config_rows(
    *,
    status: str = "ACTIVE",
    priority_bucket_size: str = "0",
    priority_queue_sheet: str = "new_games_queue",
    wave_end_job_id: str = "G077",
    priority_wave_end_job_id: str = "",
    delimiter: str = ",",
) -> list[list[str]]:
    return [
        ["key", "value", "description"],
        ["STATUS", status, ""],
        ["PRIORITY_QUEUE_SHEET", priority_queue_sheet, ""],
        ["PRIORITY_BUCKET_SIZE", priority_bucket_size, ""],
        ["WAVE_END_JOB_ID", wave_end_job_id, ""],
        ["PRIORITY_WAVE_END_JOB_ID", priority_wave_end_job_id, ""],
        ["MULTI_URL_DELIMITER", delimiter, ""],
    ]


def _header_row() -> list[str]:
    return list(bqe.QUEUE_HEADERS_16) + ["yt_highlight_url", "merge_status"]


def _seed_db(db_path: Path) -> None:
    """建立含各種邊界情境的測試 SQLite 資料庫。"""
    init_db(db_path)
    conn = get_db_connection(db_path)
    try:
        conn.execute(
            """
            INSERT INTO leagues (league_id, league_title, year, season, tournament_type, age_group, division)
            VALUES (468, '2026 就是棒秋季聯賽 臺中U12 小聯盟', 2026, '秋季', '例行賽', 'U12', '小聯盟')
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

        # match 1: 正常完賽新場次（1 段原片，含 event）-> 應入列
        # match 2 & 3: 海盜內戰雙視角（2 段原片，含 event）-> 應歸併為 1 列，填 youtube_url_2
        # match 4: 未完賽（away_score/home_score NULL）-> 必排除
        # match 5: 完賽但缺原片 -> 必排除
        # match 6: 完賽且原片存在，但 match_events == 0（交由驗證測試）
        # match 7: 舊賽（2026-11-10，小於 --since 2026-12-01）-> 預設排除，--backfill-match-ids 可納入
        # match 8: 已有 match_highlights -> 必排除
        # match 9: 已有本地 manifest -> 必排除
        # match 10: 3 段以上原片 -> D 欄逗號串接、P 欄留空
        matches = [
            (1, 1, "12/20", "2026-12-20", "08:00", "台中小海盜(黑)", "台中擊速王牌", 10, 5, "https://myscore.games/show_record.php?id=10234&game_id=468", "https://myscore.games/show_text.php?id=10234&game_id=468"),
            (2, 1, "12/21", "2026-12-21", "09:00", "台中小海盜(黑)", "台中小海盜(白)", 8, 6, "https://myscore.games/show_record.php?id=10235&game_id=468", "https://myscore.games/show_text.php?id=10235&game_id=468"),
            (3, 2, "12/21", "2026-12-21", "09:00", "台中小海盜(黑)", "台中小海盜(白)", 8, 6, "https://myscore.games/show_record.php?id=10235&game_id=468", "https://myscore.games/show_text.php?id=10235&game_id=468"),
            (4, 2, "12/22", "2026-12-22", "10:00", "台中小海盜(白)", "台中小洋基", None, None, "https://myscore.games/show_record.php?id=10236&game_id=468", "https://myscore.games/show_text.php?id=10236&game_id=468"),
            (5, 1, "12/22", "2026-12-22", "11:00", "台中小海盜(黑)", "台中戰狼", 7, 3, "https://myscore.games/show_record.php?id=10237&game_id=468", "https://myscore.games/show_text.php?id=10237&game_id=468"),
            (6, 1, "12/22", "2026-12-22", "12:00", "台中小海盜(黑)", "種子棒球學校", 9, 2, "https://myscore.games/show_record.php?id=10238&game_id=468", "https://myscore.games/show_text.php?id=10238&game_id=468"),
            (7, 1, "11/10", "2026-11-10", "08:30", "台中小海盜(黑)", "健行小牛", 12, 4, "https://myscore.games/show_record.php?id=10010&game_id=468", "https://myscore.games/show_text.php?id=10010&game_id=468"),
            (8, 1, "12/23", "2026-12-23", "08:00", "台中小海盜(黑)", "德芙蘭黑熊", 5, 4, "https://myscore.games/show_record.php?id=10239&game_id=468", "https://myscore.games/show_text.php?id=10239&game_id=468"),
            (9, 1, "12/23", "2026-12-23", "09:30", "台中小海盜(黑)", "東螺犀", 6, 3, "https://myscore.games/show_record.php?id=10240&game_id=468", "https://myscore.games/show_text.php?id=10240&game_id=468"),
            (10, 1, "12/23", "2026-12-23", "11:00", "台中小海盜(黑)", "台中道奇", 11, 9, "https://myscore.games/show_record.php?id=10241&game_id=468", "https://myscore.games/show_text.php?id=10241&game_id=468"),
        ]
        conn.executemany(
            """
            INSERT INTO matches (
                id, team_id, league_id, match_date, match_date_iso, match_time,
                away_team, home_team, away_score, home_score, boxscore_url, pbp_url
            )
            VALUES (?, ?, 468, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            matches,
        )

        videos = [
            ("vidAAA11111", "【臺中U12 小聯盟】G26: 台中小海盜(黑) vs 台中擊速王牌"),
            ("vidBBB11111", "內戰 Part1"),
            ("vidBBB22222", "內戰 Part2"),
            ("vidUNPLAYED", "未完賽直播"),
            ("vidNOEVENT1", "待驗證事件場次"),
            ("vidOLD00001", "舊賽回補場次"),
            ("vidHIGHLT01", "已有精華場次"),
            ("vidMANIFST1", "已有Manifest場次"),
            ("vidTRI00001", "三段原片 Part1"),
            ("vidTRI00002", "三段原片 Part2"),
            ("vidTRI00003", "三段原片 Part3"),
        ]
        conn.executemany(
            """
            INSERT INTO youtube_videos (video_id, channel_id, channel_handle, title, url)
            VALUES (?, 'UCtest', '@test', ?, ?)
            """,
            [(vid, title, f"https://www.youtube.com/watch?v={vid}") for vid, title in videos],
        )

        match_video_links = [
            (1, "vidAAA11111", 0),
            (2, "vidBBB11111", 0),
            (2, "vidBBB22222", 1),
            (3, "vidBBB11111", 0),
            (3, "vidBBB22222", 1),
            (4, "vidUNPLAYED", 0),
            (6, "vidNOEVENT1", 0),
            (7, "vidOLD00001", 0),
            (8, "vidHIGHLT01", 0),
            (9, "vidMANIFST1", 0),
            (10, "vidTRI00001", 0),
            (10, "vidTRI00002", 1),
            (10, "vidTRI00003", 2),
        ]
        conn.executemany(
            "INSERT INTO match_videos (match_id, video_id, sort_order) VALUES (?, ?, ?)",
            match_video_links,
        )

        # 為已具備文字紀錄的場次建立 match_events（刻意不含 match 6）
        for mid in (1, 2, 3, 7, 8, 9, 10):
            conn.execute(
                """
                INSERT INTO match_events (match_id, inning, half_side, event_index, event_type, event_text)
                VALUES (?, 1, 'TOP', 1, 'batting', '一壘安打')
                """,
                (mid,),
            )

        # 為 match 8 建立既有精華關聯
        conn.execute(
            """
            INSERT INTO highlight_videos (video_id, drive_file_name, title, url)
            VALUES ('hlExist0001', 'exist.mp4', '既有精華', 'https://www.youtube.com/watch?v=hlExist0001')
            """
        )
        conn.execute(
            "INSERT INTO match_highlights (match_id, video_id) VALUES (8, 'hlExist0001')"
        )
        conn.commit()
    finally:
        conn.close()


def _prepare_manifest_dir(tmp_path: Path) -> Path:
    manifest_dir = tmp_path / "manifests"
    manifest_dir.mkdir(exist_ok=True)
    (manifest_dir / "vidMANIFST1.json").write_text("{}", encoding="utf-8")
    (manifest_dir / "manifest_index.json").write_text("{}", encoding="utf-8")
    return manifest_dir


def test_detect_filters_unplayed_missing_derby_manifest_highlight(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "test.db"
    manifest_dir = _prepare_manifest_dir(tmp_path)
    _seed_db(db_path)

    verify_calls: list[dict[str, Any]] = []

    def _fake_fetch(**kwargs):
        verify_calls.append(kwargs)
        # 模擬 match 6 官網仍無逐打席文字紀錄（event_count 維持 0）
        return []

    monkeypatch.setattr(bqe, "fetch_and_parse_matches", _fake_fetch)

    cands = bqe.detect_enqueue_candidates(
        db_path=db_path,
        existing_rows=[],
        manifest_dir=manifest_dir,
        since_date="2026-12-01",
    )

    assert len(verify_calls) == 1
    assert verify_calls[0]["since_date"] is None
    assert verify_calls[0]["match_ids"] == [6]

    game_ids = [c["official_game_id"] for c in cands]
    assert game_ids == ["10234", "10235", "10241"]

    # 內戰雙視角應歸併為單一場次並保留兩筆 match_id
    derby = next(c for c in cands if c["official_game_id"] == "10235")
    assert derby["match_ids"] == [2, 3]
    assert len(derby["videos"]) == 2


def test_detect_verifies_zero_events_and_enqueues_when_populated(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "test.db"
    _seed_db(db_path)

    def _fake_fetch(**kwargs):
        assert kwargs["since_date"] is None
        conn = get_db_connection(kwargs["db_path"])
        try:
            conn.execute(
                """
                INSERT INTO match_events (match_id, inning, half_side, event_index, event_type, event_text)
                VALUES (6, 1, 'TOP', 1, 'batting', '保送')
                """
            )
            conn.commit()
        finally:
            conn.close()
        return []

    monkeypatch.setattr(bqe, "fetch_and_parse_matches", _fake_fetch)

    cands = bqe.detect_enqueue_candidates(
        db_path=db_path,
        existing_rows=[],
        manifest_dir=tmp_path / "no_manifests",
        since_date="2026-12-01",
    )
    game_ids = [c["official_game_id"] for c in cands]
    assert "10238" in game_ids


def test_cross_sheet_union_dedup_covers_url2_and_official_game_id(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "test.db"
    _seed_db(db_path)
    monkeypatch.setattr(bqe, "fetch_and_parse_matches", lambda **kwargs: [])

    store = {
        "CONFIG": _base_config_rows(),
        "new_games_queue": [
            _header_row(),
            ["N001", "20261201", "已存在新賽", "https://www.youtube.com/watch?v=vidAAA11111", "vidAAA11111", "", "", "FALSE", "DONE", "1", "", "", "", "", "", "", "", ""],
        ],
        "baseball_pa_batch_queue": [
            _header_row(),
            # 透過 youtube_url_2 命中內戰第 2 段
            ["G169", "20261221", "舊分頁內戰", "https://www.youtube.com/watch?v=vidOTHER001", "vidOTHER001", "", "", "FALSE", "PENDING", "0", "", "", "", "", "", "https://www.youtube.com/watch?v=vidBBB22222", "", ""],
            # 透過 official_game_id 命中 match 10
            ["G170", "20261223", "舊分頁三段", "https://www.youtube.com/watch?v=vidOTHER002", "vidOTHER002", "https://myscore.games/show_text.php?id=10241&game_id=468", "10241", "FALSE", "PENDING", "0", "", "", "", "", "", "", "", ""],
        ],
    }
    service = _FakeSheetsService(store)

    res = bqe.sync_new_matches_to_sheet(
        spreadsheet_id="sheet123",
        db_path=db_path,
        manifest_dir=_prepare_manifest_dir(tmp_path),
        since_date="2026-12-01",
        sheets_service=service,
    )
    assert res["candidates_count"] == 0
    assert res["appended_count"] == 0
    assert service.values_api.append_calls == []


def test_format_queue_row_single_double_triple_and_sanitize():
    assert bqe.sanitize_game_name("【臺中U12 小聯盟】G26: A/B*C?  D") == "【臺中U12_小聯盟】G26_A_B_C_D"

    cand_1 = {
        "match_date_iso": "2026-12-20",
        "age_group": "U12",
        "away_team": "黑隊",
        "home_team": "王牌",
        "pbp_url": "https://myscore.games/show_text.php?id=10234&game_id=468",
        "official_game_id": "10234",
        "videos": [{"video_id": "vidAAA11111", "url": "https://www.youtube.com/watch?v=vidAAA11111", "title": ""}],
    }
    row_1 = bqe.format_queue_row(cand_1, "N001")
    assert len(row_1) == 16
    assert row_1[0] == "N001"
    assert row_1[1] == "20261220"
    assert row_1[2] == "U12_黑隊_vs_王牌"
    assert row_1[3] == "https://www.youtube.com/watch?v=vidAAA11111"
    assert row_1[4] == "vidAAA11111"
    assert row_1[6] == "10234"
    assert row_1[7] == "FALSE"
    assert row_1[8] == "PENDING"
    assert row_1[9] == "0"
    assert row_1[15] == ""

    cand_2 = copy.deepcopy(cand_1)
    cand_2["videos"].append({"video_id": "vidBBB22222", "url": "https://www.youtube.com/watch?v=vidBBB22222", "title": "P2"})
    row_2 = bqe.format_queue_row(cand_2, "N002")
    assert row_2[3] == "https://www.youtube.com/watch?v=vidAAA11111"
    assert row_2[15] == "https://www.youtube.com/watch?v=vidBBB22222"

    cand_3 = copy.deepcopy(cand_2)
    cand_3["videos"].append({"video_id": "vidCCC33333", "url": "https://www.youtube.com/watch?v=vidCCC33333", "title": "P3"})
    row_3 = bqe.format_queue_row(cand_3, "N003", delimiter=",")
    assert row_3[3] == (
        "https://www.youtube.com/watch?v=vidAAA11111,"
        "https://www.youtube.com/watch?v=vidBBB22222,"
        "https://www.youtube.com/watch?v=vidCCC33333"
    )
    assert row_3[15] == ""


def test_prefix_increment_and_backfill_legacy_sheet(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "test.db"
    _seed_db(db_path)
    monkeypatch.setattr(bqe, "fetch_and_parse_matches", lambda **kwargs: [])

    # 1. new_games_queue 從 N004 續編
    store_new = {
        "CONFIG": _base_config_rows(),
        "new_games_queue": [
            _header_row(),
            ["N003", "20261202", "舊優先", "https://www.youtube.com/watch?v=vidZZZZZ001", "vidZZZZZ001", "", "9999", "FALSE", "DONE", "1", "", "", "", "", "", "", "", ""],
        ],
        "baseball_pa_batch_queue": [_header_row()],
    }
    service_new = _FakeSheetsService(store_new)
    res_new = bqe.sync_new_matches_to_sheet(
        spreadsheet_id="sheet123",
        db_path=db_path,
        manifest_dir=_prepare_manifest_dir(tmp_path),
        since_date="2026-12-01",
        sheets_service=service_new,
    )
    assert [r[0] for r in res_new["rows"]] == ["N004", "N005", "N006"]
    assert res_new["appended_count"] == 3

    # 2. --backfill-match-ids 7 突破 --since，且 --target-sheet baseball_pa_batch_queue 從 G171 起編
    store_old = {
        "CONFIG": _base_config_rows(wave_end_job_id="G077"),
        "new_games_queue": [_header_row()],
        "baseball_pa_batch_queue": [
            _header_row(),
            ["G170", "20261101", "舊賽", "https://www.youtube.com/watch?v=vidZZZZZ002", "vidZZZZZ002", "", "8888", "FALSE", "PENDING", "0", "", "", "", "", "", "", "", ""],
        ],
    }
    service_old = _FakeSheetsService(store_old)
    res_old = bqe.sync_new_matches_to_sheet(
        spreadsheet_id="sheet123",
        db_path=db_path,
        manifest_dir=_prepare_manifest_dir(tmp_path),
        target_sheet="baseball_pa_batch_queue",
        since_date="2026-12-01",
        backfill_match_ids=[7],
        sheets_service=service_old,
    )
    assert [r[0] for r in res_old["rows"]] == ["G171"]
    assert res_old["rows"][0][6] == "10010"
    assert any("WAVE_END_JOB_ID" in msg for msg in res_old["infos"])


@pytest.mark.parametrize("paused_status", ["PAUSED", "AUTO_PAUSED"])
def test_config_paused_and_auto_paused_never_overwritten(tmp_path: Path, monkeypatch, paused_status: str):
    db_path = tmp_path / "test.db"
    _seed_db(db_path)
    monkeypatch.setattr(bqe, "fetch_and_parse_matches", lambda **kwargs: [])

    store = {
        "CONFIG": _base_config_rows(status=paused_status, priority_bucket_size="0"),
        "new_games_queue": [_header_row()],
        "baseball_pa_batch_queue": [_header_row()],
    }
    service = _FakeSheetsService(store)
    res = bqe.sync_new_matches_to_sheet(
        spreadsheet_id="sheet123",
        db_path=db_path,
        manifest_dir=_prepare_manifest_dir(tmp_path),
        since_date="2026-12-01",
        reactivate_completed=True,
        sheets_service=service,
    )
    assert res["appended_count"] == 3
    assert res["reactivated"] is False
    assert service.values_api.update_calls == []
    assert any(paused_status in w for w in res["warnings"])


def test_completed_reactivation_and_dry_run_and_step_summary(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "test.db"
    _seed_db(db_path)
    monkeypatch.setattr(bqe, "fetch_and_parse_matches", lambda **kwargs: [])

    # 1. PRIORITY_BUCKET_SIZE == 0 -> 自動喚醒為 ACTIVE
    store_wake = {
        "CONFIG": _base_config_rows(status="COMPLETED", priority_bucket_size="0"),
        "new_games_queue": [_header_row()],
        "baseball_pa_batch_queue": [_header_row()],
    }
    summary_file = tmp_path / "step_summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_file))
    service_wake = _FakeSheetsService(store_wake)
    res_wake = bqe.sync_new_matches_to_sheet(
        spreadsheet_id="sheet123",
        db_path=db_path,
        manifest_dir=_prepare_manifest_dir(tmp_path),
        since_date="2026-12-01",
        reactivate_completed=True,
        write_step_summary=True,
        sheets_service=service_wake,
    )
    assert res_wake["reactivated"] is True
    assert store_wake["CONFIG"][1][1] == "ACTIVE"
    assert "N001" in summary_file.read_text(encoding="utf-8")

    # 2. PRIORITY_BUCKET_SIZE == 1 -> 不喚醒
    store_no_wake = {
        "CONFIG": _base_config_rows(status="COMPLETED", priority_bucket_size="1", priority_wave_end_job_id="N001"),
        "new_games_queue": [_header_row()],
        "baseball_pa_batch_queue": [_header_row()],
    }
    service_no_wake = _FakeSheetsService(store_no_wake)
    res_no_wake = bqe.sync_new_matches_to_sheet(
        spreadsheet_id="sheet123",
        db_path=db_path,
        manifest_dir=_prepare_manifest_dir(tmp_path),
        since_date="2026-12-01",
        reactivate_completed=True,
        sheets_service=service_no_wake,
    )
    assert res_no_wake["reactivated"] is False
    assert store_no_wake["CONFIG"][1][1] == "COMPLETED"
    assert any("PRIORITY_WAVE_END_JOB_ID" in msg for msg in res_no_wake["infos"])

    # 3. dry_run=True -> 零寫入
    store_dry = {
        "CONFIG": _base_config_rows(status="COMPLETED", priority_bucket_size="0"),
        "new_games_queue": [_header_row()],
        "baseball_pa_batch_queue": [_header_row()],
    }
    service_dry = _FakeSheetsService(store_dry)
    res_dry = bqe.sync_new_matches_to_sheet(
        spreadsheet_id="sheet123",
        db_path=db_path,
        manifest_dir=_prepare_manifest_dir(tmp_path),
        since_date="2026-12-01",
        dry_run=True,
        reactivate_completed=True,
        sheets_service=service_dry,
    )
    assert res_dry["candidates_count"] == 3
    assert res_dry["appended_count"] == 0
    assert service_dry.values_api.append_calls == []
    assert service_dry.values_api.update_calls == []


def test_read_sheet_permission_error_raises_helpful_message():
    store = {"CONFIG": _base_config_rows()}
    service = _FakeSheetsService(
        store,
        error_map={"new_games_queue": RuntimeError("403 ACCESS_TOKEN_SCOPE_INSUFFICIENT")},
    )
    with pytest.raises(RuntimeError, match="setup_google_oauth.py"):
        bqe.read_sheet_queues_and_config(service, "sheet123")


def test_setup_google_oauth_scopes():
    assert "https://www.googleapis.com/auth/drive" in setup_google_oauth.DRIVE_SCOPES
    assert "https://www.googleapis.com/auth/spreadsheets" in setup_google_oauth.DRIVE_SCOPES
    assert "https://www.googleapis.com/auth/spreadsheets" in setup_google_oauth.SCOPES
    assert setup_google_oauth.YOUTUBE_SCOPES == ["https://www.googleapis.com/auth/youtube"]
