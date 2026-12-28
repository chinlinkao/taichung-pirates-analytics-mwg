"""Phase 3 規模化擴展單元與整合測試 (tests/test_phase3_scale.py)。

涵蓋：
1. `--hwaccel` 硬體編碼器探測、快取、auto/nvenc/videotoolbox 與執行期自動回退 `libx264`。
2. `GDriveAPIBackend` 雲端直讀、分頁列舉快取、原子下載、缺失報錯與 `build_storage_backend("auto")` 降級鏈。
3. `prune_cache()` 清除殘留 `.tmp.*` 與 LRU 容量裁剪、`--dry-run` 零刪除及獨立 CLI。
4. 按球季分片 `build_season_shards()`、`--shard-mode always / auto`、離線位元一致及隱私／體積閘道涵蓋分片檔。
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import scripts.build_player_reel as build_player_reel
from scripts.build_highlights_index import build_highlights_index, build_season_shards
from scripts.check_privacy_hygiene import run_privacy_audit, scan_public_files
from tools.player_reel.probe import probe_media, resolve_binary
from tools.player_reel.storage import (
    GDriveAPIBackend,
    LocalMountBackend,
    RcloneBackend,
    build_storage_backend,
    prune_cache,
)
from tools.player_reel.transcoder import (
    clear_hw_encoder_cache,
    normalize_clip,
    probe_hw_encoder,
)


def _make_short_mp4(dest: Path, *, duration_s: float = 1.0) -> Path:
    ffmpeg = resolve_binary("ffmpeg")
    dest.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"color=c=navy:s=640x360:r=30:d={duration_s}",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=440:sample_rate=48000:duration={duration_s}",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-ar",
        "48000",
        "-ac",
        "2",
        "-shortest",
        str(dest),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30)
    assert proc.returncode == 0, proc.stderr[-300:]
    return dest


def test_probe_hw_encoder_auto_nvenc_videotoolbox_and_fallback() -> None:
    clear_hw_encoder_cache()
    assert probe_hw_encoder("none") == "libx264"

    # auto：nvenc 失敗、videotoolbox 成功 → 回傳 h264_videotoolbox，且重複呼叫命中快取
    seen_encoders: list[str] = []

    def fake_run_vt(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        enc = cmd[cmd.index("-c:v") + 1]
        seen_encoders.append(enc)
        rc = 0 if enc == "h264_videotoolbox" else 1
        return subprocess.CompletedProcess(cmd, rc, "", "")

    with patch("tools.player_reel.transcoder.subprocess.run", side_effect=fake_run_vt):
        assert probe_hw_encoder("auto") == "h264_videotoolbox"
        assert probe_hw_encoder("auto") == "h264_videotoolbox"
    assert seen_encoders == ["h264_nvenc", "h264_videotoolbox"]

    # 指定 nvenc 成功
    clear_hw_encoder_cache()
    with patch(
        "tools.player_reel.transcoder.subprocess.run",
        side_effect=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, "", ""),
    ):
        assert probe_hw_encoder("nvenc") == "h264_nvenc"

    # 全部失敗回退 libx264
    clear_hw_encoder_cache()
    with patch(
        "tools.player_reel.transcoder.subprocess.run",
        side_effect=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "unsupported"),
    ):
        assert probe_hw_encoder("auto") == "libx264"
        assert probe_hw_encoder("videotoolbox") == "libx264"

    clear_hw_encoder_cache()


def test_normalize_clip_hwaccel_runtime_fallback_to_libx264(tmp_path: Path) -> None:
    src = _make_short_mp4(tmp_path / "src.mp4", duration_s=1.0)
    dst = tmp_path / "out.mp4"
    real_run = subprocess.run
    attempted_encoders: list[str] = []

    def flaky_hw_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "-c:v" in cmd:
            enc = cmd[cmd.index("-c:v") + 1]
            attempted_encoders.append(enc)
            if enc == "h264_nvenc":
                return subprocess.CompletedProcess(cmd, 1, "", "NVENC driver unavailable")
        return real_run(cmd, **kwargs)

    with patch("tools.player_reel.transcoder.subprocess.run", side_effect=flaky_hw_run):
        normalize_clip(
            src,
            dst,
            target_aspect="16:9",
            target_fps=30,
            loudnorm=False,
            resolved_encoder="h264_nvenc",
        )

    assert "h264_nvenc" in attempted_encoders
    assert "libx264" in attempted_encoders
    assert dst.is_file()
    fp = probe_media(dst)
    assert fp.has_video and fp.has_audio and fp.width == 1920 and fp.height == 1080


class _FakeDriveExec:
    def __init__(self, payload: Any) -> None:
        self._payload = payload

    def execute(self) -> Any:
        return self._payload


class _FakeDriveFiles:
    def __init__(self, tree: dict[str, list[dict[str, Any]]], payloads: dict[str, bytes]) -> None:
        self._tree = tree
        self._payloads = payloads
        self.list_calls: list[str] = []

    def list(self, q: str, **kwargs: Any) -> _FakeDriveExec:
        self.list_calls.append(q)
        parent_id = q.split("'")[1]
        return _FakeDriveExec({"files": self._tree.get(parent_id, [])})

    def get_media(self, fileId: str, supportsAllDrives: bool = True) -> bytes:
        return self._payloads[fileId]


class _FakeDriveService:
    def __init__(self, tree: dict[str, list[dict[str, Any]]], payloads: dict[str, bytes]) -> None:
        self._files = _FakeDriveFiles(tree, payloads)

    def files(self) -> _FakeDriveFiles:
        return self._files


def test_gdrive_api_backend_exists_fetch_cache_and_auto_select(tmp_path: Path) -> None:
    folder_mime = "application/vnd.google-apps.folder"
    tree = {
        "root_id": [
            {"id": "game_1", "name": "20260501_101", "mimeType": folder_mime},
        ],
        "game_1": [
            {"id": "segs_1", "name": "mp4_segments", "mimeType": folder_mime},
            {"id": "up_1", "name": "uploaded", "mimeType": folder_mime},
        ],
        "segs_1": [
            {"id": "f_pa1", "name": "part01_PA01.mp4", "mimeType": "video/mp4", "size": "12"},
            {"id": "f_pa2", "name": "part02_PA02.mp4", "mimeType": "video/mp4", "size": "12"},
        ],
        "up_1": [
            {"id": "f_full", "name": "20260501_101.mp4", "mimeType": "video/mp4", "size": "20"},
        ],
    }
    payloads = {
        "f_pa1": b"fake-mp4-pa1",
        "f_pa2": b"fake-mp4-pa2",
        "f_full": b"fake-mp4-whole-game!",
    }
    fake_drive = _FakeDriveService(tree, payloads)
    backend = GDriveAPIBackend(root_folder_id="root_id", drive_service=fake_drive)

    assert backend.exists("20260501_101", "mp4_segments/part01_PA01.mp4") is True
    assert backend.exists("20260501_101", "mp4_segments/missing.mp4") is False
    assert backend.exists("20260501_101", "mp4_segments") is False

    out1 = tmp_path / "pa1.mp4"
    out2 = tmp_path / "pa2.mp4"
    backend.fetch_file("20260501_101", "mp4_segments/part01_PA01.mp4", out1)
    backend.fetch_file("20260501_101", "mp4_segments/part02_PA02.mp4", out2)
    assert out1.read_bytes() == b"fake-mp4-pa1"
    assert out2.read_bytes() == b"fake-mp4-pa2"

    # 同目錄多次查詢應命中 _dir_cache，root/game_1/segs_1 各僅查 1 次
    assert len(fake_drive.files().list_calls) == 3

    with pytest.raises(FileNotFoundError):
        backend.fetch_file("20260501_101", "mp4_segments/nope.mp4", tmp_path / "nope.mp4")

    # build_storage_backend 解析測試
    assert isinstance(
        build_storage_backend("gdrive_api", gdrive_folder_id="root_id", drive_service=fake_drive),
        GDriveAPIBackend,
    )
    missing_local = tmp_path / "does_not_exist"
    assert isinstance(
        build_storage_backend("local", local_root=tmp_path),
        LocalMountBackend,
    )
    with patch("tools.player_reel.storage.shutil.which", return_value="/usr/bin/rclone"):
        assert isinstance(
            build_storage_backend("auto", local_root=missing_local, gdrive_folder_id="root_id"),
            RcloneBackend,
        )
    with patch("tools.player_reel.storage.shutil.which", return_value=None):
        assert isinstance(
            build_storage_backend(
                "auto",
                local_root=missing_local,
                gdrive_folder_id="root_id",
                drive_service=fake_drive,
            ),
            GDriveAPIBackend,
        )


def test_prune_cache_lru_tmp_cleanup_dry_run_and_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cache_dir = tmp_path / "cache"
    raw_dir = cache_dir / "raw"
    segs_dir = cache_dir / "segments" / "old_game"
    norm_dir = cache_dir / "normalized"
    raw_dir.mkdir(parents=True)
    segs_dir.mkdir(parents=True)
    norm_dir.mkdir(parents=True)

    now = time.time()
    # 建立殘留 .tmp 檔與三筆各 1000 bytes 之快取檔
    tmp_stale = raw_dir / ".clip1.tmp.9999.mp4"
    tmp_stale.write_bytes(b"T" * 500)
    f_oldest = segs_dir / "seg_old.mp4"
    f_mid = raw_dir / "clip_mid.mp4"
    f_newest = norm_dir / "clip_new.mp4"
    for f in (f_oldest, f_mid, f_newest):
        f.write_bytes(b"X" * 1000)

    os.utime(f_oldest, (now - 300, now - 300))
    os.utime(f_mid, (now - 200, now - 200))
    os.utime(f_newest, (now - 100, now - 100))

    # 1. dry-run：不刪除任何檔案，但回報預計清除量
    max_gb_for_2000_bytes = 2000 / (1024 ** 3)
    dry_res = prune_cache(cache_dir, max_cache_gb=max_gb_for_2000_bytes, dry_run=True)
    assert dry_res["removed_tmp_files"] == 1
    assert dry_res["removed_files"] == 2
    assert dry_res["freed_bytes"] == 1500
    assert tmp_stale.exists() and f_oldest.exists() and f_mid.exists() and f_newest.exists()

    # 2. 獨立 CLI --prune-cache 正式清理
    rc = build_player_reel.main(
        [
            "--prune-cache",
            "--cache-dir",
            str(cache_dir),
            "--max-cache-gb",
            repr(max_gb_for_2000_bytes),
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "快取容量清理摘要" in out
    assert not tmp_stale.exists()
    assert not f_oldest.exists()
    assert not segs_dir.exists()  # 空子資料夾應一併移除
    assert f_mid.exists()
    assert f_newest.exists()


def _seed_multiseason_db(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE leagues (
            league_id INTEGER PRIMARY KEY,
            league_title TEXT, year INTEGER, season TEXT, age_group TEXT
        );
        CREATE TABLE teams (team_id INTEGER PRIMARY KEY, team_name TEXT);
        CREATE TABLE matches (
            id INTEGER PRIMARY KEY, team_id INTEGER, league_id INTEGER,
            match_date_iso TEXT, away_team TEXT, home_team TEXT
        );
        CREATE TABLE match_highlights (match_id INTEGER, video_id TEXT, sort_order INTEGER);
        CREATE TABLE highlight_videos (video_id TEXT PRIMARY KEY, drive_file_name TEXT);
        CREATE TABLE match_videos (match_id INTEGER, video_id TEXT, sort_order INTEGER);
        CREATE TABLE match_events (
            match_id INTEGER, inning INTEGER, half_side TEXT, event_index INTEGER,
            event_type TEXT, batter_uid TEXT, batter_name TEXT, event_text TEXT
        );
        CREATE TABLE player_video_clips (
            match_id INTEGER, video_id TEXT, inning INTEGER, half_side TEXT,
            event_index INTEGER, player_uid TEXT, batter_name TEXT
        );
        INSERT INTO leagues VALUES (1, '2025 秋季 U10', 2025, '秋季', 'U10');
        INSERT INTO leagues VALUES (2, '2026 春季 U10', 2026, '春季', 'U10');
        INSERT INTO teams VALUES (1, '台中小海盜(黑)');
        INSERT INTO matches VALUES (10, 1, 1, '2025-10-05', '台中小海盜(黑)', '對手A');
        INSERT INTO matches VALUES (20, 1, 2, '2026-04-12', '台中小海盜(黑)', '對手B');
        INSERT INTO highlight_videos VALUES ('HL_2025', '20251005_10.mp4');
        INSERT INTO highlight_videos VALUES ('HL_2026', '20260412_20.mp4');
        INSERT INTO match_highlights VALUES (10, 'HL_2025', 1);
        INSERT INTO match_highlights VALUES (20, 'HL_2026', 1);
        INSERT INTO match_videos VALUES (10, 'RAW_2025_01', 1);
        INSERT INTO match_videos VALUES (20, 'RAW_2026_01', 1);
        INSERT INTO match_events VALUES (10, 1, 'TOP', 1, 'pa', '蔡〇宇_2015-11', '蔡〇宇', '二壘安打帶有 1 分打點');
        INSERT INTO match_events VALUES (20, 1, 'TOP', 1, 'pa', '蔡〇宇_2015-11', '蔡〇宇', '全壘打帶有 2 分打點');
        """
    )
    conn.commit()
    conn.close()


