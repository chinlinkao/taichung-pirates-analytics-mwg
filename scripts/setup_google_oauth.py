"""一次性本機 Google OAuth 2.0 授權與頻道驗證輔助腳本 (scripts/setup_google_oauth.py)。

用途：
- 導引完成 Google Drive API v3 與 YouTube Data API v3 的 OAuth 2.0 桌面應用程式授權
- 支援單一帳號合併授權（--mode all）或雙 Token 分離授權：
  - --mode drive：僅請求 Drive 權限（供個人主帳號讀取雲端硬碟，產出 GOOGLE_REFRESH_TOKEN）
  - --mode youtube：僅請求 YouTube 權限（解決合併授權阻擋品牌帳戶 Brand Account 之限制，產出 YOUTUBE_REFRESH_TOKEN）
- 立即呼叫 YouTube channels.list(mine=True) 顯示授權頻道名稱、Handle (customUrl) 與 ID，並支援 --expected-handle 核對
- 選填以安全合併方式寫入專案根目錄 `.env`（保留既有 GEMINI_API_KEY 等設定）
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Optional

from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    load_dotenv = None

DRIVE_SCOPES = [
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/spreadsheets",
]
YOUTUBE_SCOPES = ["https://www.googleapis.com/auth/youtube"]
SCOPES = DRIVE_SCOPES + YOUTUBE_SCOPES
DEFAULT_BATCH_QUEUE_SHEET_ID = "1SGOy0rV15FI-I3CM9ooWjvGkgyzXvIY3Va4sw-rOY8M"


def _find_drive_highlights_folder_id(drive_service) -> Optional[str]:
    """嘗試自動查詢 My Drive 中的 pirates_baseball/highlights 資料夾 ID。"""
    try:
        parent_resp = (
            drive_service.files()
            .list(
                q="name = 'pirates_baseball' and mimeType = 'application/vnd.google-apps.folder' and trashed = false",
                spaces="drive",
                fields="files(id, name)",
                pageSize=10,
            )
            .execute()
        )
        for p in parent_resp.get("files", []):
            sub_resp = (
                drive_service.files()
                .list(
                    q=f"'{p['id']}' in parents and name = 'highlights' and mimeType = 'application/vnd.google-apps.folder' and trashed = false",
                    spaces="drive",
                    fields="files(id, name)",
                    pageSize=10,
                )
                .execute()
            )
            subs = sub_resp.get("files", [])
            if subs:
                return str(subs[0]["id"])
    except Exception:
        return None
    return None


def _find_batch_queue_sheet_id(drive_service) -> Optional[str]:
    """嘗試自動查詢 My Drive 中的 baseball_pa_batch_queue 試算表 ID。"""
    try:
        resp = (
            drive_service.files()
            .list(
                q="name = 'baseball_pa_batch_queue' and mimeType = 'application/vnd.google-apps.spreadsheet' and trashed = false",
                spaces="drive",
                fields="files(id, name)",
                pageSize=10,
            )
            .execute()
        )
        files = resp.get("files", [])
        if files:
            return str(files[0]["id"])
    except Exception:
        return None
    return None


def _upsert_env_file(env_path: Path, updates: dict[str, str]) -> None:
    """保留既有 .env 內容，僅更新或附加指定鍵值。"""
    lines: list[str] = []
    if env_path.exists():
        lines = env_path.read_text(encoding="utf-8").splitlines()

    seen: set[str] = set()
    new_lines: list[str] = []
    for line in lines:
        stripped = line.strip()
        if "=" in stripped and not stripped.startswith("#"):
            key = stripped.split("=", 1)[0].strip()
            if key in updates:
                new_lines.append(f"{key}={updates[key]}")
                seen.add(key)
                continue
        new_lines.append(line)

    for key, val in updates.items():
        if key not in seen:
            new_lines.append(f"{key}={val}")

    env_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")


def _normalize_handle(handle: Optional[str]) -> Optional[str]:
    if not handle:
        return None
    s = handle.strip()
    if not s:
        return None
    if not s.startswith("@"):
        s = f"@{s}"
    return s.lower()


def _scopes_for_mode(mode: str) -> list[str]:
    if mode == "drive":
        return list(DRIVE_SCOPES)
    if mode == "youtube":
        return list(YOUTUBE_SCOPES)
    return list(SCOPES)


def main() -> None:
    if load_dotenv is not None:
        load_dotenv(override=False)

    parser = argparse.ArgumentParser(description="台中小海盜 Google OAuth 2.0 授權輔助工具")
    parser.add_argument(
        "--mode",
        choices=["all", "drive", "youtube"],
        default="all",
        help="授權模式：all=Drive+Sheets+YouTube合併、drive=Drive+Sheets、youtube=僅YouTube(品牌帳戶必選)",
    )
    parser.add_argument(
        "--expected-handle",
        type=str,
        help="選填：核對授權的 YouTube 頻道 Handle（例如 @ethanyckao_baseball）",
    )
    parser.add_argument("--client-secrets", type=str, help="從 Google Cloud 下載的 client_secret_*.json 路徑")
    parser.add_argument("--client-id", type=str, help="OAuth Client ID")
    parser.add_argument("--client-secret", type=str, help="OAuth Client Secret")
    parser.add_argument("--folder-id", type=str, help="選填：指定 GDRIVE_HIGHLIGHTS_FOLDER_ID")
    parser.add_argument("--sheet-id", type=str, help="選填：指定 GDRIVE_BATCH_QUEUE_SHEET_ID（預設批次佇列試算表 ID）")
    parser.add_argument("--playlist-id", type=str, help="選填：指定 YOUTUBE_HIGHLIGHTS_PLAYLIST_ID")
    parser.add_argument("--write-env", action="store_true", help="自動將憑證寫入或更新至 .env")
    parser.add_argument("--env-path", type=str, default=".env", help="目標 .env 檔案路徑 (預設: .env)")
    args = parser.parse_args()

    target_scopes = _scopes_for_mode(args.mode)

    if args.client_secrets:
        secrets_path = Path(args.client_secrets)
        if not secrets_path.exists():
            print(f"[ERROR] 找不到憑證檔：{secrets_path}")
            sys.exit(1)
        flow = InstalledAppFlow.from_client_secrets_file(str(secrets_path), scopes=target_scopes)
        client_config = flow.client_config
        client_id = client_config["client_id"]
        client_secret = client_config["client_secret"]
    else:
        client_id = (args.client_id or os.environ.get("GOOGLE_CLIENT_ID") or "").strip()
        client_secret = (args.client_secret or os.environ.get("GOOGLE_CLIENT_SECRET") or "").strip()
        if not client_id:
            client_id = input("請輸入 Google OAuth Client ID: ").strip()
        if not client_secret:
            client_secret = input("請輸入 Google OAuth Client Secret: ").strip()
        if not client_id or not client_secret:
            print("[ERROR] Client ID 與 Client Secret 不可為空。")
            sys.exit(1)
        client_config = {
            "installed": {
                "client_id": client_id,
                "client_secret": client_secret,
                "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                "token_uri": "https://oauth2.googleapis.com/token",
                "redirect_uris": ["http://localhost"],
            }
        }
        flow = InstalledAppFlow.from_client_config(client_config, scopes=target_scopes)

    if args.mode == "youtube":
        print("\n[1/3] 即將開啟瀏覽器進行【純 YouTube】授權（支援品牌帳戶），請務必選取目標 YouTube 頻道...")
    elif args.mode == "drive":
        print(
            "\n[1/3] 即將開啟瀏覽器進行【Google Drive + Sheets】授權，請選擇雲端硬碟所屬帳號..."
            "\n  [TIP] 請先確認已在 Google Cloud Console 啟用 Google Drive API 與 Google Sheets API。"
        )
    else:
        print(
            "\n[1/3] 即將開啟瀏覽器進行 Google 帳號授權，請務必選擇目標 YouTube 頻道所屬帳號..."
            "\n  [TIP] 請先確認已在 Google Cloud Console 啟用 Google Drive API、Google Sheets API 與 YouTube Data API v3。"
        )

    creds = flow.run_local_server(
        port=0,
        access_type="offline",
        prompt="consent",
    )
    if not creds.refresh_token:
        print("[ERROR] 未取得 Refresh Token，請確認是否已移除舊授權並加上 prompt=consent。")
        sys.exit(1)

    print("\n[2/3] 正在驗證授權結果...")
    env_values: dict[str, str] = {
        "GOOGLE_CLIENT_ID": client_id,
        "GOOGLE_CLIENT_SECRET": client_secret,
    }

    if args.mode in ("all", "youtube"):
        youtube = build("youtube", "v3", credentials=creds, cache_discovery=False)
        ch_resp = youtube.channels().list(part="snippet", mine=True).execute()
        channels = ch_resp.get("items", [])
        if channels:
            ch = channels[0]
            snippet = ch.get("snippet", {})
            ch_title = snippet.get("title", "")
            ch_handle = snippet.get("customUrl") or "(無 Handle)"
            print(f"  - 已授權 YouTube 頻道：{ch_title} | Handle: {ch_handle} | ID: {ch['id']}")

            expected_norm = _normalize_handle(args.expected_handle)
            actual_norm = _normalize_handle(snippet.get("customUrl"))
            if expected_norm and actual_norm != expected_norm:
                print(
                    f"  [WARN] 授權頻道 Handle ({ch_handle}) 與預期 ({args.expected_handle}) 不符！"
                    "若選錯頻道，請重新執行並選取正確的品牌帳戶。"
                )
        else:
            print("  [WARN] 此 Google 帳號／品牌身分尚未建立 YouTube 頻道，上傳將會失敗！請確認授權選擇是否正確。")

        if args.mode == "youtube":
            env_values["YOUTUBE_REFRESH_TOKEN"] = creds.refresh_token
        else:
            env_values["GOOGLE_REFRESH_TOKEN"] = creds.refresh_token

    if args.mode in ("all", "drive"):
        drive = build("drive", "v3", credentials=creds, cache_discovery=False)
        detected_folder_id = args.folder_id or _find_drive_highlights_folder_id(drive)
        if detected_folder_id:
            print(f"  - 偵測到 highlights 資料夾 ID：{detected_folder_id}")
            env_values["GDRIVE_HIGHLIGHTS_FOLDER_ID"] = detected_folder_id
        else:
            print("  - 尚未自動偵測到 pirates_baseball/highlights 資料夾，請從 Drive 網址列手動複製資料夾 ID。")

        detected_sheet_id = args.sheet_id or _find_batch_queue_sheet_id(drive)
        if detected_sheet_id:
            print(f"  - 偵測到批次佇列 Google Sheet ID：{detected_sheet_id}")
            env_values["GDRIVE_BATCH_QUEUE_SHEET_ID"] = detected_sheet_id
        else:
            print(
                "  - 尚未自動偵測到 baseball_pa_batch_queue 試算表，請於 .env 與 GitHub Secrets 手動設定："
                f" GDRIVE_BATCH_QUEUE_SHEET_ID={DEFAULT_BATCH_QUEUE_SHEET_ID}"
            )

        if args.mode == "drive":
            env_values["GOOGLE_REFRESH_TOKEN"] = creds.refresh_token

    if args.playlist_id:
        env_values["YOUTUBE_HIGHLIGHTS_PLAYLIST_ID"] = args.playlist_id

    print("\n[3/3] 授權成功！請將以下設定加入 `.env`（本機）及 GitHub Repository Secrets（雲端）：")
    print("-" * 60)
    for k, v in env_values.items():
        print(f"{k}={v}")
    print("-" * 60)

    if args.write_env:
        env_file = Path(args.env_path)
        _upsert_env_file(env_file, env_values)
        print(f"[OK] 已安全更新 {env_file}（保留既有其他環境變數）。")
    else:
        print("[TIP] 若要自動寫入 .env，可加上 --write-env 參數重跑。")


if __name__ == "__main__":
    main()
