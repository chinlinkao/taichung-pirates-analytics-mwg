# 賽事精華影片自動上傳 YouTube 並回寫戰情看板實行計畫 (IMPLEMENTATION_PLAN_HIGHLIGHTS_AUTO_UPLOAD.md)

> **更新日期**：2026-12-18  
> **適用環境**：GitHub Actions ＋ 本機 Windows 雙用 Python 模組 ＋ Google Drive API v3 ＋ YouTube Data API v3 ＋ GitHub Pages  
> **核心目標**：將放入 Google Drive 指定資料夾（如 `我的雲端硬碟\pirates_baseball\highlights`）的賽事精華影片，全自動續傳上傳至 YouTube 頻道（預設 `unlisted`）並取得影片連結，透過三層配對機制與 CSV 人工覆寫回寫至 SQLite 獨立資料表與靜態 `pirates.json`，最終呈現於前端看板「賽程戰果、官網戰況與比賽影片連結明細表」→「官網戰況與影片連結」欄位中 **「比賽影片」連結右側的「賽事精華 ↗」連結**。

---

## 一、已確認之需求與設計決策

1. **執行架構（雲端＋本機雙用）**：
   - 採用 **GitHub Actions 雲端排程 / 手動觸發 ＋ 本機 Windows Python 模組雙用**設計。
   - 透過 Google Drive API v3（`MediaIoBaseDownload` 16 MB 分塊串流暫存）與 YouTube Data API v3（`MediaFileUpload` 16 MB 分塊 Resumable Upload），完全不受 Google Apps Script 50 MB 檔案大小與 6 分鐘執行時間限制。
2. **Google Drive 來源目錄與雙重防重複上傳機制**：
   - 來源資料夾（例如 `我的雲端硬碟\pirates_baseball\highlights`）透過 `GDRIVE_HIGHLIGHTS_FOLDER_ID` 指定，與既有完整比賽目錄 `pirates_baseball\videos` 同層隔離。
   - 每上傳完成 1 支影片，立即執行兩道防重動作：
     1. 原子寫入 `data/highlight_videos.json`，登記 `drive_file_id` 與 `video_id`（確保遇配額上限或中斷時已完成進度零遺失）。
     2. 自動查詢或建立同目錄下的 `uploaded/` 子資料夾，將來源影片移動至 `uploaded/`。
3. **YouTube 上傳預設設定**：
   - 隱私設定預設為 **`unlisted`（不公開，僅有連結者可觀看）**，分類設為 `17`（Sports）。
   - 預先查詢 `data/pirates.db` 依場次資訊自動組裝標題（如 `【2026秋季 U12】台中小海盜(黑) vs 台中仁美M 賽事精華`，多支時加上 `(Part 1)`，超過 100 字元安全截斷）與說明欄（聯賽名稱、比賽日期與時間、雙方隊名與比分、場地及官網戰況連結）。
   - 選填支援透過 `YOUTUBE_HIGHLIGHTS_PLAYLIST_ID` 自動加入指定 YouTube 播放清單。
4. **資料庫隔離原則（保護既有球員片段三軌管線）**：
   - 新增獨立資料表 **`highlight_videos`** 與 **`match_highlights`**，與既有 `youtube_videos` / `match_videos` 完全隔離。
   - 避免精華影片被 `src/youtube_match.py`（重建時執行 `DELETE FROM match_videos`）清除，也避免誤觸發 `src/clips_pipeline.py`、`scripts/download_match_videos.py`、`scripts/cloud_clips_update.py` 與 `src/verify.py` 的完整比賽轉播下載與 ASR / Scorebug / VLM 三軌對齊管線。
5. **前端呈現位置與設計規範**：
   - 於「賽程戰果與對手分析」頁籤 →「**賽程戰果、官網戰況與比賽影片連結明細表**」→「**官網戰況與影片連結**」欄位中，緊接在「比賽影片 ↗」連結**右側**新增「**賽事精華 ↗**」連結（`.ext-link.ext-link--highlight`）。
   - 遵循 Modern Web Guidance（MWG 1.0）`icons` 與無障礙指南，附上星芒 inline SVG（`aria-hidden="true"`、`focusable="false"`）及光暗雙模高對比靛紫色票，與紅色「比賽影片」及金色「Gameday」清晰區隔。

