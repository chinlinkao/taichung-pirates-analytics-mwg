"""Modal Serverless GPU 排程腳本與 GitHub Actions 工作流離線單元測試 (tests/test_modal_clips_scheduler.py)。"""

from __future__ import annotations

import base64
import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts import modal_clips_scheduler as mcs


def _init_scheduler_test_db(db_path: Path) -> None:
    """建立含 matches / match_videos / player_video_clips 之測試 SQLite DB。"""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.executescript(
        """
        CREATE TABLE matches (
            id INTEGER PRIMARY KEY,
            match_date_iso TEXT,
            boxscore_url TEXT,
            pbp_url TEXT
        );
        CREATE TABLE match_videos (
            match_id INTEGER NOT NULL,
            video_id TEXT NOT NULL,
            FOREIGN KEY (match_id) REFERENCES matches(id)
        );
        CREATE TABLE youtube_videos (
            video_id TEXT PRIMARY KEY,
            duration_sec INTEGER
        );
        CREATE TABLE player_video_clips (
            id INTEGER PRIMARY KEY,
            match_id INTEGER NOT NULL,
            player_uid TEXT NOT NULL,
            start_sec INTEGER NOT NULL,
            FOREIGN KEY (match_id) REFERENCES matches(id)
        );

        -- 場次 1：已有文字紀錄且已入庫片段
        INSERT INTO matches VALUES (1, '2026-12-06', 'http://box/1', 'http://pbp/1');
        INSERT INTO match_videos VALUES (1, 'VID_DONE001');
        INSERT INTO player_video_clips VALUES (1, 1, 'P_001', 100);

        -- 場次 2：已有文字紀錄但尚未入庫片段（例如昨天預熱過，今天官網剛補齊文字）
        INSERT INTO matches VALUES (2, '2026-12-07', 'http://box/2', 'http://pbp/2');
        INSERT INTO match_videos VALUES (2, 'VID_NEED_AL');

        -- 場次 3：尚無官網文字紀錄
        INSERT INTO matches VALUES (3, '2026-12-08', NULL, NULL);
        INSERT INTO match_videos VALUES (3, 'VID_UNPUB01');

        -- 場次 4：早於 since_date 的歷史場次
        INSERT INTO matches VALUES (4, '2026-10-15', 'http://box/4', 'http://pbp/4');
        INSERT INTO match_videos VALUES (4, 'VID_OLD0001');
        """
    )
    conn.commit()
    conn.close()


def test_decode_rclone_config_validation_and_redaction(tmp_path: Path) -> None:
    """驗證 Base64 解碼、無效內容不洩漏原文與機密遮罩。"""
    conf_raw = "[gdrive]\ntype = drive\ntoken = {\"access_token\":\"secret_tok_123\"}\n"
    b64_ok = base64.b64encode(conf_raw.encode("utf-8")).decode("ascii")

    conf_path = mcs.decode_rclone_config(f"  {b64_ok[:12]}\n{b64_ok[12:]}  ", tmp_path)
    assert conf_path.is_file()
    assert "[gdrive]" in conf_path.read_text(encoding="utf-8")

    # 非法 Base64 不可把密文印進錯誤訊息
    bad_secret = "NOT_VALID_BASE64_SECRET_XYZ!!!"
    with pytest.raises(ValueError) as exc_info:
        mcs.decode_rclone_config(bad_secret, tmp_path / "bad1")
    assert bad_secret not in str(exc_info.value)

    # 缺少 [remote] section 應拒絕並刪除檔案
    b64_no_sec = base64.b64encode(b"token = abc\n").decode("ascii")
    with pytest.raises(ValueError, match="設定區段"):
        mcs.decode_rclone_config(b64_no_sec, tmp_path / "bad2")
    assert not (tmp_path / "bad2" / "rclone.conf").exists()

    # URL-encoded 機密遮罩檢查
    raw_secret = "tok+123/abc="
    masked = mcs.sanitize_secret_text(f"err {raw_secret} and tok%2B123%2Fabc%3D", [raw_secret])
    assert raw_secret not in masked
    assert "tok%2B123" not in masked
    assert "***REDACTED***" in masked


