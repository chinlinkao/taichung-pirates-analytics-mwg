"""Colab GPU 雲端加速與雙環境相容性離線單元測試（tests/test_colab_gpu_runner.py）。"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src import clips_asr, clips_pipeline, clips_scorebug, clips_vlm_fallback


class TestColabGpuRunner(unittest.TestCase):
    def test_resolve_whisper_config_cpu_and_gpu_and_env(self) -> None:
        """驗證 _resolve_whisper_config 在 CPU、CUDA GPU 與環境變數覆寫下的正確行為。"""
        with mock.patch.dict(os.environ, {}, clear=True):
            with mock.patch.object(clips_asr, "_has_cuda_gpu", return_value=False):
                self.assertEqual(clips_asr._resolve_whisper_config(), ("base", "cpu", "int8"))
                self.assertEqual(clips_asr._resolve_whisper_config("small"), ("small", "cpu", "int8"))

            with mock.patch.object(clips_asr, "_has_cuda_gpu", return_value=True):
                self.assertEqual(clips_asr._resolve_whisper_config(), ("large-v3-turbo", "cuda", "float16"))
                self.assertEqual(clips_asr._resolve_whisper_config("auto"), ("large-v3-turbo", "cuda", "float16"))

        with mock.patch.dict(
            os.environ,
            {
                "WHISPER_MODEL": "medium",
                "WHISPER_DEVICE": "cuda",
                "WHISPER_COMPUTE_TYPE": "int8_float16",
            },
            clear=True,
        ):
            with mock.patch.object(clips_asr, "_has_cuda_gpu", return_value=False):
                self.assertEqual(clips_asr._resolve_whisper_config(), ("medium", "cuda", "int8_float16"))

    def test_get_whisper_model_cuda_fallback_to_cpu(self) -> None:
        """模擬 CUDA 載入 WhisperModel 拋錯時，應自動優雅降級回 CPU int8。"""
        calls: list[dict[str, object]] = []

        class FakeWhisperModel:
            def __init__(self, model_size: str, **kwargs: object) -> None:
                calls.append({"model_size": model_size, **kwargs})
                if kwargs.get("device") == "cuda":
                    raise RuntimeError("CUDA driver version is insufficient")

        fake_fw = types.SimpleNamespace(WhisperModel=FakeWhisperModel)
        with mock.patch.dict(sys.modules, {"faster_whisper": fake_fw}):
            with mock.patch.object(clips_asr, "_resolve_whisper_config", return_value=("large-v3-turbo", "cuda", "float16")):
                inst = clips_asr._get_whisper_model()

        self.assertIsInstance(inst, FakeWhisperModel)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["device"], "cuda")
        self.assertEqual(calls[0]["compute_type"], "float16")
        self.assertEqual(calls[1]["device"], "cpu")
        self.assertEqual(calls[1]["compute_type"], "int8")

    def test_has_onnx_cuda_respects_force_cpu_and_providers(self) -> None:
        """驗證 _has_onnx_cuda 正確檢查 CUDAExecutionProvider 與 SCOREBUG_FORCE_CPU=1。"""
        fake_ort_gpu = types.SimpleNamespace(
            get_available_providers=lambda: ["CUDAExecutionProvider", "CPUExecutionProvider"]
        )
        fake_ort_cpu = types.SimpleNamespace(
            get_available_providers=lambda: ["CPUExecutionProvider"]
        )
        with mock.patch.dict(sys.modules, {"onnxruntime": fake_ort_gpu}):
            with mock.patch.dict(os.environ, {}, clear=True):
                self.assertTrue(clips_scorebug._has_onnx_cuda())
            with mock.patch.dict(os.environ, {"SCOREBUG_FORCE_CPU": "1"}, clear=True):
                self.assertFalse(clips_scorebug._has_onnx_cuda())

        with mock.patch.dict(sys.modules, {"onnxruntime": fake_ort_cpu}):
            with mock.patch.dict(os.environ, {}, clear=True):
                self.assertFalse(clips_scorebug._has_onnx_cuda())

    def test_rapidocr_cuda_init_and_runtime_fallback(self) -> None:
        """驗證 RapidOCR CUDA 初始化失敗與單幀推理拋錯時，均能優雅降級回 CPU。"""
        init_calls: list[dict[str, object]] = []

        class FakeRapidOCRRuntimeFail:
            def __init__(self, **kwargs: object) -> None:
                init_calls.append(dict(kwargs))
                self.use_cuda = bool(kwargs.get("det_use_cuda"))

            def __call__(self, img: np.ndarray):
                if self.use_cuda:
                    raise RuntimeError("cuDNN error during inference")
                return ([[[[0, 0], [10, 0], [10, 10], [0, 10]], "TOP 3", 0.98]], None)

        fake_mod = types.SimpleNamespace(RapidOCR=FakeRapidOCRRuntimeFail)
        with mock.patch.dict(sys.modules, {"rapidocr_onnxruntime": fake_mod}):
            with mock.patch.object(clips_scorebug, "_has_onnx_cuda", return_value=True):
                ocr = clips_scorebug.ScorebugOCR(backend="rapidocr")
                self.assertTrue(ocr.using_cuda)
                dummy_img = np.zeros((20, 40, 3), dtype=np.uint8)
                lines = asyncio.run(ocr.recognize_lines(dummy_img))

        self.assertEqual(lines, ["TOP 3"])
        self.assertFalse(ocr.using_cuda)
        self.assertEqual(len(init_calls), 2)
        self.assertTrue(init_calls[0].get("det_use_cuda"))
        self.assertEqual(init_calls[1], {})

        # 測試初始化階段 CUDA 失敗直接降級 CPU
        init_calls_2: list[dict[str, object]] = []

        class FakeRapidOCRInitFail:
            def __init__(self, **kwargs: object) -> None:
                init_calls_2.append(dict(kwargs))
                if kwargs.get("det_use_cuda"):
                    raise RuntimeError("CUDA provider load error")

            def __call__(self, img: np.ndarray):
                return ([[[[0, 0], [10, 0], [10, 10], [0, 10]], "1 Out", 0.95]], None)

        fake_mod_2 = types.SimpleNamespace(RapidOCR=FakeRapidOCRInitFail)
        with mock.patch.dict(sys.modules, {"rapidocr_onnxruntime": fake_mod_2}):
            with mock.patch.object(clips_scorebug, "_has_onnx_cuda", return_value=True):
                ocr2 = clips_scorebug.ScorebugOCR(backend="rapidocr")
                self.assertFalse(ocr2.using_cuda)
                lines2 = asyncio.run(ocr2.recognize_lines(np.zeros((10, 10, 3), dtype=np.uint8)))
        self.assertEqual(lines2, ["1 Out"])

    def test_video_cache_priority_skips_yt_dlp_and_preserves_cache_files(self) -> None:
        """命中 CLIPS_VIDEO_CACHE_DIR (>1MB) 時應跳過 yt-dlp；未命中且有 cookies 時附加 --cookies。"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cache_dir = root / "drive_videos"
            cache_dir.mkdir(parents=True, exist_ok=True)
            tmp_dir = root / "tmp"
            tmp_dir.mkdir(parents=True, exist_ok=True)

            # 1) 小於 1MB 的損壞檔不應命中快取
            tiny_mp4 = cache_dir / "VID_TINY.mp4"
            tiny_mp4.write_bytes(b"0" * 1024)
            with mock.patch.dict(os.environ, {"CLIPS_VIDEO_CACHE_DIR": str(cache_dir)}, clear=True):
                self.assertIsNone(clips_scorebug.find_cached_video("VID_TINY"))

            # 2) > 1MB 的 .mkv / .mp4 應命中且完全不呼叫 subprocess.run (yt-dlp)
            big_mkv = cache_dir / "VID_HIT.mkv"
            big_mkv.write_bytes(b"x" * (1_048_576 + 100))
            with mock.patch.dict(os.environ, {"CLIPS_VIDEO_CACHE_DIR": str(cache_dir)}, clear=True):
                with mock.patch("subprocess.run") as run_mock:
                    vid_path = clips_scorebug.download_temp_video("VID_HIT", tmp_dir / "VID_HIT.mp4")
                    aud_path = clips_asr.download_temp_audio("VID_HIT", tmp_dir / "VID_HIT.audio")
                    vlm_path = clips_vlm_fallback._download_blind_section("VID_HIT", 0, 120, tmp_dir=tmp_dir)
                    run_mock.assert_not_called()
            self.assertEqual(vid_path, big_mkv)
            self.assertEqual(aud_path, big_mkv)
            self.assertEqual(vlm_path, big_mkv)
            self.assertTrue(big_mkv.exists())

            # 3) 未命中快取且 YT_COOKIES_PATH 存在時，yt-dlp 必須帶入 --cookies
            cookies_txt = root / "cookies.txt"
            cookies_txt.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
            with mock.patch.dict(
                os.environ,
                {"CLIPS_VIDEO_CACHE_DIR": str(cache_dir), "YT_COOKIES_PATH": str(cookies_txt)},
                clear=True,
            ):
                recorded_cmds: list[list[str]] = []

                def fake_run(cmd: list[str], **kwargs: object):
                    recorded_cmds.append(list(cmd))
                    if "VID_MISS_AUD" in cmd[-1]:
                        (tmp_dir / "VID_MISS_AUD.m4a").write_bytes(b"audio")
                    return mock.MagicMock(returncode=0)

                with mock.patch("subprocess.run", side_effect=fake_run):
                    clips_scorebug.download_temp_video("VID_MISS", tmp_dir / "VID_MISS.mp4")
                    clips_asr.download_temp_audio("VID_MISS_AUD", tmp_dir / "VID_MISS_AUD.audio")

            self.assertEqual(len(recorded_cmds), 2)
            for cmd in recorded_cmds:
                self.assertIn("--cookies", cmd)
                idx = cmd.index("--cookies")
                self.assertEqual(cmd[idx + 1], str(cookies_txt))

            # 4) 空白 cookies.txt (0 bytes) 必須自動忽略，不可附加 --cookies
            empty_cookies = root / "empty_cookies.txt"
            empty_cookies.write_text("", encoding="utf-8")
            with mock.patch.dict(os.environ, {"YT_COOKIES_PATH": str(empty_cookies)}, clear=True):
                self.assertEqual(clips_scorebug._get_yt_cookies_args(), [])

    def test_ensure_scorebug_scans_does_not_delete_cached_video(self) -> None:
        """ensure_scorebug_scans 使用預載快取掃描後，不可刪除該快取檔案。"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cache_dir = root / "drive_videos"
            cache_dir.mkdir(parents=True, exist_ok=True)
            cached_mp4 = cache_dir / "VID_KEEP.mp4"
            cached_mp4.write_bytes(b"v" * (1_048_576 + 50))

            timeline_dir = root / "timelines"
            tmp_dir = root / "tmp"
            games = [
                {
                    "match_date_iso": "2026-10-10",
                    "away_team": "A隊",
                    "home_team": "B隊",
                    "youtube_videos": [{"video_id": "VID_KEEP"}],
                }
            ]
            fake_scan = {"video_id": "VID_KEEP", "duration_sec": 60, "samples": []}

            with mock.patch.dict(os.environ, {"CLIPS_VIDEO_CACHE_DIR": str(cache_dir)}, clear=True):
                with mock.patch.object(clips_scorebug, "ScorebugOCR", return_value=mock.MagicMock()):
                    with mock.patch.object(
                        clips_scorebug,
                        "scan_video_scorebug",
                        new=mock.AsyncMock(return_value=fake_scan),
                    ) as scan_mock:
                        res = asyncio.run(
                            clips_scorebug.ensure_scorebug_scans(
                                games, timeline_dir=timeline_dir, tmp_dir=tmp_dir
                            )
                        )
            self.assertIn("VID_KEEP", res)
            self.assertEqual(scan_mock.call_args.args[0], cached_mp4)
            self.assertTrue(cached_mp4.exists())

    def test_tmp_media_dir_respects_env_var_dynamically(self) -> None:
        """驗證執行期設定 CLIPS_TMP_MEDIA_DIR 時，三軌與管線函式皆動態改用該暫存目錄。"""
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(clips_scorebug.get_tmp_media_dir(), Path("data/tmp_clips_media"))

        with mock.patch.dict(os.environ, {"CLIPS_TMP_MEDIA_DIR": "   "}, clear=True):
            self.assertEqual(clips_scorebug.get_tmp_media_dir(), Path("data/tmp_clips_media"))

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            custom_tmp = root / "colab_local_tmp"
            timeline_dir = root / "timelines"
            cache_dir = root / "drive_videos"
            cache_dir.mkdir(parents=True, exist_ok=True)
            cached_mp4 = cache_dir / "VID_TMP_ENV.mp4"
            cached_mp4.write_bytes(b"v" * (1_048_576 + 50))

            games = [
                {
                    "match_date_iso": "2026-10-10",
                    "away_team": "A隊",
                    "home_team": "B隊",
                    "youtube_videos": [{"video_id": "VID_TMP_ENV"}],
                }
            ]
            fake_scan = {"video_id": "VID_TMP_ENV", "duration_sec": 60, "samples": []}

            with mock.patch.dict(
                os.environ,
                {"CLIPS_TMP_MEDIA_DIR": str(custom_tmp), "CLIPS_VIDEO_CACHE_DIR": str(cache_dir)},
                clear=True,
            ):
                self.assertEqual(clips_scorebug.get_tmp_media_dir(), custom_tmp)
                with mock.patch.object(clips_scorebug, "ScorebugOCR", return_value=mock.MagicMock()):
                    with mock.patch.object(
                        clips_scorebug,
                        "scan_video_scorebug",
                        new=mock.AsyncMock(return_value=fake_scan),
                    ) as scan_mock:
                        asyncio.run(
                            clips_scorebug.ensure_scorebug_scans(games, timeline_dir=timeline_dir)
                        )
                self.assertTrue(custom_tmp.exists())
                self.assertEqual(scan_mock.call_args.kwargs.get("tmp_dir"), custom_tmp)

                # 不傳 tmp_dir 呼叫 VLM 下載備援時，亦應落在 custom_tmp
                seen_cmds: list[list[str]] = []

                def fake_vlm_dl(cmd: list[str], **kwargs: object):
                    seen_cmds.append(list(cmd))
                    out_file = Path(cmd[cmd.index("-o") + 1])
                    out_file.parent.mkdir(parents=True, exist_ok=True)
                    out_file.write_bytes(b"v" * 200_000)
                    return mock.MagicMock(returncode=0)

                with mock.patch("subprocess.run", side_effect=fake_vlm_dl):
                    sec_path = clips_vlm_fallback._download_blind_section("VID_NO_CACHE", 0, 90)
                self.assertEqual(sec_path.parent, custom_tmp)
                self.assertTrue(seen_cmds)

    def test_colab_notebook_structure_and_valid_json(self) -> None:
        """驗證 notebooks/colab_pipeline_runner.ipynb 為合法 nbformat v4 JSON 並包含 6 個核心區塊。"""
        nb_path = Path(__file__).resolve().parent.parent / "notebooks" / "colab_pipeline_runner.ipynb"
        self.assertTrue(nb_path.exists())
        nb = json.loads(nb_path.read_text(encoding="utf-8"))
        self.assertEqual(nb.get("nbformat"), 4)
        cells = nb.get("cells", [])
        code_cells = [c for c in cells if c.get("cell_type") == "code"]
        self.assertGreaterEqual(len(code_cells), 6)

        joined_code = "\n".join("".join(c.get("source", [])) for c in code_cells)
        for required_token in (
            "nvidia-smi",
            "/content/drive",
            "os.symlink",
            "existing_data.is_symlink()",
            "onnxruntime-gpu",
            "userdata.get(\"GEMINI_API_KEY\")",
            "large-v3-turbo",
            "CLIPS_VIDEO_CACHE_DIR",
            "CLIPS_AUDIO_CACHE_DIR",
            "WHISPER_USE_BATCHED",
            "voice_first",
            "CLIPS_TMP_MEDIA_DIR",
            "/content/tmp_clips_media",
            "2024-01-01",
            "TWO_STAGE_FULL_REALIGN",
            "low_medium",
            "speech_pa",
            "upgrade_v3",
            "src/clips_pipeline.py",
            "src/export_clips_json.py",
            "FORCE_SCOREBUG",
            "--force-scorebug",
            "UPGRADE_ASR_MODEL",
            "--upgrade-asr-model",
            "FORCE_REALIGN",
            "--force-realign",
            "run_streaming",
            'errors="replace"',
            "114,115,118,119,122,123,131,138,139,154,155,156,157",
            "AUTO_SHUTDOWN_GPU",
            "SHUTDOWN_ON_ERROR",
            "finally:",
            "runtime.unassign()",
        ):
            self.assertIn(required_token, joined_code)

    def test_audio_cache_priority_and_batched_runner_fallback(self) -> None:
        """驗證純音軌快取優先於影片且不誤被 Scorebug 當影片讀取，並測試 BatchedInferencePipeline 降級。"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            aud_dir = root / "drive_audios"
            vid_dir = root / "drive_videos"
            aud_dir.mkdir(parents=True, exist_ok=True)
            vid_dir.mkdir(parents=True, exist_ok=True)
            tmp_dir = root / "tmp"
            tmp_dir.mkdir(parents=True, exist_ok=True)

            m4a_file = aud_dir / "VID_AUD_ONLY.m4a"
            m4a_file.write_bytes(b"a" * (120 * 1024))
            mp4_file = vid_dir / "VID_AUD_ONLY.mp4"
            mp4_file.write_bytes(b"v" * (1_048_576 + 100))

            with mock.patch.dict(
                os.environ,
                {"CLIPS_AUDIO_CACHE_DIR": str(aud_dir), "CLIPS_VIDEO_CACHE_DIR": str(vid_dir)},
                clear=True,
            ):
                with mock.patch("subprocess.run") as run_mock:
                    got_aud = clips_asr.download_temp_audio("VID_AUD_ONLY", tmp_dir / "VID_AUD_ONLY.audio")
                    run_mock.assert_not_called()
                self.assertEqual(got_aud, m4a_file)
                # Scorebug 不可誤把純音軌目錄的 .m4a 當成影片讀取
                self.assertIsNone(clips_scorebug.find_cached_video("VID_BOTH_MISS", cache_dir=aud_dir))
                (aud_dir / "VID_M4A_ONLY.m4a").write_bytes(b"x" * (2 * 1024 * 1024))
                self.assertIsNone(clips_scorebug.find_cached_video("VID_M4A_ONLY", cache_dir=aud_dir))

        # BatchedInferencePipeline：CUDA 啟用、CPU 或不支援時安全退回原 model
        class FakeBaseModel:
            def __init__(self, is_cuda: bool) -> None:
                self._is_cuda = is_cuda

        class FakeBatchedPipeline:
            def __init__(self, model: object) -> None:
                self.model = model

        fake_fw = types.SimpleNamespace(BatchedInferencePipeline=FakeBatchedPipeline)
        with mock.patch.dict(sys.modules, {"faster_whisper": fake_fw}):
            # 預設（未設定 WHISPER_USE_BATCHED）應關閉 BatchedInferencePipeline
            with mock.patch.dict(os.environ, {}, clear=True):
                cuda_default = FakeBaseModel(is_cuda=True)
                runner_def, extra_def = clips_asr._get_transcribe_runner(cuda_default)
                self.assertIs(runner_def, cuda_default)
                self.assertEqual(extra_def, {})

            with mock.patch.dict(os.environ, {"WHISPER_USE_BATCHED": "1", "WHISPER_BATCH_SIZE": "12"}, clear=True):
                cuda_m = FakeBaseModel(is_cuda=True)
                runner, extra = clips_asr._get_transcribe_runner(cuda_m)
                self.assertIsInstance(runner, FakeBatchedPipeline)
                self.assertEqual(extra, {"batch_size": 12})

                cpu_m = FakeBaseModel(is_cuda=False)
                runner_cpu, extra_cpu = clips_asr._get_transcribe_runner(cpu_m)
                self.assertIs(runner_cpu, cpu_m)
                self.assertEqual(extra_cpu, {})

            with mock.patch.dict(os.environ, {"WHISPER_USE_BATCHED": "0"}, clear=True):
                cuda_m2 = FakeBaseModel(is_cuda=True)
                runner_off, extra_off = clips_asr._get_transcribe_runner(cuda_m2)
                self.assertIs(runner_off, cuda_m2)
                self.assertEqual(extra_off, {})

    def test_ensure_scorebug_scans_force_rescan(self) -> None:
        """驗證 ensure_scorebug_scans(force_rescan=True) 忽略既有快取重掃並覆寫；align_only=True 仍唯讀。"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cache_dir = root / "drive_videos"
            cache_dir.mkdir(parents=True, exist_ok=True)
            cached_mp4 = cache_dir / "VID_RESCAN.mp4"
            cached_mp4.write_bytes(b"v" * (1_048_576 + 50))

            timeline_dir = root / "timelines"
            timeline_dir.mkdir(parents=True, exist_ok=True)
            old_scan = {"video_id": "VID_RESCAN", "duration_sec": 60, "samples": [{"t": 0, "detected": False}]}
            (timeline_dir / "VID_RESCAN.json").write_text(
                json.dumps({"raw_scan": old_scan}), encoding="utf-8"
            )

            games = [
                {
                    "match_date_iso": "2026-10-10",
                    "away_team": "A隊",
                    "home_team": "B隊",
                    "youtube_videos": [{"video_id": "VID_RESCAN"}],
                }
            ]
            new_scan = {"video_id": "VID_RESCAN", "duration_sec": 60, "samples": [{"t": 5, "detected": True}]}

            with mock.patch.dict(os.environ, {"CLIPS_VIDEO_CACHE_DIR": str(cache_dir)}, clear=True):
                with mock.patch.object(clips_scorebug, "ScorebugOCR", return_value=mock.MagicMock()):
                    with mock.patch.object(
                        clips_scorebug,
                        "scan_video_scorebug",
                        new=mock.AsyncMock(return_value=new_scan),
                    ) as scan_mock:
                        # align_only=True 即使 force_rescan=True 也不應重掃
                        res_ro = asyncio.run(
                            clips_scorebug.ensure_scorebug_scans(
                                games, timeline_dir=timeline_dir, tmp_dir=root / "tmp", align_only=True, force_rescan=True
                            )
                        )
                        scan_mock.assert_not_called()
                        self.assertEqual(res_ro["VID_RESCAN"]["samples"], old_scan["samples"])

                        # force_rescan=True 且 align_only=False 應強制重掃並覆寫快取
                        res_new = asyncio.run(
                            clips_scorebug.ensure_scorebug_scans(
                                games, timeline_dir=timeline_dir, tmp_dir=root / "tmp", align_only=False, force_rescan=True
                            )
                        )
                        scan_mock.assert_called_once()
                        self.assertEqual(res_new["VID_RESCAN"]["samples"], new_scan["samples"])
                        saved = json.loads((timeline_dir / "VID_RESCAN.json").read_text(encoding="utf-8"))
                        self.assertEqual(saved["raw_scan"]["samples"], new_scan["samples"])

            # 降級保護：既有健康快取 (>=50 偵測幀) 在強制重掃偵測驟降時不應被覆寫
            healthy_scan = {
                "video_id": "VID_RESCAN",
                "duration_sec": 600,
                "samples": [{"t": i * 5, "detected": True} for i in range(60)],
            }
            degraded_scan = {
                "video_id": "VID_RESCAN",
                "duration_sec": 600,
                "samples": [{"t": i * 5, "detected": (i < 2)} for i in range(60)],
            }
            (timeline_dir / "VID_RESCAN.json").write_text(
                json.dumps({"raw_scan": healthy_scan}), encoding="utf-8"
            )
            with mock.patch.dict(os.environ, {"CLIPS_VIDEO_CACHE_DIR": str(cache_dir)}, clear=True):
                with mock.patch.object(clips_scorebug, "ScorebugOCR", return_value=mock.MagicMock()):
                    with mock.patch.object(
                        clips_scorebug,
                        "scan_video_scorebug",
                        new=mock.AsyncMock(return_value=degraded_scan),
                    ):
                        res_guard = asyncio.run(
                            clips_scorebug.ensure_scorebug_scans(
                                games, timeline_dir=timeline_dir, tmp_dir=root / "tmp", align_only=False, force_rescan=True
                            )
                        )
                        self.assertEqual(len([s for s in res_guard["VID_RESCAN"]["samples"] if s["detected"]]), 60)
                        saved_guard = json.loads((timeline_dir / "VID_RESCAN.json").read_text(encoding="utf-8"))
                        self.assertEqual(len([s for s in saved_guard["raw_scan"]["samples"] if s["detected"]]), 60)

    def test_run_clips_pipeline_force_realign_disables_preserve_higher_confidence(self) -> None:
        """驗證 force_asr=False 但 force_realign=True 時，store_player_clips_to_db 應關閉舊高信心保留。"""
        fake_game = {
            "match_id": 114,
            "match_date_iso": "2025-05-01",
            "away_team": "A",
            "home_team": "B",
            "youtube_videos": [{"video_id": "VID_114"}],
            "players": {},
            "half_innings": [],
        }
        fake_conn = mock.MagicMock()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with (
                mock.patch.object(clips_pipeline, "init_db"),
                mock.patch.object(clips_pipeline, "ensure_overrides_template"),
                mock.patch.object(clips_pipeline, "fetch_and_parse_matches", return_value=[fake_game]),
                mock.patch.object(clips_pipeline, "ensure_scorebug_scans", new=mock.AsyncMock(return_value={})),
                mock.patch.object(clips_pipeline, "_load_or_prepare_zero_scorebug_transcripts", return_value={}),
                mock.patch.object(clips_pipeline, "get_db_connection", return_value=fake_conn),
                mock.patch.object(clips_pipeline, "align_game_all_players", return_value=[]),
                mock.patch.object(clips_pipeline, "apply_manual_overrides", return_value=0),
                mock.patch.object(clips_pipeline, "refine_clips_with_asr", return_value={"videos_transcribed": 0, "clips_upgraded": 0}),
                mock.patch.object(clips_pipeline, "refine_clips_with_vlm_fallback", return_value={"blind_windows": 0, "cache_hits": 0, "vlm_calls": 0, "clips_upgraded": 0}),
                mock.patch.object(clips_pipeline, "store_player_clips_to_db", return_value=0) as store_mock,
                mock.patch.object(clips_pipeline, "export_clips_json"),
            ):
                asyncio.run(
                    clips_pipeline.run_clips_pipeline(
                        since_date="2024-01-01",
                        match_ids=[114],
                        asr_mode="voice_first",
                        vlm_mode="off",
                        force_asr=False,
                        force_realign=True,
                        parse_only=True,
                        db_path=root / "test.db",
                        json_output=root / "out.json",
                    )
                )
        store_mock.assert_called_once()
        self.assertFalse(store_mock.call_args.kwargs.get("preserve_higher_confidence"))

    def test_upgrade_asr_model_resumes_skipping_already_upgraded_videos(self) -> None:
        """upgrade_asr_model=True 應僅重轉非目標模型 (small->large-v3-turbo)，並跳過已完成升級之影片。"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tr_dir = root / "transcripts"
            tr_dir.mkdir(parents=True, exist_ok=True)
            tmp_dir = root / "tmp"
            tmp_dir.mkdir(parents=True, exist_ok=True)

            (tr_dir / "VID_DONE.json").write_text(
                json.dumps(
                    {
                        "video_id": "VID_DONE",
                        "model": "large-v3-turbo",
                        "windows": [[0, 600]],
                        "segments": [{"start": 10.0, "end": 12.0, "text": "舊turbo保留"}],
                    }
                ),
                encoding="utf-8",
            )
            (tr_dir / "VID_SMALL.json").write_text(
                json.dumps(
                    {
                        "video_id": "VID_SMALL",
                        "model": "small",
                        "windows": [[0, 600]],
                        "segments": [{"start": 10.0, "end": 12.0, "text": "舊small應被替換"}],
                    }
                ),
                encoding="utf-8",
            )

            games = [
                {
                    "away_team": "A",
                    "home_team": "B",
                    "players": {},
                    "youtube_videos": [
                        {"video_id": "VID_DONE", "duration_sec": 600},
                        {"video_id": "VID_SMALL", "duration_sec": 600},
                    ],
                }
            ]
            raw_scans = {
                "VID_DONE": {"duration_sec": 600, "samples": [{"detected": True}]},
                "VID_SMALL": {"duration_sec": 600, "samples": [{"detected": True}]},
            }

            transcribed_vids: list[str] = []

            def fake_transcribe(model, audio_path, vid, windows, prompt, tdir):
                transcribed_vids.append(vid)
                return [{"start": 25.0, "end": 28.0, "text": f"upgraded_{vid}", "words": []}]

            with (
                mock.patch.object(clips_pipeline, "_resolve_whisper_config", return_value=("large-v3-turbo", "cuda", "float16")),
                mock.patch.object(clips_pipeline, "_get_whisper_model", return_value=mock.MagicMock()),
                mock.patch.object(clips_pipeline, "download_temp_audio", return_value=root / "dummy.m4a"),
                mock.patch.object(clips_pipeline, "_transcribe_audio_windows", side_effect=fake_transcribe),
            ):
                res = clips_pipeline._load_or_prepare_zero_scorebug_transcripts(
                    games=games,
                    raw_scans=raw_scans,
                    asr_mode="voice_first",
                    model_size=None,
                    align_only=False,
                    transcript_dir=tr_dir,
                    tmp_dir=tmp_dir,
                    force_asr=False,
                    upgrade_asr_model=True,
                )

            self.assertEqual(transcribed_vids, ["VID_SMALL"])
            self.assertEqual(res["VID_DONE"]["segments"][0]["text"], "舊turbo保留")
            self.assertEqual(res["VID_SMALL"]["model"], "large-v3-turbo")
            self.assertEqual(res["VID_SMALL"]["segments"][0]["text"], "upgraded_VID_SMALL")


if __name__ == "__main__":
    unittest.main()