---

## 二、整體系統架構與資料流

```mermaid
flowchart LR
    A["Google Drive 指定資料夾\n(精華影片 MP4/MOV + pa_clips_manifest.json)"] --> B["1. src/highlights_sync.py\n(GitHub Actions / 本機雙用)"]
    B -->|1a. 預查 pirates.db 產生標題說明| C["YouTube Data API v3\nResumable Upload (unlisted)"]
    B -->|1b. md5 增量下載 manifest| M["data/gemini_manifests/\n{video_id}.json + manifest_index.json"]
    C -->|2a. 取得 video_id 與連結| D["data/highlight_videos.json\n(登記 drive_file_id + video_id)"]
    C -->|2b. 移至 uploaded/ 子資料夾| E["Google Drive uploaded/\n(雙重防重複上傳)"]
    D --> F["2. src/highlights_match.py\n(離線三層配對 + CSV 覆寫)"]
    F --> G["data/pirates.db\n(highlight_videos / match_highlights)"]
    G --> IM["2.5 src/import_gemini_manifest.py --apply --allow-empty\n(校準既有打擊/守備秒數 → player_clip_overrides.csv / player-clips.json / Gameday)"]
    M --> IM
    IM --> PB["3. src/export_pbp_review.py --sync-highlights\n(補齊其餘 Gameday 賽事精華連結)"]
    PB --> H["4. src/verify.py & export_json.py"]
    H --> I["web/public/data/pirates.json"]
    I --> J["GitHub Pages 自動部署\n明細表「比賽影片」右側顯示「賽事精華 ↗」"]
```

---

## 三、標準檔案命名規範與三層配對機制（含已驗證實例）

### 實測驗證範例

以實際目錄與檔名 `我的雲端硬碟\pirates_baseball\highlights\20261026_468_XegkC7ILcrs_臺中U12小聯盟_G16_台中小海盜黑_vs_台中仁美M`（含 `.mp4` 等影片副檔名）直接對照 `data/pirates.db` 實測結果如下：

| 檔名片段 | 解析結果 | 資料庫實際對照（`data/pirates.db`） |
| :--- | :--- | :--- |
| `20261026` | 比賽日期 `2026-10-26` | `matches.match_date_iso = '2026-10-26'` |
| `468` | 聯賽編號 `league_id = 468` | `leagues.league_id = 468`（2026 秋季臺中 U12 小聯盟） |
| `XegkC7ILcrs` | 原完整比賽 YouTube `video_id` | 精準命中 `match_videos` → `match_id = 157`（`boxscore_url = https://myscore.games/show_record.php?id=9685&game_id=468`） |
| `臺中U12小聯盟` | 層級 `U12` ＋ 組別 `小聯盟` | `age_group = 'U12'`、`division = '小聯盟'` |
| `G16` | 場次編號（自動剝離不干擾隊名） | 原比賽影片標題：`【臺中U12 小聯盟】G16 台中小海盜黑 vs 台中仁美M` |
| `台中小海盜黑_vs_台中仁美M` | 雙方對戰隊名 | `台中小海盜(黑)` `6 : 9` `台中仁美M`（`match_time = '11:00'`） |

### 三層優先級配對機制

1. **第一層（精準鍵值，100% 鎖定單場）**：檔名任一處含以下任一識別鍵即直接鎖定該場次，且海盜內戰同 `boxscore_url` 雙隊視角自動同步綁定：
   - **原完整比賽 YouTube `video_id`**：自動掃描底線、空白或括號分隔之 11 碼 Token（如 `XegkC7ILcrs`、`[ArSHEORs5n0]`、`yt_ArSHEORs5n0`），反查資料庫 `match_videos.video_id`，**不需強制加中括號或 `yt_` 前綴**。
   - **官網場次 ID**：如 `id9587`（對應 `boxscore_url` 參數 `?id=9587`）。
   - **資料庫場次 ID**：如 `match123` 或 `m123`（對應 `matches.id`）。