def test_season_sharding_build_determinism_and_privacy_gate(tmp_path: Path) -> None:
    db_path = tmp_path / "pirates.db"
    _seed_multiseason_db(db_path)

    manifests_dir = tmp_path / "manifests"
    manifests_dir.mkdir()
    for vid, start_s in (("RAW_2025_01", 10.0), ("RAW_2026_01", 20.0)):
        (manifests_dir / f"{vid}.json").write_text(
            json.dumps(
                {
                    "source": f"https://www.youtube.com/watch?v={vid}",
                    "clips": [
                        {
                            "pa_id": "PA_01",
                            "pa_index": 1,
                            "inning_half_guess": "1上",
                            "clip_start_sec": start_s,
                            "clip_end_sec": start_s + 15.0,
                            "result_short": "安打",
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

    roster_path = tmp_path / "roster.yaml"
    roster_path.write_text(
        "version: 1\nplayers:\n  - player_uid: '蔡〇宇_2015-11'\n    masked_name: '蔡〇宇'\n    birth_ym: '2015-11'\n    jerseys: {'2025': '7', '2026': '7'}\n",
        encoding="utf-8",
    )
    reels_path = tmp_path / "player_reels.yaml"
    reels_path.write_text("version: 1\nreels: {}\n", encoding="utf-8")
    dur_path = tmp_path / "segment_durations_manifest.json"
    dur_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "updated_at": "2026-12-24T00:00:00Z",
                "games": {
                    "10": {
                        "timing_confidence": "exact",
                        "segment_order": ["part01_PA01.mp4"],
                        "segments": {"part01_PA01.mp4": {"duration_s": 14.5, "size_bytes": 100}},
                    },
                    "20": {
                        "timing_confidence": "exact",
                        "segment_order": ["part01_PA01.mp4"],
                        "segments": {"part01_PA01.mp4": {"duration_s": 16.0, "size_bytes": 120}},
                    },
                },
            },
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    hv_path = tmp_path / "highlight_videos.json"
    hv_path.write_text(json.dumps({"videos": {}}), encoding="utf-8")

    local_out_dir = tmp_path / "pub_local"
    ci_out_dir = tmp_path / "pub_ci"

    m_local = build_highlights_index(
        db_path=db_path,
        manifests_dir=manifests_dir,
        roster_path=roster_path,
        local_roster_path=None,
        player_reels_path=reels_path,
        durations_manifest_path=dur_path,
        highlights_cache_path=hv_path,
        public_output_path=local_out_dir / "highlights_index.json",
        private_output_path=tmp_path / "priv.json",
        unmatched_csv_path=tmp_path / "unmatched.csv",
        player_clips_json_path=tmp_path / "no_pc.json",
        storage_mode="offline",
        local_root=tmp_path / "no_mount",
        offline_public_only=False,
        shard_mode="always",
    )
    m_ci = build_highlights_index(
        db_path=db_path,
        manifests_dir=manifests_dir,
        roster_path=roster_path,
        local_roster_path=None,
        player_reels_path=reels_path,
        durations_manifest_path=dur_path,
        highlights_cache_path=hv_path,
        public_output_path=ci_out_dir / "highlights_index.json",
        private_output_path=tmp_path / "priv_ci.json",
        unmatched_csv_path=tmp_path / "unmatched_ci.csv",
        player_clips_json_path=tmp_path / "no_pc.json",
        storage_mode="offline",
        local_root=tmp_path / "no_mount",
        offline_public_only=True,
        shard_mode="always",
    )

    assert m_local["sharded_output"] is True
    assert m_local["shard_seasons"] == [2026, 2025]
    assert m_ci["sharded_output"] is True

    # 本機與 CI 離線模式之 meta 與各季分片必須 100% 位元一致
    for fname in ("highlights_meta.json", "highlights_2026.json", "highlights_2025.json"):
        assert (local_out_dir / fname).read_bytes() == (ci_out_dir / fname).read_bytes()

    meta = json.loads((local_out_dir / "highlights_meta.json").read_text(encoding="utf-8"))
    assert meta["seasons"] == [2026, 2025]
    assert meta["games"]["10"]["clip_count"] == 1
    assert meta["games"]["20"]["clip_count"] == 1
    assert meta["players"]["蔡〇宇_2015-11"]["seasons"] == [2026, 2025]
    assert meta["players"]["蔡〇宇_2015-11"]["counts"]["total"] == 2

    # 測試 build_season_shards 去重規則（同 PA 保留 batting 優先）
    sample_doc = {
        "generated_at": "2026-12-24T00:00:00Z",
        "games": {"99": {"date": "2026-05-01", "season": 2026, "yt_id": "Y99"}},
        "players": {
            "A": {
                "name": "甲〇",
                "jersey": "1",
                "reels": [],
                "highlights": [{"clip_id": "99_PA01", "g": "99", "pa": "PA_01", "role": "batting", "ev": "1B", "t": 1, "d": 10}],
            },
            "B": {
                "name": "乙〇",
                "jersey": "2",
                "reels": [],
                "highlights": [
                    {"clip_id": "99_PA01_defense_F6", "g": "99", "pa": "PA_01", "role": "defense", "ev": "PUTOUT", "t": 1, "d": 10},
                    {"clip_id": "99_EV1T_02_baserunning", "g": "99", "pa": "", "inn": "1上", "role": "baserunning", "ev": "SB", "yt": "RAW99", "t": 30, "d": 10},
                ],
            },
        },
    }
    dedup_meta, _ = build_season_shards(sample_doc)
    assert dedup_meta["games"]["99"]["clip_count"] == 2
    assert dedup_meta["players"]["B"]["counts"]["baserunning"] == 1
    assert dedup_meta["players"]["B"]["counts"]["defense"] == 1

    # 隱私與體積閘道必須自動掃描 web/public/data/highlights_meta.json 與 highlights_YYYY.json
    fake_repo = tmp_path / "repo"
    data_dir = fake_repo / "web/public/data"
    data_dir.mkdir(parents=True)
    local_roster = tmp_path / "roster.local.yaml"
    local_roster.write_text(
        "players:\n  '蔡〇宇_2015-11':\n    real_name: '測試真名甲'\n",
        encoding="utf-8",
    )
    (data_dir / "highlights_meta.json").write_text(
        json.dumps({"note": "ok"}), encoding="utf-8"
    )
    (data_dir / "highlights_2025.json").write_text(
        json.dumps({"leak": "測試真名甲"}, ensure_ascii=False), encoding="utf-8"
    )
    violations = run_privacy_audit(
        repo_root=fake_repo,
        local_roster_path=local_roster,
        check_git=False,
    )
    assert any("REAL_NAME_LEAK" in v and "highlights_2025.json" in v for v in violations)

    # 體積紅燈閘道應同樣攔截過大之分片檔
    oversized_shard = data_dir / "highlights_2026.json"
    oversized_shard.write_text('{"x":"' + ("a" * 2048) + '"}', encoding="utf-8")
    size_violations = scan_public_files(
        fake_repo,
        [oversized_shard],
        max_index_bytes=1024,
    )
    assert any("SIZE_LIMIT_EXCEEDED" in v for v in size_violations)