def test_parse_rclone_lsjson_videos_filters_and_extracts_ids() -> None:
    """驗證 rclone lsjson 解析 Muse 檔名、子目錄、過濾 .tmp.mp4 與小檔及快取 stem 解析。"""
    lsjson = json.dumps(
        [
            {"Path": "subdir", "Name": "subdir", "Size": 0, "IsDir": True},
            {"Path": "2026-12-06_9HydnY01u4Y.mp4", "Name": "2026-12-06_9HydnY01u4Y.mp4", "Size": 50_000_000, "IsDir": False},
            {"Path": "sub/精彩賽事 [AbCdEfGhIjK].mp4", "Name": "精彩賽事 [AbCdEfGhIjK].mp4", "Size": 25_000_000, "IsDir": False},
            {"Path": "2026-12-06_TmpSkip001.tmp.mp4", "Name": "2026-12-06_TmpSkip001.tmp.mp4", "Size": 30_000_000, "IsDir": False},
            {"Path": "2026-12-06_TinySkip01.mp4", "Name": "2026-12-06_TinySkip01.mp4", "Size": 500_000, "IsDir": False},
            {"Path": "readme.txt", "Name": "readme.txt", "Size": 2_000_000, "IsDir": False},
        ]
    )
    videos = mcs.parse_rclone_lsjson_videos(lsjson, known_video_ids={"9HydnY01u4Y", "AbCdEfGhIjK"})
    assert set(videos.keys()) == {"9HydnY01u4Y", "AbCdEfGhIjK"}
    assert videos["9HydnY01u4Y"]["path"] == "2026-12-06_9HydnY01u4Y.mp4"
    assert videos["AbCdEfGhIjK"]["path"] == "sub/精彩賽事 [AbCdEfGhIjK].mp4"

    stems_raw = json.dumps(
        [
            {"Name": "9HydnY01u4Y.json", "Size": 1200, "IsDir": False},
            {"Name": "broken_empty.json", "Size": 2, "IsDir": False},
            {"Name": "ignore.txt", "Size": 500, "IsDir": False},
        ]
    )
    assert mcs.parse_rclone_lsjson_stem_set(stems_raw) == {"9HydnY01u4Y"}


def test_plan_modal_dispatch_work_idle_skips_gpu(tmp_path: Path) -> None:
    """所有 Muse 影片已完成快取且入庫（或未發布者已預熱）時，應略過啟動 GPU。"""
    db_path = tmp_path / "pirates.db"
    _init_scheduler_test_db(db_path)

    muse_videos = {
        "VID_DONE001": {"video_id": "VID_DONE001", "path": "2026-12-06_VID_DONE001.mp4", "size": 5_000_000},
        "VID_UNPUB01": {"video_id": "VID_UNPUB01", "path": "2026-12-08_VID_UNPUB01.mp4", "size": 5_000_000},
        "VID_OLD0001": {"video_id": "VID_OLD0001", "path": "2026-10-15_VID_OLD0001.mp4", "size": 5_000_000},
    }
    plan = mcs.plan_modal_dispatch_work(
        db_path=db_path,
        muse_remote_videos=muse_videos,
        cached_timeline_vids={"VID_DONE001", "VID_UNPUB01"},
        cached_transcript_vids={"VID_DONE001", "VID_UNPUB01"},
        since_date="2026-11-01",
    )
    assert plan["should_launch_gpu"] is False
    assert plan["files_to_download"] == []
    assert "VID_DONE001" in plan["already_done_video_ids"]
    assert "VID_UNPUB01" in plan["unpublished_precached_video_ids"]


def test_plan_modal_dispatch_work_new_unpublished_triggers_precache(tmp_path: Path) -> None:
    """新上傳尚無官網文字之影片，precache_unpublished=True 應觸發 GPU 預熱，False 則略過。"""
    db_path = tmp_path / "pirates.db"
    _init_scheduler_test_db(db_path)

    muse_videos = {
        "VID_UNPUB01": {"video_id": "VID_UNPUB01", "path": "2026-12-08_VID_UNPUB01.mp4", "size": 8_000_000},
        "VID_UNBND01": {"video_id": "VID_UNBND01", "path": "2026-12-09_VID_UNBND01.mp4", "size": 8_000_000},
    }
    plan_on = mcs.plan_modal_dispatch_work(
        db_path=db_path,
        muse_remote_videos=muse_videos,
        cached_timeline_vids=set(),
        cached_transcript_vids=set(),
        since_date="2026-11-01",
        precache_unpublished=True,
    )
    assert plan_on["should_launch_gpu"] is True
    assert plan_on["gpu_needed_video_ids"] == ["VID_UNBND01", "VID_UNPUB01"]
    assert plan_on["files_to_download"] == [
        "2026-12-09_VID_UNBND01.mp4",
        "2026-12-08_VID_UNPUB01.mp4",
    ]

    plan_off = mcs.plan_modal_dispatch_work(
        db_path=db_path,
        muse_remote_videos=muse_videos,
        cached_timeline_vids=set(),
        cached_transcript_vids=set(),
        since_date="2026-11-01",
        precache_unpublished=False,
    )
    assert plan_off["should_launch_gpu"] is False
    assert plan_off["files_to_download"] == []