2. **第二層（標準人類可讀檔名備援）**：當檔名未附帶第一層精準 ID（例如尚未有完整轉播或純手動命名）時啟用：
   - 原生支援以下兩類命名格式（亦容錯 `YYYY-MM-DD` / `YYYYMMDD` / `YYYY.MM.DD`、`_` / 空白 / `-`、`vs` / `v.s.` / `對`）：
     - 完整標頭格式：`{YYYYMMDD}_{league_id}_{可選video_id}_{地區層級組別}_{G場次}_{客隊}_vs_{主隊}[_選填標記].mp4`
     - 精簡日常格式：`YYYY-MM-DD_{層級}_{海盜隊名}_vs_{對手隊名}[_選填標記].mp4`
   - 自動抽取 `league_id`（如 `468`）作為聯賽精準加權條件，支援無空白連寫之地區層級組別（如 `臺中U12小聯盟`），自動剝離 `G16` 等場次前綴，並複用 `src/youtube_match.py` 的隊名正規化與別名表。
   - **日期比對鐵則**：精華影片常於賽後數日才剪輯上傳，因此嚴格以**檔名解析出的比賽日期**與 `matches.match_date_iso` 進行同日精準比對（同日雙重賽可加註時間如 `0930` 消歧義），絕不以 YouTube 上傳日期誤判。
3. **第三層（人工覆寫與每日自動補綁）**：
   - `data/highlight_manual_overrides.csv`（`utf-8-sig`，欄位：`action,video_id,boxscore_url,label,note`），支援 `bind`、`unbind`、`ignore`。
   - 搭配輸出 `data/highlight_match_mapping_report.csv`（`utf-8-sig`）供查核 `unmatched` / `ambiguous` 項目。
   - 若上傳當下官網尚未公布該場賽程，系統仍先完成上傳並紀錄於 `data/highlight_videos.json`；待每日 `run_pipeline.py`（`update-data.yml`）抓到最新賽程時，將自動離線重跑 `highlights_match.py` 完成補綁。

---

## 四、Google Cloud OAuth2、YouTube API 限制與風險防護

1. **必須使用 OAuth 2.0 桌面憑證（Desktop App Refresh Token）**：
   - YouTube Data API v3 官方不支援 Service Account 上傳影片，因此必須由目標 YouTube 頻道所屬 Google 帳號授權核發 Refresh Token（Scopes：`https://www.googleapis.com/auth/drive` 與 `https://www.googleapis.com/auth/youtube`）。
   - 透過一次性本機工具 `scripts/setup_google_oauth.py` 導引取得並驗證授權頻道名稱／ID，避免誤授權至錯誤頻道。
2. **OAuth 同意畫面必須切換為「正式版 (In Production)」**：
   - 若同意畫面停留在「測試中 (Testing)」，Google 核發的 Refresh Token 將於 **7 天後過期**，導致 GitHub Actions 定期排程失敗。切換為「正式版」即可長期有效（個人／隊內自用不影響功能）。
3. **未通過 YouTube API 審核專案之隱私鎖定規則**：
   - 2020 年 7 月後新建且尚未通過 YouTube API Services 合規審核的 Google Cloud 專案，透過 API 上傳的影片即使指定 `privacyStatus = "unlisted"`，YouTube 端仍可能強制將其鎖定為 `private`（僅頻道本人可見）。
   - 程式會依需求預設送出 `privacyStatus = "unlisted"`，並於 API 回傳後檢查實際權限；若偵測到被降為 `private`，會印出明確警示提醒（不中斷資料庫與看板回寫），使用者可向 Google 提交免費審核或於 YouTube Studio 手動切換為不公開。
