"""scripts/sync_colab_outputs.py 離線單元測試 (tests/test_sync_colab_outputs.py)。"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.sync_colab_outputs import (  # noqa: E402
    build_unique_backup_path,
    main,
    run_sync,
)


def _create_mini_db(
    db_path: Path,
    *,
    matches: list[tuple[int, str]],
    clips: list[tuple[int, str, int]],
) -> None:
    """建立含 matches 與 player_video_clips 資料表之迷你 SQLite 資料庫。"""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute(
            """
            CREATE TABLE matches (
                id INTEGER PRIMARY KEY,
                match_date_iso TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE player_video_clips (
                id INTEGER PRIMARY KEY,
                match_id INTEGER NOT NULL,
                player_uid TEXT NOT NULL,
                start_sec INTEGER NOT NULL,
                FOREIGN KEY (match_id) REFERENCES matches(id)
            )
            """
        )
        conn.executemany(
            "INSERT INTO matches (id, match_date_iso) VALUES (?, ?)",
            matches,
        )
        conn.executemany(
            "INSERT INTO player_video_clips (match_id, player_uid, start_sec) VALUES (?, ?, ?)",
            clips,
        )
        conn.commit()
    finally:
        conn.close()


def _write_valid_clips_json(path: Path, *, total_clips: int = 10) -> None:
    """寫入符合結構檢查之 player-clips.json。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": "1.0.0",
        "meta": {"counts": {"total_clips": total_clips}},
        "players": {"player_a_2015-01": {"player_uid": "player_a_2015-01"}},
    }
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _write_json(path: Path, obj: dict) -> None:
    """寫入一般 UTF-8 JSON 快取檔案。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")


def test_sync_whitelist_and_db_backup_end_to_end(tmp_path: Path) -> None:
    """驗證白名單 5 項與 pirates.db 先備份後覆蓋，且 Drive 原檔完全保留。"""
    drive_dir = tmp_path / "drive_data"
    local_root = tmp_path / "local_repo"
    backup_dir = local_root / "data" / "poc_eval"

    # 建立本機舊版檔案
    _write_valid_clips_json(local_root / "web" / "public" / "data" / "player-clips.json", total_clips=5)
    _write_json(local_root / "data" / "transcripts" / "vid1.json", {"v": "old"})
    _create_mini_db(
        local_root / "data" / "pirates.db",
        matches=[(1, "2026-11-01")],
        clips=[(1, "p1", 100)],
    )

    # 建立 Drive 新版檔案
    _write_valid_clips_json(drive_dir / "player-clips.json", total_clips=12)
    _write_json(drive_dir / "transcripts" / "vid1.json", {"v": "new"})
    _write_json(drive_dir / "transcripts" / "vid2.json", {"v": "added"})
    _write_json(drive_dir / "video_timelines" / "tl1.json", {"ok": True})
    _write_json(drive_dir / "vlm_cache" / "vlm1.json", {"ok": True})
    _write_json(drive_dir / "scorebug_cache" / "sb1.json", {"ok": True})
    _create_mini_db(
        drive_dir / "pirates.db",
        matches=[(1, "2026-11-01"), (2, "2026-11-15")],
        clips=[(1, "p1", 100), (2, "p2", 250)],
    )

    report = run_sync(
        drive_data_dir=drive_dir,
        local_root=local_root,
        db_backup_dir=backup_dir,
        dry_run=False,
    )

    # 驗證白名單 5 項統計與目標內容
    buckets = {b.name: b for b in report["buckets"]}
    assert buckets["player-clips.json"].updated == 1
    assert buckets["data/transcripts/"].updated == 1
    assert buckets["data/transcripts/"].added == 1
    assert buckets["data/video_timelines/"].added == 1
    assert buckets["data/vlm_cache/"].added == 1
    assert buckets["data/scorebug_cache/"].added == 1

    clips_data = json.loads((local_root / "web" / "public" / "data" / "player-clips.json").read_text(encoding="utf-8"))
    assert clips_data["meta"]["counts"]["total_clips"] == 12
    assert json.loads((local_root / "data" / "transcripts" / "vid1.json").read_text(encoding="utf-8")) == {"v": "new"}

    # 驗證 pirates.db 先備份本機舊檔再覆蓋新版
    db_res = report["db_result"]
    assert db_res.status == "updated"
    assert db_res.backup_path is not None
    assert db_res.backup_path.is_file()
    assert db_res.backup_path.parent == backup_dir

    # 備份檔保留舊資料 (1 場)，本機 data/pirates.db 更新為新資料 (2 場)
    conn_bak = sqlite3.connect(str(db_res.backup_path))
    assert conn_bak.execute("SELECT COUNT(*) FROM matches").fetchone()[0] == 1
    conn_bak.close()

    conn_new = sqlite3.connect(str(local_root / "data" / "pirates.db"))
    assert conn_new.execute("SELECT COUNT(*) FROM matches").fetchone()[0] == 2
    conn_new.close()

    # 驗證 Drive 原檔完全未被刪除
    assert (drive_dir / "player-clips.json").is_file()
    assert (drive_dir / "pirates.db").is_file()
    assert (drive_dir / "transcripts" / "vid1.json").is_file()
    assert (drive_dir / "scorebug_cache" / "sb1.json").is_file()


def test_blacklist_excluded_and_local_extras_preserved(tmp_path: Path) -> None:
    """驗證黑名單檔案不會同步，且本機既有額外檔案不會被刪除。"""
    drive_dir = tmp_path / "drive_data"
    local_root = tmp_path / "local_repo"
    backup_dir = local_root / "data" / "poc_eval"

    # Drive 放入許多非白名單項目
    (drive_dir / "videos").mkdir(parents=True, exist_ok=True)
    (drive_dir / "videos" / "match1.mp4").write_bytes(b"video")
    (drive_dir / "raw_html").mkdir(parents=True, exist_ok=True)
    (drive_dir / "raw_html" / "page.html").write_text("<html/>", encoding="utf-8")
    (drive_dir / "tmp_clips_media").mkdir(parents=True, exist_ok=True)
    (drive_dir / "tmp_clips_media" / "a.wav").write_bytes(b"wav")
    (drive_dir / "poc_eval").mkdir(parents=True, exist_ok=True)
    (drive_dir / "poc_eval" / "note.txt").write_text("drive-note", encoding="utf-8")
    (drive_dir / "player_clip_overrides.csv").write_text("drive-csv", encoding="utf-8")
    (drive_dir / "youtube_videos.json").write_text('{"drive": true}', encoding="utf-8")
    _write_json(drive_dir / "transcripts" / "from_drive.json", {"from": "drive"})

    # 本機既有受保護與額外檔案
    (local_root / "data" / "review_pages").mkdir(parents=True, exist_ok=True)
    (local_root / "data" / "review_pages" / "audit.html").write_text("keep-me", encoding="utf-8")
    (local_root / "data").mkdir(parents=True, exist_ok=True)
    (local_root / "data" / "player_clip_overrides.csv").write_text("local-csv", encoding="utf-8")
    (local_root / "data" / "youtube_videos.json").write_text('{"local": true}', encoding="utf-8")
    _write_json(local_root / "data" / "transcripts" / "local_only.json", {"from": "local"})

    run_sync(
        drive_data_dir=drive_dir,
        local_root=local_root,
        db_backup_dir=backup_dir,
        skip_db=True,
    )

    assert not (local_root / "data" / "videos").exists()
    assert not (local_root / "data" / "raw_html").exists()
    assert not (local_root / "data" / "tmp_clips_media").exists()
    assert not (local_root / "data" / "poc_eval" / "note.txt").exists()
    assert (local_root / "data" / "player_clip_overrides.csv").read_text(encoding="utf-8") == "local-csv"
    assert (local_root / "data" / "youtube_videos.json").read_text(encoding="utf-8") == '{"local": true}'
    assert (local_root / "data" / "review_pages" / "audit.html").read_text(encoding="utf-8") == "keep-me"
    assert (local_root / "data" / "transcripts" / "local_only.json").is_file()
    assert (local_root / "data" / "transcripts" / "from_drive.json").is_file()


def test_unchanged_files_and_same_db_skipped(tmp_path: Path) -> None:
    """重複同步時內容相同項目應標記為 unchanged，且不重複建立 DB 備份。"""
    drive_dir = tmp_path / "drive_data"
    local_root = tmp_path / "local_repo"
    local_root.mkdir(parents=True, exist_ok=True)
    backup_dir = local_root / "data" / "poc_eval"

    _write_valid_clips_json(drive_dir / "player-clips.json", total_clips=8)
    _write_json(drive_dir / "vlm_cache" / "a.json", {"k": 1})
    _create_mini_db(drive_dir / "pirates.db", matches=[(1, "2026-11-01")], clips=[(1, "p1", 10)])

    first = run_sync(drive_data_dir=drive_dir, local_root=local_root, db_backup_dir=backup_dir)
    assert first["db_result"].status == "added"

    second = run_sync(drive_data_dir=drive_dir, local_root=local_root, db_backup_dir=backup_dir)
    buckets = {b.name: b for b in second["buckets"]}
    assert buckets["player-clips.json"].unchanged == 1
    assert buckets["player-clips.json"].updated == 0
    assert buckets["data/vlm_cache/"].unchanged == 1
    assert buckets["data/vlm_cache/"].updated == 0
    assert second["db_result"].status == "unchanged"
    assert second["db_result"].backup_path is None
    assert not backup_dir.exists()


def test_dry_run_no_side_effects(tmp_path: Path) -> None:
    """--dry-run 模式必須精準統計預計異動，但不建立或修改任何檔案。"""
    drive_dir = tmp_path / "drive_data"
    local_root = tmp_path / "local_repo"
    backup_dir = local_root / "data" / "poc_eval"

    _write_valid_clips_json(drive_dir / "player-clips.json", total_clips=20)
    _write_json(drive_dir / "transcripts" / "t1.json", {"a": 1})
    _create_mini_db(local_root / "data" / "pirates.db", matches=[(1, "2026-11-01")], clips=[])
    _create_mini_db(drive_dir / "pirates.db", matches=[(1, "2026-11-01"), (2, "2026-11-02")], clips=[])

    report = run_sync(
        drive_data_dir=drive_dir,
        local_root=local_root,
        db_backup_dir=backup_dir,
        dry_run=True,
    )

    buckets = {b.name: b for b in report["buckets"]}
    assert buckets["player-clips.json"].added == 1
    assert buckets["data/transcripts/"].added == 1
    assert report["db_result"].status == "updated"
    assert report["db_result"].backup_path is not None

    # 實際磁碟完全沒變動
    assert not (local_root / "web" / "public" / "data" / "player-clips.json").exists()
    assert not (local_root / "data" / "transcripts" / "t1.json").exists()
    assert not backup_dir.exists()
    conn = sqlite3.connect(str(local_root / "data" / "pirates.db"))
    assert conn.execute("SELECT COUNT(*) FROM matches").fetchone()[0] == 1
    conn.close()


def test_corrupted_json_and_temp_files_blocked(tmp_path: Path) -> None:
    """損壞 JSON、缺欄位 JSON、0 bytes 檔案與系統暫存檔必須被攔截，保留本機正常檔。"""
    drive_dir = tmp_path / "drive_data"
    local_root = tmp_path / "local_repo"
    backup_dir = local_root / "data" / "poc_eval"

    # 本機已有正常檔案
    local_clips = local_root / "web" / "public" / "data" / "player-clips.json"
    _write_valid_clips_json(local_clips, total_clips=99)
    local_cache = local_root / "data" / "transcripts" / "bad.json"
    _write_json(local_cache, {"safe": True})

    # Drive 放入異常或未同步完的檔案
    (drive_dir / "player-clips.json").parent.mkdir(parents=True, exist_ok=True)
    (drive_dir / "player-clips.json").write_text('{"schema_version": "1.0"}', encoding="utf-8")  # 缺 players/meta
    (drive_dir / "transcripts").mkdir(parents=True, exist_ok=True)
    (drive_dir / "transcripts" / "bad.json").write_text("{broken json", encoding="utf-8")
    (drive_dir / "transcripts" / "empty.json").write_bytes(b"")
    (drive_dir / "transcripts" / "desktop.ini").write_text("sys", encoding="utf-8")
    (drive_dir / "transcripts" / "syncing.json.tmp").write_text("tmp", encoding="utf-8")
    _write_json(drive_dir / "transcripts" / "good.json", {"ok": 1})

    report = run_sync(
        drive_data_dir=drive_dir,
        local_root=local_root,
        db_backup_dir=backup_dir,
        skip_db=True,
    )
    buckets = {b.name: b for b in report["buckets"]}
    assert buckets["player-clips.json"].skipped == 1
    assert buckets["data/transcripts/"].skipped == 2  # bad.json, empty.json
    assert buckets["data/transcripts/"].ignored_temp == 2  # desktop.ini, syncing.json.tmp
    assert buckets["data/transcripts/"].added == 1  # good.json

    # 本機既有正常檔案未被覆蓋
    assert json.loads(local_clips.read_text(encoding="utf-8"))["meta"]["counts"]["total_clips"] == 99
    assert json.loads(local_cache.read_text(encoding="utf-8")) == {"safe": True}
    assert not (local_root / "data" / "transcripts" / "empty.json").exists()
    assert not (local_root / "data" / "transcripts" / "desktop.ini").exists()


def test_corrupted_drive_db_preserves_local_db(tmp_path: Path) -> None:
    """Drive pirates.db 損壞或缺資料表時，不可動到本機 DB 或產生備份檔。"""
    drive_dir = tmp_path / "drive_data"
    local_root = tmp_path / "local_repo"
    backup_dir = local_root / "data" / "poc_eval"

    _create_mini_db(local_root / "data" / "pirates.db", matches=[(1, "2026-11-01")], clips=[(1, "p1", 10)])
    drive_dir.mkdir(parents=True, exist_ok=True)
    (drive_dir / "pirates.db").write_bytes(b"not a valid sqlite database")

    report = run_sync(drive_data_dir=drive_dir, local_root=local_root, db_backup_dir=backup_dir)
    db_res = report["db_result"]
    assert db_res.status == "skipped_invalid"
    assert db_res.backup_path is None
    assert not backup_dir.exists()

    conn = sqlite3.connect(str(local_root / "data" / "pirates.db"))
    assert conn.execute("SELECT COUNT(*) FROM matches").fetchone()[0] == 1
    conn.close()


def test_cli_skip_flags_only_caches_and_invalid_cache_name(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """驗證 --skip-db、--skip-clips-json、--only-caches 與無效快取名稱錯誤處理。"""
    drive_dir = tmp_path / "drive_data"
    local_root = tmp_path / "local_repo"
    local_root.mkdir(parents=True, exist_ok=True)

    _write_valid_clips_json(drive_dir / "player-clips.json")
    _write_json(drive_dir / "transcripts" / "a.json", {"a": 1})
    _write_json(drive_dir / "vlm_cache" / "b.json", {"b": 2})
    _write_json(drive_dir / "scorebug_cache" / "c.json", {"c": 3})
    _create_mini_db(drive_dir / "pirates.db", matches=[(1, "2026-11-01")], clips=[])

    rc = main(
        [
            "--drive-data-dir",
            str(drive_dir),
            "--local-root",
            str(local_root),
            "--skip-clips-json",
            "--skip-db",
            "--only-caches",
            "transcripts,vlm_cache",
        ]
    )
    assert rc == 0
    assert (local_root / "data" / "transcripts" / "a.json").is_file()
    assert (local_root / "data" / "vlm_cache" / "b.json").is_file()
    assert not (local_root / "data" / "scorebug_cache" / "c.json").exists()
    assert not (local_root / "web" / "public" / "data" / "player-clips.json").exists()
    assert not (local_root / "data" / "pirates.db").exists()

    # 無效快取名稱應回傳非零退出碼
    rc_bad = main(
        [
            "--drive-data-dir",
            str(drive_dir),
            "--local-root",
            str(local_root),
            "--only-caches",
            "videos",
        ]
    )
    assert rc_bad == 1
    captured = capsys.readouterr()
    assert "不支援的快取目錄名稱" in captured.err


def test_backup_filename_collision_avoidance(tmp_path: Path) -> None:
    """同秒內已存在備份檔時，應自動遞增 _1、_2 後綴避免覆蓋。"""
    backup_dir = tmp_path / "poc_eval"
    backup_dir.mkdir(parents=True, exist_ok=True)

    p0 = build_unique_backup_path(backup_dir, timestamp="20261202_135500")
    assert p0.name == "pirates_backup_20261202_135500.db"
    p0.write_bytes(b"0")

    p1 = build_unique_backup_path(backup_dir, timestamp="20261202_135500")
    assert p1.name == "pirates_backup_20261202_135500_1.db"
    p1.write_bytes(b"1")

    p2 = build_unique_backup_path(backup_dir, timestamp="20261202_135500")
    assert p2.name == "pirates_backup_20261202_135500_2.db"


def test_recursive_cache_subdirectories(tmp_path: Path) -> None:
    """快取目錄內含巢狀子目錄時，應保留相對路徑結構正確同步。"""
    drive_dir = tmp_path / "drive_data"
    local_root = tmp_path / "local_repo"
    local_root.mkdir(parents=True, exist_ok=True)
    backup_dir = local_root / "data" / "poc_eval"

    _write_json(drive_dir / "scorebug_cache" / "2026" / "match_10" / "frame_01.json", {"score": "1:0"})

    report = run_sync(
        drive_data_dir=drive_dir,
        local_root=local_root,
        db_backup_dir=backup_dir,
        skip_clips_json=True,
        skip_db=True,
        cache_names=["scorebug_cache"],
    )
    assert report["buckets"][0].added == 1
    target_file = local_root / "data" / "scorebug_cache" / "2026" / "match_10" / "frame_01.json"
    assert target_file.is_file()
    assert json.loads(target_file.read_text(encoding="utf-8")) == {"score": "1:0"}


def test_matches_decrease_warning(tmp_path: Path) -> None:
    """當 Drive pirates.db 場次數少於本機舊檔時，應備份覆蓋並產生醒目警告。"""
    drive_dir = tmp_path / "drive_data"
    local_root = tmp_path / "local_repo"
    backup_dir = local_root / "data" / "poc_eval"

    _create_mini_db(
        local_root / "data" / "pirates.db",
        matches=[(1, "2026-11-01"), (2, "2026-11-15"), (3, "2026-12-01")],
        clips=[],
    )
    _create_mini_db(
        drive_dir / "pirates.db",
        matches=[(1, "2026-11-01"), (2, "2026-11-15")],
        clips=[(1, "p1", 50)],
    )

    report = run_sync(drive_data_dir=drive_dir, local_root=local_root, db_backup_dir=backup_dir)
    db_res = report["db_result"]
    assert db_res.status == "updated"
    assert db_res.backup_path is not None and db_res.backup_path.is_file()
    assert db_res.warning is not None
    assert "少於本機舊檔" in db_res.warning

    from scripts.sync_colab_outputs import format_sync_report

    text = format_sync_report(report)
    assert "scripts/state_store.py push --assets db" in text
    assert "data/pipeline_state.json" in text
    assert "勿提交 data/pirates.db" in text
