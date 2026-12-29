"""GitHub Actions 純 cookies.txt 未開賽比賽影片下載管線離線測試。

涵蓋 M1 (`scripts/unplayed_match_downloader.py`)、
M2 (`scripts/sync_unplayed_videos_to_drive.py`) 與
M3 (`.github/workflows/download-unplayed-matches.yml`) 契約驗證。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from scripts import sync_unplayed_videos_to_drive as sync_mod
from scripts import unplayed_match_downloader as dl_mod

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "download-unplayed-matches.yml"


def _create_minimal_test_db(db_path: Path) -> None:
    """建立含 matches / match_videos / youtube_videos 必要資料表之最小測試 SQLite DB。"""
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.executescript(
        """
        CREATE TABLE leagues (
            league_id INTEGER PRIMARY KEY,
            league_title TEXT,
            year INTEGER,
            season TEXT,
            tournament_type TEXT,
            age_group TEXT,
            division TEXT
        );
        CREATE TABLE teams (
            id INTEGER PRIMARY KEY,
            league_id INTEGER,
            team_name TEXT,
            division TEXT
        );
        CREATE TABLE matches (
            id INTEGER PRIMARY KEY,
            league_id INTEGER,
            team_id INTEGER,
            match_date_iso TEXT,
            match_time TEXT,
            away_team TEXT,
            home_team TEXT,
            away_score INTEGER,
            home_score INTEGER,
            boxscore_url TEXT
        );
        CREATE TABLE youtube_videos (
            video_id TEXT PRIMARY KEY,
            url TEXT,
            title TEXT,
            duration_sec INTEGER,
            broadcast_date_iso TEXT,
            broadcast_time TEXT,
            is_match_video INTEGER
        );
        CREATE TABLE match_videos (
            match_id INTEGER,
            video_id TEXT,
            sort_order INTEGER DEFAULT 0
        );
        INSERT INTO leagues VALUES (1, '2026秋季聯賽', 2026, '秋', '聯賽', 'U12', 'A組');
        INSERT INTO teams VALUES (1, 1, '台中小海盜', 'A組');
        INSERT INTO matches VALUES (10, 1, 1, '2026-12-20', '09:00', '台中小海盜', '對手A', NULL, NULL, 'http://example/10');
        INSERT INTO matches VALUES (11, 1, 1, '2026-12-21', '09:00', '台中小海盜', '對手B', NULL, NULL, 'http://example/11');
        INSERT INTO matches VALUES (12, 1, 1, '2026-12-22', '09:00', '台中小海盜', '對手C', NULL, NULL, 'http://example/12');
        INSERT INTO youtube_videos VALUES ('VidRemote01', 'https://www.youtube.com/watch?v=VidRemote01', '比賽1', 3600, '2026-12-20', '09:00', 1);
        INSERT INTO youtube_videos VALUES ('VidNew00002', 'https://www.youtube.com/watch?v=VidNew00002', '比賽2', 3600, '2026-12-21', '09:00', 1);
        INSERT INTO youtube_videos VALUES ('VidNew00003', 'https://www.youtube.com/watch?v=VidNew00003', '比賽3', 3600, '2026-12-22', '09:00', 1);
        INSERT INTO match_videos VALUES (10, 'VidRemote01', 0);
        INSERT INTO match_videos VALUES (11, 'VidNew00002', 0);
        INSERT INTO match_videos VALUES (12, 'VidNew00003', 0);
        """
    )
    conn.commit()
    conn.close()


class _FakeReq:
    def __init__(self, payload: dict[str, Any], *, chunked: bool = False) -> None:
        self._payload = payload
        self._chunked = chunked
        self._done = False

    def execute(self) -> dict[str, Any]:
        return self._payload

    def next_chunk(self) -> tuple[Any, Any]:
        if not self._done:
            self._done = True
            return None, self._payload
        return None, self._payload


class _FakeDriveFiles:
    def __init__(self, pages: dict[str, list[dict[str, Any]]]) -> None:
        self._pages = pages
        self.created: list[dict[str, Any]] = []
        self.updated: list[dict[str, Any]] = []
        self._next_id = 100

    def list(self, **kwargs: Any) -> _FakeReq:
        q = kwargs.get("q", "")
        token = kwargs.get("pageToken")
        # 擷取 parent_id：'<id>' in parents
        parent = q.split("'", 2)[1] if "'" in q else ""
        all_items = self._pages.get(parent, [])
        if token is None and len(all_items) > 2:
            return _FakeReq({"files": all_items[:2], "nextPageToken": "p2"})
        if token == "p2":
            return _FakeReq({"files": all_items[2:]})
        return _FakeReq({"files": all_items})

    def create(self, **kwargs: Any) -> _FakeReq:
        self._next_id += 1
        fid = f"created-{self._next_id}"
        body = kwargs.get("body", {})
        rec = {"id": fid, "name": body.get("name"), "parents": body.get("parents")}
        self.created.append(rec)
        return _FakeReq({"id": fid, "name": body.get("name"), "webViewLink": f"https://drive.google.com/file/d/{fid}/view"})

    def update(self, **kwargs: Any) -> _FakeReq:
        fid = kwargs.get("fileId")
        self.updated.append({"fileId": fid})
        return _FakeReq({"id": fid, "webViewLink": f"https://drive.google.com/file/d/{fid}/view"})


class _FakeDriveService:
    def __init__(self, pages: dict[str, list[dict[str, Any]]]) -> None:
        self._files = _FakeDriveFiles(pages)

    def files(self) -> _FakeDriveFiles:
        return self._files


# ---------- M1：scripts/unplayed_match_downloader.py 測試 ----------


def test_load_existing_inventory(tmp_path: Path) -> None:
    assert (
        dl_mod._extract_ytdlp_error_tail(
            "WARNING: something\nERROR: [youtube] AbCdEfGhIj1: Sign in to confirm you're not a bot",
            "null\n",
            1,
        )
        == "ERROR: [youtube] AbCdEfGhIj1: Sign in to confirm you're not a bot"
    )
    assert dl_mod._extract_ytdlp_error_tail("", "null\n", 1) == "exit=1"
    assert dl_mod._is_format_degraded_error("Requested format is not available") is True
    assert dl_mod._is_format_degraded_error("Only images are available for download") is True
    assert dl_mod._is_format_degraded_error("network timeout") is False
    alert_fmt = sync_mod.detect_cookie_or_bot_alert(
        {
            "summary": {"auth_or_bot_failures": 0, "format_degraded_failures": 0},
            "videos": [
                {
                    "video_id": "FmtVid12345",
                    "status": "failed",
                    "detail": "ERROR: [youtube] FmtVid12345: Requested format is not available",
                }
            ],
        }
    )
    assert alert_fmt["should_alert"] is True
    assert alert_fmt["format_degraded_failures"] == 1
    inv_file = tmp_path / "inv.json"
    inv_file.write_text(
        json.dumps(
            {
                "video_ids": ["AbCdEfGhIj1", " ", "XyZ12345678"],
                "filename_sizes": {"2026-12-20_AbCdEfGhIj1.mp4": 2000000, "bad": "oops"},
            }
        ),
        encoding="utf-8",
    )
    ids, sizes = dl_mod.load_existing_inventory(inv_file)
    assert ids == {"AbCdEfGhIj1", "XyZ12345678"}
    assert sizes == {"2026-12-20_AbCdEfGhIj1.mp4": 2000000}
    assert dl_mod.load_existing_inventory(None) == (set(), {})
    assert dl_mod.load_existing_inventory(tmp_path / "missing.json") == (set(), {})


def test_pot_server_url_passed_to_ytdlp_and_probe(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cmd = dl_mod.build_ytdlp_command(
        "AbCdEfGhIjK",
        tmp_path / "out.%(ext)s",
        working_cookies=tmp_path / "cookies.txt",
        pot_server_url="http://127.0.0.1:4416",
    )
    assert "--extractor-args" in cmd
    idx = cmd.index("--extractor-args")
    assert cmd[idx + 1] == "youtubepot-bgutilhttp:base_url=http://127.0.0.1:4416"
    assert "--proxy" not in cmd

    captured_cmds: list[list[str]] = []

    def _fake_run(c: list[str], **kwargs: Any) -> SimpleNamespace:
        captured_cmds.append(c)
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps(
                {
                    "formats": [
                        {"vcodec": "avc1", "acodec": "none", "height": 1080},
                        {"vcodec": "none", "acodec": "mp4a", "height": None},
                    ]
                }
            ),
            stderr="",
        )

    monkeypatch.setattr(dl_mod.subprocess, "run", _fake_run)
    res = dl_mod._probe_video_only_formats(
        "AbCdEfGhIjK",
        working_cookies=tmp_path / "cookies.txt",
        pot_server_url="http://127.0.0.1:4416",
    )
    assert res["error"] is None
    assert res["heights"] == [1080]
    assert "youtubepot-bgutilhttp:base_url=http://127.0.0.1:4416" in captured_cmds[0]


def test_merged_output_already_exists_remote_behavior(tmp_path: Path) -> None:
    group_items = [
        {"video_id": "SegOne11111", "match_date_iso": "2026-12-20", "duration_sec": 1800},
        {"video_id": "SegTwo22222", "match_date_iso": "2026-12-20", "duration_sec": 1800},
    ]
    remote_sizes = {"2026-12-20_SegOne11111.mp4": 500_000_000}

    # 情境 1：Drive 僅有舊單段檔（prev manifest 未記錄相同 merged_from）-> 不略過
    assert (
        dl_mod._merged_output_already_exists(
            tmp_path,
            group_items,
            prev_manifest_videos=[{"video_id": "SegOne11111", "status": "downloaded"}],
            skip_ffprobe=True,
            remote_filename_sizes=remote_sizes,
        )
        is None
    )

    # 情境 2：prev manifest 已確認相同 merged_from 且 Drive 存在合併檔 -> 整組略過
    found = dl_mod._merged_output_already_exists(
        tmp_path,
        group_items,
        prev_manifest_videos=[
            {
                "video_id": "SegOne11111",
                "merged_from": ["SegOne11111", "SegTwo22222"],
                "status": "downloaded",
            }
        ],
        skip_ffprobe=True,
        remote_filename_sizes=remote_sizes,
    )
    assert found == tmp_path / "2026-12-20_SegOne11111.mp4"


def test_scan_channel_skips_remote_existing_and_clears_pending(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pending_path = tmp_path / "pending.json"
    pending_path.write_text(
        json.dumps(
            {
                "updated_at_taipei": "2026-12-28T23:30:00+08:00",
                "videos": {
                    "VidDone1234": {
                        "url": "https://www.youtube.com/watch?v=VidDone1234",
                        "title": "小海盜 vs 對手",
                        "duration_sec": 3000,
                        "broadcast_date_iso": "2026-12-28",
                        "first_seen_iso": "2026-12-28",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        dl_mod,
        "list_channel_pirate_entries",
        lambda **kwargs: [
            {
                "video_id": "VidDone1234",
                "url": "https://www.youtube.com/watch?v=VidDone1234",
                "title": "小海盜 vs 對手",
                "duration_sec": 3000,
            }
        ],
    )
    targets = dl_mod.scan_channel_new_pirate_videos(
        exclude_video_ids=set(),
        output_dir=tmp_path / "out",
        today=date(2026, 12, 29),
        yt_cache_path=tmp_path / "cache.json",
        pending_path=pending_path,
        remote_existing_video_ids={"VidDone1234"},
    )
    assert targets == []
    saved_pending = json.loads(pending_path.read_text(encoding="utf-8"))
    assert "VidDone1234" not in saved_pending.get("videos", {})


def test_run_downloader_remote_skip_max_new_and_alert_summary(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db_path = tmp_path / "test.db"
    _create_minimal_test_db(db_path)
    out_dir = tmp_path / "out"
    inv_path = tmp_path / "inv.json"
    inv_path.write_text(
        json.dumps(
            {
                "video_ids": ["VidRemote01"],
                "filename_sizes": {"2026-12-20_VidRemote01.mp4": 99_000_000},
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(dl_mod, "_check_runtime_dependencies", lambda **kwargs: None)
    attempted: list[str] = []

    def _fake_download(vid: str, mdate: str, output_dir: Path, **kwargs: Any) -> dict[str, Any]:
        attempted.append(vid)
        return {
            "ok": False,
            "error": (
                "YouTube 僅回傳 360p 合併格式、無純視訊分流"
                "（疑似 player API 403 降級）"
            ),
        }

    monkeypatch.setattr(dl_mod, "download_single_video", _fake_download)

    rc = dl_mod.run_downloader(
        db_path=db_path,
        no_sync=True,
        output_dir=out_dir,
        as_of="2026-12-29 18:00",
        hours_before=3.0,
        sleep_sec=0.0,
        live_yt_discovery=False,
        channel_scan=False,
        skip_ffprobe=True,
        existing_video_ids_file=inv_path,
        pot_server_url="http://127.0.0.1:4416",
        pending_path=tmp_path / "pending.json",
        staging_dir=tmp_path / "staging",
        max_new_downloads=1,
    )
    assert rc == 1
    # VidRemote01 被遠端略過不佔配額，因此會嘗試 VidNew00002，並把 VidNew00003 延後
    assert attempted == ["VidNew00002"]

    manifest = json.loads((out_dir / "download_manifest.json").read_text(encoding="utf-8"))
    s = manifest["summary"]
    assert manifest["pot_server_url"] == "http://127.0.0.1:4416"
    assert s["skipped_existing"] == 1
    assert s["failed"] == 1
    assert s["deferred"] == 1
    assert s["auth_or_bot_failures"] == 0
    assert s["format_degraded_failures"] == 1


# ---------- M2：scripts/sync_unplayed_videos_to_drive.py 測試 ----------


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        ("2026-12-26_AbCdEfGhIj1.mp4", "AbCdEfGhIj1"),
        ("AbCdEfGhIj1.mp4", "AbCdEfGhIj1"),
        ("台中小海盜 vs 對手 [XyZ12345678].mp4", "XyZ12345678"),
        ("notes.txt", None),
        ("short.mp4", None),
    ],
)
def test_extract_video_id_from_filename(filename: str, expected: str | None) -> None:
    assert sync_mod.extract_video_id_from_filename(filename) == expected


def test_fetch_drive_existing_inventory_paginated() -> None:
    drive = _FakeDriveService(
        {
            "root-folder": [
                {"id": "f1", "name": "2026-12-20_AbCdEfGhIj1.mp4", "mimeType": "video/mp4", "size": str(5_000_000)},
                {"id": "f2", "name": "tiny_BadVid12345.mp4", "mimeType": "video/mp4", "size": "1024"},
                {"id": "f3", "name": "比賽 [XyZ12345678].mp4", "mimeType": "video/mp4", "size": str(9_000_000)},
                {"id": "state-dir", "name": "_state", "mimeType": sync_mod.DRIVE_FOLDER_MIME},
            ],
            "state-dir": [
                {"id": "s1", "name": "live_yt_cache.json", "mimeType": "application/json", "size": "500"},
            ],
        }
    )
    inv = sync_mod.fetch_drive_existing_inventory(drive, "root-folder")
    assert inv["video_ids"] == ["AbCdEfGhIj1", "XyZ12345678"]
    assert inv["state_folder_id"] == "state-dir"
    assert "live_yt_cache.json" in inv["state_files_by_name"]
    assert "2026-12-20_AbCdEfGhIj1.mp4" in inv["filename_sizes"]


def test_upload_new_merged_overwrite_and_skip_segments(tmp_path: Path) -> None:
    new_mp4 = tmp_path / "2026-12-26_NewVid11111.mp4"
    new_mp4.write_bytes(b"0" * 2048)
    merged_mp4 = tmp_path / "2026-12-26_Merged11111.mp4"
    merged_mp4.write_bytes(b"1" * 4096)
    same_mp4 = tmp_path / "2026-12-26_SameVid1111.mp4"
    same_mp4.write_bytes(b"2" * 3000)

    drive = _FakeDriveService({})
    inventory = {
        "files_by_name": {
            merged_mp4.name: {"id": "old-single-id", "name": merged_mp4.name, "size": 1000},
            same_mp4.name: {"id": "same-id", "name": same_mp4.name, "size": 3000},
        }
    }
    manifest = {
        "videos": [
            {"video_id": "NewVid11111", "status": "downloaded", "local_path": str(new_mp4)},
            {
                "video_id": "Merged11111",
                "status": "downloaded",
                "local_path": str(merged_mp4),
                "merged_from": ["Merged11111", "Merged22222"],
            },
            {"video_id": "SameVid1111", "status": "downloaded", "local_path": str(same_mp4)},
            {"video_id": "Merged22222", "status": "merged_segment", "local_path": str(merged_mp4)},
            {"video_id": "PendingSeg1", "status": "downloaded_segment_pending_merge", "local_path": str(new_mp4)},
        ]
    }

    stats = sync_mod.upload_new_and_merged_videos(
        drive,
        "root-folder",
        manifest,
        inventory,
        keep_local_files=False,
        media_factory=lambda: object(),
    )
    assert stats["uploaded"] == 1
    assert stats["overwritten"] == 1
    assert stats["skipped_drive_existing"] == 1
    assert stats["skipped_segments"] == 2
    assert stats["failed"] == 0
    assert [c["name"] for c in drive.files().created] == [new_mp4.name]
    assert drive.files().updated == [{"fileId": "old-single-id"}]
    # 上傳成功後應立即刪除本地檔釋放磁碟
    assert not new_mp4.exists()
    assert not merged_mp4.exists()
    assert same_mp4.exists()


def test_detect_alert_and_step_summary_redacts_secrets(tmp_path: Path) -> None:
    fake_secret = "SUPER_SECRET_COOKIE_VALUE_XYZ"
    manifest_ok = {
        "executed_at_taipei": "2026-12-29T18:00:00+08:00",
        "cutoff_at_taipei": "2026-12-29T15:00:00+08:00",
        "dry_run": False,
        "summary": {
            "target_videos": 1,
            "failed": 1,
            "auth_or_bot_failures": 0,
            "format_degraded_failures": 0,
        },
        "videos": [
            {"video_id": "TimeoutVid1", "status": "failed", "detail": "network timeout"}
        ],
        "unmatched_matches": [],
    }
    alert_ok = sync_mod.detect_cookie_or_bot_alert(manifest_ok, secrets=[fake_secret])
    assert alert_ok["should_alert"] is False

    manifest_bot = {
        **manifest_ok,
        "summary": {
            "target_videos": 1,
            "failed": 1,
            "auth_or_bot_failures": 1,
            "format_degraded_failures": 1,
        },
        "videos": [
            {
                "video_id": "BotVid12345",
                "status": "failed",
                "detail": f"HTTP Error 403 / 360p 合併格式 leaked={fake_secret}",
            }
        ],
    }
    alert_bot = sync_mod.detect_cookie_or_bot_alert(manifest_bot, secrets=[fake_secret])
    assert alert_bot["should_alert"] is True
    assert alert_bot["affected_video_ids"] == ["BotVid12345"]
    assert fake_secret not in json.dumps(alert_bot)

    summary_path = tmp_path / "summary.md"
    sync_mod.write_step_summary(
        manifest_bot,
        {"uploaded": 0, "overwritten": 0, "skipped_drive_existing": 0, "skipped_segments": 0, "failed": 0},
        alert_bot,
        summary_path,
        secrets=[fake_secret],
    )
    summary_text = summary_path.read_text(encoding="utf-8")
    assert "BotVid12345" in summary_text
    assert fake_secret not in summary_text


# ---------- M3：.github/workflows/download-unplayed-matches.yml 契約測試 ----------


def test_download_unplayed_workflow_contract() -> None:
    raw = WORKFLOW_PATH.read_text(encoding="utf-8")
    assert "muse-unplayed-downloader" not in raw, "Workflow 不可參照 muse-unplayed-downloader 目錄"

    wf = yaml.safe_load(raw)
    on_block = wf.get("on") or wf.get(True)
    assert isinstance(on_block, dict)
    crons = [item["cron"] for item in on_block["schedule"]]
    assert "15 2 * * *" in crons
    assert "30 15 * * *" in crons

    inputs = on_block["workflow_dispatch"]["inputs"]
    for key in ("dry_run", "max_downloads", "hours_before", "channel_scan_days", "as_of", "skip_upload"):
        assert key in inputs

    assert wf["permissions"] == {"contents": "read", "issues": "write"}
    assert wf["concurrency"]["group"] == "unplayed-video-downloader"
    assert wf["concurrency"]["cancel-in-progress"] is False

    steps_text = raw
    for required in (
        "scripts/state_store.py pull --assets db",
        "brainicism/bgutil-ytdlp-pot-provider",
        "bgutil-ytdlp-pot-provider",
        "YT_COOKIES_BASE64",
        "GDRIVE_VIDEOS_FOLDER_ID",
        "scripts/sync_unplayed_videos_to_drive.py",
        "yt-cookies-alert",
        "if: always()",
        "rm -f \"${RUNNER_TEMP}/yt_cookies.txt\"",
        "docker rm -f bgutil-provider",
    ):
        assert required in steps_text, f"Workflow 缺少關鍵設定：{required}"
