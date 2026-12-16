# 賽事精華影片自動上傳 YouTube 並回寫戰情看板設定手冊

本手冊說明如何設定 Google Cloud OAuth 2.0 憑證、執行單一測試資料夾驗證、啟用 GitHub Actions 全自動排程，以及使用人工覆寫微調賽程綁定。

---

## 一、Google Cloud 憑證設定（一次性）

1. 前往 [Google Cloud Console](https://console.cloud.google.com/) 建立或選擇專案。
2. 啟用兩個 API：
   - **Google Drive API**
   - **YouTube Data API v3**
3. 設定 **OAuth 同意畫面（OAuth consent screen）**：
   - 使用者類型選 **外部（External）**，填寫應用程式名稱與聯絡信箱。
   - 範圍（Scopes）加入 `https://www.googleapis.com/auth/drive` 與 `https://www.googleapis.com/auth/youtube`。
   - **關鍵步驟**：完成後請點擊「**發布應用程式（Publish App）**」，將狀態從「測試中 (Testing)」切換為「**正式版 (In Production)**」。
     - 若停留在測試中，Google 核發的 Refresh Token 將於 **7 天後過期**，導致雲端排程失效。
4. 前往「憑證」→「建立憑證」→「**OAuth 用戶端 ID**」→ 應用程式類型選 **電腦版應用程式（Desktop app）**，下載 JSON 憑證檔（或記下 Client ID / Client Secret）。

---

## 二、本機取得 Refresh Token 與設定 `.env`

安裝同步依賴後執行一次性授權工具：

```powershell
.venv\Scripts\python.exe -m pip install -r requirements-highlights.txt
.venv\Scripts\python.exe scripts/setup_google_oauth.py --client-secrets "你的client_secret.json路徑" --write-env
```

腳本會：
1. 開啟瀏覽器請你登入 **目標 YouTube 頻道** 所屬的 Google 帳號。
2. 印出驗證後的頻道名稱與 ID，避免誤傳至錯誤頻道。
3. 自動搜尋 Google Drive `pirates_baseball/highlights` 資料夾 ID 並安全寫入 `.env`（不會覆蓋既有 `GEMINI_API_KEY`）。

### YouTube 品牌帳戶（Brand Account）雙 Token 設定（推薦）

若要上傳影片至「品牌帳戶」頻道（例如 `@ethanyckao_baseball`），因 Google OAuth 合併請求 Drive ＋ YouTube 權限時會阻擋無 Drive 服務的品牌帳戶，請執行純 YouTube 模式取得獨立 `YOUTUBE_REFRESH_TOKEN`（沿用既有 `.env` 中的 `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET`，不覆蓋 `GOOGLE_REFRESH_TOKEN`）：

```powershell
.venv\Scripts\python.exe scripts/setup_google_oauth.py --mode youtube --expected-handle @ethanyckao_baseball --write-env
```

### GitHub Repository Secrets 設定

前往 GitHub 專案 `Settings` → `Secrets and variables` → `Actions` → `New repository secret`，新增以下 Secrets：

| Secret 名稱 | 必填 | 說明 |
| :--- | :---: | :--- |
| `GOOGLE_CLIENT_ID` | 必填 | OAuth 2.0 桌面應用程式 Client ID |
| `GOOGLE_CLIENT_SECRET` | 必填 | OAuth 2.0 桌面應用程式 Client Secret |
| `GOOGLE_REFRESH_TOKEN` | 必填 | `setup_google_oauth.py` 取得之個人主帳號 Refresh Token（存取 Drive） |
| `YOUTUBE_REFRESH_TOKEN` | 選填 | 上傳至品牌帳戶頻道時必填（由 `--mode youtube` 取得） |
| `GDRIVE_HIGHLIGHTS_FOLDER_ID` | 必填 | `pirates_baseball/highlights` 的 Google Drive 資料夾 ID |
| `YOUTUBE_HIGHLIGHTS_PLAYLIST_ID` | 選填 | 若要自動加入指定 YouTube 播放清單，填入播放清單 ID |

---

## 三、單場測試資料夾試跑（推薦先從單一場次開始）

系統會自動略過 `mp4_segments/`、`uploaded/` 子資料夾及 `.json` / `.jpg` / `.gdoc` 非影片檔，僅處理場次主精華影片（如 `.mp4`）。

### 1. 本機 `--dry-run` 預覽（不消耗配額、不異動檔案）

```powershell
.venv\Scripts\python.exe src/highlights_sync.py --local-dir "G:\我的雲端硬碟\pirates_baseball\highlights\20261026_468_XegkC7ILcrs_臺中U12小聯盟_G16_台中小海盜黑_vs_台中仁美M" --dry-run
```

### 2. 僅上傳指定單一子資料夾（Drive API 模式）

```powershell
.venv\Scripts\python.exe src/highlights_sync.py --subfolder "20261026_468_XegkC7ILcrs_臺中U12小聯盟_G16_台中小海盜黑_vs_台中仁美M" --dry-run
.venv\Scripts\python.exe src/highlights_sync.py --subfolder "20261026_468_XegkC7ILcrs_臺中U12小聯盟_G16_台中小海盜黑_vs_台中仁美M"
```

### 3. 本機掛載目錄直接上傳至 YouTube

```powershell
.venv\Scripts\python.exe src/highlights_sync.py --local-dir "G:\我的雲端硬碟\pirates_baseball\highlights\20261026_468_XegkC7ILcrs_臺中U12小聯盟_G16_台中小海盜黑_vs_台中仁美M"
```

---

## 四、標準檔案命名與三層配對規則

建議採用以下任一命名方式（可放置於 `highlights/` 根目錄或各場次子資料夾）：

1. **完整標頭格式**（可 100% 鎖定單場）：
   - `20261026_468_XegkC7ILcrs_臺中U12小聯盟_G16_台中小海盜黑_vs_台中仁美M.mp4`
   - 亦可帶官網場次 ID（`id9685`）或資料庫場次 ID（`match157`）。
2. **精簡日常格式**：
   - `2026-10-26_U12_台中小海盜黑_vs_台中仁美M.mp4`
   - 若同日有兩場比賽，可加時間提示例如 `0930` 或 `1100` 消歧義；若單場有多段精華，請加上 `_Part1` / `_Part2`。

---

## 五、人工覆寫與強制驗證

若遇到特殊命名需要人工綁定、解除綁定或忽略，請編輯 `data/highlight_manual_overrides.csv`（UTF-8 BOM）：

```csv
action,video_id,boxscore_url,label,note
bind,xxxxxxxxxxx,https://myscore.games/show_record.php?id=9685&game_id=468,賽事精華,人工補綁
```

修改後執行離線重配對與強制驗證閘道：

```powershell
.venv\Scripts\python.exe src/highlights_match.py
.venv\Scripts\python.exe src/verify.py
.venv\Scripts\python.exe src/export_json.py
```

---

## 六、常見問題排除

- **上傳後 YouTube 顯示為「私人 (private)」而非「不公開 (unlisted)」**：
  - Google Cloud 於 2020 年 7 月後新建且未通過 YouTube API Compliance Audit 的專案，透過 API 上傳的影片會被 YouTube 強制鎖定為 `private`。程式會照常將連結寫入資料庫與看板（並印出 `[WARN]`），你可至 YouTube Studio 手動切為「不公開」，或於 Google Cloud 提交免費合規審核表單。
- **出現 `quotaExceeded` (HTTP 403)**：
  - YouTube 預設免費配額為每日 10,000 units（單支 `videos.insert` 消耗 1,600 units，每日約上限 6 支）。程式預設 `--max-uploads 5`，且每上傳成功 1 支立即寫入 `data/highlight_videos.json` 並移至 `uploaded/`，下次執行不會重複上傳。
