#!/usr/bin/env python3
"""GitHub Actions / 雲端環境未開賽比賽影片編排與 Google Drive 同步引擎。

獨立於 `muse-unplayed-downloader/`，呼叫同目錄之 `scripts/unplayed_match_downloader.py`
搭配 `cookies.txt` ＋ `bgutil-ytdlp-pot-provider`（PO Token）執行下載與同場多連結合併，
並透過既有 Google OAuth 憑證（`src/highlights_sync.py`）將新片、合併檔、報告與
跨次持久化狀態同步至 Google Drive `pirates_baseball/videos`。
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.highlights_sync import (
    _escape_drive_q,
    _list_drive_children,
    build_drive_and_youtube_services,
)

SCRIPTS_DIR = Path(__file__).resolve().parent
DOWNLOADER_SCRIPT = SCRIPTS_DIR / "unplayed_match_downloader.py"
TAIPEI_TZ = timezone(timedelta(hours=8))
DRIVE_FOLDER_MIME = "application/vnd.google-apps.folder"
STATE_SUBFOLDER_NAME = "_state"
MIN_VALID_VIDEO_BYTES = 1 * 1024 * 1024  # 1 MB
RESUMABLE_CHUNK_BYTES = 16 * 1024 * 1024  # 16 MB
UPLOAD_MAX_RETRIES = 3

MANIFEST_FILENAME = "download_manifest.json"
REPORT_CSV_FILENAME = "unplayed_matches_report.csv"
LIVE_YT_CACHE_FILENAME = "live_yt_cache.json"
CHANNEL_PENDING_FILENAME = "channel_scan_pending.json"

_DATED_VID_RE = re.compile(r"^\d{4}-\d{2}-\d{2}_([A-Za-z0-9_-]{11})\.mp4$", re.IGNORECASE)
_PLAIN_VID_RE = re.compile(r"^([A-Za-z0-9_-]{11})\.mp4$", re.IGNORECASE)
_BRACKET_VID_RE = re.compile(r"\[([A-Za-z0-9_-]{11})\]\.mp4$", re.IGNORECASE)

_AUTH_OR_BOT_KEYWORDS = (
    "sign in to confirm",
    "not a bot",
    "http error 403",
    "forbidden",
    "cookies",
    "login required",
)
_FORMAT_DEGRADED_KEYWORDS = (
    "360p 合併格式",
    "requested format is not available",
    "only images are available",
)


def sanitize_secret(text: str, secrets: Iterable[Optional[str]]) -> str:
    """遮罩輸出中的機密字串，防止 Cookie 或 Token 外洩至日誌與告警檔。"""
    masked = text
    for sec in secrets:
        if sec:
            masked = masked.replace(sec, "***REDACTED***")
    return masked


def extract_video_id_from_filename(filename: str) -> Optional[str]:
    """從 Drive 影片檔名萃取 11 碼 YouTube video_id。

    支援格式：
    - `YYYY-MM-DD_<video_id>.mp4`
    - `<video_id>.mp4`
    - `<任意標題> [<video_id>].mp4`
    """
    name = (filename or "").strip()
    if not name.lower().endswith(".mp4"):
        return None
    for pat in (_DATED_VID_RE, _PLAIN_VID_RE, _BRACKET_VID_RE):
        match = pat.search(name)
        if match:
            return match.group(1)
    return None


def _list_drive_children_with_links(drive_service: Any, parent_id: str) -> list[dict[str, Any]]:
    """列舉 Drive 資料夾子項目（包含 webViewLink），若舊 Mock 不相容則退回共用函式。"""
    items: list[dict[str, Any]] = []
    page_token: Optional[str] = None
    query = f"'{_escape_drive_q(parent_id)}' in parents and trashed = false"
    try:
        while True:
            resp = (
                drive_service.files()
                .list(
                    q=query,
                    spaces="drive",
                    fields=(
                        "nextPageToken, files(id, name, mimeType, size, "
                        "parents, createdTime, modifiedTime, webViewLink)"
                    ),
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
    except TypeError:
        return _list_drive_children(drive_service, parent_id)


def fetch_drive_existing_inventory(drive_service: Any, folder_id: str) -> dict[str, Any]:
    """掃描 Google Drive 影片資料夾，整理防重清單與既有檔案索引。"""
    children = _list_drive_children_with_links(drive_service, folder_id)
    video_ids: set[str] = set()
    filename_sizes: dict[str, int] = {}
    files_by_name: dict[str, dict[str, Any]] = {}
    state_folder_id: Optional[str] = None

    for item in children:
        name = str(item.get("name") or "").strip()
        mime = str(item.get("mimeType") or "")
        file_id = str(item.get("id") or "")
        if not name or not file_id:
            continue
        if mime == DRIVE_FOLDER_MIME:
            if name == STATE_SUBFOLDER_NAME:
                state_folder_id = file_id
            continue
        try:
            size_int = int(item.get("size") or 0)
        except (TypeError, ValueError):
            size_int = 0
        files_by_name[name] = {
            "id": file_id,
            "name": name,
            "size": size_int,
            "mimeType": mime,
            "webViewLink": item.get("webViewLink") or "",
        }
        if name.lower().endswith(".mp4") and size_int > MIN_VALID_VIDEO_BYTES:
            filename_sizes[name] = size_int
            vid = extract_video_id_from_filename(name)
            if vid:
                video_ids.add(vid)

    state_files_by_name: dict[str, dict[str, Any]] = {}
    if state_folder_id:
        for item in _list_drive_children_with_links(drive_service, state_folder_id):
            if str(item.get("mimeType") or "") == DRIVE_FOLDER_MIME:
                continue
            name = str(item.get("name") or "").strip()
            file_id = str(item.get("id") or "")
            if not name or not file_id:
                continue
            try:
                size_int = int(item.get("size") or 0)
            except (TypeError, ValueError):
                size_int = 0
            state_files_by_name[name] = {
                "id": file_id,
                "name": name,
                "size": size_int,
            }

    return {
        "video_ids": sorted(video_ids),
        "filename_sizes": filename_sizes,
        "files_by_name": files_by_name,
        "state_folder_id": state_folder_id,
        "state_files_by_name": state_files_by_name,
    }


def ensure_drive_subfolder(
    drive_service: Any,
    parent_id: str,
    name: str = STATE_SUBFOLDER_NAME,
) -> str:
    """查找或建立 Drive 子資料夾，回傳其 file_id。"""
    for item in _list_drive_children_with_links(drive_service, parent_id):
        if item.get("mimeType") == DRIVE_FOLDER_MIME and item.get("name") == name:
            return str(item["id"])
    created = (
        drive_service.files()
        .create(
            body={
                "name": name,
                "mimeType": DRIVE_FOLDER_MIME,
                "parents": [parent_id],
            },
            fields="id",
            supportsAllDrives=True,
        )
        .execute()
    )
    return str(created["id"])


def download_drive_file_to_path(drive_service: Any, file_id: str, dest_path: Path) -> Path:
    """自 Google Drive 下載單一小型設定／狀態檔至本機路徑。"""
    from googleapiclient.http import MediaIoBaseDownload

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    request = drive_service.files().get_media(fileId=file_id, supportsAllDrives=True)
    tmp_path = dest_path.with_suffix(dest_path.suffix + ".tmp")
    with open(tmp_path, "wb") as fp:
        downloader = MediaIoBaseDownload(fp, request, chunksize=4 * 1024 * 1024)
        done = False
        while not done:
            _, done = downloader.next_chunk()
    os.replace(tmp_path, dest_path)
    return dest_path


def pull_runtime_state_from_drive(
    drive_service: Any,
    inventory: dict[str, Any],
    work_dir: Path,
    output_dir: Path,
) -> dict[str, bool]:
    """前置拉回 manifest 與狀態快取檔至乾淨 Runner 工作目錄。"""
    pulled: dict[str, bool] = {}
    work_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)

    root_files = inventory.get("files_by_name") or {}
    state_files = inventory.get("state_files_by_name") or {}

    targets = [
        (root_files.get(MANIFEST_FILENAME), output_dir / MANIFEST_FILENAME, MANIFEST_FILENAME),
        (state_files.get(LIVE_YT_CACHE_FILENAME), work_dir / LIVE_YT_CACHE_FILENAME, LIVE_YT_CACHE_FILENAME),
        (state_files.get(CHANNEL_PENDING_FILENAME), work_dir / CHANNEL_PENDING_FILENAME, CHANNEL_PENDING_FILENAME),
    ]
    for meta, dest, key in targets:
        if not meta or not meta.get("id"):
            pulled[key] = False
            continue
        try:
            download_drive_file_to_path(drive_service, str(meta["id"]), dest)
            pulled[key] = True
            print(f"[+] 已自 Drive 拉回前置狀態檔：{key}", flush=True)
        except Exception as exc:
            pulled[key] = False
            print(f"[WARN] 拉回 {key} 失敗（略過不中斷）：{exc}", flush=True)
    return pulled


def _upload_or_update_file(
    drive_service: Any,
    parent_id: str,
    local_path: Path,
    *,
    existing_file_id: Optional[str] = None,
    resumable: bool = True,
    mime_type: Optional[str] = None,
    media_factory: Any = None,
) -> dict[str, Any]:
    """上傳新檔或覆蓋既有 Drive 檔案，內建暫時性錯誤指數退避重試。"""
    if media_factory is None:
        from googleapiclient.http import MediaFileUpload

        def _make_media() -> Any:
            guessed = mime_type or mimetypes.guess_type(local_path.name)[0] or "application/octet-stream"
            return MediaFileUpload(
                str(local_path),
                mimetype=guessed,
                chunksize=RESUMABLE_CHUNK_BYTES if resumable else -1,
                resumable=resumable,
            )

        media_factory = _make_media

    last_exc: Optional[Exception] = None
    for attempt in range(1, UPLOAD_MAX_RETRIES + 1):
        try:
            media = media_factory()
            if existing_file_id:
                req = drive_service.files().update(
                    fileId=existing_file_id,
                    media_body=media,
                    fields="id, name, size, webViewLink",
                    supportsAllDrives=True,
                )
            else:
                req = drive_service.files().create(
                    body={"name": local_path.name, "parents": [parent_id]},
                    media_body=media,
                    fields="id, name, size, webViewLink",
                    supportsAllDrives=True,
                )
            resp: Any = None
            if resumable and hasattr(req, "next_chunk"):
                while resp is None:
                    _, resp = req.next_chunk()
            else:
                resp = req.execute()
            return resp if isinstance(resp, dict) else {}
        except Exception as exc:
            last_exc = exc
            if attempt < UPLOAD_MAX_RETRIES:
                wait_s = 2 ** attempt
                print(
                    f"[WARN] 上傳 {local_path.name} 第 {attempt} 次失敗 ({exc})，"
                    f"等待 {wait_s}s 後重試...",
                    flush=True,
                )
                time.sleep(wait_s)
    assert last_exc is not None
    raise last_exc


def upload_new_and_merged_videos(
    drive_service: Any,
    folder_id: str,
    manifest: dict[str, Any],
    inventory: dict[str, Any],
    *,
    keep_local_files: bool = False,
    media_factory: Any = None,
) -> dict[str, Any]:
    """上傳 manifest 中 status == 'downloaded' 的新片與合併檔至 Google Drive。

    同步規則：
    - 嚴格略過 `merged_segment` 與 `downloaded_segment_pending_merge`。
    - 檔名不存在於 Drive → 新增上傳。
    - 帶 `merged_from` 且 Drive 同名檔大小與本機不同 → `files().update` 覆蓋成合併檔。
    - 上傳成功後刪除本機 `.mp4`（除非指定 `keep_local_files=True`）。
    """
    files_by_name = inventory.setdefault("files_by_name", {})
    stats: dict[str, Any] = {
        "uploaded": 0,
        "overwritten": 0,
        "skipped_drive_existing": 0,
        "skipped_segments": 0,
        "failed": 0,
        "items": [],
        "errors": [],
    }

    for rec in manifest.get("videos", []):
        status = str(rec.get("status") or "")
        if status in ("merged_segment", "downloaded_segment_pending_merge"):
            stats["skipped_segments"] += 1
            continue
        if status != "downloaded":
            continue

        local_str = str(rec.get("local_path") or "").strip()
        if not local_str:
            continue
        local_path = Path(local_str)
        if not local_path.is_file():
            stats["failed"] += 1
            msg = f"找不到待上傳本機檔：{local_path}"
            stats["errors"].append(msg)
            print(f"[ERROR] {msg}", flush=True)
            continue

        fname = local_path.name
        local_size = int(local_path.stat().st_size)
        is_merged = bool(rec.get("merged_from")) and len(rec.get("merged_from") or []) > 1
        existing_meta = files_by_name.get(fname)

        if existing_meta is not None:
            remote_size = int(existing_meta.get("size") or 0)
            if is_merged and remote_size != local_size:
                action = "overwrite_merged"
                existing_id = str(existing_meta["id"])
            else:
                stats["skipped_drive_existing"] += 1
                stats["items"].append(
                    {
                        "video_id": rec.get("video_id", ""),
                        "filename": fname,
                        "action": "skipped_existing",
                        "webViewLink": existing_meta.get("webViewLink", ""),
                    }
                )
                print(f"[*] 略過 Drive 已存在同名檔：{fname}", flush=True)
                continue
        else:
            action = "upload_new"
            existing_id = None

        try:
            resp = _upload_or_update_file(
                drive_service,
                folder_id,
                local_path,
                existing_file_id=existing_id,
                resumable=True,
                mime_type="video/mp4",
                media_factory=media_factory,
            )
            file_id = str(resp.get("id") or existing_id or "")
            web_link = str(resp.get("webViewLink") or "")
            files_by_name[fname] = {
                "id": file_id,
                "name": fname,
                "size": local_size,
                "mimeType": "video/mp4",
                "webViewLink": web_link,
            }
            if action == "overwrite_merged":
                stats["overwritten"] += 1
                print(f"[+] 已覆蓋更新合併檔：{fname} ({local_size / (1024 * 1024):.1f} MB)", flush=True)
            else:
                stats["uploaded"] += 1
                print(f"[+] 已上傳新影片：{fname} ({local_size / (1024 * 1024):.1f} MB)", flush=True)

            stats["items"].append(
                {
                    "video_id": rec.get("video_id", ""),
                    "filename": fname,
                    "action": action,
                    "file_id": file_id,
                    "webViewLink": web_link,
                    "merged_from": rec.get("merged_from") or [],
                }
            )
            if not keep_local_files:
                local_path.unlink(missing_ok=True)
                print(f"    已釋放本機暫存檔：{fname}", flush=True)
        except Exception as exc:
            stats["failed"] += 1
            msg = f"上傳 {fname} 失敗：{exc}"
            stats["errors"].append(msg)
            print(f"[ERROR] {msg}", flush=True)

    return stats


def push_reports_and_state_to_drive(
    drive_service: Any,
    folder_id: str,
    output_dir: Path,
    work_dir: Path,
    inventory: dict[str, Any],
    *,
    media_factory: Any = None,
) -> dict[str, str]:
    """覆蓋更新 manifest / CSV 至影片根目錄，並將狀態快取檔同步至 `_state/` 子資料夾。"""
    results: dict[str, str] = {}
    root_files = inventory.get("files_by_name") or {}
    for fname, mime in (
        (MANIFEST_FILENAME, "application/json"),
        (REPORT_CSV_FILENAME, "text/csv"),
    ):
        local_path = output_dir / fname
        if not local_path.is_file():
            continue
        existing = root_files.get(fname)
        resp = _upload_or_update_file(
            drive_service,
            folder_id,
            local_path,
            existing_file_id=str(existing["id"]) if existing else None,
            resumable=False,
            mime_type=mime,
            media_factory=media_factory,
        )
        results[fname] = str(resp.get("id") or (existing or {}).get("id") or "")
        print(f"[+] 已同步報告檔至 Drive：{fname}", flush=True)

    state_paths = [
        work_dir / LIVE_YT_CACHE_FILENAME,
        work_dir / CHANNEL_PENDING_FILENAME,
    ]
    existing_state_paths = [p for p in state_paths if p.is_file()]
    if existing_state_paths:
        state_folder_id = inventory.get("state_folder_id") or ensure_drive_subfolder(
            drive_service, folder_id, STATE_SUBFOLDER_NAME
        )
        inventory["state_folder_id"] = state_folder_id
        state_files = inventory.get("state_files_by_name") or {}
        for local_path in existing_state_paths:
            existing = state_files.get(local_path.name)
            resp = _upload_or_update_file(
                drive_service,
                str(state_folder_id),
                local_path,
                existing_file_id=str(existing["id"]) if existing else None,
                resumable=False,
                mime_type="application/json",
                media_factory=media_factory,
            )
            results[f"{STATE_SUBFOLDER_NAME}/{local_path.name}"] = str(
                resp.get("id") or (existing or {}).get("id") or ""
            )
            print(f"[+] 已同步狀態檔至 Drive：{STATE_SUBFOLDER_NAME}/{local_path.name}", flush=True)
    return results


def detect_cookie_or_bot_alert(
    manifest: dict[str, Any],
    *,
    secrets: Optional[Iterable[Optional[str]]] = None,
) -> dict[str, Any]:
    """依 manifest 摘要與失敗明細判定是否需發出 Cookie 失效／360p 降級告警。"""
    summary = manifest.get("summary") or {}
    auth_cnt = int(summary.get("auth_or_bot_failures") or 0)
    degraded_cnt = int(summary.get("format_degraded_failures") or 0)
    affected_ids: list[str] = []
    sample_errors: list[str] = []
    secret_list = [s for s in (secrets or []) if s]

    for rec in manifest.get("videos") or []:
        if rec.get("status") != "failed":
            continue
        detail = str(rec.get("detail") or "")
        lowered = detail.lower()
        is_auth = any(kw in lowered for kw in _AUTH_OR_BOT_KEYWORDS)
        is_deg = any(kw in lowered for kw in _FORMAT_DEGRADED_KEYWORDS)
        if is_auth or is_deg:
            vid = str(rec.get("video_id") or "")
            if vid and vid not in affected_ids:
                affected_ids.append(vid)
            if len(sample_errors) < 5:
                sample_errors.append(sanitize_secret(detail[:240], secret_list))
            if auth_cnt == 0 and is_auth:
                auth_cnt += 1
            if degraded_cnt == 0 and is_deg:
                degraded_cnt += 1

    should_alert = auth_cnt > 0 or degraded_cnt > 0
    return {
        "should_alert": should_alert,
        "detected_at_taipei": datetime.now(TAIPEI_TZ).isoformat(),
        "auth_or_bot_failures": auth_cnt,
        "format_degraded_failures": degraded_cnt,
        "affected_video_ids": affected_ids,
        "sample_errors": sample_errors,
    }


def write_step_summary(
    manifest: dict[str, Any],
    upload_stats: dict[str, Any],
    alert_info: dict[str, Any],
    summary_path: Path,
    *,
    secrets: Optional[Iterable[Optional[str]]] = None,
) -> None:
    """輸出繁體中文 Markdown 執行摘要至 GitHub Actions Step Summary。"""
    s = manifest.get("summary") or {}
    lines = [
        "## 未開賽比賽影片下載與 Google Drive 同步摘要",
        "",
        f"- 執行時間（台北）：`{manifest.get('executed_at_taipei', '')}`",
        f"- 截止時間（台北）：`{manifest.get('cutoff_at_taipei', '')}`",
        f"- 預檢模式（dry_run）：`{manifest.get('dry_run', False)}`",
        f"- PO Token 位址：`{manifest.get('pot_server_url') or '預設'}`",
        "",
        "| 指標 | 數量 |",
        "| :--- | ---: |",
        f"| 目標影片 | {s.get('target_videos', 0)} |",
        f"| 即時探測配對 | {s.get('live_discovered_videos', 0)} |",
        f"| 頻道新片掃描 | {s.get('channel_scan_videos', 0)} |",
        f"| 新下載／合併成功 | {s.get('downloaded', 0)} |",
        f"| 略過已存在（本機／Drive） | {s.get('skipped_existing', 0)} |",
        f"| 延後留待下輪（deferred） | {s.get('deferred', 0)} |",
        f"| 下載失敗 | {s.get('failed', 0)} |",
        f"| 同場合併組完成／失敗 | {s.get('merged_groups', 0)} / {s.get('merge_failed', 0)} |",
        f"| Drive 新上傳／覆蓋合併檔 | {upload_stats.get('uploaded', 0)} / {upload_stats.get('overwritten', 0)} |",
        f"| Drive 略過既有／略過分段 | {upload_stats.get('skipped_drive_existing', 0)} / {upload_stats.get('skipped_segments', 0)} |",
        f"| Drive 上傳失敗 | {upload_stats.get('failed', 0)} |",
        f"| 仍無 YT 連結未開賽場次 | {s.get('unmatched_unplayed_matches', 0)} |",
    ]
    if alert_info.get("should_alert"):
        lines.extend(
            [
                "",
                "> [!WARNING]",
                f"> 偵測到 YouTube 認證／風控失敗 **{alert_info.get('auth_or_bot_failures', 0)}** 支、"
                f"360p 格式降級守門 **{alert_info.get('format_degraded_failures', 0)}** 支；"
                f"受影響 video_id：`{', '.join(alert_info.get('affected_video_ids') or []) or '無'}`。",
            ]
        )
    unmatched = manifest.get("unmatched_matches") or []
    if unmatched:
        lines.extend(["", "### 尚無 YouTube 連結之未開賽場次"])
        for um in unmatched[:20]:
            lines.append(
                f"- {um.get('match_date_iso', '')} {um.get('match_time', '')}｜"
                f"{um.get('matchup', '')}（match_id={um.get('match_id', '')}）"
            )
    text = sanitize_secret("\n".join(lines) + "\n", secrets or [])
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    with open(summary_path, "a", encoding="utf-8") as fp:
        fp.write(text)


def run_downloader_subprocess(
    *,
    db_path: Path,
    output_dir: Path,
    work_dir: Path,
    inventory_path: Path,
    cookies_path: Optional[str] = None,
    pot_server_url: Optional[str] = None,
    max_height: int = 4320,
    max_downloads: Optional[int] = 6,
    hours_before: float = 3.0,
    channel_scan_days: int = 2,
    as_of: Optional[str] = None,
    min_free_gb: float = 2.0,
    dry_run: bool = False,
) -> int:
    """呼叫 `scripts/unplayed_match_downloader.py`（純 cookies + PO Token，不啟用 --home-proxy）。"""
    cmd = [
        sys.executable,
        str(DOWNLOADER_SCRIPT),
        "--no-sync",
        "--db-path",
        str(db_path),
        "--output-dir",
        str(output_dir),
        "--yt-cache-path",
        str(work_dir / LIVE_YT_CACHE_FILENAME),
        "--pending-path",
        str(work_dir / CHANNEL_PENDING_FILENAME),
        "--staging-dir",
        str(work_dir / "staging"),
        "--existing-video-ids-file",
        str(inventory_path),
        "--max-height",
        str(max_height),
        "--hours-before",
        str(hours_before),
        "--channel-scan-days",
        str(channel_scan_days),
        "--min-free-gb",
        str(min_free_gb),
    ]
    if max_downloads is not None and max_downloads > 0:
        cmd += ["--max-new-downloads", str(max_downloads)]
    if cookies_path:
        cmd += ["--cookies", str(cookies_path)]
    if pot_server_url:
        cmd += ["--pot-server-url", str(pot_server_url)]
    if as_of:
        cmd += ["--as-of", str(as_of)]
    if dry_run:
        cmd.append("--dry-run")

    print(f"[*] 呼叫下載器：{' '.join(cmd)}", flush=True)
    proc = subprocess.run(cmd, cwd=str(REPO_ROOT), check=False)
    return int(proc.returncode)


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="雲端未開賽比賽影片編排與 Google Drive 同步引擎（GitHub Actions 版）"
    )
    parser.add_argument("--db-path", type=Path, default=Path("data/pirates.db"))
    parser.add_argument("--cookies", default=os.environ.get("YT_COOKIES_PATH", ""))
    parser.add_argument(
        "--folder-id",
        default=os.environ.get("GDRIVE_VIDEOS_FOLDER_ID", ""),
        help="Google Drive 目標資料夾 ID（pirates_baseball/videos）",
    )
    parser.add_argument("--work-dir", type=Path, default=Path("work/unplayed_cloud"))
    parser.add_argument("--output-dir", type=Path, default=Path("downloads/unplayed_matches"))
    parser.add_argument(
        "--pot-server-url",
        default=os.environ.get("BGUTIL_POT_SERVER_URL", "http://127.0.0.1:4416"),
    )
    parser.add_argument("--max-height", type=int, default=4320)
    parser.add_argument("--max-downloads", type=int, default=6)
    parser.add_argument("--hours-before", type=float, default=3.0)
    parser.add_argument("--channel-scan-days", type=int, default=2)
    parser.add_argument("--as-of", default="")
    parser.add_argument("--min-free-gb", type=float, default=2.0)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--skip-upload", action="store_true")
    parser.add_argument("--keep-local-files", action="store_true")
    parser.add_argument("--alert-json", type=Path, default=None)
    parser.add_argument("--summary-file", type=Path, default=None)
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    work_dir: Path = args.work_dir
    output_dir: Path = args.output_dir
    work_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)
    inventory_path = work_dir / "existing_inventory.json"
    secrets = [
        os.environ.get("YT_COOKIES_BASE64"),
        os.environ.get("GOOGLE_REFRESH_TOKEN"),
        os.environ.get("GOOGLE_CLIENT_SECRET"),
    ]

    drive_service = None
    inventory: dict[str, Any] = {
        "video_ids": [],
        "filename_sizes": {},
        "files_by_name": {},
        "state_folder_id": None,
        "state_files_by_name": {},
    }

    folder_id = (args.folder_id or "").strip()
    need_drive = not args.skip_upload or bool(folder_id)
    if args.skip_upload and not folder_id:
        print("[*] --skip-upload 且未提供 folder-id，略過 Google Drive 連線。", flush=True)
    elif need_drive:
        if not folder_id:
            print("[ERROR] 缺少 GDRIVE_VIDEOS_FOLDER_ID（或 --folder-id）", file=sys.stderr)
            return 1
        drive_service, _ = build_drive_and_youtube_services(need_drive=True, need_youtube=False)
        inventory = fetch_drive_existing_inventory(drive_service, folder_id)
        print(
            f"[+] Drive 既有影片盤點完成：{len(inventory['video_ids'])} 支有效 .mp4",
            flush=True,
        )
        pull_runtime_state_from_drive(drive_service, inventory, work_dir, output_dir)

    inventory_path.write_text(
        json.dumps(
            {
                "video_ids": inventory["video_ids"],
                "filename_sizes": inventory["filename_sizes"],
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    dl_rc = run_downloader_subprocess(
        db_path=args.db_path,
        output_dir=output_dir,
        work_dir=work_dir,
        inventory_path=inventory_path,
        cookies_path=args.cookies or None,
        pot_server_url=args.pot_server_url or None,
        max_height=args.max_height,
        max_downloads=args.max_downloads,
        hours_before=args.hours_before,
        channel_scan_days=args.channel_scan_days,
        as_of=args.as_of or None,
        min_free_gb=args.min_free_gb,
        dry_run=args.dry_run,
    )

    manifest_path = output_dir / MANIFEST_FILENAME
    manifest: dict[str, Any] = {}
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    upload_stats: dict[str, Any] = {
        "uploaded": 0,
        "overwritten": 0,
        "skipped_drive_existing": 0,
        "skipped_segments": 0,
        "failed": 0,
        "items": [],
        "errors": [],
    }
    if not args.dry_run and not args.skip_upload and drive_service is not None and folder_id:
        upload_stats = upload_new_and_merged_videos(
            drive_service,
            folder_id,
            manifest,
            inventory,
            keep_local_files=args.keep_local_files,
        )
        try:
            push_reports_and_state_to_drive(
                drive_service, folder_id, output_dir, work_dir, inventory
            )
        except Exception as exc:
            upload_stats["failed"] += 1
            upload_stats["errors"].append(f"同步報告／狀態檔失敗：{exc}")
            print(f"[ERROR] 同步報告／狀態檔失敗：{exc}", flush=True)

    alert_info = detect_cookie_or_bot_alert(manifest, secrets=secrets)
    if args.alert_json is not None:
        args.alert_json.parent.mkdir(parents=True, exist_ok=True)
        args.alert_json.write_text(
            json.dumps(alert_info, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    summary_target = args.summary_file
    if summary_target is None and os.environ.get("GITHUB_STEP_SUMMARY"):
        summary_target = Path(os.environ["GITHUB_STEP_SUMMARY"])
    if summary_target is not None:
        write_step_summary(manifest, upload_stats, alert_info, summary_target, secrets=secrets)

    if dl_rc != 0 or upload_stats.get("failed", 0) > 0:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
