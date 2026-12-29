---
name: pirates-unplayed-match-downloader
description: "從 GitHub 同步最新台中小海盜棒球資料庫 (pirates.db)，找出勝負為未開賽且比賽時間在執行當下 3 小時以前的比賽 YouTube 影片連結並依序下載至 Meta Muse Secure VM（若 VM 空間已有有效檔案則自動略過不重複下載）。"
compatibility: "needs python3 (>=3.11), pip, ffmpeg, ffprobe"
allowed-tools: ["shell", "files", "python"]
---

# 台中小海盜未開賽比賽影片下載器（Meta Muse Skill）

當使用者要求「下載尚未開賽的比賽影片」、「下載執行前 3 小時已開打但尚未紀錄比分的比賽影片」或設定定期自動抓取時，請依下列標準作業程序（SOP）執行。

## 1. 環境與依賴檢查

確認目前位於 `muse-unplayed-downloader/` 目錄，並檢查 Python 與必要系統工具是否就緒：

```bash
python3 --version
ffmpeg -version
ffprobe -version
```

若尚未建立虛擬環境或未安裝 `yt-dlp`，請執行：

```bash
python3 -m venv .venv
.venv/bin/pip install -U pip
.venv/bin/pip install -r requirements.txt
```

## 2. 先執行 `--dry-run` 預檢清單

在實際下載前，先同步最新資料庫並執行預檢，確認本次命中的影片支數、Muse 空間已存在略過數與無影片連結場次：

```bash
.venv/bin/python unplayed_match_downloader.py --dry-run
```

- 程式會以台灣時間（`Asia/Taipei`, UTC+8）取得執行當下時間，計算 3 小時前截止時間（可用 `--hours-before` 調整，或用 `--as-of "YYYY-MM-DD HH:MM"` 指定時間）。
- 篩選條件：`away_score IS NULL OR home_score IS NULL`（未開賽）且 `match_datetime <= 現在時間 - 3 小時`，並依 `video_id` 去重。
- 同時會遞迴檢查輸出目錄與 `--scan-dirs` / `MUSE_EXISTING_VIDEO_DIRS` 內是否已有包含 `video_id` 的有效 `.mp4`，已下載過則自動標記 `skipped_existing` 略過。

## 3. 依序下載至 Muse VM

確認待下載清單與磁碟空間足夠後，執行正式下載：

```bash
.venv/bin/python unplayed_match_downloader.py
```

- 預設輸出目錄為 `downloads/unplayed_matches/`（可透過 `--output-dir` 或環境變數 `MUSE_DOWNLOAD_DIR` 覆寫）。
- 若 Muse VM 上另有其他資料夾存放過去下載過的比賽影片，可加上 `--scan-dirs /path/to/archive`（或設定 `MUSE_EXISTING_VIDEO_DIRS`），避免重複下載。
- 預設畫質上限為 `720p`（含視訊與音軌）；若 VM 空間吃緊，可加上 `--max-height 360`。
- 若環境變數已設定 `YT_COOKIES_BASE64` 或 `YT_COOKIES_PATH`，程式會自動建立 `0o600` 唯讀工作副本供 `yt-dlp` 使用，執行後自動清除。

## 4. 讀取報告並回報使用者

下載完成後，讀取 `downloads/unplayed_matches/download_manifest.json`（或指定輸出目錄內同檔名檔案），向使用者摘要回報：
1. **執行時間與截止時間**（`executed_at_taipei`、`cutoff_at_taipei`）與資料庫來源。
2. **本次成果**：新下載成功數（`downloaded`）、Muse 空間已存在略過數（`skipped_existing`）、失敗數（`failed`）與成功影片的本地路徑。
3. **失敗排查**：若出現 YouTube `403` 或 `Sign in to confirm you're not a bot`，請引導使用者依 `README.md` 以無痕視窗匯出 `cookies.txt` 並設定 `YT_COOKIES_BASE64`。
4. **無影片連結提醒**：列出 `unmatched_matches`（符合時間與未開賽條件，但資料庫尚未配對 YouTube 連結的場次）。

## 5. 定時排程（選用）

若使用者希望每日自動執行，建議排在台灣時間 **10:15**（UTC `02:15`，錯開 GitHub Actions 每日 09:41 的資料庫同步），並使用 `flock` 防止重疊執行（詳見 `README.md`）。
