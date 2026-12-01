"""本機批次下載比賽 MP4（含音軌驗證）離線單元測試（tests/test_download_match_videos.py）。"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts import download_match_videos as dmv  # noqa: E402
from src import clips_scorebug  # noqa: E402


def _create_test_db(db_path: Path) -> None:
    """建立包含海盜內戰共用影片與多日期賽程之測試 SQLite。"""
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
        INSERT INTO matches (id, match_date_iso) VALUES
            (101, '2026-10-10'),
            (2353, '2026-11-21'),
            (2354, '2026-11-21');
        INSERT INTO youtube_videos (video_id, title, duration_sec, broadcast_date_iso) VALUES
            ('VID_OLD', '舊場次影片', 3600, '2026-10-10'),
            ('VID_SHARED', '海盜內戰雙視角共用影片', 4800, '2026-11-21'),
            ('VID_NEW', '十一月新比賽', 4200, '2026-11-21'),
            ('VID_UNMATCHED', '未配對場次影片', 1800, '2026-11-25');
        INSERT INTO match_videos (match_id, video_id) VALUES
            (101, 'VID_OLD'),
            (2353, 'VID_SHARED'),
            (2354, 'VID_SHARED'),
            (2354, 'VID_NEW');
        """
    )
    conn.commit()
    conn.close()


def _ffprobe_ok_proc(vcodec: str = "h264", acodec: str = "aac") -> mock.MagicMock:
    payload = {
        "streams": [
            {"codec_type": "video", "codec_name": vcodec, "width": 640, "height": 360},
            {"codec_type": "audio", "codec_name": acodec},
        ],
        "format": {"duration": "3600.0", "size": "2097152"},
    }
    return mock.MagicMock(returncode=0, stdout=json.dumps(payload), stderr="")


def _ffprobe_video_only_proc() -> mock.MagicMock:
    payload = {
        "streams": [{"codec_type": "video", "codec_name": "h264", "width": 640, "height": 360}],
        "format": {"duration": "3600.0", "size": "2097152"},
    }
    return mock.MagicMock(returncode=0, stdout=json.dumps(payload), stderr="")


def _ffprobe_audio_only_proc() -> mock.MagicMock:
    payload = {
        "streams": [{"codec_type": "audio", "codec_name": "aac"}],
        "format": {"duration": "3600.0", "size": "2097152"},
    }
    return mock.MagicMock(returncode=0, stdout=json.dumps(payload), stderr="")