4. **YouTube 每日配額與斷點防護**：
   - 預設免費配額為每日 `10,000` units，單支 `videos.insert` 消耗 `1,600` units（每日上限約 **6 支**）。
   - 程式預設每次最多上傳 `--max-uploads 5`，且每完成 1 支立即原子寫入 `data/highlight_videos.json`；若遇 HTTP 403 `quotaExceeded` 會安全中止該輪並保留所有已完成紀錄，下次執行絕不重複上傳。

---

## 五、資料庫 Schema 與前端 JSON 資料契約

### 1. SQLite 新增資料表（`src/db.py`）

```sql
-- 15. 賽事精華影片總表（由 Google Drive 自動上傳至 YouTube 之精華影片紀錄）
CREATE TABLE IF NOT EXISTS highlight_videos (
    video_id            TEXT PRIMARY KEY,
    drive_file_id       TEXT UNIQUE,
    drive_file_name     TEXT NOT NULL,
    channel_id          TEXT,
    title               TEXT NOT NULL,
    url                 TEXT NOT NULL,
    privacy_status      TEXT NOT NULL DEFAULT 'unlisted',
    duration_sec        INTEGER,
    match_date_hint     TEXT,
    part_label          TEXT,
    uploaded_at         TEXT
);

-- 16. 賽程與賽事精華影片多對多關聯表（支援單場多支精華與海盜內戰雙視角同步）
CREATE TABLE IF NOT EXISTS match_highlights (
    match_id            INTEGER NOT NULL REFERENCES matches(id) ON DELETE CASCADE,
    video_id            TEXT NOT NULL REFERENCES highlight_videos(video_id) ON DELETE CASCADE,
    label               TEXT NOT NULL DEFAULT '賽事精華',
    match_confidence    REAL,
    match_source        TEXT NOT NULL DEFAULT 'auto',
    sort_order          INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (match_id, video_id)
);

CREATE INDEX IF NOT EXISTS idx_match_highlights_match_id ON match_highlights(match_id);
CREATE INDEX IF NOT EXISTS idx_match_highlights_video_id ON match_highlights(video_id);
```

### 2. 前端靜態 JSON Schema 擴充（`web/public/data/pirates.json`）

- 每筆 `matches[]` 物件新增：
  ```json
  "highlight_videos": [
    {
      "video_id": "xxxxxxxxxxx",
      "url": "https://www.youtube.com/watch?v=xxxxxxxxxxx",
      "title": "【2026秋季 U12】台中小海盜(黑) vs 台中仁美M 賽事精華",
      "label": "賽事精華"
    }
  ]
  ```
- `meta.counts` 新增：
  - `"highlight_videos"`：已綁定賽程之不重複精華影片數
  - `"matches_with_highlight"`：具備賽事精華連結之賽程筆數

---

## 六、預計新增與修改檔案清單

