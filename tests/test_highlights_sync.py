"""Google Drive + YouTube 賽事精華同步模組離線 Mock 測試 (tests/test_highlights_sync.py)。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.setup_google_oauth import _upsert_env_file
from src.highlights_sync import (
    DRIVE_SCOPES,
    FOLDER_MIME,
    SCOPES,
    YOUTUBE_SCOPES,
    build_drive_and_youtube_services,
    list_drive_highlight_files,
    list_drive_manifest_files,
    list_local_highlight_files,
    list_local_manifest_files,
    sync_gemini_manifests,
    sync_highlights,
    writeback_highlight_to_sheet,
)
from tests.test_highlights_match import _seed_test_db


class _FakeExecute:
    def __init__(self, payload: dict):
        self._payload = payload

    def execute(self):
        return self._payload


class _FakeFilesResource:
    def __init__(self, tree: dict[str, list[dict]], contents: dict[str, bytes]):
        self.tree = tree
        self.contents = contents
        self.created_folders: list[dict] = []
        self.moved_files: list[dict] = []

    def list(self, q: str = "", **kwargs):
        # 簡化解析 "'<parent_id>' in parents"
        parent_id = q.split("'")[1]
        children = self.tree.get(parent_id, [])
        if "name = 'uploaded'" in q:
            children = [
                f for f in children if f.get("name") == "uploaded" and f.get("mimeType") == FOLDER_MIME
            ]
        return _FakeExecute({"files": list(children)})

    def create(self, body: dict, **kwargs):
        new_id = f"uploaded_{body['parents'][0]}"
        folder_rec = {"id": new_id, "name": body["name"], "mimeType": FOLDER_MIME}
        self.tree.setdefault(body["parents"][0], []).append(folder_rec)
        self.created_folders.append(folder_rec)
        return _FakeExecute({"id": new_id})

    def update(self, fileId: str, addParents: str, removeParents: str, **kwargs):
        self.moved_files.append(
            {"fileId": fileId, "addParents": addParents, "removeParents": removeParents}
        )
        return _FakeExecute({"id": fileId, "parents": [addParents]})

    def get_media(self, fileId: str, **kwargs):
        return {"fileId": fileId, "data": self.contents.get(fileId, b"fake-mp4-bytes")}


class _FakeDriveService:
    def __init__(self, tree: dict[str, list[dict]], contents: dict[str, bytes]):
        self._files = _FakeFilesResource(tree, contents)

    def files(self):
        return self._files


class _FakeUploadRequest:
    def __init__(self, result_or_exc):
        self._result_or_exc = result_or_exc

    def next_chunk(self):
        if isinstance(self._result_or_exc, Exception):
            raise self._result_or_exc
        return None, self._result_or_exc


class _FakeVideosResource:
    def __init__(self, responses: list[dict | Exception]):
        self._responses = list(responses)
        self.calls: list[dict] = []

    def insert(self, part: str, body: dict, media_body=None):
        self.calls.append({"part": part, "body": body, "media_body": media_body})
        item = self._responses.pop(0)
        return _FakeUploadRequest(item)


class _FakePlaylistItemsResource:
    def __init__(self):
        self.calls: list[dict] = []

    def insert(self, part: str, body: dict):
        self.calls.append({"part": part, "body": body})
        return _FakeExecute({"id": "pli_1"})


class _FakeYoutubeService:
    def __init__(self, responses: list[dict | Exception]):
        self._videos = _FakeVideosResource(responses)
        self._playlist_items = _FakePlaylistItemsResource()

    def videos(self):
        return self._videos

    def playlistItems(self):
        return self._playlist_items


class _FakeHttpError(Exception):
    def __init__(self, status: int, reason: str):
        super().__init__(f"HTTP {status}: {reason}")

        class _Resp:
            def __init__(self, s: int):
                self.status = s

        self.resp = _Resp(status)
        self.content = json.dumps({"error": {"errors": [{"reason": reason}]}}).encode("utf-8")


def _fake_download_drive_file(drive_service, file_id: str, dest_path: Path) -> Path:
    data = drive_service.files().contents.get(file_id, b"mp4")
    dest_path.write_bytes(data)
    return dest_path


class TestHighlightsSync(unittest.TestCase):
    def _build_mock_drive(self) -> _FakeDriveService:
        sub_name = "20261026_468_XegkC7ILcrs_臺中U12小聯盟_G16_台中小海盜黑_vs_台中仁美M"
        tree = {
            "root_hl": [
                {"id": "sub_157", "name": sub_name, "mimeType": FOLDER_MIME},
                {"id": "sub_uploaded", "name": "uploaded", "mimeType": FOLDER_MIME},
                {"id": "drv_direct", "name": "match160_精華.mp4", "mimeType": "video/mp4", "size": "1024"},
                {"id": "drv_ignore_txt", "name": "readme.txt", "mimeType": "text/plain", "size": "10"},
            ],
            "sub_157": [
                {
                    "id": "drv_157_mp4",
                    "name": f"{sub_name}.mp4",
                    "mimeType": "video/mp4",
                    "size": "91601758",
                },
                {"id": "sub_seg", "name": "mp4_segments", "mimeType": FOLDER_MIME},
                {"id": "drv_json", "name": "pa_audit_report.json", "mimeType": "application/json", "size": "200"},
                {"id": "drv_jpg", "name": "pa_review_grid.jpg", "mimeType": "image/jpeg", "size": "500"},
            ],
            "sub_seg": [
                {"id": "seg_1", "name": "pa_01.mp4", "mimeType": "video/mp4", "size": "5000"},
            ],
            "sub_uploaded": [
                {"id": "old_1", "name": "already_done.mp4", "mimeType": "video/mp4", "size": "1000"},
            ],
        }
        contents = {"drv_157_mp4": b"video-157", "drv_direct": b"video-160"}
        return _FakeDriveService(tree, contents)

    def test_drive_listing_skips_segments_uploaded_and_non_videos(self) -> None:
        drive = self._build_mock_drive()
        all_items = list_drive_highlight_files(drive, "root_hl")
        self.assertEqual([i["drive_file_id"] for i in all_items], ["drv_direct", "drv_157_mp4"])

        sub_items = list_drive_highlight_files(
            drive,
            "root_hl",
            subfolder_name="20261026_468_XegkC7ILcrs_臺中U12小聯盟_G16_台中小海盜黑_vs_台中仁美M",
        )
        self.assertEqual([i["drive_file_id"] for i in sub_items], ["drv_157_mp4"])

    def test_dry_run_has_zero_side_effects_on_local_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            db_path = tmp_dir / "pirates.db"
            conn = _seed_test_db(db_path)
            conn.close()

            sub_dir = tmp_dir / "20261026_468_XegkC7ILcrs_臺中U12小聯盟_G16_台中小海盜黑_vs_台中仁美M"
            sub_dir.mkdir()
            mp4 = sub_dir / "20261026_468_XegkC7ILcrs_臺中U12小聯盟_G16_台中小海盜黑_vs_台中仁美M.mp4"
            mp4.write_bytes(b"test-mp4")
            (sub_dir / "pa_audit_report.json").write_text("{}", encoding="utf-8")
            seg_dir = sub_dir / "mp4_segments"
            seg_dir.mkdir()
            (seg_dir / "pa_01.mp4").write_bytes(b"seg")

            cache_path = tmp_dir / "highlight_videos.json"
            summary = sync_highlights(
                local_dir=sub_dir,
                dry_run=True,
                db_path=db_path,
                cache_path=cache_path,
                manifest_cache_dir=tmp_dir / "gemini_manifests",
                chapter_state_path=tmp_dir / "yt_chapter_backfill_state.json",
                durations_manifest_path=tmp_dir / "segment_durations_manifest.json",
            )
            self.assertEqual(summary["found"], 1)
            self.assertEqual(summary["uploaded"], 0)
            self.assertEqual(summary["results"][0]["match_ids"], [157])
            self.assertEqual(
                summary["results"][0]["title"],
                "【2026秋季 U12】台中小海盜(黑) vs 台中仁美M 賽事精華",
            )
            self.assertFalse(cache_path.exists())
            self.assertTrue(mp4.exists())
            self.assertFalse((sub_dir / "uploaded").exists())

    def test_upload_dedup_move_playlist_and_quota_checkpoint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            db_path = tmp_dir / "pirates.db"
            conn = _seed_test_db(db_path)
            conn.close()

            cache_path = tmp_dir / "highlight_videos.json"
            cache_path.write_text(
                json.dumps(
                    {
                        "schema_version": "1.0.0",
                        "updated_at": None,
                        "videos": {
                            "EXISTING_YT": {
                                "video_id": "EXISTING_YT",
                                "drive_file_id": "drv_direct",
                                "drive_file_name": "match160_精華.mp4",
                                "channel_id": "UC1",
                                "title": "已存在",
                                "url": "https://www.youtube.com/watch?v=EXISTING_YT",
                                "privacy_status": "unlisted",
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )

            drive = self._build_mock_drive()
            youtube = _FakeYoutubeService(
                [
                    {
                        "id": "YT_NEW_157",
                        "snippet": {"channelId": "UC_PIRATES"},
                        "status": {"privacyStatus": "private"},  # 測試未審核專案降級警示但不中斷
                    }
                ]
            )

            with (
                patch("src.highlights_sync.download_drive_file", side_effect=_fake_download_drive_file),
                patch("src.highlights_sync.MediaFileUpload", side_effect=lambda *a, **k: object()),
            ):
                summary = sync_highlights(
                    folder_id="root_hl",
                    playlist_id="PL_TEST_1",
                    privacy_status="unlisted",
                    dry_run=False,
                    run_match=False,
                    db_path=db_path,
                    cache_path=cache_path,
                    drive_service=drive,
                    youtube_service=youtube,
                    manifest_cache_dir=tmp_dir / "gemini_manifests",
                    chapter_state_path=tmp_dir / "yt_chapter_backfill_state.json",
                    durations_manifest_path=tmp_dir / "segment_durations_manifest.json",
                )

            self.assertEqual(summary["found"], 2)
            self.assertEqual(summary["skipped"], 1)
            self.assertEqual(summary["uploaded"], 1)
            self.assertFalse(summary["quota_exceeded"])

            # 檢查原子寫入註冊表、播放清單與 Drive uploaded/ 移動
            saved = json.loads(cache_path.read_text(encoding="utf-8"))
            self.assertIn("YT_NEW_157", saved["videos"])
            self.assertEqual(saved["videos"]["YT_NEW_157"]["privacy_status"], "private")
            self.assertEqual(len(youtube._playlist_items.calls), 1)
            self.assertEqual(len(drive.files().created_folders), 1)
            self.assertEqual(
                drive.files().moved_files[0],
                {"fileId": "drv_157_mp4", "addParents": "uploaded_sub_157", "removeParents": "sub_157"},
            )

            # 模擬第 2 支遇到 HTTP 403 quotaExceeded，確認第 1 支已完成紀錄不遺失
            drive_q = self._build_mock_drive()
            cache_q = tmp_dir / "highlight_videos_q.json"
            youtube_q = _FakeYoutubeService(
                [
                    {
                        "id": "YT_OK_FIRST",
                        "snippet": {"channelId": "UC_PIRATES"},
                        "status": {"privacyStatus": "unlisted"},
                    },
                    _FakeHttpError(403, "quotaExceeded"),
                ]
            )

            with (
                patch("src.highlights_sync.download_drive_file", side_effect=_fake_download_drive_file),
                patch("src.highlights_sync.MediaFileUpload", side_effect=lambda *a, **k: object()),
                patch("src.highlights_sync.HttpError", _FakeHttpError),
            ):
                summary_q = sync_highlights(
                    folder_id="root_hl",
                    dry_run=False,
                    run_match=False,
                    db_path=db_path,
                    cache_path=cache_q,
                    drive_service=drive_q,
                    youtube_service=youtube_q,
                    manifest_cache_dir=tmp_dir / "gemini_manifests",
                    chapter_state_path=tmp_dir / "yt_chapter_backfill_state.json",
                    durations_manifest_path=tmp_dir / "segment_durations_manifest.json",
                )

            self.assertEqual(summary_q["uploaded"], 1)
            self.assertTrue(summary_q["quota_exceeded"])
            saved_q = json.loads(cache_q.read_text(encoding="utf-8"))
            self.assertIn("YT_OK_FIRST", saved_q["videos"])

    def test_local_scan_subfolders_skips_uploaded_and_segments(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "highlights"
            sub = root / "20261026_468_XegkC7ILcrs_臺中U12小聯盟_G16_台中小海盜黑_vs_台中仁美M"
            sub.mkdir(parents=True)
            (sub / "main.mp4").write_bytes(b"1")
            (sub / "mp4_segments").mkdir()
            (sub / "mp4_segments" / "seg.mp4").write_bytes(b"2")
            (root / "uploaded").mkdir()
            (root / "uploaded" / "done.mp4").write_bytes(b"3")

            items = list_local_highlight_files(root, scan_subfolders=True)
            self.assertEqual([i["file_name"] for i in items], ["main.mp4"])

    def test_dual_token_brand_account_and_single_token_fallback(self) -> None:
        captured_cred_calls: list[dict] = []

        def _fake_build_creds(
            client_id=None,
            client_secret=None,
            refresh_token=None,
            scopes=None,
            token_env_name="GOOGLE_REFRESH_TOKEN",
        ):
            tok = (refresh_token or os.environ.get(token_env_name) or "").strip()
            call_info = {"token": tok, "scopes": scopes, "env_name": token_env_name}
            captured_cred_calls.append(call_info)
            return call_info

        def _fake_build_services(creds, need_drive=True, need_youtube=True):
            return (
                {"service": "drive", "creds": creds} if need_drive else None,
                {"service": "youtube", "creds": creds} if need_youtube else None,
            )

        # 1. 有設定 YOUTUBE_REFRESH_TOKEN 時，Drive 與 YouTube 必須各自用對應 Scope 與 Token
        with (
            patch.dict(
                os.environ,
                {
                    "GOOGLE_CLIENT_ID": "cid",
                    "GOOGLE_CLIENT_SECRET": "csec",
                    "GOOGLE_REFRESH_TOKEN": "drv_tok",
                    "YOUTUBE_REFRESH_TOKEN": "yt_brand_tok",
                },
                clear=False,
            ),
            patch("src.highlights_sync.build_google_credentials", side_effect=_fake_build_creds),
            patch("src.highlights_sync.build_google_services", side_effect=_fake_build_services),
        ):
            drv, yt = build_drive_and_youtube_services(need_drive=True, need_youtube=True)

        self.assertEqual(drv["creds"], {"token": "drv_tok", "scopes": DRIVE_SCOPES, "env_name": "GOOGLE_REFRESH_TOKEN"})
        self.assertEqual(yt["creds"], {"token": "yt_brand_tok", "scopes": YOUTUBE_SCOPES, "env_name": "YOUTUBE_REFRESH_TOKEN"})

        # 2. 未設定 YOUTUBE_REFRESH_TOKEN 時，向下相容使用單一 GOOGLE_REFRESH_TOKEN + SCOPES
        captured_cred_calls.clear()
        with (
            patch.dict(
                os.environ,
                {
                    "GOOGLE_CLIENT_ID": "cid",
                    "GOOGLE_CLIENT_SECRET": "csec",
                    "GOOGLE_REFRESH_TOKEN": "drv_tok",
                    "YOUTUBE_REFRESH_TOKEN": "",
                },
                clear=False,
            ),
            patch("src.highlights_sync.build_google_credentials", side_effect=_fake_build_creds),
            patch("src.highlights_sync.build_google_services", side_effect=_fake_build_services),
        ):
            drv2, yt2 = build_drive_and_youtube_services(need_drive=True, need_youtube=True)

        self.assertEqual(len(captured_cred_calls), 1)
        self.assertEqual(drv2["creds"]["token"], "drv_tok")
        self.assertEqual(drv2["creds"]["scopes"], SCOPES)
        self.assertEqual(yt2["creds"]["token"], "drv_tok")

        # 3. 單 Token 且僅需 Drive 時（如 update-data.yml --manifests-only），僅請求 DRIVE_SCOPES
        captured_cred_calls.clear()
        with (
            patch.dict(
                os.environ,
                {
                    "GOOGLE_CLIENT_ID": "cid",
                    "GOOGLE_CLIENT_SECRET": "csec",
                    "GOOGLE_REFRESH_TOKEN": "drv_tok",
                    "YOUTUBE_REFRESH_TOKEN": "",
                },
                clear=False,
            ),
            patch("src.highlights_sync.build_google_credentials", side_effect=_fake_build_creds),
            patch("src.highlights_sync.build_google_services", side_effect=_fake_build_services),
        ):
            drv_only, yt_none = build_drive_and_youtube_services(need_drive=True, need_youtube=False)

        self.assertEqual(len(captured_cred_calls), 1)
        self.assertEqual(drv_only["creds"], {"token": "drv_tok", "scopes": DRIVE_SCOPES, "env_name": "GOOGLE_REFRESH_TOKEN"})
        self.assertIsNone(yt_none)

        # 4. 單 Token 且僅需 YouTube 時，僅請求 YOUTUBE_SCOPES
        captured_cred_calls.clear()
        with (
            patch.dict(
                os.environ,
                {
                    "GOOGLE_CLIENT_ID": "cid",
                    "GOOGLE_CLIENT_SECRET": "csec",
                    "GOOGLE_REFRESH_TOKEN": "drv_tok",
                    "YOUTUBE_REFRESH_TOKEN": "",
                },
                clear=False,
            ),
            patch("src.highlights_sync.build_google_credentials", side_effect=_fake_build_creds),
            patch("src.highlights_sync.build_google_services", side_effect=_fake_build_services),
        ):
            drv_none, yt_only = build_drive_and_youtube_services(need_drive=False, need_youtube=True)

        self.assertEqual(len(captured_cred_calls), 1)
        self.assertIsNone(drv_none)
        self.assertEqual(yt_only["creds"], {"token": "drv_tok", "scopes": YOUTUBE_SCOPES, "env_name": "GOOGLE_REFRESH_TOKEN"})

    def test_upsert_env_preserves_existing_keys_when_adding_youtube_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            env_path.write_text(
                "GEMINI_API_KEY=gem_123\n"
                "GOOGLE_CLIENT_ID=cid_1\n"
                "GOOGLE_CLIENT_SECRET=csec_1\n"
                "GOOGLE_REFRESH_TOKEN=drv_tok_1\n"
                "GDRIVE_HIGHLIGHTS_FOLDER_ID=folder_1\n",
                encoding="utf-8",
            )
            _upsert_env_file(
                env_path,
                {
                    "GOOGLE_CLIENT_ID": "cid_1",
                    "GOOGLE_CLIENT_SECRET": "csec_1",
                    "YOUTUBE_REFRESH_TOKEN": "yt_brand_tok_2",
                },
            )
            content = env_path.read_text(encoding="utf-8")
            self.assertIn("GEMINI_API_KEY=gem_123", content)
            self.assertIn("GOOGLE_REFRESH_TOKEN=drv_tok_1", content)
            self.assertIn("GDRIVE_HIGHLIGHTS_FOLDER_ID=folder_1", content)
            self.assertIn("YOUTUBE_REFRESH_TOKEN=yt_brand_tok_2", content)

    def test_sync_gemini_manifests_drive_incremental_and_md5_dedup(self) -> None:
        sub_name = "20261026_468_XegkC7ILcrs_臺中U12小聯盟_G16_台中小海盜黑_vs_台中仁美M"
        manifest_v1 = json.dumps(
            {
                "source": "https://www.youtube.com/watch?v=XegkC7ILcrs",
                "clips": [{"pa_id": "PA_01", "clip_start_sec": 144.0}],
            },
            ensure_ascii=False,
        ).encode("utf-8")
        manifest_v2 = json.dumps(
            {
                "source": "https://www.youtube.com/watch?v=XegkC7ILcrs",
                "clips": [{"pa_id": "PA_01", "clip_start_sec": 140.0}],
            },
            ensure_ascii=False,
        ).encode("utf-8")

        tree = {
            "root_hl": [
                {"id": "sub_157", "name": sub_name, "mimeType": FOLDER_MIME},
                {"id": "sub_uploaded", "name": "uploaded", "mimeType": FOLDER_MIME},
            ],
            "sub_157": [
                {
                    "id": "mf_157",
                    "name": "pa_clips_manifest.json",
                    "mimeType": "application/json",
                    "size": str(len(manifest_v1)),
                    "modifiedTime": "2026-12-18T01:00:00Z",
                    "md5Checksum": "md5_v1",
                }
            ],
            "sub_uploaded": [
                {
                    "id": "mf_old",
                    "name": "pa_clips_manifest.json",
                    "mimeType": "application/json",
                    "size": "50",
                    "md5Checksum": "md5_old",
                }
            ],
        }
        drive = _FakeDriveService(tree, {"mf_157": manifest_v1})
        listed = list_drive_manifest_files(drive, "root_hl")
        self.assertEqual([i["drive_file_id"] for i in listed], ["mf_157"])

        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp) / "gemini_manifests"
            download_calls: list[str] = []

            def _counting_download(drv, fid: str, dest: Path) -> Path:
                download_calls.append(fid)
                return _fake_download_drive_file(drv, fid, dest)

            with patch("src.highlights_sync.download_drive_file", side_effect=_counting_download):
                r1 = sync_gemini_manifests(
                    drive_service=drive,
                    folder_id="root_hl",
                    manifest_cache_dir=cache_dir,
                )
                self.assertEqual(r1["found"], 1)
                self.assertEqual(r1["synced"], 1)
                self.assertEqual(len(download_calls), 1)
                self.assertEqual(drive.files().moved_files, [])  # 絕不移動雲端 JSON

                cached_file = cache_dir / "XegkC7ILcrs.json"
                self.assertTrue(cached_file.exists())
                self.assertTrue((cache_dir / "manifest_index.json").exists())

                # 第二次執行 md5 未變：完全跳過下載
                r2 = sync_gemini_manifests(
                    drive_service=drive,
                    folder_id="root_hl",
                    manifest_cache_dir=cache_dir,
                )
                self.assertEqual(r2["synced"], 0)
                self.assertEqual(r2["unchanged"], 1)
                self.assertEqual(len(download_calls), 1)

                # md5 變更後應重新下載並覆寫
                tree["sub_157"][0]["md5Checksum"] = "md5_v2"
                tree["sub_157"][0]["modifiedTime"] = "2026-12-18T02:00:00Z"
                drive.files().contents["mf_157"] = manifest_v2
                r3 = sync_gemini_manifests(
                    drive_service=drive,
                    folder_id="root_hl",
                    manifest_cache_dir=cache_dir,
                )
                self.assertEqual(r3["synced"], 1)
                self.assertEqual(len(download_calls), 2)
                self.assertEqual(json.loads(cached_file.read_text(encoding="utf-8"))["clips"][0]["clip_start_sec"], 140.0)

    def test_sync_highlights_manifests_only_and_dry_run(self) -> None:
        sub_name = "20261026_468_XegkC7ILcrs_臺中U12小聯盟_G16_台中小海盜黑_vs_台中仁美M"
        manifest_bytes = json.dumps(
            {
                "source": "https://www.youtube.com/watch?v=XegkC7ILcrs",
                "clips": [{"pa_id": "PA_01", "clip_start_sec": 144.0}],
            }
        ).encode("utf-8")
        tree = {
            "root_hl": [{"id": "sub_157", "name": sub_name, "mimeType": FOLDER_MIME}],
            "sub_157": [
                {"id": "drv_157_mp4", "name": f"{sub_name}.mp4", "mimeType": "video/mp4", "size": "100"},
                {
                    "id": "mf_157",
                    "name": "pa_clips_manifest.json",
                    "mimeType": "application/json",
                    "size": str(len(manifest_bytes)),
                    "md5Checksum": "md5_1",
                },
            ],
        }
        drive = _FakeDriveService(tree, {"mf_157": manifest_bytes})

        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp) / "gemini_manifests"
            # dry_run 零下載零寫入
            res_dry = sync_highlights(
                folder_id="root_hl",
                dry_run=True,
                manifests_only=True,
                manifest_cache_dir=cache_dir,
                drive_service=drive,
                youtube_service=None,
                chapter_state_path=Path(tmp) / "yt_chapter_backfill_state.json",
                durations_manifest_path=Path(tmp) / "segment_durations_manifest.json",
            )
            self.assertEqual(res_dry["found"], 0)
            self.assertEqual(res_dry["manifests"]["dry_run"], 1)
            self.assertFalse((cache_dir / "XegkC7ILcrs.json").exists())

            # manifests_only 正式執行：不需要 YouTube service，也不移動影片
            with patch("src.highlights_sync.download_drive_file", side_effect=_fake_download_drive_file):
                res_real = sync_highlights(
                    folder_id="root_hl",
                    dry_run=False,
                    manifests_only=True,
                    manifest_cache_dir=cache_dir,
                    drive_service=drive,
                    youtube_service=None,
                    chapter_state_path=Path(tmp) / "yt_chapter_backfill_state.json",
                    durations_manifest_path=Path(tmp) / "segment_durations_manifest.json",
                )
            self.assertEqual(res_real["uploaded"], 0)
            self.assertEqual(res_real["manifests"]["synced"], 1)
            self.assertTrue((cache_dir / "XegkC7ILcrs.json").exists())
            self.assertEqual(drive.files().moved_files, [])

    def test_sync_gemini_manifests_local_dir_and_invalid_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "highlights"
            sub_ok = root / "20261026_468_XegkC7ILcrs_G16"
            sub_bad = root / "bad_folder"
            sub_ok.mkdir(parents=True)
            sub_bad.mkdir(parents=True)
            # source 缺失時應自動由資料夾名解析 video_id
            (sub_ok / "pa_clips_manifest.json").write_text(
                json.dumps({"clips": [{"pa_id": "PA_01"}]}),
                encoding="utf-8",
            )
            (sub_bad / "pa_clips_manifest.json").write_text("{not-json", encoding="utf-8")

            local_items = list_local_manifest_files(root, scan_subfolders=True)
            self.assertEqual(len(local_items), 2)

            cache_dir = Path(tmp) / "cache"
            res = sync_gemini_manifests(
                local_dir=root,
                scan_subfolders=True,
                manifest_cache_dir=cache_dir,
            )
            self.assertEqual(res["found"], 2)
            self.assertEqual(res["synced"], 1)
            self.assertEqual(res["invalid"], 1)
            self.assertTrue((cache_dir / "XegkC7ILcrs.json").exists())

    def test_sync_highlights_with_import_manifests_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            db_path = tmp_dir / "pirates.db"
            conn = _seed_test_db(db_path)
            conn.close()
            root = tmp_dir / "highlights"
            sub = root / "20261026_468_XegkC7ILcrs_G16"
            sub.mkdir(parents=True)
            (sub / "pa_clips_manifest.json").write_text(
                json.dumps({"source": "https://www.youtube.com/watch?v=XegkC7ILcrs", "clips": []}),
                encoding="utf-8",
            )
            cache_dir = tmp_dir / "gemini_manifests"

            with patch("src.import_gemini_manifest.run_import", return_value=[]) as mock_import:
                res = sync_highlights(
                    local_dir=root,
                    scan_subfolders=True,
                    manifests_only=True,
                    import_manifests=True,
                    db_path=db_path,
                    manifest_cache_dir=cache_dir,
                    chapter_state_path=tmp_dir / "yt_chapter_backfill_state.json",
                    durations_manifest_path=tmp_dir / "segment_durations_manifest.json",
                )
            mock_import.assert_called_once()
            self.assertEqual(res["manifest_import"], {"matches": 0, "updates": 0})

    def test_sync_gemini_manifests_sanitizes_and_keeps_raw_md5_dedup(self) -> None:
        from src.highlights_sync import _resolve_manifest_video_id

        sub_name = "20261026_468_XegkC7ILcrs_臺中U12小聯盟_G16_台中小海盜黑_vs_台中仁美M"
        raw_payload = json.dumps(
            {
                "source": "https://www.youtube.com/watch?v=XegkC7ILcrs",
                "audit_notes": "未遮罩真名王大明",
                "clips": [
                    {
                        "pa_id": "PA_01",
                        "inning_half_guess": "1上",
                        "official_batter": "王〇明",
                        "clip_start_sec": 144.0,
                        "asr_text": "王大明揮棒",
                        "notes": "敏感備註",
                    }
                ],
            },
            ensure_ascii=False,
        ).encode("utf-8")
        tree = {
            "root_hl": [{"id": "sub_157", "name": sub_name, "mimeType": FOLDER_MIME}],
            "sub_157": [
                {
                    "id": "mf_157",
                    "name": "pa_clips_manifest.json",
                    "mimeType": "application/json",
                    "size": str(len(raw_payload)),
                    "modifiedTime": "2026-12-18T01:00:00Z",
                    "md5Checksum": "orig_raw_md5_1",
                }
            ],
        }
        drive = _FakeDriveService(tree, {"mf_157": raw_payload})
        download_calls: list[str] = []

        def _counting_dl(drv, fid: str, dest: Path) -> Path:
            download_calls.append(fid)
            return _fake_download_drive_file(drv, fid, dest)

        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp) / "gemini_manifests"
            with patch("src.highlights_sync.download_drive_file", side_effect=_counting_dl):
                r1 = sync_gemini_manifests(drive_service=drive, folder_id="root_hl", manifest_cache_dir=cache_dir)
                r2 = sync_gemini_manifests(drive_service=drive, folder_id="root_hl", manifest_cache_dir=cache_dir)

            self.assertEqual(r1["synced"], 1)
            self.assertEqual(r2["unchanged"], 1)
            self.assertEqual(len(download_calls), 1)
            saved_text = (cache_dir / "XegkC7ILcrs.json").read_text(encoding="utf-8")
            self.assertNotIn("王大明", saved_text)
            self.assertNotIn("asr_text", saved_text)
            idx_data = json.loads((cache_dir / "manifest_index.json").read_text(encoding="utf-8"))
            self.assertEqual(idx_data["files"]["mf_157"]["md5_checksum"], "orig_raw_md5_1")

        # 多段影片資料夾缺 source 時應拒絕猜測
        multi_folder = "20261026_468_XegkC7ILcrs_akXKpIQUDTM_G16"
        self.assertIsNone(_resolve_manifest_video_id({"clips": []}, multi_folder))

    def test_resolve_manifest_video_id_underscore_payload_and_known_fallback(self) -> None:
        from src.highlights_sync import _resolve_manifest_video_id

        # 1. payload.source 為本機暫存路徑時，從含底線之標準場次資料夾名解析 11 碼 ID
        local_source_payload = {"source": "/tmp/baseball_pa_G067/raw_hq.mp4", "clips": []}
        underscore_folders = [
            ("20260502_8360__PqyNudo1P4_【臺中U12_大聯盟】G19_德芙蘭黑熊_vs_台中小海盜", "_PqyNudo1P4"),
            ("20260503_8365_34VfvsLY_Vo_【臺中U10_小聯盟】G14_台中小海盜(白)B_vs_台中戰狼", "34VfvsLY_Vo"),
            ("20260531_8699_eRYHGLT_ssM_【臺中U8】G16_台中小洋基_vs_台中小海盜(白)", "eRYHGLT_ssM"),
            ("20260621_8886_FChV_H1s3pc_【臺中U10_小聯盟】G22_台中擊速王牌_vs_台中小海盜(白)B", "FChV_H1s3pc"),
        ]
        for folder_name, expected_vid in underscore_folders:
            with self.subTest(folder=folder_name):
                self.assertEqual(
                    _resolve_manifest_video_id(local_source_payload, folder_name),
                    expected_vid,
                )

        # 2. payload.video_id 直接提供合法 11 碼 ID 時可直接解析
        self.assertEqual(
            _resolve_manifest_video_id(
                {"source": "/tmp/raw.mp4", "video_id": "_PqyNudo1P4", "clips": []},
                None,
            ),
            "_PqyNudo1P4",
        )

        # 3. 含底線之多段影片資料夾缺 source 時仍拒絕猜測（即使提供 known_video_ids 也不得覆蓋）
        multi_us_folder = "20261026_468__PqyNudo1P4_34VfvsLY_Vo_G16"
        self.assertIsNone(
            _resolve_manifest_video_id(
                local_source_payload,
                multi_us_folder,
                known_video_ids={"_PqyNudo1P4"},
            )
        )

        # 4. 非標準無日期前綴資料夾可透過 known_video_ids / db_path 後備解析並寫入快取
        non_std_folder = "G19__PqyNudo1P4_德芙蘭黑熊"
        self.assertIsNone(_resolve_manifest_video_id(local_source_payload, non_std_folder))
        self.assertEqual(
            _resolve_manifest_video_id(
                local_source_payload,
                non_std_folder,
                known_video_ids={"_PqyNudo1P4", "34VfvsLY_Vo"},
            ),
            "_PqyNudo1P4",
        )
        # 命中多筆已知 ID 時拒絕猜測
        self.assertIsNone(
            _resolve_manifest_video_id(
                local_source_payload,
                "G19__PqyNudo1P4_34VfvsLY_Vo_雙段",
                known_video_ids={"_PqyNudo1P4", "34VfvsLY_Vo"},
            )
        )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            db_path = tmp_dir / "pirates.db"
            conn = _seed_test_db(db_path)
            with conn:
                conn.execute(
                    """
                    INSERT INTO youtube_videos (
                        video_id, channel_id, channel_handle, title, url, is_match_video
                    )
                    VALUES (
                        '_PqyNudo1P4', 'UC1', '@justbestgames6021',
                        '【臺中U12 大聯盟】G19 德芙蘭黑熊 vs 台中小海盜',
                        'https://www.youtube.com/watch?v=_PqyNudo1P4', 1
                    );
                    """
                )
            conn.close()

            root = tmp_dir / "highlights"
            sub = root / non_std_folder
            sub.mkdir(parents=True)
            (sub / "pa_clips_manifest.json").write_text(
                json.dumps({"source": "/tmp/raw.mp4", "clips": [{"pa_id": "PA_01"}]}),
                encoding="utf-8",
            )
            cache_dir = tmp_dir / "gemini_manifests"

            # 未提供 db_path 時無法解析非標準資料夾
            res_no_db = sync_gemini_manifests(
                local_dir=root,
                scan_subfolders=True,
                manifest_cache_dir=cache_dir,
            )
            self.assertEqual(res_no_db["synced"], 0)
            self.assertEqual(res_no_db["invalid"], 1)

            # 提供 db_path 時應透過 youtube_videos 後備解析成功
            res_with_db = sync_gemini_manifests(
                local_dir=root,
                scan_subfolders=True,
                manifest_cache_dir=cache_dir,
                db_path=db_path,
            )
            self.assertEqual(res_with_db["synced"], 1)
            self.assertEqual(res_with_db["invalid"], 0)
            self.assertTrue((cache_dir / "_PqyNudo1P4.json").exists())

    def test_p0_segment_and_temp_files_blocked_in_drive_and_local_listing(self) -> None:
        sub_name = "20260405_8096_BH_M_mE5vsA_G15"
        tree = {
            "root_hl": [
                {"id": "sub_b", "name": sub_name, "mimeType": FOLDER_MIME},
                {"id": "drv_part2_main", "name": "20260704_8943_AgV3yQK3dHY_G11_part_2.mp4", "mimeType": "video/mp4", "size": "999"},
                {"id": "drv_tmp", "name": ".20260405_8096.merging.tmp.mp4", "mimeType": "video/mp4", "size": "111"},
            ],
            "sub_b": [
                {"id": "seg_1", "name": f"{sub_name}_part01_PA01a.mp4", "mimeType": "video/mp4", "size": "100"},
                {"id": "seg_2", "name": f"{sub_name}_part02_PA02.mp4", "mimeType": "video/mp4", "size": "100"},
                {"id": "seg_3", "name": f"{sub_name}_part03_PA03-PA05.mp4", "mimeType": "video/mp4", "size": "100"},
                {"id": "seg_4", "name": f"{sub_name}_seg001.mp4", "mimeType": "video/mp4", "size": "100"},
                {"id": "drv_real_main", "name": f"{sub_name}.mp4", "mimeType": "video/mp4", "size": "5000"},
                {"id": "drv_sub_tmp", "name": f".{sub_name}.merging.tmp.mp4", "mimeType": "video/mp4", "size": "50"},
            ],
        }
        drive = _FakeDriveService(tree, {})
        drive_items = list_drive_highlight_files(drive, "root_hl")
        self.assertEqual(
            [i["drive_file_id"] for i in drive_items],
            ["drv_part2_main", "drv_real_main"],
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "highlights"
            sub = root / sub_name
            sub.mkdir(parents=True)
            (sub / f"{sub_name}_part01_PA01a.mp4").write_bytes(b"s1")
            (sub / f"{sub_name}_part02_PA02-PA04.mp4").write_bytes(b"s2")
            (sub / f"{sub_name}_seg002.mp4").write_bytes(b"s3")
            (sub / f".{sub_name}.merging.tmp.mp4").write_bytes(b"tmp")
            (sub / f"{sub_name}.mp4").write_bytes(b"main")
            (root / "20260704_8943_AgV3yQK3dHY_G11_part_2.mp4").write_bytes(b"part2")

            local_items = list_local_highlight_files(root, scan_subfolders=True)
            self.assertEqual(
                [i["file_name"] for i in local_items],
                ["20260704_8943_AgV3yQK3dHY_G11_part_2.mp4", f"{sub_name}.mp4"],
            )

    def test_sync_highlights_auto_merge_and_dual_sheet_writeback(self) -> None:
        header = [
            "job_id", "game_date", "game_name", "youtube_url", "yt_video_id",
            "official_pbp_url", "official_game_id", "pure_visual", "status",
            "attempts", "pa_count", "needs_review_count", "drive_folder_url",
            "error_note", "updated_at", "youtube_url_2", "yt_highlight_url", "merge_status",
        ]
        sheet_data = {
            "new_games_queue!A1:R": [
                header,
                ["N001", "20261220", "G26", "https://www.youtube.com/watch?v=XegkC7ILcrs", "XegkC7ILcrs", "", "468", "FALSE", "DONE", "1", "30", "0", "", "", "", "", "", ""],
            ],
            "baseball_pa_batch_queue!A1:R": [
                header,
                ["G071", "20260405", "G15", "https://www.youtube.com/watch?v=BH_M_mE5vsA", "BH_M_mE5vsA", "", "8096", "FALSE", "DONE", "1", "46", "0", "", "", "", "https://youtu.be/SECOND12345", "", ""],
            ],
        }
        updated_calls: list[dict] = []

        class _FakeValues:
            def get(self, spreadsheetId: str, range: str):
                return _FakeExecute({"values": sheet_data.get(range, [])})

            def update(self, spreadsheetId: str, range: str, valueInputOption: str, body: dict):
                updated_calls.append({"range": range, "body": body, "opt": valueInputOption})
                return _FakeExecute({})

        class _FakeSpreadsheets:
            def values(self):
                return _FakeValues()

        class _FakeSheetsService:
            def spreadsheets(self):
                return _FakeSpreadsheets()

        sheets = _FakeSheetsService()
        # 1. 優先命中 new_games_queue
        wb1 = writeback_highlight_to_sheet(
            sheets,
            "sheet_123",
            video_url="https://www.youtube.com/watch?v=HL_NEW_1",
            source_video_ids=["XegkC7ILcrs"],
        )
        self.assertEqual(wb1, {"sheet_name": "new_games_queue", "row_index": 2, "job_id": "N001"})
        self.assertEqual(updated_calls[-1]["range"], "new_games_queue!Q2:R2")
        self.assertEqual(updated_calls[-1]["body"]["values"], [["https://www.youtube.com/watch?v=HL_NEW_1", "MERGED_UPLOADED"]])

        # 2. 命中 baseball_pa_batch_queue 的 youtube_url_2
        wb2 = writeback_highlight_to_sheet(
            sheets,
            "sheet_123",
            video_url="https://www.youtube.com/watch?v=HL_OLD_2",
            source_video_ids=["SECOND12345"],
        )
        self.assertEqual(wb2, {"sheet_name": "baseball_pa_batch_queue", "row_index": 2, "job_id": "G071"})
        self.assertEqual(updated_calls[-1]["range"], "baseball_pa_batch_queue!Q2:R2")
        # 既有 18 欄標題齊全時不應重複寫入第 1 列
        self.assertEqual(len(updated_calls), 2)

        # 3. auto_merge=True 在掃描前先呼叫 merge_highlights；writeback 異常不中斷主流程
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            db_path = tmp_dir / "pirates.db"
            conn = _seed_test_db(db_path)
            conn.close()
            sub_dir = tmp_dir / "20261026_468_XegkC7ILcrs_臺中U12小聯盟_G16_台中小海盜黑_vs_台中仁美M"
            sub_dir.mkdir()
            (sub_dir / "20261026_468_XegkC7ILcrs_臺中U12小聯盟_G16_台中小海盜黑_vs_台中仁美M.mp4").write_bytes(b"mp4")
            cache_path = tmp_dir / "highlight_videos.json"
            youtube = _FakeYoutubeService(
                [{"id": "YT_AUTO_1", "snippet": {"channelId": "UC1"}, "status": {"privacyStatus": "unlisted"}}]
            )
            with (
                patch("src.highlights_merge.merge_highlights", return_value={"merged": 1, "failed": 0}) as mock_merge,
                patch("src.highlights_sync.MediaFileUpload", side_effect=lambda *a, **k: object()),
                patch("src.highlights_sync.writeback_highlight_to_sheet", side_effect=RuntimeError("boom")),
            ):
                summary = sync_highlights(
                    local_dir=sub_dir,
                    dry_run=False,
                    run_match=False,
                    sync_manifests=False,
                    auto_merge=True,
                    merge_min_stable_sec=180.0,
                    writeback_sheet=True,
                    sheet_id="sheet_123",
                    sheets_service=sheets,
                    db_path=db_path,
                    cache_path=cache_path,
                    youtube_service=youtube,
                    manifest_cache_dir=tmp_dir / "gemini_manifests",
                    chapter_state_path=tmp_dir / "yt_chapter_backfill_state.json",
                    durations_manifest_path=tmp_dir / "segment_durations_manifest.json",
                )
            mock_merge.assert_called_once()
            self.assertEqual(mock_merge.call_args.kwargs.get("min_stable_sec"), 180.0)
            self.assertEqual(summary["uploaded"], 1)
            self.assertEqual(summary["merge"], {"merged": 1, "failed": 0})

    def test_writeback_highlight_backfills_missing_extension_headers(self) -> None:
        header_16 = [
            "job_id", "game_date", "game_name", "youtube_url", "yt_video_id",
            "official_pbp_url", "official_game_id", "pure_visual", "status",
            "attempts", "pa_count", "needs_review_count", "drive_folder_url",
            "error_note", "updated_at", "youtube_url_2",
        ]
        sheet_data = {
            "new_games_queue!A1:R": [header_16 + ["yt_highlight_url", "merge_status"]],
            "baseball_pa_batch_queue!A1:R": [
                header_16,
                ["G071", "20260405", "G15", "https://www.youtube.com/watch?v=BH_M_mE5vsA", "BH_M_mE5vsA", "", "8096", "FALSE", "DONE", "1", "46", "0", "", "", "", ""],
            ],
        }
        updated_calls: list[dict] = []

        class _FakeValues:
            def get(self, spreadsheetId: str, range: str):
                return _FakeExecute({"values": sheet_data.get(range, [])})

            def update(self, spreadsheetId: str, range: str, valueInputOption: str, body: dict):
                updated_calls.append({"range": range, "body": body, "opt": valueInputOption})
                return _FakeExecute({})

        class _FakeSpreadsheets:
            def values(self):
                return _FakeValues()

        class _FakeSheetsService:
            def spreadsheets(self):
                return _FakeSpreadsheets()

        wb = writeback_highlight_to_sheet(
            _FakeSheetsService(),
            "sheet_123",
            video_url="https://www.youtube.com/watch?v=HL_BACKFILL",
            source_video_ids=["BH_M_mE5vsA"],
        )
        self.assertEqual(wb, {"sheet_name": "baseball_pa_batch_queue", "row_index": 2, "job_id": "G071"})
        self.assertEqual(len(updated_calls), 2)
        self.assertEqual(updated_calls[0]["range"], "baseball_pa_batch_queue!Q1:R1")
        self.assertEqual(updated_calls[0]["body"]["values"], [["yt_highlight_url", "merge_status"]])
        self.assertEqual(updated_calls[1]["range"], "baseball_pa_batch_queue!Q2:R2")
        self.assertEqual(updated_calls[1]["body"]["values"], [["https://www.youtube.com/watch?v=HL_BACKFILL", "MERGED_UPLOADED"]])

    def test_upload_embeds_chapters_and_respects_no_chapters_flag(self) -> None:
        from src.db import get_db_connection
        from tools.player_reel.chapters import CHAPTER_BLOCK_START

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "pirates.db"
            cache_path = root / "highlight_videos.json"
            mf_dir = root / "manifests"
            mf_dir.mkdir()
            state_path = root / "chapter_state.json"
            local_dir = root / "local_hl"
            local_dir.mkdir()

            conn = _seed_test_db(db_path)
            try:
                match_id = conn.execute("SELECT id FROM matches LIMIT 1;").fetchone()[0]
                with conn:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO youtube_videos
                            (video_id, channel_id, channel_handle, url, title)
                        VALUES (?, ?, ?, ?, ?);
                        """,
                        ("RAWVID12345", "ch_test", "@test", "https://www.youtube.com/watch?v=RAWVID12345", "raw"),
                    )
                    conn.execute(
                        "INSERT OR IGNORE INTO match_videos (match_id, video_id, sort_order) VALUES (?, ?, 0);",
                        (match_id, "RAWVID12345"),
                    )
                    for idx, bname, txt in (
                        (1, "王〇明", "一壘安打"),
                        (2, "林〇華", "二壘安打"),
                        (3, "張〇愷", "全壘打"),
                    ):
                        uid = f"{bname}_2016-01"
                        conn.execute(
                            "INSERT OR IGNORE INTO players (player_uid, masked_name, birth_ym) VALUES (?, ?, ?);",
                            (uid, bname, "2016-01"),
                        )
                        conn.execute(
                            """
                            INSERT INTO match_events
                                (match_id, inning, half_side, event_index, event_type, batter_uid, batter_name, event_text)
                            VALUES (?, 1, 'TOP', ?, 'pa', ?, ?, ?);
                            """,
                            (match_id, idx, uid, bname, txt),
                        )
            finally:
                conn.close()

            mf_payload = {
                "source": "RAWVID12345",
                "clips": [
                    {"pa_id": "PA_01", "inning_half_guess": "1上", "result_short": "1B", "clip_start_sec": 0, "clip_end_sec": 15},
                    {"pa_id": "PA_02", "inning_half_guess": "1上", "result_short": "2B", "clip_start_sec": 15, "clip_end_sec": 35},
                    {"pa_id": "PA_03", "inning_half_guess": "1上", "result_short": "HR", "clip_start_sec": 35, "clip_end_sec": 60},
                ],
            }
            (mf_dir / "RAWVID12345.json").write_text(
                json.dumps(mf_payload, ensure_ascii=False), encoding="utf-8"
            )

            vid_file = local_dir / f"20260405_m{match_id}_RAWVID12345.mp4"
            vid_file.write_bytes(b"fake-video-data")

            # 1. 預設 include_chapters=True：首次 videos.insert 應夾帶自動章節區塊並寫入 state 檔
            yt_svc_on = _FakeYoutubeService([{"id": "HL_CHAP_01", "status": {"privacyStatus": "unlisted"}}])
            summary_on = sync_highlights(
                local_dir=local_dir,
                db_path=db_path,
                cache_path=cache_path,
                youtube_service=yt_svc_on,
                sync_manifests=False,
                manifest_cache_dir=mf_dir,
                run_match=False,
                include_chapters=True,
                chapter_state_path=state_path,
                durations_manifest_path=root / "no_dur.json",
            )
            self.assertEqual(summary_on["uploaded"], 1)
            desc_on = yt_svc_on._videos.calls[0]["body"]["snippet"]["description"]
            self.assertIn(CHAPTER_BLOCK_START, desc_on)
            self.assertIn("00:00", desc_on)
            state_data = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertIn("HL_CHAP_01", state_data["videos"])
            self.assertEqual(state_data["videos"]["HL_CHAP_01"]["status"], "uploaded_with_chapters")

            # 2. include_chapters=False (--no-chapters)：不可嵌入章節區塊
            vid_file2 = local_dir / f"20260405_m{match_id}_RAWVID12345_part2.mp4"
            vid_file2.write_bytes(b"fake-video-data-2")
            yt_svc_off = _FakeYoutubeService([{"id": "HL_CHAP_02", "status": {"privacyStatus": "unlisted"}}])
            summary_off = sync_highlights(
                local_dir=local_dir,
                db_path=db_path,
                cache_path=cache_path,
                youtube_service=yt_svc_off,
                sync_manifests=False,
                manifest_cache_dir=mf_dir,
                run_match=False,
                include_chapters=False,
                chapter_state_path=state_path,
                durations_manifest_path=root / "no_dur.json",
            )
            self.assertEqual(summary_off["uploaded"], 1)
            desc_off = yt_svc_off._videos.calls[0]["body"]["snippet"]["description"]
            self.assertNotIn(CHAPTER_BLOCK_START, desc_off)
            state_data2 = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertNotIn("HL_CHAP_02", state_data2["videos"])

            # 釋放 Fake YoutubeService 持有的 MediaFileUpload 檔案控制代碼（Windows 暫存目錄清理必要）
            for svc in (yt_svc_on, yt_svc_off):
                for call in svc._videos.calls:
                    mb = call.get("media_body")
                    fd = getattr(mb, "_fd", None)
                    if fd is not None and hasattr(fd, "close"):
                        fd.close()


if __name__ == "__main__":
    unittest.main()