class TestDownloadMatchVideos(unittest.TestCase):
    def test_defaults_and_build_format_selector_requires_audio_and_video(self) -> None:
        """驗證預設輸出路徑、預設 360p，以及格式鏈每段備援皆同時強制要求視訊與音軌。"""
        self.assertEqual(dmv.DEFAULT_OUTPUT_DIR, Path(r"G:\我的雲端硬碟\pirates_baseball\videos"))
        self.assertEqual(dmv.DEFAULT_MAX_HEIGHT, 360)

        fmt_360 = dmv.build_format_selector(360)
        parts_360 = fmt_360.split("/")
        self.assertGreaterEqual(len(parts_360), 5)
        for branch in parts_360:
            has_combined = ("bestvideo" in branch and "+bestaudio" in branch) or (
                "[vcodec!=none]" in branch and "[acodec!=none]" in branch
            )
            self.assertTrue(has_combined, f"分支缺少同時含視訊與音軌條件: {branch}")

        fmt_480 = dmv.build_format_selector(480)
        self.assertIn("height<=480", fmt_480)

    def test_query_target_videos_filters_and_deduplicates(self) -> None:
        """驗證 --match-ids / --since / --all / --video-ids 查詢與海盜內戰共用影片去重。"""
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "pirates.db"
            _create_test_db(db_path)

            # 1) --all 應回傳 3 支去重後的配對影片
            all_items = dmv.query_target_videos(db_path, fetch_all=True)
            self.assertEqual([x["video_id"] for x in all_items], ["VID_NEW", "VID_SHARED", "VID_OLD"])

            # 2) --match-ids 2353,2354 中 VID_SHARED 共用兩場，只能出現一次
            m_items = dmv.query_target_videos(db_path, match_ids=[2353, 2354])
            self.assertEqual([x["video_id"] for x in m_items], ["VID_NEW", "VID_SHARED"])
            shared = next(x for x in m_items if x["video_id"] == "VID_SHARED")
            self.assertEqual(set(shared["match_ids_csv"].split(",")), {"2353", "2354"})

            # 3) --since 2026-11-01 過濾掉 2026-10-10
            since_items = dmv.query_target_videos(db_path, since_date="2026-11-01")
            self.assertEqual([x["video_id"] for x in since_items], ["VID_NEW", "VID_SHARED"])

            # 4) --video-ids 支援未配對場次影片與全新未入庫 ID
            vid_items = dmv.query_target_videos(db_path, video_ids=["VID_UNMATCHED", "VID_CUSTOM"])
            self.assertEqual([x["video_id"] for x in vid_items], ["VID_UNMATCHED", "VID_CUSTOM"])
            self.assertEqual(vid_items[0]["title"], "未配對場次影片")
            self.assertEqual(vid_items[1]["title"], "")

    def test_verify_video_file_valid_and_rejections(self) -> None:
        """驗證 ffprobe 雙軌閘門：須同時有視訊+音訊且大於 1MB。"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            missing = root / "missing.mp4"
            self.assertFalse(dmv.verify_video_file(missing)["valid"])

            tiny = root / "tiny.mp4"
            tiny.write_bytes(b"0" * 2048)
            res_tiny = dmv.verify_video_file(tiny)
            self.assertFalse(res_tiny["valid"])
            self.assertIn("過小", res_tiny["reason"])

            big = root / "big.mp4"
            big.write_bytes(b"x" * (clips_scorebug.MIN_CACHED_VIDEO_BYTES + 1024))

            with mock.patch("subprocess.run", return_value=_ffprobe_ok_proc()):
                res_ok = dmv.verify_video_file(big)
                self.assertTrue(res_ok["valid"])
                self.assertEqual(res_ok["video_codec"], "h264")
                self.assertEqual(res_ok["audio_codec"], "aac")

            with mock.patch("subprocess.run", return_value=_ffprobe_video_only_proc()):
                res_no_aud = dmv.verify_video_file(big)
                self.assertFalse(res_no_aud["valid"])
                self.assertIn("缺少音軌", res_no_aud["reason"])

            with mock.patch("subprocess.run", return_value=_ffprobe_audio_only_proc()):
                res_no_vid = dmv.verify_video_file(big)
                self.assertFalse(res_no_vid["valid"])
                self.assertIn("缺少視訊軌", res_no_vid["reason"])

            with mock.patch("subprocess.run", return_value=mock.MagicMock(returncode=1, stdout="", stderr="moov atom not found")):
                res_err = dmv.verify_video_file(big)
                self.assertFalse(res_err["valid"])
                self.assertIn("ffprobe 解析失敗", res_err["reason"])

    def test_build_ytdlp_command_merge_mp4_and_cookies_precedence(self) -> None:
        """驗證 yt-dlp 指令強制合併 mp4 與 Cookies 優先順序。"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cli_cookies = root / "cli_cookies.txt"
            cli_cookies.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
            env_cookies = root / "env_cookies.txt"
            env_cookies.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
            out_tpl = root / "VID1.%(ext)s"

            with mock.patch.dict(os.environ, {"YT_COOKIES_PATH": str(env_cookies)}, clear=True):
                cmd_cli = dmv.build_ytdlp_command("VID1", out_tpl, cookies_path=str(cli_cookies))
                self.assertIn("--merge-output-format", cmd_cli)
                self.assertEqual(cmd_cli[cmd_cli.index("--merge-output-format") + 1], "mp4")
                self.assertEqual(cmd_cli[cmd_cli.index("--cookies") + 1], str(cli_cookies))

                cmd_browser = dmv.build_ytdlp_command("VID1", out_tpl, cookies_from_browser="firefox")
                self.assertEqual(cmd_browser[cmd_browser.index("--cookies-from-browser") + 1], "firefox")
                self.assertNotIn("--cookies", cmd_browser)

                cmd_env = dmv.build_ytdlp_command("VID1", out_tpl)
                self.assertEqual(cmd_env[cmd_env.index("--cookies") + 1], str(env_cookies))

    def test_download_single_video_atomic_and_cleans_up_on_invalid(self) -> None:
        """驗證暫存下載驗證通過才原子寫入；缺音軌時絕不污染目標檔或遺留 tmp。"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            out_dir = root / "videos"
            stage_root = root / "stage"
            stage_root.mkdir()
            valid_payload = b"m" * (clips_scorebug.MIN_CACHED_VIDEO_BYTES + 4096)

            def fake_subproc(cmd: list[str], **kwargs: object):
                if "yt_dlp" in cmd:
                    out_arg = Path(cmd[cmd.index("-o") + 1])
                    out_arg.parent.mkdir(parents=True, exist_ok=True)
                    (out_arg.parent / "VID_BAD.mp4").write_bytes(valid_payload)
                    return mock.MagicMock(returncode=0, stdout="", stderr="")
                if cmd[0] == "ffprobe":
                    return _ffprobe_video_only_proc()
                raise AssertionError(f"未預期的指令: {cmd}")

            with mock.patch("subprocess.run", side_effect=fake_subproc):
                with mock.patch("time.sleep"):
                    res_bad = dmv.download_single_video(
                        "VID_BAD", out_dir, retries=1, staging_parent=stage_root
                    )

            self.assertFalse(res_bad["ok"])
            self.assertIn("缺少音軌", res_bad["error"])
            self.assertFalse((out_dir / "VID_BAD.mp4").exists())
            self.assertFalse((out_dir / "VID_BAD.tmp.mp4").exists())

            def fake_subproc_ok(cmd: list[str], **kwargs: object):
                if "yt_dlp" in cmd:
                    out_arg = Path(cmd[cmd.index("-o") + 1])
                    (out_arg.parent / "VID_OK.mp4").write_bytes(valid_payload)
                    return mock.MagicMock(returncode=0, stdout="", stderr="")
                if cmd[0] == "ffprobe":
                    return _ffprobe_ok_proc()
                raise AssertionError(f"未預期的指令: {cmd}")

            with mock.patch("subprocess.run", side_effect=fake_subproc_ok):
                res_ok = dmv.download_single_video(
                    "VID_OK", out_dir, retries=0, staging_parent=stage_root
                )

            self.assertTrue(res_ok["ok"])
            self.assertTrue((out_dir / "VID_OK.mp4").is_file())
            self.assertFalse((out_dir / "VID_OK.tmp.mp4").exists())

    def test_batch_skips_valid_redownloads_defective_limit_and_isolates_failure(self) -> None:
        """驗證斷點續傳略過有效檔、重下缺音軌檔、--limit 只計待下載數與單支失敗隔離。"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_path = root / "pirates.db"
            out_dir = root / "videos"
            stage_root = root / "stage"
            out_dir.mkdir()
            stage_root.mkdir()
            _create_test_db(db_path)

            big_bytes = b"z" * (clips_scorebug.MIN_CACHED_VIDEO_BYTES + 2048)
            # VID_NEW 已存在且有效 -> 應略過
            (out_dir / "VID_NEW.mp4").write_bytes(big_bytes)
            # VID_SHARED 已存在但缺音軌 -> 應排入重下並修復
            (out_dir / "VID_SHARED.mp4").write_bytes(big_bytes)
            # VID_OLD 不存在 -> 應嘗試下載（此處模擬失敗以測試隔離）

            yt_calls: list[str] = []

            def fake_subproc(cmd: list[str], **kwargs: object):
                if "yt_dlp" in cmd:
                    vid = cmd[-1].split("v=")[-1]
                    yt_calls.append(vid)
                    if vid == "VID_OLD":
                        return mock.MagicMock(returncode=1, stdout="", stderr="ERROR: Private video")
                    out_arg = Path(cmd[cmd.index("-o") + 1])
                    (out_arg.parent / f"{vid}.mp4").write_bytes(big_bytes)
                    return mock.MagicMock(returncode=0, stdout="", stderr="")
                if cmd[0] == "ffprobe":
                    target = Path(cmd[-1])
                    # out_dir 下尚未重寫的 VID_SHARED.mp4 模擬為缺音軌；staging 下通過雙軌驗證
                    if target == out_dir / "VID_SHARED.mp4":
                        return _ffprobe_video_only_proc()
                    return _ffprobe_ok_proc()
                raise AssertionError(f"未預期的指令: {cmd}")

            with mock.patch("shutil.which", return_value="C:/ffmpeg/bin/tool.exe"):
                with mock.patch("subprocess.run", side_effect=fake_subproc):
                    with mock.patch("time.sleep"):
                        rc = dmv.run_batch_download(
                            db_path=db_path,
                            output_dir=out_dir,
                            fetch_all=True,
                            retries=0,
                            sleep_sec=0.0,
                            staging_parent=stage_root,
                        )

            # VID_NEW 略過、VID_SHARED 重下成功、VID_OLD 失敗隔離 -> 回傳 1 且不曾下載 VID_NEW
            self.assertEqual(rc, 1)
            self.assertEqual(yt_calls, ["VID_SHARED", "VID_OLD"])

            # 再測 --limit 1：從 VID_SHARED(缺音軌) 與 VID_OLD 中僅下載第 1 支
            yt_calls.clear()
            with mock.patch("shutil.which", return_value="C:/ffmpeg/bin/tool.exe"):
                with mock.patch("subprocess.run", side_effect=fake_subproc):
                    with mock.patch("time.sleep"):
                        rc_lim = dmv.run_batch_download(
                            db_path=db_path,
                            output_dir=out_dir,
                            fetch_all=True,
                            limit=1,
                            retries=0,
                            sleep_sec=0.0,
                            staging_parent=stage_root,
                        )
            self.assertEqual(rc_lim, 0)
            self.assertEqual(yt_calls, ["VID_SHARED"])

    def test_dry_run_and_verify_only_modes(self) -> None:
        """驗證 --dry-run 不觸發下載，--verify-only 對缺音軌檔案正確回報 1。"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_path = root / "pirates.db"
            out_dir = root / "videos"
            out_dir.mkdir()
            _create_test_db(db_path)

            big_bytes = b"a" * (clips_scorebug.MIN_CACHED_VIDEO_BYTES + 2048)
            (out_dir / "VID_NEW.mp4").write_bytes(big_bytes)
            (out_dir / "VID_OLD.mp4").write_bytes(big_bytes)

            def fake_ffprobe(cmd: list[str], **kwargs: object):
                if cmd[0] == "ffprobe":
                    if Path(cmd[-1]).name == "VID_OLD.mp4":
                        return _ffprobe_video_only_proc()
                    return _ffprobe_ok_proc()
                raise AssertionError(f"不應呼叫外部下載: {cmd}")

            with mock.patch("shutil.which", return_value="C:/ffmpeg/bin/ffprobe.exe"):
                with mock.patch("subprocess.run", side_effect=fake_ffprobe):
                    rc_dry = dmv.run_batch_download(
                        db_path=db_path,
                        output_dir=out_dir,
                        fetch_all=True,
                        dry_run=True,
                    )
                    self.assertEqual(rc_dry, 0)

                    rc_ver = dmv.run_batch_download(
                        db_path=db_path,
                        output_dir=out_dir,
                        verify_only=True,
                    )
                    self.assertEqual(rc_ver, 1)

    def test_downloaded_mp4_hits_clips_scorebug_find_cached_video(self) -> None:
        """驗證本腳本落盤之 MP4 可直接被 clips_scorebug.find_cached_video() 命中。"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            drive_videos = root / "videos"
            drive_videos.mkdir()
            mp4 = drive_videos / "VID_HIT_DRIVE.mp4"
            mp4.write_bytes(b"v" * (clips_scorebug.MIN_CACHED_VIDEO_BYTES + 512))

            with mock.patch.dict(os.environ, {"CLIPS_VIDEO_CACHE_DIR": str(drive_videos)}, clear=True):
                found = clips_scorebug.find_cached_video("VID_HIT_DRIVE")
            self.assertEqual(found, mp4)


if __name__ == "__main__":
    unittest.main()
