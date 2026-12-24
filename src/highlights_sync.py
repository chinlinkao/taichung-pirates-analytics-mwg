"""Google Drive 賽事精華影片自動上傳 YouTube 並同步至本地註冊表 (src/highlights_sync.py)。

功能職責：
- 支援 GitHub Actions 排程與本機 Windows 雙用執行（自動載入 .env）
- 支援 Google Drive API v3（--folder-id / --subfolder）與本機掛載目錄（--local-dir）雙來源模式
- 自動跳過 uploaded/、mp4_segments/ 等非待上傳子目錄與非影片檔案（.json/.jpg/.gdoc 等）
- 預查 data/pirates.db 透過三層配對引擎自動組裝 YouTube 標題與說明欄
- 16 MB 分塊串流下載暫存與 YouTube Resumable Upload（預設 unlisted、categoryId=17、指數退避重試）
- 雙重防重複上傳：每完成 1 支立即原子寫入 data/highlight_videos.json，並將來源檔移至 uploaded/
- 遇 HTTP 403 quotaExceeded 安全中止該輪並保留已完成進度
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import re
import shutil
import sqlite3
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

# 支援直接執行腳本時能匯入根目錄模組
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.clips_manifest import (
    DEFAULT_MANIFEST_CACHE_DIR,
    extract_youtube_video_id,
    sanitize_manifest_payload,
)
from src.db import DEFAULT_DB_PATH, get_db_connection, init_db
from src.highlights_match import (
    DEFAULT_HIGHLIGHTS_CACHE_PATH,
    KNOWN_VIDEO_EXTENSIONS,
    build_highlight_youtube_metadata,
    load_highlights_cache,
    match_and_store_highlights,
    parse_highlight_filename,
    resolve_highlight_event,
    save_highlights_cache,
)
from src.highlights_merge import is_segment_video_filename, is_temp_merge_filename
from src.youtube_match import load_match_events

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    load_dotenv = None

try:
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    from googleapiclient.errors import HttpError
    from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload
except ImportError:  # pragma: no cover
    Request = None
    Credentials = None
    build = None
    HttpError = Exception  # type: ignore[misc,assignment]
    MediaFileUpload = None
    MediaIoBaseDownload = None

DRIVE_SCOPES = ["https://www.googleapis.com/auth/drive"]
YOUTUBE_SCOPES = ["https://www.googleapis.com/auth/youtube"]
SHEETS_SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
SCOPES = DRIVE_SCOPES + YOUTUBE_SCOPES
DEFAULT_QUEUE_SHEETS: tuple[str, ...] = ("new_games_queue", "baseball_pa_batch_queue")
DEFAULT_CHAPTER_STATE_PATH = Path("data/yt_chapter_backfill_state.json")
DEFAULT_DURATIONS_MANIFEST_PATH = Path("data/segment_durations_manifest.json")
_YOUTUBE_ID_IN_URL_RE = re.compile(r"(?:[?&]v=|youtu\.be/|/live/|/shorts/|/embed/)([A-Za-z0-9_-]{11})")
FOLDER_MIME = "application/vnd.google-apps.folder"
CHUNK_SIZE_BYTES = 16 * 1024 * 1024  # 16 MB
DEFAULT_MAX_UPLOADS = 25
MAX_RETRIES = 5
RETRIABLE_STATUS_CODES = {429, 500, 502, 503, 504}
IGNORED_SUBFOLDER_NAMES = {"uploaded", "mp4_segments", "segments", "tmp", "temp", ".git"}
MANIFEST_FILE_NAMES = {"pa_clips_manifest.json"}
MANIFEST_INDEX_FILENAME = "manifest_index.json"
MANIFEST_INDEX_SCHEMA_VERSION = "1.0.0"


class QuotaExceededError(RuntimeError):
    """YouTube API 每日配額耗盡例外。"""


def _load_env_if_available() -> None:
    if load_dotenv is not None:
        load_dotenv(override=False)


def _escape_drive_q(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


def _is_video_filename(name: str) -> bool:
    return Path(name).suffix.lower() in KNOWN_VIDEO_EXTENSIONS


def _is_uploadable_video_filename(name: str, label: str = "") -> bool:
    """判定是否為可上傳之主精華影片；嚴格阻擋分段碎段與合併暫存檔。"""
    if not _is_video_filename(name):
        return False
    if is_temp_merge_filename(name):
        return False
    if is_segment_video_filename(name):
        print(f"  [WARN] 略過疑似分段碎段影片：{label or name}", flush=True)
        return False
    return True


def build_google_credentials(
    client_id: Optional[str] = None,
    client_secret: Optional[str] = None,
    refresh_token: Optional[str] = None,
    scopes: Optional[list[str]] = None,
    token_env_name: str = "GOOGLE_REFRESH_TOKEN",
) -> Any:
    """建立並刷新 Google OAuth 2.0 憑證。"""
    if Credentials is None or Request is None:
        raise RuntimeError(
            "尚未安裝 Google API 依賴，請執行: pip install -r requirements-highlights.txt"
        )

    cid = (client_id or os.environ.get("GOOGLE_CLIENT_ID") or "").strip()
    csec = (client_secret or os.environ.get("GOOGLE_CLIENT_SECRET") or "").strip()
    rtok = (refresh_token or os.environ.get(token_env_name) or "").strip()
    missing = [
        name
        for name, val in (
            ("GOOGLE_CLIENT_ID", cid),
            ("GOOGLE_CLIENT_SECRET", csec),
            (token_env_name, rtok),
        )
        if not val
    ]
    if missing:
        raise RuntimeError(
            f"缺少必要的 Google OAuth 環境變數：{', '.join(missing)}。"
            "請先執行 scripts/setup_google_oauth.py 設定。"
        )

    creds = Credentials(
        token=None,
        refresh_token=rtok,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=cid,
        client_secret=csec,
        scopes=scopes if scopes is not None else SCOPES,
    )
    creds.refresh(Request())
    return creds


def build_google_services(
    creds: Any,
    need_drive: bool = True,
    need_youtube: bool = True,
) -> tuple[Any, Any]:
    """建置 Drive v3 與 YouTube Data API v3 服務客戶端。"""
    if build is None:
        raise RuntimeError(
            "尚未安裝 google-api-python-client，請執行: pip install -r requirements-highlights.txt"
        )
    drive_service = build("drive", "v3", credentials=creds, cache_discovery=False) if need_drive else None
    youtube_service = (
        build("youtube", "v3", credentials=creds, cache_discovery=False) if need_youtube else None
    )
    return drive_service, youtube_service


def build_drive_and_youtube_services(
    need_drive: bool = True,
    need_youtube: bool = True,
) -> tuple[Any, Any]:
    """依環境變數自動選擇「雙 Token（品牌帳戶）」或「單一合併 Token」建置服務客戶端。"""
    if not need_drive and not need_youtube:
        return None, None

    yt_refresh_token = (os.environ.get("YOUTUBE_REFRESH_TOKEN") or "").strip()
    if yt_refresh_token:
        drive_service = None
        youtube_service = None
        if need_drive:
            drive_creds = build_google_credentials(
                scopes=DRIVE_SCOPES,
                token_env_name="GOOGLE_REFRESH_TOKEN",
            )
            drive_service, _ = build_google_services(drive_creds, need_drive=True, need_youtube=False)
        if need_youtube:
            yt_creds = build_google_credentials(
                refresh_token=yt_refresh_token,
                scopes=YOUTUBE_SCOPES,
                token_env_name="YOUTUBE_REFRESH_TOKEN",
            )
            _, youtube_service = build_google_services(yt_creds, need_drive=False, need_youtube=True)
        return drive_service, youtube_service

    if need_drive and not need_youtube:
        single_scopes = DRIVE_SCOPES
    elif need_youtube and not need_drive:
        single_scopes = YOUTUBE_SCOPES
    else:
        single_scopes = SCOPES
    creds = build_google_credentials(scopes=single_scopes, token_env_name="GOOGLE_REFRESH_TOKEN")
    return build_google_services(creds, need_drive=need_drive, need_youtube=need_youtube)


def _log_target_youtube_channel(youtube_service: Any) -> None:
    """嘗試印出目標上傳之 YouTube 頻道名稱與 Handle，供執行紀錄防呆查核。"""
    if youtube_service is None or not hasattr(youtube_service, "channels"):
        return
    try:
        resp = youtube_service.channels().list(part="snippet", mine=True).execute()
        items = resp.get("items", []) if isinstance(resp, dict) else []
        if items:
            snippet = items[0].get("snippet", {})
            title = snippet.get("title", "")
            handle = snippet.get("customUrl") or ""
            ch_id = items[0].get("id", "")
            handle_part = f" ({handle})" if handle else ""
            print(f"[INFO] 目標 YouTube 上傳頻道：{title}{handle_part} [ID: {ch_id}]")
    except Exception:
        pass


def _list_drive_children(drive_service: Any, parent_id: str) -> list[dict[str, Any]]:
    """列舉指定 Google Drive 資料夾底下的所有未刪除直接子項目。"""
    items: list[dict[str, Any]] = []
    page_token: Optional[str] = None
    query = f"'{_escape_drive_q(parent_id)}' in parents and trashed = false"
    while True:
        resp = (
            drive_service.files()
            .list(
                q=query,
                spaces="drive",
                fields="nextPageToken, files(id, name, mimeType, size, parents, createdTime, modifiedTime, md5Checksum)",
                pageSize=200,
                pageToken=page_token,
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            )
            .execute()
        )
        items.extend(resp.get("files", []))
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    return items


def list_drive_highlight_files(
    drive_service: Any,
    folder_id: str,
    subfolder_name: Optional[str] = None,
) -> list[dict[str, Any]]:
    """掃描 Google Drive 精華來源資料夾（支援指定單一子資料夾與忽略 uploaded/mp4_segments）。"""
    root_children = _list_drive_children(drive_service, folder_id)
    results: list[dict[str, Any]] = []

    if subfolder_name:
        target_folders = [
            item
            for item in root_children
            if item.get("mimeType") == FOLDER_MIME and item.get("name") == subfolder_name
        ]
        if not target_folders:
            raise FileNotFoundError(
                f"在 Google Drive 資料夾 ({folder_id}) 中找不到指定子資料夾：{subfolder_name}"
            )
        target_sub = target_folders[0]
        sub_children = _list_drive_children(drive_service, target_sub["id"])
        for item in sub_children:
            if item.get("mimeType") == FOLDER_MIME:
                continue
            item_name = item.get("name", "")
            if not _is_uploadable_video_filename(item_name, f"{target_sub['name']}/{item_name}"):
                continue
            results.append(
                {
                    "source_type": "drive",
                    "drive_file_id": item["id"],
                    "file_name": item_name,
                    "parent_folder_id": target_sub["id"],
                    "parent_folder_name": target_sub["name"],
                    "size_bytes": int(item["size"]) if item.get("size") else None,
                }
            )
    else:
        for item in root_children:
            name = item.get("name", "")
            mime = item.get("mimeType", "")
            if mime == FOLDER_MIME:
                if name.strip().lower() in IGNORED_SUBFOLDER_NAMES:
                    continue
                sub_children = _list_drive_children(drive_service, item["id"])
                for sub_item in sub_children:
                    if sub_item.get("mimeType") == FOLDER_MIME:
                        continue
                    sub_name = sub_item.get("name", "")
                    if not _is_uploadable_video_filename(sub_name, f"{name}/{sub_name}"):
                        continue
                    results.append(
                        {
                            "source_type": "drive",
                            "drive_file_id": sub_item["id"],
                            "file_name": sub_name,
                            "parent_folder_id": item["id"],
                            "parent_folder_name": name,
                            "size_bytes": int(sub_item["size"]) if sub_item.get("size") else None,
                        }
                    )
            elif _is_uploadable_video_filename(name, name):
                results.append(
                    {
                        "source_type": "drive",
                        "drive_file_id": item["id"],
                        "file_name": name,
                        "parent_folder_id": folder_id,
                        "parent_folder_name": None,
                        "size_bytes": int(item["size"]) if item.get("size") else None,
                    }
                )

    results.sort(key=lambda x: (x.get("parent_folder_name") or "", x["file_name"]))
    return results


def list_local_highlight_files(
    local_dir: Path | str,
    scan_subfolders: bool = False,
) -> list[dict[str, Any]]:
    """掃描本機目錄（如已掛載的 Google Drive 雲端硬碟路徑）中的待上傳精華影片。"""
    root = Path(local_dir)
    if not root.exists() or not root.is_dir():
        raise FileNotFoundError(f"找不到指定的本機資料夾：{root}")

    results: list[dict[str, Any]] = []
    for entry in sorted(root.iterdir(), key=lambda p: p.name):
        if entry.is_file():
            if not _is_uploadable_video_filename(entry.name, f"{root.name}/{entry.name}"):
                continue
            parent_hint = root.name if root.name.lower() != "highlights" else None
            results.append(
                {
                    "source_type": "local",
                    "drive_file_id": f"local:{root.name}/{entry.name}",
                    "file_name": entry.name,
                    "parent_folder_id": None,
                    "parent_folder_name": parent_hint,
                    "local_path": entry,
                    "size_bytes": entry.stat().st_size,
                }
            )
        elif entry.is_dir() and scan_subfolders:
            if entry.name.strip().lower() in IGNORED_SUBFOLDER_NAMES:
                continue
            for sub_entry in sorted(entry.iterdir(), key=lambda p: p.name):
                if sub_entry.is_file() and _is_uploadable_video_filename(
                    sub_entry.name, f"{entry.name}/{sub_entry.name}"
                ):
                    results.append(
                        {
                            "source_type": "local",
                            "drive_file_id": f"local:{entry.name}/{sub_entry.name}",
                            "file_name": sub_entry.name,
                            "parent_folder_id": None,
                            "parent_folder_name": entry.name,
                            "local_path": sub_entry,
                            "size_bytes": sub_entry.stat().st_size,
                        }
                    )

    results.sort(key=lambda x: (x.get("parent_folder_name") or "", x["file_name"]))
    return results


def _is_manifest_filename(name: str) -> bool:
    low = (name or "").strip().lower()
    return low in MANIFEST_FILE_NAMES or low.endswith("_pa_clips_manifest.json")


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """以暫存檔＋原子替換寫入格式化 JSON。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.tmp.{os.getpid()}")
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_path, path)


