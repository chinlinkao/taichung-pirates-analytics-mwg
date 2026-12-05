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
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    _init_minimal_valid_db(local_repo / "data" / "pirates.db")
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
        "data/pirates.db",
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
                # 模擬遠端此時同步推送了新賽果 DB
                conn2 = sqlite3.connect(other_clone / "data/pirates.db")
                conn2.execute("INSERT INTO matches (id, match_date_iso) VALUES (2, '2026-12-05')")
                conn2.commit()
                conn2.close()
                _git(other_clone, "add", "data/pirates.db")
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
        with pytest.raises(RuntimeError, match="二進位資料庫衝突"):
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
    ):
        assert required_token in joined_code
