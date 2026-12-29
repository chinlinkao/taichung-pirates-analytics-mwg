# 台中小海盜未開賽比賽影片下載器（Meta Muse Secure VM 版）

本套件為完全自包含（Standalone）的 **Meta Muse Skill**，可獨立部署至 Meta Muse Secure VM。每次執行時會自動同步最新比賽資料庫，找出「勝負為未開賽」且「比賽時間在程式執行當下 3 小時以前（台灣時間 UTC+8）」的比賽 YouTube 影片連結，並依序安全下載至 VM 本地目錄；若 Muse 空間內已存在下載過的有效影片檔案，則自動略過不重複下載。

---

## 一、目錄結構

```text
muse-unplayed-downloader/
├── SKILL.md                     # Meta Muse Agent Skill 定義與執行 SOP
├── unplayed_match_downloader.py # 獨立 Python 3.11+ 主程式（僅依賴 yt-dlp 與標準庫）
├── requirements.txt             # Python 依賴清單
├── README.md                    # 本部署與維運手冊
└── .gitignore                   # 忽略 work/、downloads/、.venv/ 與暫存檔
```

---

## 二、核心運作邏輯

1. **自動同步最新資料庫**：
   - 預設從 GitHub `main` 分支拉取最新的 `data/pirates.db` 至 `work/pirates.db`。
   - 下載後先驗證 SQLite 3 檔頭與必要資料表（`matches`、`match_videos`、`youtube_videos`），通過後才以 `os.replace()` 原子替換，避免網路中斷損壞既有檔案。
2. **精準篩選目標場次**（唯讀連線 `mode=ro` + `PRAGMA foreign_keys = ON`）：
   - 基準時間：以台灣時間（`Asia/Taipei`, UTC+8）取得程式執行當下時間（可用 `--as-of "YYYY-MM-DD HH:MM"` 覆寫）。
   - 時間條件：`match_datetime <= 執行當下時間 - 3 小時`（可用 `--hours-before` 調整時數；若資料庫中該場次缺少 `match_time`，則保守視為當日 `23:59:59+08:00` 以免誤判尚未開打的當日賽程）。
   - 勝負條件：`away_score IS NULL OR home_score IS NULL`（完全對齊前端「未開賽」判定）。
   - 去重與排序：關聯 `match_videos` 與 `youtube_videos`，依 `video_id` 去重（海盜內戰雙視角僅下載一次），按比賽日期時間由舊到新依序處理。
3. **Muse 空間防重複下載機制**：
   - 下載前會優先檢查輸出目錄內的 `{match_date_iso}_{video_id}.mp4` 與 `{video_id}.mp4`，並進一步**遞迴掃描**輸出目錄及 `--scan-dirs`（或環境變數 `MUSE_EXISTING_VIDEO_DIRS`）指定之 Muse VM 目錄中所有 `.mp4` 檔案（例如任意子資料夾或 `標題 [video_id].mp4`）。
   - 只要找到包含對應 `video_id` 且通過 `ffprobe` 雙軌驗收（> 1MB 且含視訊與音軌）的有效影片，即自動標記為 `skipped_existing` 並跳過下載。
4. **循序安全下載與雙軌驗收**：
   - 單線程循序呼叫 `yt-dlp` 下載含視訊與音軌之 `.mp4`（預設最高 `720p`，每支影片間加入禮貌間隔）。
   - 先於暫存目錄下載，並以 `ffprobe` 確認同時具備視訊軌、音訊軌且檔案大於 1 MB，驗收通過後才原子寫入輸出目錄。
   - 支援斷點續傳與指數退避重試。
5. **結構化報告**：
   - 產出 `download_manifest.json` 與 `unplayed_matches_report.csv`（UTF-8-SIG 含 BOM，Excel 開啟不亂碼），同時列出「符合時間且未開賽、但資料庫尚無 YouTube 影片連結」的場次以便追蹤。

---

## 三、Meta Muse Secure VM 部署步驟

### 1. 將套件上傳或同步至 Muse VM

將整個 `muse-unplayed-downloader/` 資料夾複製到 Muse VM 工作區（例如 `~/skills/muse-unplayed-downloader`）。

### 2. 安裝系統工具與 Python 依賴

確認 VM 具備 Python 3.11+ 與 `ffmpeg` / `ffprobe`（若無 `ffmpeg` 可透過 `sudo apt-get update && sudo apt-get install -y ffmpeg` 安裝）：

```bash
cd ~/skills/muse-unplayed-downloader
python3 -m venv .venv
.venv/bin/pip install -U pip
.venv/bin/pip install -r requirements.txt
```

### 3. 環境健康檢查（Dry-Run）

```bash
.venv/bin/python unplayed_match_downloader.py --dry-run
```

執行成功後會在 `downloads/unplayed_matches/` 產生預檢報告 `download_manifest.json` 與 `unplayed_matches_report.csv`，但不會下載實際影片。

---

## 四、手動觸發方式

### 方式 A：透過 Meta Muse 對話觸發
直接在 Meta Muse 對話中輸入：
> 「執行 `pirates-unplayed-match-downloader` 技能，把執行當下 3 小時前還沒開賽的比賽影片下載到 VM。」

### 方式 B：在 Muse VM 終端手動執行