### A. 資料庫與後端管線
- **[修改] `src/db.py`**：於 `SCHEMA_SQL` 尾端新增 `highlight_videos`、`match_highlights` 資料表與索引（開啟 `PRAGMA foreign_keys = ON;`）。
- **[新增] `src/highlights_match.py`**：離線檔名解析器（Tier 1 / Tier 2）、三層配對引擎、YouTube 自動標題／說明組裝器、`highlight_videos` / `match_highlights` 冪等入庫（同場多支標記 `賽事精華 (Part 1)` / `(Part 2)`，單支標記 `賽事精華`）與 `data/highlight_match_mapping_report.csv`（`utf-8-sig`）報表匯出。
- **[新增] `src/highlights_sync.py`**：Google Drive API v3 + YouTube Data API v3 雙用同步模組（支援 `.env` 與環境變數、16 MB 分塊下載暫存、Resumable Upload + 指數退避重試、`drive_file_id` 去重、自動移至 `uploaded/` 子資料夾、選填加入播放清單、`--dry-run` / `--max-uploads` / `--privacy` / `--folder-id` / `--playlist-id`），並於上傳前透過 `md5Checksum` 增量下載各場次 `pa_clips_manifest.json` 至 `data/gemini_manifests/{video_id}.json`（支援 `--manifests-only`、`--no-manifests`、`--import-manifests`）。
- **[修改] `src/import_gemini_manifest.py`**：解除對 `src/clips_pipeline.py` 的重型影像/語音依賴以相容 GitHub Actions 輕量執行環境，擴充支援掃描 `data/gemini_manifests/{video_id}.json` 與 `--allow-empty` / `--continue-on-error` 安全參數，作為環節 2.5 併入 `sync-highlights.yml`（位於 `highlights_match.py` 之後、`export_pbp_review.py --sync-highlights` 之前）。
- **[新增] `data/gemini_manifests/manifest_index.json`**：追蹤雲端與本地 `pa_clips_manifest.json` 之 `md5Checksum` 與 `video_id` 增量同步索引。
- **[修改] `src/export_json.py`**：防禦性查詢 `match_highlights` 與 `highlight_videos`，輸出 `highlight_videos` 陣列及 `meta.counts` 新計數欄位。
- **[修改] `src/verify.py`**：新增 `check_highlight_videos(conn)`，驗證精華影片 YouTube URL 格式合法性與海盜內戰雙視角綁定一致性（無資料時正常通過不誤報）。
- **[修改] `run_pipeline.py`**：於階段 3 接續執行離線 `match_and_store_highlights(db_path=db_path)`，確保日常賽程更新自動補綁既有精華。
- **[新增] `data/highlight_videos.json`**：初始化空白 JSON 註冊檔（`schema_version: "1.0.0"`, `updated_at: null`, `videos: {}`）。
- **[新增] `data/highlight_manual_overrides.csv`**：初始化含 UTF-8 BOM 表頭之人工覆寫範本（`action,video_id,boxscore_url,label,note`）。

### B. 憑證工具、文件與 GitHub Actions
- **[新增] `requirements-highlights.txt`**：獨立管理 `google-api-python-client`、`google-auth`、`google-auth-oauthlib`、`google-auth-httplib2`、`python-dotenv`，不影響現有每日爬蟲安裝速度。
- **[新增] `scripts/setup_google_oauth.py`**：一次性本機 OAuth 2.0 授權與頻道驗證輔助腳本，產出 `.env` 與 GitHub Secrets 所需設定值。
- **[新增] `docs/HIGHLIGHTS_AUTO_UPLOAD_SETUP.md`**：完整繁體中文設定、命名規範、手動補綁與故障排除手冊。
- **[新增] `.github/workflows/sync-highlights.yml`**：
  - 支援 `workflow_dispatch`（含 `dry_run`、`max_uploads`、`privacy_status`、`subfolder`、`match_only`、`manifests_only`、`run_manifest_import`；排程預設註解待啟用）。
  - 與 `.github/workflows/update-data.yml` 共用 `concurrency: group: "data-pipeline", cancel-in-progress: false`，防止 SQLite 併發推送衝突。
  - 於 `highlights_match.py` 之後、`export_pbp_review.py --sync-highlights` 之前執行 `import_gemini_manifest.py data/gemini_manifests --apply --allow-empty` 完成球員片段秒數校準與受影響 Gameday 重建。
  - 排程缺 Secrets 時僅輸出 `::warning::` 並正常結束；手動觸發缺 Secrets 時明確報錯；僅於 `highlight_videos.json`、`highlight_manual_overrides.csv`、`data/gemini_manifests`、`data/player_clip_overrides.csv`、`data/review_pages`、`web/public/gameday`、`pirates.json` 或 `player-clips.json`（排除 `meta.generated_at`）有實質變動時提交並呼叫 `deploy-web.yml` 部署 GitHub Pages。
- **[修改] `.github/workflows/update-data.yml`**：將 `data/highlight_match_mapping_report.csv`、`data/highlight_videos.json`、`data/highlight_manual_overrides.csv` 納入變動檢查還原與 `git add` 清單。

