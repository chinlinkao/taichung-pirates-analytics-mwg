"""多段精華影片無損合併引擎離線單元與 ffmpeg 整合測試 (tests/test_highlights_merge.py)。"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.highlights_merge import (
    FOLDER_MIME,
    GOOGLE_DOC_MIME,
    MergeError,
    MergeIntegrityError,
    MergeVerificationError,
    check_local_stability,
    is_main_highlight_video_filename,
    is_segment_video_filename,
    is_temp_merge_filename,
    merge_highlights,
    probe_video_info,
    resolve_segment_order,
    run_ffmpeg_concat,
    validate_pa_clips_manifest,
    verify_merged_output,
)

HAS_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def _generate_mini_mp4(dest: Path, duration_sec: float = 0.6, freq: int = 440) -> Path:
    """使用 ffmpeg lavfi 產生含視訊與音訊軌的迷你測試 mp4 分段。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"testsrc=duration={duration_sec}:size=160x120:rate=30",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency={freq}:duration={duration_sec}",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-ar",
        "44100",
        "-ac",
        "2",
        "-shortest",
        str(dest),
    ]
    subprocess.run(cmd, check=True)
    return dest


class _FakeExecute:
    def __init__(self, payload: dict):
        self._payload = payload

    def execute(self):
        return self._payload


class _FakeDriveFiles:
    def __init__(self, tree: dict[str, list[dict]], contents: dict[str, bytes]):
        self.tree = tree
        self.contents = contents
        self.created_folders: list[dict] = []
        self.uploaded_files: list[dict] = []
        self.moved_files: list[dict] = []

    def list(self, q: str = "", **kwargs):
        parent_id = q.split("'")[1]
        children = list(self.tree.get(parent_id, []))
        if "name = 'mp4_segments'" in q:
            children = [
                f
                for f in children
                if f.get("name") == "mp4_segments" and f.get("mimeType") == FOLDER_MIME
            ]
        return _FakeExecute({"files": children})

    def create(self, body: dict, media_body=None, **kwargs):
        parent_id = body["parents"][0]
        if body.get("mimeType") == FOLDER_MIME:
            new_id = f"seg_folder_{parent_id}"
            rec = {"id": new_id, "name": body["name"], "mimeType": FOLDER_MIME}
            self.tree.setdefault(parent_id, []).append(rec)
            self.created_folders.append(rec)
            return _FakeExecute({"id": new_id})

        new_id = f"uploaded_{body['name']}"
        self.uploaded_files.append({"id": new_id, "body": body, "media_body": media_body})

        class _UploadReq:
            def next_chunk(self_req):
                return None, {"id": new_id, "name": body["name"], "size": "12345"}

        return _UploadReq()

    def update(self, fileId: str, addParents: str, removeParents: str, **kwargs):
        self.moved_files.append(
            {"fileId": fileId, "addParents": addParents, "removeParents": removeParents}
        )
        return _FakeExecute({"id": fileId, "parents": [addParents]})


class _FakeDriveService:
    def __init__(self, tree: dict[str, list[dict]], contents: dict[str, bytes]):
        self._files = _FakeDriveFiles(tree, contents)

    def files(self):
        return self._files