def test_plan_modal_dispatch_work_precached_now_published_triggers_align(tmp_path: Path) -> None:
    """昨日已預熱快取、今日官網補齊文字且尚未入庫片段之場次，應喚醒執行對齊且只抓該支影片。"""
    db_path = tmp_path / "pirates.db"
    _init_scheduler_test_db(db_path)

    muse_videos = {
        "VID_DONE001": {"video_id": "VID_DONE001", "path": "2026-12-06_VID_DONE001.mp4", "size": 8_000_000},
        "VID_NEED_AL": {"video_id": "VID_NEED_AL", "path": "2026-12-07_VID_NEED_AL.mp4", "size": 8_000_000},
    }
    plan = mcs.plan_modal_dispatch_work(
        db_path=db_path,
        muse_remote_videos=muse_videos,
        cached_timeline_vids={"VID_DONE001", "VID_NEED_AL"},
        cached_transcript_vids={"VID_DONE001", "VID_NEED_AL"},
        since_date="2026-11-01",
    )
    assert plan["should_launch_gpu"] is True
    assert plan["gpu_needed_video_ids"] == []
    assert plan["align_needed_match_ids"] == [2]
    assert plan["align_needed_video_ids"] == ["VID_NEED_AL"]
    assert plan["files_to_download"] == ["2026-12-07_VID_NEED_AL.mp4"]


def test_build_rclone_copy_cmd_never_uses_destructive_sync(tmp_path: Path) -> None:
    """確認所有 rclone 指令皆使用安全增量 copy --update，絕不使用 sync / purge / delete。"""
    conf = tmp_path / "rclone.conf"
    cmd = mcs.build_rclone_copy_cmd(
        conf,
        "gdrive:yt_daily_job/cloud_sync_upload",
        "/tmp/muse_upload",
        include_patterns=["sub/2026-12-06_9HydnY01u4Y.mp4"],
    )
    assert cmd[:2] == ["rclone", "copy"]
    assert "--update" in cmd
    assert "--config" in cmd
    assert "/sub/2026-12-06_9HydnY01u4Y.mp4" in cmd
    for forbidden in ("sync", "purge", "delete", "deletefile"):
        assert forbidden not in cmd