### C. 前端戰情看板（遵循 MWG 1.0 與無障礙規範）
- **[修改] `web/src/types/data.ts`**：`MatchRecord` 新增 `highlight_videos?: MatchYoutubeVideo[]`、`MatchViewRow` 新增 `highlightVideos: MatchYoutubeVideo[]`、`PiratesDataset["meta"]["counts"]` 新增 `highlight_videos?: number` 與 `matches_with_highlight?: number`。
- **[修改] `web/src/core/filters.ts`**：`computeOpponents` 映射 `highlightVideos: match.highlight_videos ?? []`。
- **[修改] `web/src/views/opponents.ts`**：新增 `createHighlightIconSvg()`（12×12 星芒 inline SVG，`aria-hidden="true"`、`focusable="false"`）；於 `createExternalLinksCell` 的 `row.youtubeVideos` 迴圈緊接右側輸出 `.ext-link.ext-link--highlight` 連結（含 `target="_blank"`、`rel="noopener noreferrer"` 與語意化 `aria-label`）。
- **[修改] `web/src/styles/tokens.css` & `web/src/styles/components.css`**：新增光暗雙模高對比靛紫色票（淺色 `#5b21b6` / `#f5f3ff`、深色 `#ddd6fe` / `#241b3a`，涵蓋 `:root`、`@media (prefers-color-scheme: dark)`、`:root:has(> head > meta[name="color-scheme"][content="dark"])` 與 `@supports (color: light-dark(white, black))`）及 `.ext-link--highlight` 樣式。

---

## 七、驗證與上線驗收計畫

### 1. Python 單元與整合測試（離線 Mock + 暫存 SQLite 閉環）
- 新增 `tests/test_highlights_match.py`：驗證實例命名 `20261026_468_XegkC7ILcrs_臺中U12小聯盟_G16_台中小海盜黑_vs_台中仁美M.mp4`、Tier 1（`id9587`、`match123`、`video_id`）、Tier 2（連寫地區層級、海盜內戰雙視角同步、同日雙重賽、多支 Part 排序）、Tier 3 人工覆寫與 `match_and_store_highlights` → `verify.py` → `export_json.py` 全鏈條。
- 新增 `tests/test_highlights_sync.py`：Mock 驗證 Drive 清單過濾、重複 `drive_file_id` 跳過、`unlisted` 續傳上傳、`uploaded/` 自動建立與移動、遇 `quotaExceeded` (403) 保留已完成進度及 `--dry-run` 零副作用。
- 執行指令：
  ```powershell
  .venv\Scripts\python.exe -m pytest tests/test_highlights_match.py tests/test_highlights_sync.py tests/test_youtube_match.py -v
  ```

### 2. 後端強制驗證閘道（`AGENTS.md`）
```powershell
.venv\Scripts\python.exe src/highlights_match.py
.venv\Scripts\python.exe src/verify.py
.venv\Scripts\python.exe src/export_json.py
```

### 3. 前端強制驗證閘道（`AGENTS.md`）
- 擴充 `web/src/tests/stats.test.ts`，補齊 `highlight_videos` → `highlightVideos` 映射、連結格式與海盜內戰雙視角一致性測試。
- 依序執行並確認全數通過：
  ```powershell
  Set-Location web; npm run typecheck; npm test; npm run build
  npx.cmd modern-web-guidance@latest legacy-scan ./web/src
  ```

### 4. 首次實機連線驗收（於程式碼實作完成後執行）
1. 依 `docs/HIGHLIGHTS_AUTO_UPLOAD_SETUP.md` 執行 `.venv\Scripts\python.exe scripts/setup_google_oauth.py` 取得憑證並設定 `.env` / GitHub Secrets。
2. 將測試精華影片放入 `我的雲端硬碟\pirates_baseball\highlights`，先執行 `.venv\Scripts\python.exe src/highlights_sync.py --dry-run` 確認偵測、配對場次與自動標題無誤。
3. 移除 `--dry-run` 正式試跑（或觸發 GitHub Actions `sync-highlights.yml`），確認影片成功上傳為 `unlisted`、Drive 原檔移入 `uploaded/`、`data/pirates.db` 與 `web/public/data/pirates.json` 成功回寫，且在「賽程戰果、官網戰況與比賽影片連結明細表」中緊接於「比賽影片 ↗」右側顯示「賽事精華 ↗」。
