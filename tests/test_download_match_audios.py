"""本機批次下載比賽純音軌（.m4a + ffprobe 驗收）離線單元測試（tests/test_download_match_audios.py）。"""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts import download_match_audios as dma  # noqa: E402


def _create_audio_test_db(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.executescript(
        """
        CREATE TABLE matches (
            id INTEGER PRIMARY KEY,
            match_date_iso TEXT
        );
        CREATE TABLE youtube_videos (
            video_id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            duration_sec INTEGER,
            broadcast_date_iso TEXT
        );
        CREATE TABLE match_videos (
            match_id INTEGER NOT NULL REFERENCES matches(id),
            video_id TEXT NOT NULL REFERENCES youtube_videos(video_id),
            PRIMARY KEY (match_id, video_id)
        );
        CREATE TABLE video_scorebug_segments (
            video_id TEXT NOT NULL,
            inning INTEGER NOT NULL,
            half_side TEXT NOT NULL,
            start_sec INTEGER NOT NULL,
            end_sec INTEGER NOT NULL,
            sample_count INTEGER NOT NULL,
            is_interpolated INTEGER NOT NULL
        );
        INSERT INTO matches (id, match_date_iso) VALUES
            (101, '2026-10-10'),
            (102, '2026-11-21');
        INSERT INTO youtube_videos (video_id, title, duration_sec, broadcast_date_iso) VALUES
            ('VID_FULL_TR', '已全片轉錄場次', 3600, '2026-10-10'),
            ('VID_PARTIAL_TR', '部分轉錄缺口場次', 3600, '2026-11-21'),
            ('VID_NO_TR', '尚未轉錄場次', NULL, '2026-11-21');
        INSERT INTO match_videos (match_id, video_id) VALUES
            (101, 'VID_FULL_TR'),
            (102, 'VID_PARTIAL_TR'),
            (102, 'VID_NO_TR');
        INSERT INTO video_scorebug_segments VALUES
            ('VID_NO_TR', 1, 'TOP', 0, 2400, 30, 0);
        """
    )
    conn.commit()
    conn.close()


def _ffprobe_audio_ok() -> mock.MagicMock:
    payload = {
        "streams": [{"codec_type": "audio", "codec_name": "aac", "sample_rate": "44100", "channels": 2}],
        "format": {"duration": "3600.0", "size": "2048000"},
    }
    return mock.MagicMock(returncode=0, stdout=json.dumps(payload), stderr="")


def _ffprobe_no_audio() -> mock.MagicMock:
    payload = {
        "streams": [{"codec_type": "video", "codec_name": "h264"}],
        "format": {"duration": "3600.0", "size": "2048000"},
    }
    return mock.MagicMock(returncode=0, stdout=json.dumps(payload), stderr="")


class TestDownloadMatchAudios(unittest.TestCase):
    def test_build_audio_format_selector_audio_only(self) -> None:
        sel = dma.build_audio_format_selector()
        self.assertIn("bestaudio[ext=m4a]", sel)
        self.assertNotIn("bestvideo", sel)

    def test_verify_audio_file_validation_gates(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            missing = root / "missing.m4a"
            self.assertFalse(dma.verify_audio_file(missing)["valid"])

            tiny = root / "tiny.m4a"
            tiny.write_bytes(b"0" * 1024)
            res_tiny = dma.verify_audio_file(tiny)
            self.assertFalse(res_tiny["valid"])
            self.assertIn("過小", res_tiny["reason"])

            big = root / "ok.m4a"
            big.write_bytes(b"a" * (120 * 1024))
            with mock.patch("subprocess.run", return_value=_ffprobe_no_audio()):
                res_no_a = dma.verify_audio_file(big)
                self.assertFalse(res_no_a["valid"])
                self.assertEqual(res_no_a["reason"], "缺少音軌")

            with mock.patch("subprocess.run", return_value=_ffprobe_audio_ok()):
                res_ok = dma.verify_audio_file(big)
                self.assertTrue(res_ok["valid"])
                self.assertEqual(res_ok["audio_codec"], "aac")

    def test_query_target_audios_all_and_missing_transcript_only(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_path = root / "test.db"
            tr_dir = root / "transcripts"
            tr_dir.mkdir(parents=True, exist_ok=True)
            _create_audio_test_db(db_path)

            (tr_dir / "VID_FULL_TR.json").write_text(
                json.dumps({"video_id": "VID_FULL_TR", "windows": [[0, 3550]], "segments": []}),
                encoding="utf-8",
            )
            (tr_dir / "VID_PARTIAL_TR.json").write_text(
                json.dumps({"video_id": "VID_PARTIAL_TR", "windows": [[100, 1000]], "segments": []}),
                encoding="utf-8",
            )

            all_items = dma.query_target_audios(db_path, fetch_all=True, transcript_dir=tr_dir)
            self.assertEqual({x["video_id"] for x in all_items}, {"VID_FULL_TR", "VID_PARTIAL_TR", "VID_NO_TR"})

            miss_items = dma.query_target_audios(
                db_path, missing_transcript_only=True, transcript_dir=tr_dir
            )
            self.assertEqual({x["video_id"] for x in miss_items}, {"VID_PARTIAL_TR", "VID_NO_TR"})
            no_tr = next(x for x in miss_items if x["video_id"] == "VID_NO_TR")
            self.assertEqual(no_tr["duration_sec"], 2400)

    def test_download_single_audio_resume_skip_and_corrupted_redownload(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            out_dir = root / "audios"
            out_dir.mkdir(parents=True, exist_ok=True)

            # 1) 既有有效檔 -> 應直接略過且不呼叫 yt-dlp
            existing_ok = out_dir / "VID_SKIP.m4a"
            existing_ok.write_bytes(b"a" * (150 * 1024))
            with mock.patch("subprocess.run", return_value=_ffprobe_audio_ok()) as run_mock:
                res_skip = dma.download_single_audio("VID_SKIP", out_dir, staging_parent=root)
            self.assertTrue(res_skip["ok"])
            self.assertEqual(res_skip["status"], "skipped")
            self.assertEqual(run_mock.call_count, 1)  # 僅 ffprobe 驗證，無 yt-dlp

            # 2) 既有異常小檔 -> 刪除並重新下載
            bad_file = out_dir / "VID_REDL.m4a"
            bad_file.write_bytes(b"bad")

            def fake_subproc(cmd: list[str], **kwargs: object):
                if "yt_dlp" in cmd:
                    out_tpl = Path(cmd[cmd.index("-o") + 1])
                    staged = out_tpl.parent / "VID_REDL.m4a"
                    staged.write_bytes(b"b" * (150 * 1024))
                    return mock.MagicMock(returncode=0, stdout="", stderr="")
                if cmd[0] == "ffprobe":
                    return _ffprobe_audio_ok()
                raise AssertionError(f"未預期指令: {cmd}")

            with mock.patch("subprocess.run", side_effect=fake_subproc):
                res_dl = dma.download_single_audio("VID_REDL", out_dir, staging_parent=root)
            self.assertTrue(res_dl["ok"])
            self.assertEqual(res_dl["status"], "downloaded")
            self.assertTrue((out_dir / "VID_REDL.m4a").exists())
            self.assertGreater((out_dir / "VID_REDL.m4a").stat().st_size, dma.MIN_CACHED_AUDIO_BYTES)

    def test_query_target_audios_non_turbo_only_and_video_cache_skip(self) -> None:
        """non_turbo_only 應排除已完整 large-v3-turbo 與已存在 >1MB MP4 的影片，並僅選有逐打席場次。"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_path = root / "test_c2.db"
            tr_dir = root / "transcripts"
            vid_dir = root / "videos"
            tr_dir.mkdir(parents=True, exist_ok=True)
            vid_dir.mkdir(parents=True, exist_ok=True)

            conn = sqlite3.connect(str(db_path))
            conn.execute("PRAGMA foreign_keys = ON;")
            conn.executescript(
                """
                CREATE TABLE matches (id INTEGER PRIMARY KEY, match_date_iso TEXT);
                CREATE TABLE youtube_videos (
                    video_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    duration_sec INTEGER,
                    broadcast_date_iso TEXT
                );
                CREATE TABLE match_videos (
                    match_id INTEGER NOT NULL REFERENCES matches(id),
                    video_id TEXT NOT NULL REFERENCES youtube_videos(video_id),
                    PRIMARY KEY (match_id, video_id)
                );
                CREATE TABLE video_scorebug_segments (
                    video_id TEXT NOT NULL, inning INTEGER NOT NULL, half_side TEXT NOT NULL,
                    start_sec INTEGER NOT NULL, end_sec INTEGER NOT NULL,
                    sample_count INTEGER NOT NULL, is_interpolated INTEGER NOT NULL
                );
                CREATE TABLE match_events (id INTEGER PRIMARY KEY, match_id INTEGER NOT NULL);
                INSERT INTO matches (id, match_date_iso) VALUES (101, '2026-10-10'), (102, '2026-11-21'), (103, '2026-11-28');
                INSERT INTO match_events (id, match_id) VALUES (1, 101), (2, 102);
                INSERT INTO youtube_videos (video_id, title, duration_sec, broadcast_date_iso) VALUES
                    ('VID_TURBO_FULL', '已完成turbo全片', 3600, '2026-10-10'),
                    ('VID_TURBO_GAP', 'turbo有缺口', 3600, '2026-10-10'),
                    ('VID_SMALL_FULL', 'small全片需升級', 3600, '2026-11-21'),
                    ('VID_HAS_MP4', '已有預載MP4', 3600, '2026-11-21'),
                    ('VID_NO_PBP', '無逐打席事件', 3600, '2026-11-28');
                INSERT INTO match_videos (match_id, video_id) VALUES
                    (101, 'VID_TURBO_FULL'),
                    (101, 'VID_TURBO_GAP'),
                    (102, 'VID_SMALL_FULL'),
                    (102, 'VID_HAS_MP4'),
                    (103, 'VID_NO_PBP');
                """
            )
            conn.commit()
            conn.close()

            (tr_dir / "VID_TURBO_FULL.json").write_text(
                json.dumps({"video_id": "VID_TURBO_FULL", "model": "large-v3-turbo", "windows": [[0, 3580]], "segments": []}),
                encoding="utf-8",
            )
            (tr_dir / "VID_TURBO_GAP.json").write_text(
                json.dumps({"video_id": "VID_TURBO_GAP", "model": "large-v3-turbo", "windows": [[0, 2000]], "segments": []}),
                encoding="utf-8",
            )
            (tr_dir / "VID_SMALL_FULL.json").write_text(
                json.dumps({"video_id": "VID_SMALL_FULL", "model": "small", "windows": [[0, 3600]], "segments": []}),
                encoding="utf-8",
            )
            (vid_dir / "VID_HAS_MP4.mp4").write_bytes(b"v" * (1_048_576 + 100))

            res = dma.query_target_audios(
                db_path,
                non_turbo_only=True,
                video_cache_dir=vid_dir,
                transcript_dir=tr_dir,
            )
            self.assertEqual({x["video_id"] for x in res}, {"VID_TURBO_GAP", "VID_SMALL_FULL"})


if __name__ == "__main__":
    unittest.main()