def _atomic_write_text(path: Path, text: str) -> None:
    """以暫存檔＋原子替換寫入純文字檔案。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.tmp.{os.getpid()}")
    tmp_path.write_text(text, encoding="utf-8")
    os.replace(tmp_path, path)


def load_manifest_index(index_path: Path) -> dict[str, Any]:
    """讀取 manifest_index.json；若不存在則回傳初始結構。"""
    if not index_path.exists():
        return {
            "schema_version": MANIFEST_INDEX_SCHEMA_VERSION,
            "updated_at": None,
            "files": {},
        }
    data = json.loads(index_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        return {
            "schema_version": MANIFEST_INDEX_SCHEMA_VERSION,
            "updated_at": None,
            "files": {},
        }
    if not isinstance(data.get("files"), dict):
        data["files"] = {}
    data.setdefault("schema_version", MANIFEST_INDEX_SCHEMA_VERSION)
    data.setdefault("updated_at", None)
    return data


def save_manifest_index(index_path: Path, data: dict[str, Any]) -> None:
    """原子寫入 manifest_index.json。"""
    _atomic_write_json(index_path, data)


def list_drive_manifest_files(
    drive_service: Any,
    folder_id: str,
    subfolder_name: Optional[str] = None,
) -> list[dict[str, Any]]:
    """掃描 Google Drive 精華資料夾中的 `pa_clips_manifest.json`（不移動雲端 JSON）。"""
    root_children = _list_drive_children(drive_service, folder_id)
    results: list[dict[str, Any]] = []

    def _to_manifest_item(item: dict[str, Any], parent_id: str, parent_name: Optional[str]) -> dict[str, Any]:
        return {
            "source_type": "drive",
            "drive_file_id": str(item["id"]),
            "file_name": str(item["name"]),
            "parent_folder_id": parent_id,
            "parent_folder_name": parent_name,
            "size_bytes": int(item["size"]) if item.get("size") else None,
            "modified_time": item.get("modifiedTime"),
            "md5_checksum": item.get("md5Checksum"),
        }

    if subfolder_name:
        target_folders = [
            item
            for item in root_children
            if item.get("mimeType") == FOLDER_MIME and item.get("name") == subfolder_name
        ]
        if not target_folders:
            raise FileNotFoundError(
                f"在 Google Drive 資料夾 ({folder_id}) 中找不到指定子資料夾：{subfolder_name}"
            )
        target_sub = target_folders[0]
        for item in _list_drive_children(drive_service, target_sub["id"]):
            if item.get("mimeType") != FOLDER_MIME and _is_manifest_filename(item.get("name", "")):
                results.append(_to_manifest_item(item, str(target_sub["id"]), str(target_sub["name"])))
    else:
        for item in root_children:
            name = str(item.get("name") or "")
            mime = str(item.get("mimeType") or "")
            if mime == FOLDER_MIME:
                if name.strip().lower() in IGNORED_SUBFOLDER_NAMES:
                    continue
                for sub_item in _list_drive_children(drive_service, item["id"]):
                    if sub_item.get("mimeType") != FOLDER_MIME and _is_manifest_filename(
                        str(sub_item.get("name") or "")
                    ):
                        results.append(_to_manifest_item(sub_item, str(item["id"]), name))
            elif _is_manifest_filename(name):
                results.append(_to_manifest_item(item, folder_id, None))

    results.sort(key=lambda x: (x.get("parent_folder_name") or "", x["file_name"]))
    return results


def list_local_manifest_files(
    local_dir: Path | str,
    scan_subfolders: bool = False,
) -> list[dict[str, Any]]:
    """掃描本機目錄中的 `pa_clips_manifest.json` 檔案。"""
    root = Path(local_dir)
    if not root.exists() or not root.is_dir():
        raise FileNotFoundError(f"找不到指定的本機資料夾：{root}")

    results: list[dict[str, Any]] = []

    def _to_local_manifest(entry: Path, parent_hint: Optional[str]) -> dict[str, Any]:
        stat = entry.stat()
        key_scope = parent_hint or root.name
        return {
            "source_type": "local",
            "drive_file_id": f"local:{key_scope}/{entry.name}",
            "file_name": entry.name,
            "parent_folder_id": None,
            "parent_folder_name": parent_hint,
            "local_path": entry,
            "size_bytes": stat.st_size,
            "modified_time": str(stat.st_mtime_ns),
            "md5_checksum": hashlib.md5(entry.read_bytes()).hexdigest(),
        }

    for entry in sorted(root.iterdir(), key=lambda p: p.name):
        if entry.is_file() and _is_manifest_filename(entry.name):
            parent_hint = root.name if root.name.lower() != "highlights" else None
            results.append(_to_local_manifest(entry, parent_hint))
        elif entry.is_dir() and scan_subfolders:
            if entry.name.strip().lower() in IGNORED_SUBFOLDER_NAMES:
                continue
            for sub_entry in sorted(entry.iterdir(), key=lambda p: p.name):
                if sub_entry.is_file() and _is_manifest_filename(sub_entry.name):
                    results.append(_to_local_manifest(sub_entry, entry.name))

    results.sort(key=lambda x: (x.get("parent_folder_name") or "", x["file_name"]))
    return results


def _is_manifest_unchanged(
    item: dict[str, Any],
    indexed: Optional[dict[str, Any]],
    cache_dir: Path,
) -> bool:
    """比對索引紀錄與本地快取檔存在性，判斷是否可跳過下載。"""
    if not indexed:
        return False
    vid = str(indexed.get("video_id") or "").strip()
    if not vid or not (cache_dir / f"{vid}.json").exists():
        return False

    item_md5 = item.get("md5_checksum")
    idx_md5 = indexed.get("md5_checksum")
    if item_md5 and idx_md5:
        return str(item_md5) == str(idx_md5)

    return (
        item.get("modified_time") is not None
        and item.get("modified_time") == indexed.get("modified_time")
        and item.get("size_bytes") == indexed.get("size_bytes")
    )


def _load_known_youtube_video_ids(db_path: Optional[Path | str]) -> set[str]:
    """唯讀載入 SQLite `youtube_videos` 中的合法 11 碼 video_id 集合，絕不建立空資料庫。"""
    if not db_path:
        return set()
    path = Path(db_path)
    if not path.exists() or not path.is_file():
        return set()
    try:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    except (sqlite3.Error, OSError):
        return set()
    try:
        has_table = conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='youtube_videos';"
        ).fetchone()[0]
        if not has_table:
            return set()
        rows = conn.execute("SELECT video_id FROM youtube_videos;").fetchall()
    except sqlite3.Error:
        return set()
    finally:
        conn.close()

    known: set[str] = set()
    for row in rows:
        vid = extract_youtube_video_id(str(row[0] or ""))
        if vid:
            known.add(vid)
    return known


def _resolve_manifest_video_id(
    payload: dict[str, Any],
    parent_folder_name: Optional[str],
    known_video_ids: Optional[Iterable[str]] = None,
) -> Optional[str]:
    """依 manifest 內容、上層資料夾結構與已知 YouTube ID 後備比對解析 11 碼 video_id。"""
    for field in ("source", "video_id"):
        vid = extract_youtube_video_id(str(payload.get(field) or ""))
        if vid:
            return vid

    if not parent_folder_name:
        return None

    parsed = parse_highlight_filename(parent_folder_name)
    src_vids = parsed.get("source_video_ids") or []
    if len(src_vids) == 1:
        return str(src_vids[0])
    if len(src_vids) > 1:
        print(
            f"  [WARN] 資料夾 {parent_folder_name!r} 對應多段影片 {src_vids} 且 manifest 缺少 source，"
            "拒絕猜測 video_id 以防張冠李戴",
            flush=True,
        )
        return None

    # 後備：僅在結構化解析完全無命中且有提供已知 ID 集合時，進行精準邊界掃描
    if known_video_ids is not None:
        search_text = str(parsed.get("raw_norm") or parent_folder_name)
        matched_known: list[str] = []
        seen_known: set[str] = set()
        for raw_kvid in known_video_ids:
            kvid = extract_youtube_video_id(str(raw_kvid or ""))
            if not kvid or kvid in seen_known:
                continue
            seen_known.add(kvid)
            if re.search(rf"(?<![A-Za-z0-9-]){re.escape(kvid)}(?![A-Za-z0-9-])", search_text):
                matched_known.append(kvid)
        if len(matched_known) == 1:
            return matched_known[0]
        if len(matched_known) > 1:
            matched_known.sort()
            print(
                f"  [WARN] 資料夾 {parent_folder_name!r} 命中多筆已知影片 {matched_known} 且 manifest 缺少 source，"
                "拒絕猜測 video_id 以防張冠李戴",
                flush=True,
            )
            return None

    return None


def sync_gemini_manifests(
    drive_service: Any = None,
    folder_id: Optional[str] = None,
    subfolder: Optional[str] = None,
    local_dir: Optional[Path | str] = None,
    scan_subfolders: bool = False,
    manifest_cache_dir: Path | str = DEFAULT_MANIFEST_CACHE_DIR,
    dry_run: bool = False,
    db_path: Optional[Path | str] = None,
    known_video_ids: Optional[Iterable[str]] = None,
) -> dict[str, Any]:
    """增量同步 Google Drive 或本機目錄之 `pa_clips_manifest.json` 至本地快取。"""
    cache_dir = Path(manifest_cache_dir)
    index_path = cache_dir / MANIFEST_INDEX_FILENAME

    resolved_known_vids: Optional[set[str]] = None
    if known_video_ids is not None:
        resolved_known_vids = {
            vid for raw in known_video_ids if (vid := extract_youtube_video_id(str(raw or "")))
        }
    elif db_path is not None:
        resolved_known_vids = _load_known_youtube_video_ids(db_path)

    if local_dir is not None:
        candidates = list_local_manifest_files(local_dir, scan_subfolders=scan_subfolders)
    else:
        resolved_folder_id = (folder_id or os.environ.get("GDRIVE_HIGHLIGHTS_FOLDER_ID") or "").strip()
        if not resolved_folder_id:
            raise RuntimeError(
                "未指定 Google Drive 來源資料夾 ID（請設定 GDRIVE_HIGHLIGHTS_FOLDER_ID 或傳入 --folder-id / --local-dir）。"
            )
        if drive_service is None:
            drive_service, _ = build_drive_and_youtube_services(need_drive=True, need_youtube=False)
        candidates = list_drive_manifest_files(
            drive_service,
            folder_id=resolved_folder_id,
            subfolder_name=subfolder,
        )

    index_data = load_manifest_index(index_path)
    files_index: dict[str, dict[str, Any]] = index_data["files"]
    seen_video_mtime: dict[str, tuple[str, str]] = {}

    summary: dict[str, Any] = {
        "found": len(candidates),
        "synced": 0,
        "unchanged": 0,
        "invalid": 0,
        "dry_run": 0,
        "synced_paths": [],
    }
    print(f"[INFO] Manifest 掃描完成：共發現 {len(candidates)} 份 pa_clips_manifest.json")

    if not candidates:
        return summary

    index_dirty = False
    for item in candidates:
        fid = str(item["drive_file_id"])
        parent_name = item.get("parent_folder_name")
        label = f"{parent_name}/{item['file_name']}" if parent_name else item["file_name"]
        indexed = files_index.get(fid)

        if _is_manifest_unchanged(item, indexed, cache_dir):
            summary["unchanged"] += 1
            continue

        if dry_run:
            summary["dry_run"] += 1
            print(f"  [DRY-RUN] 偵測到新或異動 manifest：{label}")
            continue

        try:
            if item["source_type"] == "local":
                raw_text = Path(item["local_path"]).read_text(encoding="utf-8")
            else:
                with tempfile.TemporaryDirectory(prefix="pirates_mf_") as tmp_dir:
                    tmp_file = Path(tmp_dir) / item["file_name"]
                    download_drive_file(drive_service, fid, tmp_file)
                    raw_text = tmp_file.read_text(encoding="utf-8")
            payload = json.loads(raw_text)
        except Exception as err:
            summary["invalid"] += 1
            print(f"  [WARN] 讀取或解析 manifest 失敗（{label}）：{err}")
            continue

        if not isinstance(payload, dict) or not isinstance(payload.get("clips"), list):
            summary["invalid"] += 1
            print(f"  [WARN] manifest 結構不合法（缺少 clips 清單），已略過：{label}")
            continue

        video_id = _resolve_manifest_video_id(
            payload,
            parent_name,
            known_video_ids=resolved_known_vids,
        )
        if not video_id:
            summary["invalid"] += 1
            print(f"  [WARN] 無法解析 11 碼 YouTube video_id，已略過：{label}")
            continue

        cur_mtime = str(item.get("modified_time") or "")
        if video_id in seen_video_mtime:
            prev_mtime, prev_label = seen_video_mtime[video_id]
            print(f"  [WARN] 雲端重複存在 video_id={video_id} 之 manifest（{prev_label} vs {label}）")
            if cur_mtime and prev_mtime and cur_mtime <= prev_mtime:
                print(f"  [WARN] 較舊版本已略過：{label}")
                continue
        seen_video_mtime[video_id] = (cur_mtime, label)

        # 寫入快取前強制執行白名單欄位去敏（剝除可能含主播口播未遮罩全名之聽寫與備註欄位）
        sanitized_payload = sanitize_manifest_payload(payload, resolved_video_id=video_id)
        dest_path = cache_dir / f"{video_id}.json"
        _atomic_write_json(dest_path, sanitized_payload)

        synced_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        files_index[fid] = {
            "drive_file_id": fid,
            "video_id": video_id,
            "parent_folder_name": parent_name,
            "size_bytes": item.get("size_bytes"),
            "modified_time": item.get("modified_time"),
            "md5_checksum": item.get("md5_checksum"),
            "synced_at": synced_at,
        }
        index_data["updated_at"] = synced_at
        index_dirty = True
        summary["synced"] += 1
        summary["synced_paths"].append(str(dest_path))
        print(f"  [MANIFEST] 已快取 {label} -> {dest_path}")

    if index_dirty:
        save_manifest_index(index_path, index_data)

    return summary


def _run_manifest_import_step(
    manifest_cache_dir: Path | str,
    db_path: Path | str,
) -> dict[str, int]:
    """於需要時延遲呼叫 import_gemini_manifest 執行批次秒數校準。"""
    from src.import_gemini_manifest import run_import

    print("\n>>> 執行 Gemini Manifest 片段秒數校準 (import_gemini_manifest.py)...")
    import_summaries = run_import(
        [Path(manifest_cache_dir)],
        db_path=db_path,
        apply=True,
        allow_empty=True,
        continue_on_error=True,
    )
    return {
        "matches": len(import_summaries),
        "updates": sum(len(s.updates) for s in import_summaries if s.match_id > 0),
    }


def download_drive_file(drive_service: Any, file_id: str, dest_path: Path) -> Path:
    """以 16 MB 分塊串流下載 Google Drive 檔案至暫存路徑。"""
    if MediaIoBaseDownload is None:
        raise RuntimeError("尚未安裝 google-api-python-client")

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    request = drive_service.files().get_media(fileId=file_id, supportsAllDrives=True)
    with open(dest_path, mode="wb") as fh:
        downloader = MediaIoBaseDownload(fh, request, chunksize=CHUNK_SIZE_BYTES)
        done = False
        while not done:
            status, done = downloader.next_chunk()
            if status is not None:
                pct = int(status.progress() * 100)
                print(f"    下載進度: {pct}%", flush=True)
    return dest_path


def _extract_http_error_reasons(err: Exception) -> tuple[Optional[int], list[str]]:
    status_code: Optional[int] = None
    reasons: list[str] = []
    resp = getattr(err, "resp", None)
    if resp is not None:
        status_code = getattr(resp, "status", None)
    content = getattr(err, "content", None)
    if content:
        try:
            payload = json.loads(content.decode("utf-8", errors="ignore"))
            for item in payload.get("error", {}).get("errors", []):
                r = item.get("reason")
                if r:
                    reasons.append(str(r))
        except Exception:
            pass
    return status_code, reasons


def upload_video_to_youtube(
    youtube_service: Any,
    file_path: Path,
    title: str,
    description: str,
    privacy_status: str = "unlisted",
) -> dict[str, Any]:
    """使用 YouTube Data API v3 Resumable Upload (16 MB 分塊 + 指數退避重試) 上傳影片。"""
    if MediaFileUpload is None:
        raise RuntimeError("尚未安裝 google-api-python-client")

    body = {
        "snippet": {
            "title": title,
            "description": description,
            "categoryId": "17",  # Sports
        },
        "status": {
            "privacyStatus": privacy_status,
            "selfDeclaredMadeForKids": False,
        },
    }
    media = MediaFileUpload(
        str(file_path),
        mimetype="video/*",
        chunksize=CHUNK_SIZE_BYTES,
        resumable=True,
    )
    request = youtube_service.videos().insert(
        part="snippet,status",
        body=body,
        media_body=media,
    )

    response: Optional[dict[str, Any]] = None
    retry = 0
    while response is None:
        try:
            status, response = request.next_chunk()
            if status is not None:
                pct = int(status.progress() * 100)
                print(f"    上傳進度: {pct}%", flush=True)
        except HttpError as err:
            status_code, reasons = _extract_http_error_reasons(err)
            if status_code == 403 and any(
                r in ("quotaExceeded", "uploadLimitExceeded", "dailyLimitExceeded")
                for r in reasons
            ):
                raise QuotaExceededError(
                    f"YouTube API 每日配額或上傳上限已滿 (HTTP 403, reasons={reasons})"
                ) from err
            if status_code in RETRIABLE_STATUS_CODES and retry < MAX_RETRIES:
                retry += 1
                sleep_sec = (2**retry) + random.uniform(0.0, 1.0)
                print(
                    f"    [WARN] YouTube API 暫時錯誤 (HTTP {status_code})，"
                    f"{sleep_sec:.1f}s 後第 {retry}/{MAX_RETRIES} 次重試...",
                    flush=True,
                )
                time.sleep(sleep_sec)
                continue
            raise
        except (OSError, TimeoutError) as err:
            if retry < MAX_RETRIES:
                retry += 1
                sleep_sec = (2**retry) + random.uniform(0.0, 1.0)
                print(
                    f"    [WARN] 上傳連線中斷 ({err})，{sleep_sec:.1f}s 後第 {retry}/{MAX_RETRIES} 次重試...",
                    flush=True,
                )
                time.sleep(sleep_sec)
                continue
            raise

    actual_privacy = response.get("status", {}).get("privacyStatus", privacy_status)
    if privacy_status == "unlisted" and actual_privacy == "private":
        print(
            "    [WARN] 偵測到 Google Cloud 專案尚未通過 YouTube API 審核，"
            "YouTube 已將上傳影片強制鎖定為 private（僅頻道本人可見）。"
            "資料庫與看板仍會完成寫入，請於 YouTube Studio 手動切為不公開或申請專案審核。",
            flush=True,
        )

    return response


def ensure_youtube_playlist(
    youtube_service: Any,
    title: str = "Pirates Player Reels",
    privacy_status: str = "unlisted",
    description: str = "",
) -> Optional[str]:
    """依標題查找授權頻道既有播放清單；不存在時自動建立並回傳 playlist_id。

    API 失敗（例如配額上限或權限不足）僅印出警示並回傳 None，絕不中斷上傳與登記流程。
    """
    target_title = (title or "").strip()
    if youtube_service is None or not target_title:
        return None
    try:
        page_token: Optional[str] = None
        while True:
            resp = (
                youtube_service.playlists()
                .list(
                    part="snippet,status",
                    mine=True,
                    maxResults=50,
                    pageToken=page_token,
                )
                .execute()
            )
            items = resp.get("items") or [] if isinstance(resp, dict) else []
            for item in items:
                if not isinstance(item, dict):
                    continue
                snippet = item.get("snippet") or {}
                item_title = str(snippet.get("title") or "").strip()
                if item_title == target_title and item.get("id"):
                    return str(item["id"])
            page_token = resp.get("nextPageToken") if isinstance(resp, dict) else None
            if not page_token:
                break

        created = (
            youtube_service.playlists()
            .insert(
                part="snippet,status",
                body={
                    "snippet": {
                        "title": target_title,
                        "description": (description or "台中小海盜個人精華影片播放清單").strip(),
                    },
                    "status": {
                        "privacyStatus": (privacy_status or "unlisted").strip() or "unlisted",
                    },
                },
            )
            .execute()
        )
        new_id = str(created.get("id") or "").strip() if isinstance(created, dict) else ""
        if new_id:
            print(f"    [INFO] 已自動建立 YouTube 播放清單：{target_title} [ID: {new_id}]", flush=True)
            return new_id
        return None
    except Exception as err:
        print(f"    [WARN] 查找或建立播放清單 ({target_title}) 失敗，不影響主紀錄：{err}", flush=True)
        return None


def add_video_to_playlist(
    youtube_service: Any,
    playlist_id: str,
    video_id: str,
) -> bool:
    """將已上傳之 YouTube 影片加入指定播放清單。"""
    try:
        youtube_service.playlistItems().insert(
            part="snippet",
            body={
                "snippet": {
                    "playlistId": playlist_id,
                    "resourceId": {
                        "kind": "youtube#video",
                        "videoId": video_id,
                    },
                }
            },
        ).execute()
        return True
    except Exception as err:
        print(f"    [WARN] 加入播放清單 ({playlist_id}) 失敗，不影響主紀錄：{err}", flush=True)
        return False


def ensure_drive_uploaded_folder(drive_service: Any, parent_folder_id: str) -> str:
    """查詢或建立同目錄下的 uploaded/ 子資料夾並回傳其 folder_id。"""
    query = (
        f"'{_escape_drive_q(parent_folder_id)}' in parents "
        f"and name = 'uploaded' and mimeType = '{FOLDER_MIME}' and trashed = false"
    )
    resp = (
        drive_service.files()
        .list(
            q=query,
            spaces="drive",
            fields="files(id, name)",
            pageSize=10,
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
        )
        .execute()
    )
    files = resp.get("files", [])
    if files:
        return str(files[0]["id"])

    created = (
        drive_service.files()
        .create(
            body={
                "name": "uploaded",
                "mimeType": FOLDER_MIME,
                "parents": [parent_folder_id],
            },
            fields="id",
            supportsAllDrives=True,
        )
        .execute()
    )
    return str(created["id"])


def move_drive_file_to_uploaded(
    drive_service: Any,
    file_id: str,
    parent_folder_id: str,
) -> str:
    """將已上傳完成的 Google Drive 來源影片移動至同層 uploaded/ 子資料夾。"""
    uploaded_folder_id = ensure_drive_uploaded_folder(drive_service, parent_folder_id)
    drive_service.files().update(
        fileId=file_id,
        addParents=uploaded_folder_id,
        removeParents=parent_folder_id,
        fields="id, parents",
        supportsAllDrives=True,
    ).execute()
    return uploaded_folder_id


def move_local_file_to_uploaded(file_path: Path) -> Path:
    """將本機來源影片移至同目錄下的 uploaded/ 子資料夾。"""
    uploaded_dir = file_path.parent / "uploaded"
    uploaded_dir.mkdir(parents=True, exist_ok=True)
    dest = uploaded_dir / file_path.name
    shutil.move(str(file_path), str(dest))
    return dest


def _is_already_registered(
    item: dict[str, Any],
    registered_drive_ids: set[str],
    registered_file_names: set[str],
) -> bool:
    did = item.get("drive_file_id")
    if did and did in registered_drive_ids:
        return True
    if item.get("source_type") == "local" and item.get("file_name") in registered_file_names:
        return True
    return False


def _col_index_to_a1(index: int) -> str:
    """將 0-based 欄索引轉為 Excel/Sheets 欄字母（0 -> A, 16 -> Q, 17 -> R）。"""
    result = ""
    num = index + 1
    while num > 0:
        num, rem = divmod(num - 1, 26)
        result = chr(65 + rem) + result
    return result


def _extract_all_yt_ids_from_cell(raw_value: str) -> set[str]:
    """從儲存格內容萃取所有 11 碼 YouTube video_id（支援逗號分隔與 youtube_url_2）。"""
    ids: set[str] = set()
    text = (raw_value or "").strip()
    if not text:
        return ids
    for token in re.split(r"[\s,;]+", text):
        vid = extract_youtube_video_id(token)
        if vid:
            ids.add(vid)
    for m in _YOUTUBE_ID_IN_URL_RE.finditer(text):
        ids.add(m.group(1))
    return ids


def build_sheets_service(creds: Any = None) -> Any:
    """建置 Google Sheets API v4 服務客戶端（需含 spreadsheets scope）。"""
    if build is None:
        raise RuntimeError(
            "尚未安裝 google-api-python-client，請執行: pip install -r requirements-highlights.txt"
        )
    resolved_creds = creds or build_google_credentials(
        scopes=SHEETS_SCOPES,
        token_env_name="GOOGLE_REFRESH_TOKEN",
    )
    return build("sheets", "v4", credentials=resolved_creds, cache_discovery=False)


def writeback_highlight_to_sheet(
    sheets_service: Any,
    spreadsheet_id: str,
    *,
    video_url: str,
    source_video_ids: Iterable[str] = (),
    official_game_id: Optional[str] = None,
    merge_status: str = "MERGED_UPLOADED",
    sheet_names: tuple[str, ...] = DEFAULT_QUEUE_SHEETS,
) -> Optional[dict[str, Any]]:
    """雙分頁聯掃回寫 Google Sheet Q/R 欄（優先 new_games_queue，次掃 baseball_pa_batch_queue）。"""
    target_yt_ids = {
        vid for raw in source_video_ids if (vid := extract_youtube_video_id(str(raw or "")))
    }
    target_game_id = str(official_game_id or "").strip()
    if not target_yt_ids and not target_game_id:
        return None

    for sheet_name in sheet_names:
        try:
            resp = (
                sheets_service.spreadsheets()
                .values()
                .get(spreadsheetId=spreadsheet_id, range=f"{sheet_name}!A1:R")
                .execute()
            )
        except Exception as err:
            print(f"  [WARN] 讀取工作表 {sheet_name} 失敗，跳過：{err}", flush=True)
            continue

        values = resp.get("values") or []
        if not values:
            continue
        header = [str(h or "").strip() for h in values[0]]
        col_index = {name: idx for idx, name in enumerate(header) if name}
        url_col = col_index.get("yt_highlight_url", 16)  # 預設 Q 欄
        status_col = col_index.get("merge_status", 17)  # 預設 R 欄

        for row_offset, row in enumerate(values[1:], start=2):
            row_yt_ids: set[str] = set()
            for col_name in ("yt_video_id", "youtube_url", "youtube_url_2"):
                c_idx = col_index.get(col_name)
                if c_idx is not None and c_idx < len(row):
                    row_yt_ids.update(_extract_all_yt_ids_from_cell(str(row[c_idx])))

            gid_idx = col_index.get("official_game_id")
            row_game_id = (
                str(row[gid_idx]).strip() if gid_idx is not None and gid_idx < len(row) else ""
            )

            matched = (bool(target_yt_ids) and bool(target_yt_ids & row_yt_ids)) or (
                bool(target_game_id) and row_game_id == target_game_id
            )
            if not matched:
                continue

            missing_url_header = url_col >= len(header) or not header[url_col]
            missing_status_header = status_col >= len(header) or not header[status_col]
            url_col_a1 = _col_index_to_a1(url_col)
            status_col_a1 = _col_index_to_a1(status_col)
            if missing_url_header and missing_status_header and status_col == url_col + 1:
                sheets_service.spreadsheets().values().update(
                    spreadsheetId=spreadsheet_id,
                    range=f"{sheet_name}!{url_col_a1}1:{status_col_a1}1",
                    valueInputOption="USER_ENTERED",
                    body={"values": [["yt_highlight_url", "merge_status"]]},
                ).execute()
            else:
                if missing_url_header:
                    sheets_service.spreadsheets().values().update(
                        spreadsheetId=spreadsheet_id,
                        range=f"{sheet_name}!{url_col_a1}1",
                        valueInputOption="USER_ENTERED",
                        body={"values": [["yt_highlight_url"]]},
                    ).execute()
                if missing_status_header:
                    sheets_service.spreadsheets().values().update(
                        spreadsheetId=spreadsheet_id,
                        range=f"{sheet_name}!{status_col_a1}1",
                        valueInputOption="USER_ENTERED",
                        body={"values": [["merge_status"]]},
                    ).execute()

            url_a1 = f"{sheet_name}!{url_col_a1}{row_offset}"
            status_a1 = f"{sheet_name}!{status_col_a1}{row_offset}"
            if status_col == url_col + 1:
                write_range = f"{url_a1}:{status_col_a1}{row_offset}"
                sheets_service.spreadsheets().values().update(
                    spreadsheetId=spreadsheet_id,
                    range=write_range,
                    valueInputOption="USER_ENTERED",
                    body={"values": [[video_url, merge_status]]},
                ).execute()
            else:
                for target_range, cell_val in ((url_a1, video_url), (status_a1, merge_status)):
                    sheets_service.spreadsheets().values().update(
                        spreadsheetId=spreadsheet_id,
                        range=target_range,
                        valueInputOption="USER_ENTERED",
                        body={"values": [[cell_val]]},
                    ).execute()

            job_id_idx = col_index.get("job_id", 0)
            job_id = str(row[job_id_idx]).strip() if job_id_idx < len(row) else ""
            return {"sheet_name": sheet_name, "row_index": row_offset, "job_id": job_id}

    return None


def _try_build_upload_chapters(
    conn: sqlite3.Connection,
    ev: Any,
    parsed: dict[str, Any],
    manifest_cache_dir: Path | str,
    durations_manifest_path: Path | str,
    video_path: Optional[Path] = None,
) -> Optional[dict[str, Any]]:
    """上傳前嘗試依 manifest 與 DB 產生合法 YouTube 章節（0 額外 videos.update 配額）。"""
    if ev is None:
        return None
    try:
        from src.clips_manifest import load_manifest_cache_by_video_id, normalize_half_label
        from tools.player_reel.chapters import (
            build_chapters,
            compute_chapter_content_hash,
            format_clip_chapter_label,
        )
        from tools.player_reel.models import is_coach_pitch_player
        from tools.player_reel.probe import read_mp4_duration_fast
    except Exception:
        return None

    try:
        match_ids = [int(r["id"]) for r in ev.match_rows]
        if not match_ids:
            return None

        manifests_by_vid = load_manifest_cache_by_video_id(Path(manifest_cache_dir))
        if not manifests_by_vid:
            return None

        # 收集對應之原直播 video_id
        candidate_vids: list[str] = list(parsed.get("source_video_ids") or [])
        has_mv = conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='match_videos';"
        ).fetchone()[0]
        if has_mv:
            placeholders = ",".join("?" for _ in match_ids)
            mv_rows = conn.execute(
                f"SELECT video_id FROM match_videos WHERE match_id IN ({placeholders});",
                match_ids,
            ).fetchall()
            for row in mv_rows:
                vid = str(row[0] or "").strip()
                if vid and vid not in candidate_vids:
                    candidate_vids.append(vid)

        raw_clips: list[dict[str, Any]] = []
        for vid in candidate_vids:
            entry = manifests_by_vid.get(vid)
            if entry is None:
                continue
            _, payload = entry
            for rc in payload.get("clips") or []:
                if isinstance(rc, dict):
                    raw_clips.append(rc)
        if not raw_clips:
            return None

        # 載入 DB 打席（遮罩姓名且排除教練拋打）
        placeholders = ",".join("?" for _ in match_ids)
        ev_rows = conn.execute(
            f"""
            SELECT match_id, inning, half_side, event_index, batter_uid, batter_name, event_text
            FROM match_events
            WHERE match_id IN ({placeholders}) AND event_type = 'pa'
            ORDER BY inning ASC, CASE WHEN half_side = 'TOP' THEN 0 ELSE 1 END ASC, event_index ASC;
            """,
            match_ids,
        ).fetchall()
        db_by_half: dict[tuple[int, str], list[dict[str, Any]]] = {}
        for row in ev_rows:
            uid = str(row[4] or "")
            bname = str(row[5] or "")
            if not uid or is_coach_pitch_player(uid, bname):
                continue
            hk = (int(row[1]), str(row[2]).upper())
            db_by_half.setdefault(hk, []).append(
                {"batter_uid": uid, "batter_name": bname, "event_text": str(row[6] or "")}
            )

        # 優先讀取時長側車檔累計偏移；無側車檔時依 manifest 片段長度按實測片長等比縮放
        seg_cum_by_pa: dict[str, float] = {}
        dm_path = Path(durations_manifest_path)
        if dm_path.exists():
            dm_data = json.loads(dm_path.read_text(encoding="utf-8-sig"))
            for mid in match_ids:
                g_entry = (dm_data.get("games") or {}).get(str(mid)) or {}
                segs = g_entry.get("segments") or {}
                order = g_entry.get("segment_order") or sorted(segs.keys())
                acc = 0.0
                for sname in order:
                    smeta = segs.get(sname) or {}
                    dur = float(smeta.get("duration_s") or 0.0)
                    for pid in smeta.get("pa_ids") or []:
                        pid_norm = re.sub(r"PA_?(\d+)", lambda m: f"PA_{int(m.group(1)):02d}", str(pid), flags=re.IGNORECASE)
                        seg_cum_by_pa.setdefault(pid_norm, acc)
                    acc += dur

        actual_video_dur = 0.0
        if video_path is not None and video_path.exists():
            fast_d = read_mp4_duration_fast(video_path)
            if fast_d is not None and fast_d > 0:
                actual_video_dur = float(fast_d)

        mf_durs = [
            max(1.0, float(rc.get("clip_end_sec") or 0.0) - float(rc.get("clip_start_sec") or 0.0))
            for rc in raw_clips
        ]
        mf_total = sum(mf_durs) or 1.0
        total_dur_s = actual_video_dur if actual_video_dur > 0 else mf_total
        scale = total_dur_s / mf_total

        half_cursor: dict[tuple[int, str], int] = {}
        chapter_segments: list[tuple[float, str]] = []
        acc_mf = 0.0
        for rc, raw_d in zip(raw_clips, mf_durs):
            raw_pa_id = str(rc.get("pa_id") or "")
            pa_norm = re.sub(r"PA_?(\d+)", lambda m: f"PA_{int(m.group(1)):02d}", raw_pa_id, flags=re.IGNORECASE)
            start_s = seg_cum_by_pa.get(pa_norm, acc_mf * scale)
            acc_mf += raw_d

            hk = normalize_half_label(str(rc.get("inning_half_guess") or rc.get("inning_half") or ""))
            inn_label = f"{hk[0]}{'上' if hk[1] == 'TOP' else '下'}" if hk else ""
            masked_name = ""
            if hk and hk in db_by_half:
                cur_idx = half_cursor.get(hk, 0)
                if cur_idx < len(db_by_half[hk]):
                    masked_name = db_by_half[hk][cur_idx]["batter_name"]
                    half_cursor[hk] = cur_idx + 1
            ev_label = str(rc.get("result_short") or rc.get("official_result_zh") or "PA").strip()
            lbl = format_clip_chapter_label(inn_label, masked_name, ev_label)
            if lbl:
                chapter_segments.append((start_s, lbl))

        entries, chapter_text, valid, _warnings = build_chapters(
            chapter_segments,
            total_duration_s=total_dur_s,
        )
        if not valid:
            return None
        return {
            "chapter_text": chapter_text,
            "chapter_count": len(entries),
            "content_hash": compute_chapter_content_hash(chapter_text),
            "match_ids": [str(m) for m in match_ids],
        }
    except Exception:
        return None


def _record_chapter_state_entry(
    state_path: Path | str,
    video_id: str,
    chapter_info: dict[str, Any],
) -> None:
    """上傳夾帶章節成功後，原子更新 `data/yt_chapter_backfill_state.json`。"""
    path = Path(state_path)
    state: dict[str, Any] = {"schema_version": "1.0", "updated_at": None, "videos": {}}
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, dict):
                state = loaded
                state.setdefault("schema_version", "1.0")
                if not isinstance(state.get("videos"), dict):
                    state["videos"] = {}
        except (OSError, json.JSONDecodeError):
            pass
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    state["updated_at"] = now_iso
    state["videos"][str(video_id)] = {
        "match_ids": list(chapter_info["match_ids"]),
        "chapter_count": int(chapter_info["chapter_count"]),
        "content_hash": str(chapter_info["content_hash"]),
        "status": "uploaded_with_chapters",
        "updated_at": now_iso,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp.write_text(
        json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    os.replace(tmp, path)


def sync_highlights(
    folder_id: Optional[str] = None,
    subfolder: Optional[str] = None,
    local_dir: Optional[Path | str] = None,
    scan_subfolders: bool = False,
    playlist_id: Optional[str] = None,
    privacy_status: str = "unlisted",
    max_uploads: int = DEFAULT_MAX_UPLOADS,
    dry_run: bool = False,
    run_match: bool = True,
    db_path: Path | str = DEFAULT_DB_PATH,
    cache_path: Path | str = DEFAULT_HIGHLIGHTS_CACHE_PATH,
    drive_service: Any = None,
    youtube_service: Any = None,
    sync_manifests: bool = True,
    manifests_only: bool = False,
    manifest_cache_dir: Path | str = DEFAULT_MANIFEST_CACHE_DIR,
    import_manifests: bool = False,
    auto_merge: bool = False,
    merge_min_stable_sec: float = 0.0,
    writeback_sheet: bool = False,
    sheet_id: Optional[str] = None,
    sheets_service: Any = None,
    include_chapters: bool = True,
    chapter_state_path: Path | str = DEFAULT_CHAPTER_STATE_PATH,
    durations_manifest_path: Path | str = DEFAULT_DURATIONS_MANIFEST_PATH,
) -> dict[str, Any]:
    """執行賽事精華影片偵測、標題組裝、上傳 YouTube、原子寫入註冊表與移入 uploaded/。"""
    _load_env_if_available()

    resolved_folder_id = (folder_id or os.environ.get("GDRIVE_HIGHLIGHTS_FOLDER_ID") or "").strip()
    resolved_playlist_id = (
        playlist_id or os.environ.get("YOUTUBE_HIGHLIGHTS_PLAYLIST_ID") or ""
    ).strip() or None
    resolved_sheet_id = (sheet_id or os.environ.get("GDRIVE_BATCH_QUEUE_SHEET_ID") or "").strip() or None

    use_local = local_dir is not None
    if not use_local and not resolved_folder_id:
        raise RuntimeError(
            "未指定 Google Drive 來源資料夾 ID（請設定 GDRIVE_HIGHLIGHTS_FOLDER_ID 或傳入 --folder-id / --local-dir）。"
        )

    # 1. 視模式與 dry-run 決定需要建置哪些 Google API 服務（支援雙 Token 品牌帳戶）
    if use_local:
        if not dry_run and not manifests_only and youtube_service is None:
            _, youtube_service = build_drive_and_youtube_services(need_drive=False, need_youtube=True)
    else:
        need_yt = not dry_run and not manifests_only and youtube_service is None
        need_dr = drive_service is None
        if need_dr or need_yt:
            dr_built, yt_built = build_drive_and_youtube_services(need_drive=need_dr, need_youtube=need_yt)
            if drive_service is None:
                drive_service = dr_built
            if youtube_service is None:
                youtube_service = yt_built

    manifest_summary: Optional[dict[str, Any]] = None
    if sync_manifests or manifests_only:
        manifest_summary = sync_gemini_manifests(
            drive_service=drive_service,
            folder_id=resolved_folder_id,
            subfolder=subfolder,
            local_dir=local_dir,
            scan_subfolders=scan_subfolders,
            manifest_cache_dir=manifest_cache_dir,
            dry_run=dry_run,
            db_path=db_path,
        )

    if manifests_only:
        summary: dict[str, Any] = {
            "found": 0,
            "skipped": 0,
            "uploaded": 0,
            "quota_exceeded": False,
            "dry_run": dry_run,
            "results": [],
            "manifests": manifest_summary,
        }
        if not dry_run and import_manifests:
            summary["manifest_import"] = _run_manifest_import_step(manifest_cache_dir, db_path)
        return summary

    # 1.5 選配：列舉待上傳影片前先自動補位合併未合併的多段精華
    merge_summary: Optional[dict[str, Any]] = None
    if auto_merge:
        from src.highlights_merge import merge_highlights

        print("\n>>> 執行自動補位無損合併 (highlights_merge.py)...", flush=True)
        merge_summary = merge_highlights(
            local_dir=local_dir,
            scan_subfolders=scan_subfolders,
            folder_id=resolved_folder_id if not use_local else None,
            subfolder=subfolder,
            drive_service=drive_service if not use_local else None,
            min_stable_sec=merge_min_stable_sec,
            dry_run=dry_run,
        )

    if not dry_run and youtube_service is not None:
        _log_target_youtube_channel(youtube_service)

    # 2. 列舉來源影片檔案
    if use_local:
        candidates = list_local_highlight_files(local_dir, scan_subfolders=scan_subfolders)
    else:
        candidates = list_drive_highlight_files(
            drive_service,
            folder_id=resolved_folder_id,
            subfolder_name=subfolder,
        )

    cache_data = load_highlights_cache(cache_path)
    videos_map: dict[str, dict[str, Any]] = cache_data["videos"]
    registered_drive_ids = {
        str(v["drive_file_id"])
        for v in videos_map.values()
        if v.get("drive_file_id")
    }
    registered_file_names = {
        str(v["drive_file_name"])
        for v in videos_map.values()
        if v.get("drive_file_name")
    }

    init_db(db_path)
    conn = get_db_connection(db_path)
    try:
        events = load_match_events(conn)
        summary: dict[str, Any] = {
            "found": len(candidates),
            "skipped": 0,
            "uploaded": 0,
            "quota_exceeded": False,
            "dry_run": dry_run,
            "results": [],
            "manifests": manifest_summary,
            "merge": merge_summary,
        }

        print(f"[INFO] 掃描完成：共發現 {len(candidates)} 支待檢查精華影片（上限 {max_uploads} 支）")

        for item in candidates:
            file_name = item["file_name"]
            parent_folder_name = item.get("parent_folder_name")

            if _is_already_registered(item, registered_drive_ids, registered_file_names):
                summary["skipped"] += 1
                print(f"  [SKIP] 已登記於註冊表，略過重複上傳：{file_name}")
                continue

            if not dry_run and summary["uploaded"] >= max_uploads:
                print(f"[INFO] 已達本次上傳上限 (--max-uploads={max_uploads})，停止後續上傳。")
                break

            match_res = resolve_highlight_event(
                conn,
                file_name=file_name,
                parent_folder_name=parent_folder_name,
                events=events,
            )
            ev = match_res["event"]
            parsed = match_res["parsed"]
            yt_title, yt_desc = build_highlight_youtube_metadata(file_name, ev, parsed)

            chapter_info: Optional[dict[str, Any]] = None
            if include_chapters:
                local_vid_path = Path(item["local_path"]) if use_local else None
                chapter_info = _try_build_upload_chapters(
                    conn,
                    ev,
                    parsed,
                    manifest_cache_dir=manifest_cache_dir,
                    durations_manifest_path=durations_manifest_path,
                    video_path=local_vid_path,
                )
                if chapter_info is not None:
                    from tools.player_reel.chapters import upsert_chapter_block

                    candidate_desc = upsert_chapter_block(yt_desc, chapter_info["chapter_text"])
                    if len(candidate_desc) <= 5000:
                        yt_desc = candidate_desc
                    else:
                        chapter_info = None

            size_mb = (item["size_bytes"] / (1024 * 1024)) if item.get("size_bytes") else 0.0
            match_desc = (
                f"{match_res['status']} ({match_res['tier']}, {match_res['note']})"
                + (
                    f" -> match_id={[r['id'] for r in ev.match_rows]} "
                    f"[{ev.match_date_iso} {ev.match_time or ''} {ev.away_team} vs {ev.home_team}]"
                    if ev
                    else ""
                )
            )
            print(f"\n  - 檔案: {file_name} ({size_mb:.1f} MB)")
            if parent_folder_name:
                print(f"    資料夾: {parent_folder_name}")
            print(f"    配對預覽: {match_desc}")
            print(f"    自動標題: {yt_title}")
            print(f"    隱私設定: {privacy_status}")

            if dry_run:
                summary["results"].append(
                    {
                        "file_name": file_name,
                        "status": "dry_run",
                        "match_status": match_res["status"],
                        "tier": match_res["tier"],
                        "match_ids": [r["id"] for r in ev.match_rows] if ev else [],
                        "title": yt_title,
                        "description": yt_desc,
                    }
                )
                continue

            # 3. 正式下載（若為 Drive 模式）並上傳至 YouTube
            try:
                if use_local:
                    src_path = Path(item["local_path"])
                    yt_resp = upload_video_to_youtube(
                        youtube_service,
                        file_path=src_path,
                        title=yt_title,
                        description=yt_desc,
                        privacy_status=privacy_status,
                    )
                else:
                    with tempfile.TemporaryDirectory(prefix="pirates_hl_") as tmp_dir:
                        tmp_file = Path(tmp_dir) / file_name
                        print("    正在從 Google Drive 分塊串流下載暫存...", flush=True)
                        download_drive_file(drive_service, item["drive_file_id"], tmp_file)
                        print("    正在分塊續傳至 YouTube...", flush=True)
                        yt_resp = upload_video_to_youtube(
                            youtube_service,
                            file_path=tmp_file,
                            title=yt_title,
                            description=yt_desc,
                            privacy_status=privacy_status,
                        )
            except QuotaExceededError as q_err:
                print(f"\n[WARN] {q_err}；已安全保留先前完成的紀錄，待下次配額重置再續傳。", flush=True)
                summary["quota_exceeded"] = True
                break

            video_id = str(yt_resp["id"])
            actual_privacy = yt_resp.get("status", {}).get("privacyStatus", privacy_status)
            channel_id = yt_resp.get("snippet", {}).get("channelId")
            uploaded_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

            if resolved_playlist_id:
                add_video_to_playlist(youtube_service, resolved_playlist_id, video_id)

            if chapter_info is not None:
                try:
                    _record_chapter_state_entry(chapter_state_path, video_id, chapter_info)
                except Exception as st_err:
                    print(f"    [WARN] 更新章節狀態檔失敗（不影響上傳主紀錄）：{st_err}", flush=True)

            # 4. 原子寫入 highlight_videos.json（防重複上傳第一道防線）
            videos_map[video_id] = {
                "video_id": video_id,
                "drive_file_id": item["drive_file_id"],
                "drive_file_name": file_name,
                "parent_folder_name": parent_folder_name,
                "channel_id": channel_id,
                "title": yt_title,
                "url": f"https://www.youtube.com/watch?v={video_id}",
                "privacy_status": actual_privacy,
                "duration_sec": None,
                "match_date_hint": parsed.get("match_date_iso"),
                "part_label": parsed.get("part_label"),
                "uploaded_at": uploaded_at,
            }
            cache_data["updated_at"] = uploaded_at
            save_highlights_cache(cache_path, cache_data)
            registered_drive_ids.add(str(item["drive_file_id"]))
            registered_file_names.add(file_name)

            # 5. 移動來源檔至 uploaded/ 子資料夾（防重複上傳第二道防線）
            try:
                if use_local:
                    moved_to = move_local_file_to_uploaded(Path(item["local_path"]))
                    print(f"    已完成並移至：{moved_to}", flush=True)
                else:
                    move_drive_file_to_uploaded(
                        drive_service,
                        file_id=item["drive_file_id"],
                        parent_folder_id=item["parent_folder_id"],
                    )
                    print("    已完成並移至 Google Drive uploaded/ 子資料夾。", flush=True)
            except Exception as move_err:
                print(
                    f"    [WARN] YouTube 上傳與註冊表已儲存，但移至 uploaded/ 失敗：{move_err}",
                    flush=True,
                )

            # 6. 選配回寫 Google Sheet 雙分頁 Q/R 欄（失敗僅告警，不影響上傳主紀錄）
            sheet_writeback_info: Optional[dict[str, Any]] = None
            if writeback_sheet and resolved_sheet_id:
                try:
                    if sheets_service is None:
                        sheets_service = build_sheets_service()
                    sheet_writeback_info = writeback_highlight_to_sheet(
                        sheets_service,
                        resolved_sheet_id,
                        video_url=f"https://www.youtube.com/watch?v={video_id}",
                        source_video_ids=parsed.get("source_video_ids") or [],
                        official_game_id=parsed.get("site_match_id"),
                        merge_status="MERGED_UPLOADED",
                    )
                    if sheet_writeback_info:
                        print(
                            f"    已回寫 Google Sheet：{sheet_writeback_info['sheet_name']} "
                            f"第 {sheet_writeback_info['row_index']} 列 (job_id={sheet_writeback_info['job_id']})",
                            flush=True,
                        )
                    else:
                        print("    [INFO] Google Sheet 雙分頁未命中對應列，略過回寫。", flush=True)
                except Exception as wb_err:
                    print(
                        f"    [WARN] 回寫 Google Sheet 失敗（不影響 YouTube 上傳與註冊表）：{wb_err}",
                        flush=True,
                    )

            summary["uploaded"] += 1
            summary["results"].append(
                {
                    "file_name": file_name,
                    "status": "uploaded",
                    "video_id": video_id,
                    "url": f"https://www.youtube.com/watch?v={video_id}",
                    "privacy_status": actual_privacy,
                    "title": yt_title,
                    "sheet_writeback": sheet_writeback_info,
                }
            )
    finally:
        conn.close()

    if not dry_run and run_match:
        print("\n>>> 執行賽事精華離線配對與 SQLite 回寫 (highlights_match.py)...")
        match_and_store_highlights(db_path=db_path, cache_path=cache_path)

    if not dry_run and import_manifests:
        summary["manifest_import"] = _run_manifest_import_step(manifest_cache_dir, db_path)

    return summary


def main() -> None:
    parser = argparse.ArgumentParser(
        description="台中小海盜 賽事精華影片自動上傳 YouTube 並同步工具"
    )
    parser.add_argument("--dry-run", action="store_true", help="僅掃描與預覽配對標題，不實際上傳與異動")
    parser.add_argument(
        "--max-uploads",
        type=int,
        default=DEFAULT_MAX_UPLOADS,
        help=f"單次最多上傳支數 (預設: {DEFAULT_MAX_UPLOADS})",
    )
    parser.add_argument(
        "--privacy",
        choices=["unlisted", "private", "public"],
        default="unlisted",
        help="YouTube 影片隱私設定 (預設: unlisted)",
    )
    parser.add_argument("--folder-id", type=str, help="Google Drive 來源資料夾 ID")
    parser.add_argument(
        "--subfolder",
        type=str,
        help="僅掃描指定名稱之 Google Drive 單一子資料夾（適合單場測試）",
    )
    parser.add_argument(
        "--local-dir",
        type=str,
        help="改由本機目錄掃描來源影片（如已掛載之 Google Drive 資料夾路徑）",
    )
    parser.add_argument(
        "--scan-subfolders",
        action="store_true",
        help="搭配 --local-dir 時一併掃描 1 層子資料夾（自動跳過 uploaded 與 mp4_segments）",
    )
    parser.add_argument("--playlist-id", type=str, help="選填：自動加入指定 YouTube 播放清單 ID")
    parser.add_argument("--db", type=str, default=str(DEFAULT_DB_PATH), help="SQLite 資料庫路徑")
    parser.add_argument(
        "--cache",
        type=str,
        default=str(DEFAULT_HIGHLIGHTS_CACHE_PATH),
        help="精華影片註冊表 JSON 路徑",
    )
    parser.add_argument("--no-match", action="store_true", help="上傳後不自動執行 highlights_match.py")
    parser.add_argument("--no-manifests", action="store_true", help="停用同步 pa_clips_manifest.json")
    parser.add_argument(
        "--manifests-only",
        action="store_true",
        help="僅同步雲端/本機 pa_clips_manifest.json 至快取，不上傳精華影片",
    )
    parser.add_argument(
        "--manifest-cache-dir",
        type=str,
        default=str(DEFAULT_MANIFEST_CACHE_DIR),
        help="Gemini Manifest 本地快取資料夾路徑",
    )
    parser.add_argument(
        "--import-manifests",
        action="store_true",
        help="非 dry-run 同步完成後連帶執行 import_gemini_manifest.py --apply 校準",
    )
    parser.add_argument(
        "--auto-merge",
        action="store_true",
        help="掃描待上傳精華影片前，先呼叫 highlights_merge.py 自動補位合併未合併場次",
    )
    parser.add_argument(
        "--merge-min-stable-sec",
        type=float,
        default=0.0,
        help="搭配 --auto-merge 時的防競態穩定性閘門秒數（預設 0 停用）",
    )
    parser.add_argument(
        "--writeback-sheet",
        action="store_true",
        help="上傳成功後雙分頁聯掃回寫 Google Sheet Q/R 欄（yt_highlight_url / merge_status）",
    )
    parser.add_argument(
        "--sheet-id",
        type=str,
        help="選填：指定批次佇列 Google Sheet ID（預設讀取環境變數 GDRIVE_BATCH_QUEUE_SHEET_ID）",
    )
    parser.add_argument(
        "--no-chapters",
        action="store_true",
        help="停用首次上傳時自動夾帶逐打席 YouTube 章節區塊",
    )
    parser.add_argument(
        "--chapter-state-file",
        type=str,
        default=str(DEFAULT_CHAPTER_STATE_PATH),
        help="YouTube 章節同步狀態檔路徑",
    )
    args = parser.parse_args()

    sync_highlights(
        folder_id=args.folder_id,
        subfolder=args.subfolder,
        local_dir=args.local_dir,
        scan_subfolders=args.scan_subfolders,
        playlist_id=args.playlist_id,
        privacy_status=args.privacy,
        max_uploads=args.max_uploads,
        dry_run=args.dry_run,
        run_match=not args.no_match,
        db_path=args.db,
        cache_path=args.cache,
        sync_manifests=not args.no_manifests,
        manifests_only=args.manifests_only,
        manifest_cache_dir=args.manifest_cache_dir,
        import_manifests=args.import_manifests,
        auto_merge=args.auto_merge,
        merge_min_stable_sec=args.merge_min_stable_sec,
        writeback_sheet=args.writeback_sheet,
        sheet_id=args.sheet_id,
        include_chapters=not args.no_chapters,
        chapter_state_path=args.chapter_state_file,
    )


if __name__ == "__main__":
    main()