class TestHighlightsMergeRules(unittest.TestCase):
    def test_filename_classification_rules(self) -> None:
        # 三種合法分段與歷史碎段 + Google Drive 副本後綴
        segment_names = [
            "20260405_8096_BH_M_mE5vsA_G15_part10_PA05.mp4",
            "20260405_8096_BH_M_mE5vsA_G15_part01_PA01a.mp4",
            "20260405_8096_BH_M_mE5vsA_G15_part02_PA01b.mp4",
            "20260405_8096_BH_M_mE5vsA_G15_part01_PA01-PA04.mp4",
            "20261010_9587_pHzNMoBhQ2k_part01_PA_01-PA_03.mp4",
            "taichung_u12_g16_pa_highlights_720p30_part01_PA_01_PA_04.mp4",
            "20260411_8161_4tHNXQOtV9c_seg001.mp4",
            "20260516_8529_Ic3t4CCLgyQ_part19_PA19 (1).mp4",
            "clip_part03_PA03.mkv",
        ]
        for name in segment_names:
            with self.subTest(seg=name):
                self.assertTrue(is_segment_video_filename(name))
                self.assertFalse(is_main_highlight_video_filename(name))

        # 合法主影片（特別保護雙段比賽 `_part_2.mp4` 不得誤殺）
        main_names = [
            "20260405_8096_BH_M_mE5vsA_【臺中U10_大聯盟】G15_東螺犀_vs_台中小海盜(白)A.mp4",
            "20260704_8943_AgV3yQK3dHY_【台灣大賽_U12】G11_力量河馬_vs_台中小海盜_part_2.mp4",
            "match160_精華.mp4",
        ]
        for name in main_names:
            with self.subTest(main=name):
                self.assertFalse(is_segment_video_filename(name))
                self.assertTrue(is_main_highlight_video_filename(name))

        # 合併暫存檔
        temp_names = [
            ".20260405_8096.merging.tmp.mp4",
            ".video.tmp.123.mp4",
        ]
        for name in temp_names:
            with self.subTest(tmp=name):
                self.assertTrue(is_temp_merge_filename(name))
                self.assertFalse(is_main_highlight_video_filename(name))

    def test_resolve_order_tier1_segments_manifest_and_integrity_checks(self) -> None:
        available = {
            "g_part100_PA40.mp4": 1000,
            "g_part10_PA05.mp4": 900,
            "g_part02_PA01b.mp4": 800,
        }
        manifest = {
            "total_segments": 3,
            "segments": [
                {"part": 100, "filename": "g_part100_PA40.mp4"},
                {"part": 2, "path": "/tmp/baseball_pa_G071/mp4_segments/g_part02_PA01b.mp4"},
                {"part": 10, "filename": "g_part10_PA05.mp4"},
            ],
        }
        ordered, source = resolve_segment_order(available, segments_manifest_data=manifest)
        self.assertEqual(source, "segments_manifest")
        self.assertEqual(ordered, ["g_part02_PA01b.mp4", "g_part10_PA05.mp4", "g_part100_PA40.mp4"])

        # 缺檔必須立即拋出 MergeIntegrityError
        with self.assertRaises(MergeIntegrityError):
            resolve_segment_order(
                {"g_part02_PA01b.mp4": 800, "g_part10_PA05.mp4": 900},
                segments_manifest_data=manifest,
            )

        # 0-byte 空檔必須攔截
        with self.assertRaises(MergeIntegrityError):
            resolve_segment_order(
                {**available, "g_part10_PA05.mp4": 0},
                segments_manifest_data=manifest,
            )

        # total_segments 不符必須攔截
        bad_count_manifest = {**manifest, "total_segments": 4}
        with self.assertRaises(MergeIntegrityError):
            resolve_segment_order(available, segments_manifest_data=bad_count_manifest)

    def test_resolve_order_tier2_concat_list_bom_and_linux_paths(self) -> None:
        available = {
            "clip_part01_PA01.mp4": 500,
            "clip_part02_PA02's.mp4": 600,
        }
        concat_text = (
            "\ufeff# comment\n"
            "file '/tmp/baseball_pa_G071/mp4_segments/clip_part01_PA01.mp4'\n"
            "file '/tmp/baseball_pa_G071/mp4_segments/clip_part02_PA02'\\''s.mp4'\n"
        )
        ordered, source = resolve_segment_order(available, concat_list_text=concat_text)
        self.assertEqual(source, "concat_list")
        self.assertEqual(ordered, ["clip_part01_PA01.mp4", "clip_part02_PA02's.mp4"])

        # concat_list 引用不存在檔案時攔截
        with self.assertRaises(MergeIntegrityError):
            resolve_segment_order({"clip_part01_PA01.mp4": 500}, concat_list_text=concat_text)

    def test_resolve_order_tier3_natural_sort_and_duplicate_skip(self) -> None:
        available = {
            "m_part100_PA45.mp4": 100,
            "m_part10_PA05.mp4": 100,
            "m_part2_PA01b.mp4": 100,
            "m_part1_PA01a.mp4": 100,
            "m_part1_PA01a (1).mp4": 100,  # Google Drive 下載副本，應自動略過
        }
        ordered, source = resolve_segment_order(available)
        self.assertEqual(source, "natural_filename")
        self.assertEqual(
            ordered,
            ["m_part1_PA01a.mp4", "m_part2_PA01b.mp4", "m_part10_PA05.mp4", "m_part100_PA45.mp4"],
        )

        # 歷史 _seg001 與 _part_000 自然排序
        seg_files = {f"game_seg{i:03d}.mp4": 100 for i in (100, 2, 10, 1)}
        ordered_seg, _ = resolve_segment_order(seg_files)
        self.assertEqual(
            ordered_seg,
            ["game_seg001.mp4", "game_seg002.mp4", "game_seg010.mp4", "game_seg100.mp4"],
        )

        part_files = {f"G043_pa_highlights_part_{i:03d}.mp4": 100 for i in (10, 0, 2)}
        ordered_part, _ = resolve_segment_order(part_files)
        self.assertEqual(
            ordered_part,
            [
                "G043_pa_highlights_part_000.mp4",
                "G043_pa_highlights_part_002.mp4",
                "G043_pa_highlights_part_010.mp4",
            ],
        )

    def test_validate_pa_clips_manifest_and_stability_gate(self) -> None:
        validate_pa_clips_manifest(json.dumps({"clips": [{"pa_id": "PA_01"}]}))
        with self.assertRaises(MergeIntegrityError):
            validate_pa_clips_manifest("{bad json")
        with self.assertRaises(MergeIntegrityError):
            validate_pa_clips_manifest(json.dumps({"clips": []}))

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "seg.mp4"
            p.write_bytes(b"data")
            # 剛寫入（距今 0s < 60s）
            with self.assertRaises(MergeIntegrityError):
                check_local_stability([p], min_stable_sec=60.0)
            # 模擬超過 60s
            check_local_stability([p], min_stable_sec=60.0, now=p.stat().st_mtime + 120.0)

    def test_idempotent_skip_and_reencode_fallback_and_verify_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1. uploaded/ 已有主影片 -> 預設跳過
            f_skip = root / "20260401_100_abc_game"
            (f_skip / "uploaded").mkdir(parents=True)
            (f_skip / "uploaded" / "20260401_100_abc_game.mp4").write_bytes(b"main")
            (f_skip / "mp4_segments").mkdir()
            (f_skip / "mp4_segments" / "g_part01_PA01.mp4").write_bytes(b"seg")

            res = merge_highlights(local_dir=root, scan_subfolders=True, dry_run=True)
            self.assertEqual(res["skipped"], 1)
            self.assertEqual(res["pending"], 0)

            # 2. run_ffmpeg_concat -c copy 失敗後自動回退重編碼
            fake_copy_fail = MagicMock(returncode=1, stderr="Non-monotonous DTS")
            fake_reencode_ok = MagicMock(returncode=0, stderr="")
            with patch("src.highlights_merge.subprocess.run", side_effect=[fake_copy_fail, fake_reencode_ok]) as m_run:
                mode = run_ffmpeg_concat(root / "list.txt", root / "out.mp4", allow_reencode_fallback=True)
            self.assertEqual(mode, "reencode")
            self.assertEqual(m_run.call_count, 2)

            # 停用備援時應拋出 MergeError
            with patch("src.highlights_merge.subprocess.run", return_value=fake_copy_fail):
                with self.assertRaises(MergeError):
                    run_ffmpeg_concat(root / "list.txt", root / "out.mp4", allow_reencode_fallback=False)

            # 3. 時長誤差超標必須拋出 MergeVerificationError
            out_file = root / "merged.mp4"
            out_file.write_bytes(b"123456")
            seg_file = root / "seg1.mp4"
            seg_file.write_bytes(b"123")

            def _fake_probe(path: Path, ffprobe_bin: str = "ffprobe"):
                if path == out_file:
                    return {"size_bytes": 6, "has_video": True, "has_audio": True, "duration_sec": 10.0}
                return {"size_bytes": 3, "has_video": True, "has_audio": True, "duration_sec": 30.0}

            with patch("src.highlights_merge.probe_video_info", side_effect=_fake_probe):
                with self.assertRaises(MergeVerificationError):
                    verify_merged_output(out_file, [seg_file])

    @unittest.skipUnless(HAS_FFMPEG, "系統未安裝 ffmpeg / ffprobe")
    def test_real_ffmpeg_type_a_type_b_stage_local_and_max_folders(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "highlights"
            root.mkdir()
            stage_dir = Path(tmp) / "merge_stage"

            # 型態 A：mp4_segments/ 內含 3 支分段
            name_a = "20260403_8087_mDbhMXLXHvA_TestA"
            dir_a = root / name_a
            seg_dir_a = dir_a / "mp4_segments"
            seg_dir_a.mkdir(parents=True)
            (dir_a / "pa_clips_manifest.json").write_text(
                json.dumps({"clips": [{"pa_id": "PA_01"}]}), encoding="utf-8"
            )
            seg_names_a = [
                f"{name_a}_part01_PA01.mp4",
                f"{name_a}_part02_PA02a.mp4",
                f"{name_a}_part03_PA02b.mp4",
            ]
            for i, sname in enumerate(seg_names_a):
                _generate_mini_mp4(seg_dir_a / sname, duration_sec=0.6, freq=440 + i * 110)

            # 型態 B：根目錄散落 3 支碎段 + concat_list.txt + segments_manifest.json
            name_b = "20260405_8096_BH_M_mE5vsA_TestB"
            dir_b = root / name_b
            dir_b.mkdir(parents=True)
            (dir_b / "pa_clips_manifest.json").write_text(
                json.dumps({"clips": [{"pa_id": "PA_01"}]}), encoding="utf-8"
            )
            (dir_b / "pa_audit_report.json").write_text("{}", encoding="utf-8")
            seg_names_b = [
                f"{name_b}_part01_PA01a.mp4",
                f"{name_b}_part02_PA01b.mp4",
                f"{name_b}_part03_PA02-PA03.mp4",
            ]
            for i, sname in enumerate(seg_names_b):
                _generate_mini_mp4(dir_b / sname, duration_sec=0.6, freq=330 + i * 110)
            (dir_b / "concat_list.txt").write_text(
                "\n".join(f"file '/tmp/baseball_pa_G071/mp4_segments/{n}'" for n in seg_names_b),
                encoding="utf-8",
            )
            (dir_b / "segments_manifest.json").write_text(
                json.dumps(
                    {
                        "total_segments": 3,
                        "segments": [
                            {"part": i + 1, "filename": n} for i, n in enumerate(seg_names_b)
                        ],
                    }
                ),
                encoding="utf-8",
            )

            # 1. --max-folders 1 僅先合併型態 A
            res1 = merge_highlights(
                local_dir=root,
                scan_subfolders=True,
                stage_local_dir=stage_dir,
                max_folders=1,
            )
            self.assertEqual(res1["merged"], 1)
            self.assertEqual(res1["failed"], 0)
            out_a = dir_a / f"{name_a}.mp4"
            self.assertTrue(out_a.is_file())
            info_a = probe_video_info(out_a)
            self.assertTrue(info_a["has_video"] and info_a["has_audio"])
            self.assertAlmostEqual(info_a["duration_sec"], 1.8, delta=0.5)
            # 型態 A 分段永久保留
            for sname in seg_names_a:
                self.assertTrue((seg_dir_a / sname).is_file())
            # 暫存目錄必須已清空
            self.assertEqual(list(stage_dir.iterdir()), [])

            # 2. 再次執行應自動跳過已完成的型態 A，並合併型態 B + 自動收攏
            res2 = merge_highlights(
                local_dir=root,
                scan_subfolders=True,
                stage_local_dir=stage_dir,
            )
            self.assertEqual(res2["skipped"], 1)
            self.assertEqual(res2["merged"], 1)
            self.assertEqual(res2["failed"], 0)
            out_b = dir_b / f"{name_b}.mp4"
            self.assertTrue(out_b.is_file())
            # 型態 B 碎段與 concat_list / segments_manifest 已移入 mp4_segments/
            seg_dir_b = dir_b / "mp4_segments"
            for sname in seg_names_b:
                self.assertFalse((dir_b / sname).exists())
                self.assertTrue((seg_dir_b / sname).is_file())
            self.assertTrue((seg_dir_b / "concat_list.txt").is_file())
            self.assertTrue((seg_dir_b / "segments_manifest.json").is_file())
            # 伴隨檔留在根目錄
            self.assertTrue((dir_b / "pa_clips_manifest.json").is_file())
            self.assertTrue((dir_b / "pa_audit_report.json").is_file())
            self.assertEqual(list(stage_dir.iterdir()), [])

    @unittest.skipUnless(HAS_FFMPEG, "系統未安裝 ffmpeg / ffprobe")
    def test_drive_api_mode_type_b_merge_and_zero_traffic_consolidate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            seg1 = _generate_mini_mp4(tmp_dir / "s1.mp4", duration_sec=0.5, freq=440)
            seg2 = _generate_mini_mp4(tmp_dir / "s2.mp4", duration_sec=0.5, freq=550)
            folder_name = "20260405_8096_BH_M_mE5vsA_DriveB"
            seg1_name = f"{folder_name}_part01_PA01a.mp4"
            seg2_name = f"{folder_name}_part02_PA01b.mp4"
            manifest_bytes = json.dumps(
                {
                    "total_segments": 2,
                    "segments": [
                        {"part": 1, "filename": seg1_name},
                        {"part": 2, "filename": seg2_name},
                    ],
                }
            ).encode("utf-8")
            tree = {
                "root_hl": [{"id": "folder_b", "name": folder_name, "mimeType": FOLDER_MIME}],
                "folder_b": [
                    {"id": "f_seg1", "name": seg1_name, "mimeType": "video/mp4", "size": str(seg1.stat().st_size)},
                    {"id": "f_seg2", "name": seg2_name, "mimeType": "video/mp4", "size": str(seg2.stat().st_size)},
                    {"id": "f_sm", "name": "segments_manifest.json", "mimeType": "application/json", "size": str(len(manifest_bytes))},
                    {"id": "f_gdoc", "name": "concat_list.txt", "mimeType": GOOGLE_DOC_MIME, "size": "10"},
                ],
            }
            contents = {
                "f_seg1": seg1.read_bytes(),
                "f_seg2": seg2.read_bytes(),
                "f_sm": manifest_bytes,
            }
            drive = _FakeDriveService(tree, contents)

            def _fake_dl(drv, fid: str, dest: Path) -> Path:
                dest.write_bytes(drv.files().contents[fid])
                return dest

            with (
                patch("src.highlights_sync.download_drive_file", side_effect=_fake_dl),
                patch("src.highlights_merge.MediaFileUpload", side_effect=lambda *a, **k: object()),
            ):
                res = merge_highlights(
                    folder_id="root_hl",
                    subfolder=folder_name,
                    drive_service=drive,
                )

            self.assertEqual(res["merged"], 1)
            self.assertEqual(res["failed"], 0)
            self.assertEqual(len(drive.files().uploaded_files), 1)
            self.assertEqual(drive.files().uploaded_files[0]["body"]["name"], f"{folder_name}.mp4")
            self.assertEqual(len(drive.files().created_folders), 1)
            self.assertEqual(drive.files().created_folders[0]["name"], "mp4_segments")
            # 2 支碎段 + segments_manifest.json 共 3 檔應被零流量搬移至 mp4_segments/
            moved_ids = {m["fileId"] for m in drive.files().moved_files}
            self.assertEqual(moved_ids, {"f_seg1", "f_seg2", "f_sm"})

    def test_drive_stability_gate_blocks_recent_without_both_manifests(self) -> None:
        from datetime import datetime, timedelta, timezone

        from src.highlights_merge import check_drive_stability

        now_dt = datetime(2026, 12, 23, 0, 0, 0, tzinfo=timezone.utc)
        now_ts = now_dt.timestamp()
        recent_iso = (now_dt - timedelta(seconds=30)).isoformat().replace("+00:00", "Z")
        old_iso = (now_dt - timedelta(seconds=600)).isoformat().replace("+00:00", "Z")

        # 1. check_drive_stability 單測：近期修改阻擋、穩定後放行
        with self.assertRaises(MergeIntegrityError):
            check_drive_stability(
                [{"name": "seg1.mp4", "modifiedTime": recent_iso}],
                min_stable_sec=180.0,
                now=now_ts,
            )
        check_drive_stability(
            [{"name": "seg1.mp4", "modifiedTime": old_iso}],
            min_stable_sec=180.0,
            now=now_ts,
        )

        # 2. 無雙 manifest 且剛修改時，Drive dry-run 應被攔截（failed=1）
        folder_name = "20261223_9999_ABC12345678_RaceCheck"
        seg1_name = f"{folder_name}_part01_PA01.mp4"
        now_recent_iso = (datetime.now(timezone.utc) - timedelta(seconds=15)).isoformat().replace("+00:00", "Z")
        tree_recent = {
            "root_hl": [{"id": "folder_r", "name": folder_name, "mimeType": FOLDER_MIME}],
            "folder_r": [
                {"id": "seg_r1", "name": seg1_name, "mimeType": "video/mp4", "size": "1024", "modifiedTime": now_recent_iso},
            ],
        }
        res_blocked = merge_highlights(
            folder_id="root_hl",
            subfolder=folder_name,
            drive_service=_FakeDriveService(tree_recent, {}),
            min_stable_sec=180.0,
            dry_run=True,
        )
        self.assertEqual(res_blocked["failed"], 1)
        self.assertIn("尚未穩定", res_blocked["results"][0]["error"])

        # 3. 雙 manifest 齊全時，即使修改時間很新也不應空等
        pa_bytes = json.dumps({"clips": [{"pa": 1}]}).encode("utf-8")
        sm_bytes = json.dumps({"total_segments": 1, "segments": [{"part": 1, "filename": seg1_name}]}).encode("utf-8")
        tree_ready = {
            "root_hl": [{"id": "folder_r", "name": folder_name, "mimeType": FOLDER_MIME}],
            "folder_r": [
                {"id": "seg_r1", "name": seg1_name, "mimeType": "video/mp4", "size": "1024", "modifiedTime": now_recent_iso},
                {"id": "pa_r", "name": "pa_clips_manifest.json", "mimeType": "application/json", "size": str(len(pa_bytes)), "modifiedTime": now_recent_iso},
                {"id": "sm_r", "name": "segments_manifest.json", "mimeType": "application/json", "size": str(len(sm_bytes)), "modifiedTime": now_recent_iso},
            ],
        }
        contents_ready = {"pa_r": pa_bytes, "sm_r": sm_bytes}

        def _fake_dl(drv, fid: str, dest: Path) -> Path:
            dest.write_bytes(drv.files().contents[fid])
            return dest

        with patch("src.highlights_sync.download_drive_file", side_effect=_fake_dl):
            res_ready = merge_highlights(
                folder_id="root_hl",
                subfolder=folder_name,
                drive_service=_FakeDriveService(tree_ready, contents_ready),
                min_stable_sec=180.0,
                dry_run=True,
            )
        self.assertEqual(res_ready["failed"], 0)
        self.assertEqual(res_ready["pending"], 1)

        # 4. 無 manifest 但已超過穩定時間 → 放行 dry-run
        old_enough_iso = (datetime.now(timezone.utc) - timedelta(seconds=600)).isoformat().replace("+00:00", "Z")
        tree_old = {
            "root_hl": [{"id": "folder_r", "name": folder_name, "mimeType": FOLDER_MIME}],
            "folder_r": [
                {"id": "seg_r1", "name": seg1_name, "mimeType": "video/mp4", "size": "1024", "modifiedTime": old_enough_iso},
            ],
        }
        res_old = merge_highlights(
            folder_id="root_hl",
            subfolder=folder_name,
            drive_service=_FakeDriveService(tree_old, {}),
            min_stable_sec=180.0,
            dry_run=True,
        )
        self.assertEqual(res_old["failed"], 0)
        self.assertEqual(res_old["pending"], 1)


if __name__ == "__main__":
    unittest.main()
