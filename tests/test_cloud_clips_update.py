"""全雲端影片片段更新管線與 Notebook 離線單元測試 (tests/test_cloud_clips_update.py)。"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts import cloud_clips_update as ccu


def _init_minimal_valid_db(db_path: Path) -> None:
    """建立可通過 inspect_db_summary 檢查的最小 SQLite 資料庫。"""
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
            start_sec INTEGER NOT NULL
        );
        INSERT INTO matches (id, match_date_iso, boxscore_url, pbp_url)
        VALUES (1, '2026-11-15', 'http://example/box', 'http://example/pbp');
        INSERT INTO player_video_clips (id, match_id, player_uid, start_sec)
        VALUES (1, 1, 'P_001', 120);
        """
    )
    conn.commit()
    conn.close()


def _make_clips_json(generated_at: str, clip_id: int, start_sec: int) -> str:
    payload = {
        "schema_version": "1.0.0",
        "meta": {"generated_at": generated_at},
        "players": {
            "P_001": {
                "masked_name": "高〇展",
                "matches": [
                    {
                        "match_id": 1,
                        "batting_clips": [
                            {"id": clip_id, "inning": 1, "start_sec": start_sec}
                        ],
                        "pitching_clips": [],
                        "fielding_clips": [],
                    }
                ],
            }
        },
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _make_pirates_json(generated_at: str, total_games: int) -> str:
    payload = {
        "schema_version": "1.0.0",
        "meta": {"generated_at": generated_at, "total_games": total_games},
        "matches": [],
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )


def _setup_bare_and_local_repo(tmp_path: Path) -> tuple[Path, Path, Path]:
    """建立本機 bare remote + 工作目錄 repo + 模擬 Google Drive data 目錄。"""
    bare_repo = tmp_path / "remote.git"
    bare_repo.mkdir()
    _git(bare_repo, "init", "--bare", "--initial-branch=main")

    local_repo = tmp_path / "workspace"
    local_repo.mkdir()
    _git(local_repo, "init", "--initial-branch=main")
    _git(local_repo, "config", "user.name", "Test User")
    _git(local_repo, "config", "user.email", "test@example.com")
    _git(local_repo, "remote", "add", "origin", str(bare_repo))

    (local_repo / ".gitignore").write_text(
        "\n".join(
            [
                "data/raw_html/",
                "data/transcripts/",
                "data/video_timelines/",
                "data/scorebug_cache/",
                "data/vlm_cache/",
                "data/cookies.txt",
                "data/pirates.db",
                "data/pirates.db-wal",
                "data/pirates.db-shm",
                "!data/pipeline_state.json",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    _init_minimal_valid_db(local_repo / "data" / "pirates.db")
    (local_repo / "data" / "pipeline_state.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "revision": 1,
                "assets": {
                    "db": {
                        "local_path": "data/pirates.db",
                        "asset_name": "pirates-r000001-00000000.db.gz",
                        "raw_sha256": "00",
                    }
                },
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    (local_repo / "data" / "player_clip_overrides.csv").write_text(
        "match_id,player_uid,clip_type,inning,half_side,event_index,video_id,start_sec,note\n",
        encoding="utf-8-sig",
    )
    (local_repo / "web" / "public" / "data").mkdir(parents=True, exist_ok=True)
    (local_repo / "web" / "public" / "data" / "player-clips.json").write_text(
        _make_clips_json("2026-12-01T00:00:00Z", 10, 120),
        encoding="utf-8",
    )
    (local_repo / "web" / "public" / "data" / "pirates.json").write_text(
        _make_pirates_json("2026-12-01T00:00:00Z", 1),
        encoding="utf-8",
    )
    (local_repo / "web" / "public" / "gameday").mkdir(parents=True, exist_ok=True)
    (local_repo / "web" / "public" / "gameday" / "302_1_1.html").write_text("<html>v1</html>", encoding="utf-8")
    (local_repo / "data" / "review_pages").mkdir(parents=True, exist_ok=True)
    (local_repo / "data" / "review_pages" / "all_matches_audit_summary.json").write_text(
        '{"generated_at":"2026-12-01T00:00:00Z","totals":{"total_clips":1}}',
        encoding="utf-8",
    )

    _git(local_repo, "add", "-A")
    _git(local_repo, "commit", "-m", "init repo")
    _git(local_repo, "push", "-u", "origin", "main")

    drive_data = tmp_path / "drive_data"
    drive_data.mkdir()
    return bare_repo, local_repo, drive_data


def test_setup_drive_cache_symlinks_rejects_symlink_data_and_links_subdirs(tmp_path: Path) -> None:
    """驗證 data/ 不可為 symlink；分層快取建立軟連結並保留既有本地快取檔。"""
    repo_root = tmp_path / "repo"
    drive_data = tmp_path / "drive" / "data"
    repo_root.mkdir()
    drive_data.mkdir(parents=True)

    # 1) 若 data/ 本身為 symlink，應直接拒絕
    fake_target = tmp_path / "legacy_drive"
    fake_target.mkdir()
    symlink_calls: list[tuple[str, str]] = []

    with mock.patch.object(Path, "is_symlink", autospec=True) as mock_is_sym:
        mock_is_sym.side_effect = lambda p: p == repo_root / "data"
        with pytest.raises(RuntimeError, match="軟連結"):
            ccu.setup_drive_cache_symlinks(repo_root, drive_data)

    # 2) 建立本地待遷移的快取檔，嘗試真實建立軟連結；若 Windows 無權限 (WinError 1314) 則以受控替身驗證
    local_data = repo_root / "data"
    (local_data / "transcripts").mkdir(parents=True, exist_ok=True)
    (local_data / "transcripts" / "VID1.json").write_text('{"ok":true}', encoding="utf-8")
    (local_data / "pirates.db").write_bytes(b"sqlite-keep")

    real_symlink = os.symlink

    def guarded_symlink(src: str, dst: str, target_is_directory: bool = False) -> None:
        try:
            real_symlink(src, dst, target_is_directory=target_is_directory)
            symlink_calls.append((src, dst))
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                symlink_calls.append((src, dst))
                Path(dst).mkdir(parents=True, exist_ok=True)
            else:
                raise

    with mock.patch("scripts.cloud_clips_update.os.symlink", side_effect=guarded_symlink):
        linked = ccu.setup_drive_cache_symlinks(repo_root, drive_data)

    assert set(linked.keys()) == set(ccu.DRIVE_CACHE_SUBDIRS)
    assert len(symlink_calls) == len(ccu.DRIVE_CACHE_SUBDIRS)
    assert (drive_data / "transcripts" / "VID1.json").read_text(encoding="utf-8") == '{"ok":true}'
    assert (drive_data / "raw_html" / "matches").is_dir()
    assert (local_data / "pirates.db").read_bytes() == b"sqlite-keep"


def test_normalize_snapshots_ignore_timestamps_and_ids() -> None:
    """僅 meta.generated_at 或 clip id 變動應視為無實質異動；start_sec 或統計異動須偵測出來。"""
    c1 = _make_clips_json("2026-12-01T00:00:00Z", 101, 120)
    c2 = _make_clips_json("2026-12-05T12:34:56Z", 999, 120)
    c3 = _make_clips_json("2026-12-05T12:34:56Z", 999, 135)
    assert ccu.normalize_clips_json_text(c1) == ccu.normalize_clips_json_text(c2)
    assert ccu.normalize_clips_json_text(c1) != ccu.normalize_clips_json_text(c3)

    p1 = _make_pirates_json("2026-12-01T00:00:00Z", 10)
    p2 = _make_pirates_json("2026-12-05T12:34:56Z", 10)
    p3 = _make_pirates_json("2026-12-05T12:34:56Z", 11)
    assert ccu.normalize_pirates_json_text(p1) == ccu.normalize_pirates_json_text(p2)
    assert ccu.normalize_pirates_json_text(p1) != ccu.normalize_pirates_json_text(p3)


def test_build_git_stage_targets_whitelist(tmp_path: Path) -> None:
    """白名單僅納管追蹤產物，絕不納入快取或 cookies.txt。"""
    repo = tmp_path / "repo"
    (repo / "data" / "transcripts").mkdir(parents=True)
    (repo / "data" / "review_pages").mkdir(parents=True)
    (repo / "data" / "cookies.txt").write_text("secret", encoding="utf-8")
    (repo / "data" / "youtube_videos.json").write_text("{}", encoding="utf-8")
    (repo / "web" / "public" / "gameday").mkdir(parents=True)

    base = ccu.build_git_stage_targets(repo, include_data_sync_files=False)
    assert base == [
        "data/pipeline_state.json",
        "web/public/data/player-clips.json",
        "web/public/data/pirates.json",
        "web/public/gameday",
        "data/review_pages",
    ]
    with_sync = ccu.build_git_stage_targets(repo, include_data_sync_files=True)
    assert "data/youtube_videos.json" in with_sync
    assert all("transcripts" not in p and "cookies" not in p for p in with_sync)


def test_secret_masking_and_git_askpass_cleanup() -> None:
    """PAT 與其 URL-encoded 形式皆須被遮罩，暫存 GIT_ASKPASS 不含明文且用畢即刪。"""
    secret = "github_pat_AbC+123/XYZ="
    raw_log = f"fatal: auth failed for https://{secret}@github.com/org/repo.git and %2B {secret}"
    masked = ccu.sanitize_secret_text(raw_log, [secret])
    assert secret not in masked
    assert "github_pat_" not in masked
    assert "***REDACTED***" in masked

    created_path: Path | None = None
    with pytest.raises(RuntimeError, match="boom"):
        with ccu.git_auth_env(secret) as env:
            created_path = Path(env["GIT_ASKPASS"])
            assert created_path.is_file()
            assert env["GITHUB_PAT_FOR_ASKPASS"] == secret
            assert secret not in created_path.read_text(encoding="utf-8")
            raise RuntimeError("boom")

    assert created_path is not None
    assert not created_path.exists()


def test_run_cloud_clips_update_no_changes_restores_timestamps(tmp_path: Path) -> None:
    """無實質異動時應還原時間戳檔案、不產生新 commit 且維持工作區乾淨。"""
    _, local_repo, drive_data = _setup_bare_and_local_repo(tmp_path)
    before_head = _git(local_repo, "rev-parse", "HEAD").stdout.strip()

    def fake_run(cmd: list[str], *, cwd: Path, extra_env: Any = None, stream: bool = True, secrets: Any = ()):
        if len(cmd) >= 3 and cmd[1] == "-u":
            script = cmd[2]
            if script == "src/export_clips_json.py":
                (cwd / "web/public/data/player-clips.json").write_text(
                    _make_clips_json("2026-12-05T23:59:59Z", 888, 120),
                    encoding="utf-8",
                )
            elif script == "src/export_json.py":
                (cwd / "web/public/data/pirates.json").write_text(
                    _make_pirates_json("2026-12-05T23:59:59Z", 1),
                    encoding="utf-8",
                )
            elif script == "scripts/state_store.py":
                return subprocess.CompletedProcess(cmd, 0, '{"status":"skipped"}', "")
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return subprocess.run(cmd, cwd=str(cwd), env={**os.environ, **(extra_env or {})}, capture_output=True, text=True)

    cfg = ccu.CloudUpdateConfig(
        repo_root=local_repo,
        drive_data_dir=drive_data,
        skip_yt_preflight=True,
        auto_git_push=True,
        github_token="fake_pat_for_local_bare_repo",
    )

    with (
        mock.patch("scripts.cloud_clips_update.setup_drive_cache_symlinks", return_value={}),
        mock.patch("scripts.cloud_clips_update._run_subprocess", side_effect=fake_run),
    ):
        res = ccu.run_cloud_clips_update(cfg)

    assert res.status == "no_changes"
    assert _git(local_repo, "rev-parse", "HEAD").stdout.strip() == before_head
    assert _git(local_repo, "status", "--porcelain").stdout.strip() == ""


def test_run_cloud_clips_update_pushes_substantive_changes_and_backs_up_drive(tmp_path: Path) -> None:
    """有實質異動時應備份至 Drive、commit（不含 [skip ci]）並成功 push 至 bare origin/main。"""
    bare_repo, local_repo, drive_data = _setup_bare_and_local_repo(tmp_path)

    def fake_run(cmd: list[str], *, cwd: Path, extra_env: Any = None, stream: bool = True, secrets: Any = ()):
        if len(cmd) >= 3 and cmd[1] == "-u":
            script = cmd[2]
            if script == "src/clips_pipeline.py":
                conn = sqlite3.connect(cwd / "data/pirates.db")
                conn.execute("UPDATE player_video_clips SET start_sec = 145 WHERE id = 1")
                conn.commit()
                conn.close()
            elif script == "src/export_pbp_review.py":
                (cwd / "web/public/gameday/302_1_1.html").write_text("<html>v2</html>", encoding="utf-8")
            elif script == "src/export_clips_json.py":
                (cwd / "web/public/data/player-clips.json").write_text(
                    _make_clips_json("2026-12-05T10:00:00Z", 11, 145),
                    encoding="utf-8",
                )
            elif script == "src/export_json.py":
                (cwd / "web/public/data/pirates.json").write_text(
                    _make_pirates_json("2026-12-05T10:00:00Z", 1),
                    encoding="utf-8",
                )
            elif script == "scripts/state_store.py" and "push" in cmd:
                ptr = cwd / "data" / "pipeline_state.json"
                data = json.loads(ptr.read_text(encoding="utf-8"))
                data["revision"] = int(data.get("revision", 1)) + 1
                ptr.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                return subprocess.CompletedProcess(cmd, 0, '{"status":"ok","revision":2}', "")
            elif script == "scripts/state_store.py":
                return subprocess.CompletedProcess(cmd, 0, '{"status":"skipped"}', "")
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return subprocess.run(cmd, cwd=str(cwd), env={**os.environ, **(extra_env or {})}, capture_output=True, text=True)

    cfg = ccu.CloudUpdateConfig(
        repo_root=local_repo,
        drive_data_dir=drive_data,
        skip_yt_preflight=True,
        auto_git_push=True,
        github_token="fake_pat_12345",
    )

    with (
        mock.patch("scripts.cloud_clips_update.setup_drive_cache_symlinks", return_value={}),
        mock.patch("scripts.cloud_clips_update._run_subprocess", side_effect=fake_run),
    ):
        res = ccu.run_cloud_clips_update(cfg)

    assert res.status == "succeeded"
    assert res.commit_sha is not None
    assert "player-clips.json" in res.changed_tags
    assert "web/public/gameday" in res.changed_tags

    remote_head = _git(bare_repo, "rev-parse", "main").stdout.strip()
    local_head = _git(local_repo, "rev-parse", "HEAD").stdout.strip()
    assert remote_head == local_head

    commit_msg = _git(local_repo, "log", "-1", "--pretty=%B").stdout.strip()
    assert "[skip ci]" not in commit_msg
    assert ccu.compute_sha256(drive_data / "pirates.db") == ccu.compute_sha256(local_repo / "data" / "pirates.db")
    assert ccu.compute_sha256(drive_data / "player-clips.json") == ccu.compute_sha256(
        local_repo / "web" / "public" / "data" / "player-clips.json"
    )


def test_run_cloud_clips_update_aborts_push_on_concurrent_remote_db_update(tmp_path: Path) -> None:
    """執行期間若 origin/main 搶先更新 pirates.db，應中止推送以免覆蓋遠端二進位資料並保留 Drive 備份。"""
    bare_repo, local_repo, drive_data = _setup_bare_and_local_repo(tmp_path)

    # 建立第二個 clone 模擬每日 GitHub Actions 搶先更新 pirates.db
    other_clone = tmp_path / "other_runner"
    _git(tmp_path, "clone", str(bare_repo), str(other_clone))
    _git(other_clone, "config", "user.name", "Actions Bot")
    _git(other_clone, "config", "user.email", "actions@example.com")

    def fake_run(cmd: list[str], *, cwd: Path, extra_env: Any = None, stream: bool = True, secrets: Any = ()):
        if len(cmd) >= 3 and cmd[1] == "-u":
            script = cmd[2]
            if script == "src/clips_pipeline.py":
                conn = sqlite3.connect(cwd / "data/pirates.db")
                conn.execute("UPDATE player_video_clips SET start_sec = 199 WHERE id = 1")
                conn.commit()
                conn.close()
                # 模擬遠端此時同步推送了新狀態指標檔（ADR-01）
                ptr2 = other_clone / "data" / "pipeline_state.json"
                data2 = json.loads(ptr2.read_text(encoding="utf-8"))
                data2["revision"] = 9
                ptr2.write_text(json.dumps(data2, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                _git(other_clone, "add", "data/pipeline_state.json")
                _git(other_clone, "commit", "-m", "chore(data): remote daily sync")
                _git(other_clone, "push", "origin", "main")
            elif script == "src/export_clips_json.py":
                (cwd / "web/public/data/player-clips.json").write_text(
                    _make_clips_json("2026-12-05T10:00:00Z", 12, 199),
                    encoding="utf-8",
                )
            elif script == "src/export_json.py":
                (cwd / "web/public/data/pirates.json").write_text(
                    _make_pirates_json("2026-12-05T10:00:00Z", 1),
                    encoding="utf-8",
                )
            elif script == "scripts/state_store.py" and "push" in cmd:
                return subprocess.CompletedProcess(cmd, 5, "", "state conflict")
            elif script == "scripts/state_store.py":
                return subprocess.CompletedProcess(cmd, 0, '{"status":"skipped"}', "")
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return subprocess.run(cmd, cwd=str(cwd), env={**os.environ, **(extra_env or {})}, capture_output=True, text=True)

    remote_before_conflict_abort = _git(bare_repo, "rev-parse", "main").stdout.strip()
    cfg = ccu.CloudUpdateConfig(
        repo_root=local_repo,
        drive_data_dir=drive_data,
        skip_yt_preflight=True,
        auto_git_push=True,
        github_token="fake_pat_conflict",
    )

    with (
        mock.patch("scripts.cloud_clips_update.setup_drive_cache_symlinks", return_value={}),
        mock.patch("scripts.cloud_clips_update._run_subprocess", side_effect=fake_run),
    ):
        with pytest.raises(RuntimeError, match="併發衝突"):
            ccu.run_cloud_clips_update(cfg)

    # 遠端應該維持 Actions Bot 的提交，未被強推覆蓋；且 Drive 備份已保留
    assert _git(bare_repo, "rev-parse", "main").stdout.strip() != remote_before_conflict_abort
    assert "Actions Bot" in _git(bare_repo, "log", "-1", "--pretty=%an", "main").stdout
    assert (drive_data / "pirates.db").is_file()


def test_colab_auto_sync_notebook_structure() -> None:
    """驗證 notebooks/colab_clips_auto_sync.ipynb 為合法 nbformat v4 且具備完整防護設計。"""
    nb_path = Path(__file__).resolve().parent.parent / "notebooks" / "colab_clips_auto_sync.ipynb"
    assert nb_path.is_file()
    nb = json.loads(nb_path.read_text(encoding="utf-8"))
    assert nb.get("nbformat") == 4
    assert nb.get("metadata", {}).get("accelerator") == "GPU"

    code_cells = [c for c in nb.get("cells", []) if c.get("cell_type") == "code"]
    assert len(code_cells) == 6

    joined_code = "\n".join("".join(c.get("source", [])) for c in code_cells)
    assert "--depth" not in joined_code
    assert "github_pat_" not in joined_code
    for required_token in (
        "nvidia-smi",
        "scripts/cloud_clips_update.py",
        "--setup-symlinks-only",
        "GEMINI_API_KEY",
        "GITHUB_PAT",
        "RUN_DATA_SYNC_FIRST",
        "AUTO_GIT_PUSH",
        "AUTO_SHUTDOWN_GPU",
        "runtime.unassign()",
        "verify_cookies_file",
        "MUSE_UPLOAD_DIR",
        "yt_daily_job/cloud_sync_upload",
        "MUSE_SCOPE_MODE",
        "MUSE_ARCHIVE_MODE",
        "PRECACHE_UNPUBLISHED_VIDEOS",
        "REQUIRE_GPU_PROVIDER",
        "SHUTDOWN_ON_ERROR = False",
        "drive.flush_and_unmount()",
        "--log-file",
    ):
        assert required_token in joined_code


def _write_dummy_video(path: Path, size_bytes: int = 1_200_000, tag: bytes = b"") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    header = tag[:64]
    path.write_bytes(header + (b"\x00" * max(0, size_bytes - len(header))))
    return path


def test_extract_video_id_and_stage_muse_video_pool(tmp_path: Path) -> None:
    """驗證 Muse 檔名解析、暫存與小檔過濾、優先序與 find_cached_video() 零複製命中。"""
    from src.clips_scorebug import find_cached_video

    muse_dir = tmp_path / "yt_daily_job" / "cloud_sync_upload"
    drive_videos = tmp_path / "pirates_baseball" / "videos"
    pool_dir = tmp_path / "pool"

    muse_main = _write_dummy_video(muse_dir / "2026-12-06_9HydnY01u4Y.mp4", tag=b"MUSE_PRIORITY")
    _write_dummy_video(muse_dir / "sub" / "精彩比賽 [AbCdEfGhIjK].mp4")
    _write_dummy_video(muse_dir / "custom_title_MATCHVID999_full.mp4")
    _write_dummy_video(muse_dir / "2026-12-06_IgnoredTmp.tmp.mp4")
    _write_dummy_video(muse_dir / "too_small_9HydnY01u4Y.mp4", size_bytes=512)
    # 舊 Drive 亦有同 video_id 時，Muse 應優先勝出
    _write_dummy_video(drive_videos / "9HydnY01u4Y.mp4", tag=b"DRIVE_FALLBACK")
    _write_dummy_video(drive_videos / "DriveOnly001.mp4")

    res = ccu.stage_external_video_pool(
        [drive_videos],
        pool_dir,
        known_video_ids={"9HydnY01u4Y", "AbCdEfGhIjK", "MATCHVID999", "DriveOnly001"},
        muse_dir=muse_dir,
    )

    assert set(res["muse_sources"].keys()) == {"9HydnY01u4Y", "AbCdEfGhIjK", "MATCHVID999"}
    assert "DriveOnly001" in res["drive_sources"]
    assert res["muse_sources"]["9HydnY01u4Y"] == muse_main
    assert res["ignored_count"] >= 2

    pooled_main = find_cached_video("9HydnY01u4Y", cache_dir=pool_dir)
    assert pooled_main == pool_dir / "9HydnY01u4Y.mp4"
    assert pooled_main is not None and pooled_main.read_bytes()[:13] == b"MUSE_PRIORITY"
    assert find_cached_video("AbCdEfGhIjK", cache_dir=pool_dir) == pool_dir / "AbCdEfGhIjK.mp4"
    assert find_cached_video("DriveOnly001", cache_dir=pool_dir) == pool_dir / "DriveOnly001.mp4"


def test_resolve_muse_target_matches_classification(tmp_path: Path) -> None:
    """驗證 resolve_muse_target_matches 正確區分可對齊場次、缺網址、未綁定與過舊場次。"""
    db_path = tmp_path / "pirates.db"
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.executescript(
        """
        CREATE TABLE matches (
            id INTEGER PRIMARY KEY,
            match_date_iso TEXT,
            away_team TEXT,
            home_team TEXT,
            away_score INTEGER,
            home_score INTEGER,
            boxscore_url TEXT,
            pbp_url TEXT
        );
        CREATE TABLE match_videos (
            match_id INTEGER NOT NULL,
            video_id TEXT NOT NULL
        );
        INSERT INTO matches VALUES (10, '2026-12-06', '台中小海盜(白)', '健行小牛', 8, 3, 'http://box/10', 'http://pbp/10');
        INSERT INTO matches VALUES (11, '2026-12-06', '台中小海盜(黑)', '台中道奇', NULL, NULL, NULL, NULL);
        INSERT INTO matches VALUES (12, '2026-10-15', '台中小海盜', '東海河馬', 5, 2, 'http://box/12', 'http://pbp/12');
        INSERT INTO match_videos VALUES (10, 'VID_PLAYABLE');
        INSERT INTO match_videos VALUES (11, 'VID_NO_URLS');
        INSERT INTO match_videos VALUES (12, 'VID_OLD_DATE');
        """
    )
    conn.commit()
    conn.close()

    diag = ccu.resolve_muse_target_matches(
        db_path,
        {"VID_PLAYABLE", "VID_NO_URLS", "VID_OLD_DATE", "VID_UNBOUND"},
        since_date="2026-11-01",
    )
    assert diag["playable_match_ids"] == [10]
    assert diag["playable_video_ids"] == ["VID_PLAYABLE"]
    assert len(diag["missing_record_videos"]) == 1
    assert diag["missing_record_videos"][0]["video_id"] == "VID_NO_URLS"
    assert diag["unbound_videos"] == ["VID_UNBOUND"]
    assert len(diag["before_since_videos"]) == 1
    assert diag["before_since_videos"][0]["video_id"] == "VID_OLD_DATE"


def test_precache_unpublished_videos_writes_compatible_caches(tmp_path: Path) -> None:
    """無官網文字紀錄影片應可預熱產出相容之 Scorebug 與 Whisper 快取，且不改動 DB、重跑不重複算。"""
    repo = tmp_path / "repo"
    (repo / "data").mkdir(parents=True)
    db_path = repo / "data" / "pirates.db"
    _init_minimal_valid_db(db_path)
    before_db_sha = ccu.compute_sha256(db_path)

    vid = "VID_UNPUB01"
    src_video = _write_dummy_video(tmp_path / "muse" / f"2026-12-06_{vid}.mp4")

    async def fake_scan(video_path: Path, video_id: str, ocr: Any, tmp_dir: Any = None) -> dict[str, Any]:
        return {
            "video_id": video_id,
            "duration_sec": 300,
            "sample_interval_sec": 4,
            "samples": [{"t": 20, "detected": True, "inning": 1, "half": "TOP"}],
        }

    with (
        mock.patch("src.clips_scorebug.ScorebugOCR", return_value=object()),
        mock.patch("src.clips_scorebug.scan_video_scorebug", side_effect=fake_scan) as m_scan,
        mock.patch("src.clips_asr._get_whisper_model", return_value=object()) as m_wmodel,
        mock.patch(
            "src.clips_asr._transcribe_audio_windows",
            return_value=[{"start": 10.0, "end": 15.0, "text": "第一棒上場打擊", "words": []}],
        ) as m_transcribe,
    ):
        res1 = ccu.precache_unpublished_videos(
            {vid: src_video},
            repo_root=repo,
            db_path=db_path,
            asr_mode="voice_first",
        )
        assert res1["scorebug_cached"] == [vid]
        assert res1["asr_cached"] == [vid]
        assert res1["failed"] == []

        tl_data = json.loads((repo / "data" / "video_timelines" / f"{vid}.json").read_text(encoding="utf-8"))
        assert tl_data["raw_scan"]["video_id"] == vid
        assert tl_data["raw_scan"]["duration_sec"] == 300

        tr_data = json.loads((repo / "data" / "transcripts" / f"{vid}.json").read_text(encoding="utf-8"))
        assert tr_data["video_id"] == vid
        assert tr_data["windows"] == [[0, 300]]
        assert tr_data["word_timestamps"] is True
        assert len(tr_data["segments"]) == 1
        assert ccu.compute_sha256(db_path) == before_db_sha

        # 第二次執行應直接命中快取，不再重掃與重轉錄
        res2 = ccu.precache_unpublished_videos(
            {vid: src_video},
            repo_root=repo,
            db_path=db_path,
            asr_mode="voice_first",
        )
        assert res2["scorebug_cached"] == []
        assert res2["asr_cached"] == []
        assert res2["already_cached"] == [vid]
        assert m_scan.call_count == 1
        assert m_wmodel.call_count == 1
        assert m_transcribe.call_count == 1


def test_archive_processed_muse_videos_modes(tmp_path: Path) -> None:
    """驗證 keep / move_to_processed / move_to_videos 歸檔行為，且未完成對齊的影片絕不被搬動。"""
    muse_dir = tmp_path / "yt_daily_job" / "cloud_sync_upload"
    drive_videos = tmp_path / "pirates_baseball" / "videos"

    f_keep = _write_dummy_video(muse_dir / "2026-12-06_VID_KEEP001.mp4")
    f_unaligned = _write_dummy_video(muse_dir / "2026-12-06_VID_UNALIGN.mp4")
    assert ccu.archive_processed_muse_videos(
        {"VID_KEEP001": f_keep, "VID_UNALIGN": f_unaligned},
        {"VID_KEEP001"},
        "keep",
        muse_dir=muse_dir,
    ) == []
    assert f_keep.is_file() and f_unaligned.is_file()

    f_proc = _write_dummy_video(muse_dir / "2026-12-06_VID_PROC001.mp4")
    moved1 = ccu.archive_processed_muse_videos(
        {"VID_PROC001": f_proc, "VID_UNALIGN": f_unaligned},
        {"VID_PROC001"},
        "move_to_processed",
        muse_dir=muse_dir,
    )
    assert len(moved1) == 1
    assert not f_proc.exists()
    assert (tmp_path / "yt_daily_job" / "cloud_sync_processed" / "2026-12-06_VID_PROC001.mp4").is_file()
    assert f_unaligned.is_file()

    f_vid = _write_dummy_video(muse_dir / "2026-12-06_VID_MOVE002.mp4")
    moved2 = ccu.archive_processed_muse_videos(
        {"VID_MOVE002": f_vid},
        {"VID_MOVE002"},
        "move_to_videos",
        muse_dir=muse_dir,
        drive_videos_dir=drive_videos,
    )
    assert len(moved2) == 1
    assert not f_vid.exists()
    assert (drive_videos / "VID_MOVE002.mp4").is_file()


def test_ensure_git_identity_on_fresh_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """模擬無全域 Git 設定的全新容器，驗證自動注入 local user.name/email 並成功 commit。"""
    repo = tmp_path / "fresh_repo"
    repo.mkdir()
    _git(repo, "init", "--initial-branch=main")
    (repo / "README.md").write_text("hi\n", encoding="utf-8")
    _git(repo, "add", "README.md")

    empty_home = tmp_path / "empty_home"
    empty_home.mkdir()
    isolated_env = {
        "HOME": str(empty_home),
        "USERPROFILE": str(empty_home),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": str(empty_home / ".gitconfig"),
    }
    monkeypatch.setenv("HOME", str(empty_home))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty_home / ".gitconfig"))

    ccu.ensure_git_identity(repo, extra_env=isolated_env)
    assert _git(repo, "config", "--local", "--get", "user.name").stdout.strip() == ccu.DEFAULT_GIT_USER_NAME
    assert _git(repo, "config", "--local", "--get", "user.email").stdout.strip() == ccu.DEFAULT_GIT_USER_EMAIL

    proc = subprocess.run(
        ["git", "commit", "-m", "test identity"],
        cwd=str(repo),
        env={**os.environ, **isolated_env},
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr


def test_prepare_working_cookies_file_isolation(tmp_path: Path) -> None:
    """驗證 cookies.txt 複製為本機工作副本，修改副本不影響 Drive 原檔 SHA-256。"""
    drive_cookies = tmp_path / "drive" / "cookies.txt"
    drive_cookies.parent.mkdir(parents=True)
    drive_cookies.write_text(
        "# Netscape HTTP Cookie File\n"
        ".youtube.com\tTRUE\t/\tTRUE\t2147483647\tSID\tabcdef12345\n"
        ".youtube.com\tTRUE\t/\tTRUE\t2147483647\tHSID\txyz987\n",
        encoding="utf-8",
    )
    orig_sha = ccu.compute_sha256(drive_cookies)
    work_dir = tmp_path / "work_cookies"

    working = ccu.prepare_working_cookies_file(drive_cookies, work_dir)
    assert working.is_file()
    assert working.resolve() != drive_cookies.resolve()
    assert ccu.compute_sha256(working) == orig_sha

    working.write_text("# modified by yt-dlp\n", encoding="utf-8")
    assert ccu.compute_sha256(drive_cookies) == orig_sha


def test_finalize_sqlite_for_git_wal_checkpoint(tmp_path: Path) -> None:
    """驗證 WAL 模式寫入經 finalize_sqlite_for_git 後完整收斂至主 .db 檔且無非空 -wal。"""
    db_path = tmp_path / "pirates_wal.db"
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, val TEXT);")
    conn.execute("INSERT INTO t (id, val) VALUES (1, 'wal_row');")
    conn.commit()
    # 故意保持另一個連線未 checkpoint，或關閉前確認 -wal 寫入
    conn.close()

    ccu.finalize_sqlite_for_git(db_path)
    wal_file = Path(f"{db_path}-wal")
    assert not wal_file.exists() or wal_file.stat().st_size == 0

    ro_conn = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)
    assert ro_conn.execute("SELECT val FROM t WHERE id = 1").fetchone()[0] == "wal_row"
    ro_conn.close()


def test_log_file_persistence_and_secret_redaction(tmp_path: Path) -> None:
    """驗證 --log-file 能寫入磁碟且徹底遮罩 PAT 明文與 URL-encoded 形式。"""
    _, local_repo, drive_data = _setup_bare_and_local_repo(tmp_path)
    muse_dir = tmp_path / "empty_muse"
    muse_dir.mkdir()
    log_path = tmp_path / "logs" / "cloud_run.log"
    secret = "github_pat_Secret+Token/123="
    encoded = "github_pat_Secret%2BToken%2F123%3D"

    real_run = ccu._run_subprocess

    def fake_run(cmd: list[str], *, cwd: Path, extra_env: Any = None, stream: bool = True, secrets: Any = ()):
        if len(cmd) >= 3 and cmd[2] == "scripts/state_store.py":
            return subprocess.CompletedProcess(cmd, 0, '{"status":"skipped"}', "")
        if len(cmd) >= 2 and cmd[0] == "git" and "pull" in cmd:
            return real_run(
                [
                    sys.executable,
                    "-c",
                    f"print('remote auth url=https://{secret}@github.com and encoded={encoded}')",
                ],
                cwd=cwd,
                extra_env=extra_env,
                stream=True,
                secrets=secrets,
            )
        return real_run(cmd, cwd=cwd, extra_env=extra_env, stream=stream, secrets=secrets)

    cfg = ccu.CloudUpdateConfig(
        repo_root=local_repo,
        drive_data_dir=drive_data,
        muse_upload_dir=muse_dir,
        muse_scope_mode="muse_only",
        precache_unpublished=False,
        skip_yt_preflight=True,
        auto_git_push=True,
        github_token=secret,
        log_file=log_path,
    )

    with (
        mock.patch("scripts.cloud_clips_update.setup_drive_cache_symlinks", return_value={}),
        mock.patch("scripts.cloud_clips_update._run_subprocess", side_effect=fake_run),
    ):
        res = ccu.run_cloud_clips_update(cfg)

    assert res.status == "no_changes"
    assert log_path.is_file()
    log_text = log_path.read_text(encoding="utf-8")
    assert secret not in log_text
    assert encoded not in log_text
    assert "***REDACTED***" in log_text
    assert "muse_only" in log_text


def test_cloud_clips_manifest_mode_default_passthrough_and_exemptions(tmp_path: Path) -> None:
    """驗證 CloudUpdateConfig 預設 manifest_mode 與透傳，並豁免 Manifest 影片之 yt-dlp 預檢與 GPU 預熱。"""
    from src.clips_manifest import DEFAULT_MANIFEST_MODE

    cfg = ccu.CloudUpdateConfig()
    assert cfg.manifest_mode == DEFAULT_MANIFEST_MODE
    cmd = ccu._build_clips_cmd(cfg)
    assert "--manifest-mode" in cmd
    assert cmd[cmd.index("--manifest-mode") + 1] == DEFAULT_MANIFEST_MODE

    repo = tmp_path / "repo"
    mf_dir = repo / "data" / "gemini_manifests"
    mf_dir.mkdir(parents=True)
    db_path = repo / "data" / "pirates.db"
    _init_minimal_valid_db(db_path)

    vid = "VID_MF_EX01"
    (mf_dir / f"{vid}.json").write_text(
        json.dumps({"source": f"https://www.youtube.com/watch?v={vid}", "clips": []}),
        encoding="utf-8",
    )
    src_video = _write_dummy_video(tmp_path / "muse" / f"2026-12-06_{vid}.mp4")

    # manifest_mode=only 直接豁免所有待下載清單
    gap_only = ccu.inspect_pending_media_videos(
        db_path,
        since_date="2026-11-01",
        manifest_mode="only",
        repo_root=repo,
    )
    assert gap_only["need_download"] == []
    assert gap_only["missing_scorebug"] == []

    # precache_unpublished_videos 應跳過已有 Manifest 快取之影片
    with (
        mock.patch("src.clips_scorebug.ScorebugOCR") as m_ocr,
        mock.patch("src.clips_asr._get_whisper_model") as m_wm,
    ):
        pc_res = ccu.precache_unpublished_videos(
            {vid: src_video},
            repo_root=repo,
            db_path=db_path,
            manifest_mode="auto",
        )
    assert pc_res["already_cached"] == [vid]
    assert pc_res["scorebug_cached"] == []
    assert pc_res["asr_cached"] == []
    m_ocr.assert_not_called()
    m_wm.assert_not_called()