def test_execute_gpu_clips_job_pushes_back_caches_and_cleans_up_even_on_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """即使 cloud_clips_update.py 拋錯，finally 仍須回寫快取與日誌至 Drive、commit Volume 並清掉暫存密鑰。"""
    conf_raw = "[gdrive]\ntype = drive\n"
    monkeypatch.setenv("RCLONE_CONFIG_B64", base64.b64encode(conf_raw.encode("utf-8")).decode("ascii"))
    monkeypatch.setenv("YT_COOKIES_B64", "")
    monkeypatch.setenv("GITHUB_PAT", "fake_pat_xyz")
    monkeypatch.setenv("GEMINI_API_KEY", "fake_gem_key")

    vol_root = tmp_path / "vol"
    recorded_cmds: list[list[str]] = []
    commit_calls = 0

    def fake_commit() -> None:
        nonlocal commit_calls
        commit_calls += 1

    def fake_run_cmd(
        cmd: list[str],
        *,
        cwd: Any = None,
        env: Any = None,
        secrets: Any = (),
        stream: bool = False,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        recorded_cmds.append(list(cmd))
        # 模擬建立 log 與快取後，cloud_clips_update.py 失敗
        if len(cmd) >= 3 and cmd[2] == "scripts/cloud_clips_update.py":
            log_idx = cmd.index("--log-file") + 1
            Path(cmd[log_idx]).write_text("simulated failure log\n", encoding="utf-8")
            (vol_root / "drive_mirror" / "data" / "video_timelines" / "VID1.json").write_text("{}", encoding="utf-8")
            raise RuntimeError("simulated cloud_clips_update failure")
        return subprocess.CompletedProcess(list(cmd), 0, "", "")

    with mock.patch("scripts.modal_clips_scheduler._run_cmd", side_effect=fake_run_cmd):
        with pytest.raises(RuntimeError, match="simulated cloud_clips_update failure"):
            mcs.execute_gpu_clips_job(
                since_date="2026-11-01",
                files_to_download=["2026-12-08_VID1.mp4"],
                volume_root=vol_root,
                volume_commit_fn=fake_commit,
            )

    assert commit_calls == 1

    # 檢查 clone 後有透過 state_store.py 拉取 db 與 durations 快照
    state_pull_cmds = [c for c in recorded_cmds if len(c) >= 3 and c[2] == "scripts/state_store.py"]
    assert len(state_pull_cmds) == 1
    assert "pull" in state_pull_cmds[0] and "db,durations" in state_pull_cmds[0]

    # 檢查有傳入正確參數給 cloud_clips_update.py
    ccu_cmds = [c for c in recorded_cmds if len(c) >= 3 and c[2] == "scripts/cloud_clips_update.py"]
    assert len(ccu_cmds) == 1
    assert "--muse-scope-mode" in ccu_cmds[0] and "muse_only" in ccu_cmds[0]
    assert "--muse-archive-mode" in ccu_cmds[0] and "keep" in ccu_cmds[0]
    assert "--require-gpu-provider" in ccu_cmds[0]
    assert "--precache-unpublished" in ccu_cmds[0]

    # 檢查 finally 有回寫 video_timelines 與 logs 至 Drive，且從未出現 sync
    push_back_cmds = [
        c for c in recorded_cmds
        if len(c) >= 2 and c[:2] == ["rclone", "copy"] and any("gdrive:pirates_baseball/" in arg for arg in c[2:])
    ]
    assert any("gdrive:pirates_baseball/data/video_timelines" in c[-1] for c in push_back_cmds)
    assert any("gdrive:pirates_baseball/logs" in c[-1] for c in push_back_cmds)
    assert all("sync" not in c for c in recorded_cmds)

    # 檢查暫存 rclone.conf 與工作目錄已於 finally 刪除
    rclone_confs = [c[c.index("--config") + 1] for c in recorded_cmds if "--config" in c]
    assert rclone_confs
    for conf_p in rclone_confs:
        assert not Path(conf_p).exists()


def test_trigger_modal_workflow_yaml_and_scheduler_constants() -> None:
    """驗證每日 09:50 Asia/Taipei + L4 + 非同步 spawn + CUDA 12 onnxruntime 設定與工作流結構。"""
    assert mcs.SCHEDULE_CRON == "50 9 * * *"
    assert mcs.SCHEDULE_TIMEZONE == "Asia/Taipei"
    assert mcs.DEFAULT_GPU == "L4"
    assert mcs.ONNXRUNTIME_GPU_SPEC == "onnxruntime-gpu==1.22.0"

    scheduler_src = Path(mcs.__file__).read_text(encoding="utf-8")
    assert "run_gpu_clips_worker.spawn(" in scheduler_src
    assert "nvidia-cuda-runtime-cu12" in scheduler_src
    assert "nvidia-curand-cu12" in scheduler_src
    assert "--fast-list" in scheduler_src
    assert "ldconfig" in scheduler_src

    wf_path = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "trigger-modal-clips.yml"
    assert wf_path.is_file()
    wf_text = wf_path.read_text(encoding="utf-8")
    for token in (
        "workflow_dispatch:",
        "MODAL_TOKEN_ID",
        "MODAL_TOKEN_SECRET",
        "modal run scripts/modal_clips_scheduler.py",
        "since_date",
        "run_data_sync_first",
        "force_gpu",
        "force_realign",
        "auto_git_push",
        "dry_run",
    ):
        assert token in wf_text


def test_plan_modal_dispatch_work_manifest_eligible_skips_gpu_and_uses_cpu(tmp_path: Path) -> None:
    """具合格 Manifest 之影片即使缺三軌快取亦不得開 GPU 或下載 MP4，應走免 GPU CPU 路徑。"""
    db_path = tmp_path / "pirates.db"
    _init_scheduler_test_db(db_path)

    muse_videos = {
        "VID_NEED_AL": {"video_id": "VID_NEED_AL", "path": "2026-12-07_VID_NEED_AL.mp4", "size": 8_000_000},
    }
    plan = mcs.plan_modal_dispatch_work(
        db_path=db_path,
        muse_remote_videos=muse_videos,
        cached_timeline_vids=set(),
        cached_transcript_vids=set(),
        since_date="2026-11-01",
        manifest_eligible_vids={"VID_NEED_AL"},
    )
    assert plan["should_launch_gpu"] is False
    assert plan["should_run_cpu_align"] is True
    assert plan["gpu_needed_video_ids"] == []
    assert plan["files_to_download"] == []
    assert plan["manifest_fast_track_video_ids"] == ["VID_NEED_AL"]