```bash
# 使用預設設定（同步 GitHub 最新 DB、篩選 3 小時前未開賽比賽、下載最高 720p 至 downloads/unplayed_matches/）
.venv/bin/python unplayed_match_downloader.py

# 若 Muse 空間還有其他舊影片目錄，一併掃描避免重複下載
.venv/bin/python unplayed_match_downloader.py --scan-dirs /data/muse_archive --scan-dirs /data/videos

# 若 VM 磁碟空間有限，改用 360p 並指定輸出路徑
.venv/bin/python unplayed_match_downloader.py --max-height 360 --output-dir /data/pirates_videos

# 離線以指定時間點預檢本機 pirates.db，不向 GitHub 重新下載 DB
.venv/bin/python unplayed_match_downloader.py --no-sync --db-path ./work/pirates.db --as-of "2026-12-08 18:00" --dry-run

# 僅驗收既有已下載影片是否皆含正常視訊與音軌
.venv/bin/python unplayed_match_downloader.py --verify-only
```

---

## 五、設定每日自動排程（Cron + Flock 防重入）

母專案的 GitHub Actions 會在台灣時間每日 **09:41** 自動同步最新賽事與 YouTube 配對結果並推回 `main`。建議將 Muse VM 排程設在台灣時間 **10:15**（若 VM 時區為 UTC，則為 `15 2 * * *`）：

```bash
crontab -e
```

加入以下排程設定（使用 `flock` 防止前一次下載尚未完成時重複啟動）：

```cron
# 每日台灣時間 10:15（若系統為 UTC 則為 02:15）自動同步 DB 並下載 3 小時前未開賽比賽影片
15 2 * * * /usr/bin/flock -n /tmp/pirates_unplayed_dl.lock -c 'cd /home/ubuntu/skills/muse-unplayed-downloader && /home/ubuntu/skills/muse-unplayed-downloader/.venv/bin/python unplayed_match_downloader.py --log-file /home/ubuntu/skills/muse-unplayed-downloader/work/cron.log'
```

> 若 VM 本身時區已設為 `Asia/Taipei`，請將時間改為 `15 10 * * *`。

---

## 六、YouTube Cookie 安全設定（若遇機房 IP 風控）

若雲端 VM IP 觸發 YouTube `Sign in to confirm you're not a bot` 或 `HTTP 403`，請依以下安全流程提供 Cookie：

1. 在本機開啟瀏覽器**無痕視窗**並登入 YouTube。
2. 開啟 `https://www.youtube.com/robots.txt`，使用瀏覽器擴充功能匯出 Netscape 格式 `cookies.txt`。
3. **直接關閉無痕視窗（切勿點擊登出）**，避免 Session 失效。
4. 將 `cookies.txt` 轉為單行 Base64（Linux/macOS：`base64 -w 0 cookies.txt`；PowerShell：`[Convert]::ToBase64String([IO.File]::ReadAllBytes("cookies.txt"))`），並於 Muse VM 設定環境變數：
   ```bash
   export YT_COOKIES_BASE64="...貼上 Base64 字串..."
   ```
   或直接將檔案路徑傳給 `--cookies /secure/path/cookies.txt`。
   程式執行時只會將 Cookie 複製到權限 `0o600` 的暫存工作副本，執行結束後自動刪除，絕不修改原檔，也不會將內容印入日誌。

---

## 七、輸出檔案說明

| 檔案 | 位置 | 說明 |
| --- | --- | --- |
| 比賽影片檔 | `{output_dir}/{match_date_iso}_{video_id}.mp4` | 含視訊與音軌之 MP4，例如 `2026-06-27_9HydnY01u4Y.mp4` |
| JSON 執行清單 | `{output_dir}/download_manifest.json` | 含執行時間、3 小時截止時間、掃描目錄、統計摘要與每筆狀態 |
| CSV 執行報告 | `{output_dir}/unplayed_matches_report.csv` | `UTF-8-SIG`（含 BOM），可直接用 Excel 開啟檢視 |

## 八、常用 CLI 參數一覽

| 參數 | 預設值 | 說明 |
| --- | --- | --- |
| `--db-url` | GitHub `main` `data/pirates.db` | 自訂 DB 下載來源（亦可設環境變數 `PIRATES_DB_URL`） |
| `--db-path` | `work/pirates.db` | 本地暫存或既有 DB 路徑 |
| `--no-sync` | `False` | 略過 GitHub 下載，直接使用 `--db-path` |
| `--output-dir` | `downloads/unplayed_matches` | 影片與報告輸出目錄（亦可設 `MUSE_DOWNLOAD_DIR`） |
| `--scan-dirs` | 無（僅掃描 `--output-dir`） | 額外遞迴掃描 Muse VM 既有影片目錄（亦可設 `MUSE_EXISTING_VIDEO_DIRS`） |
| `--as-of` | 台灣時間執行當下 | 自訂基準時間（支援 `YYYY-MM-DD HH:MM`、ISO-8601 或 `YYYY-MM-DD`） |
| `--hours-before` | `3.0` | 篩選比賽時間在執行當下幾小時以前 |
| `--max-height` | `720` | 最高解析度限制（如 `360`、`720`、`1080`） |
| `--sleep-sec` | `3.0` | 每支影片下載後等待基礎秒數 |
| `--retries` | `2` | 單支影片失敗重試次數 |
| `--limit` | 無限制 | 限制單次最多處理支數 |
| `--dry-run` | `False` | 僅查詢與輸出清單，不實際下載 |
| `--verify-only` | `False` | 僅使用 `ffprobe` 驗收輸出目錄既有影片 |
| `--skip-ffprobe` | `False` | 略過 `ffprobe` 雙軌驗證（僅檢查檔案 > 1MB） |
| `--log-file` | 無 | 指定額外日誌檔路徑 |
